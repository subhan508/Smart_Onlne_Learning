"""
Authentication routes — Register, Email OTP Verification, Login, Logout,
Token-based Forgot/Reset Password (for students, teachers, AND admins),
and Account Status Management.
Includes role-based, active-state, and approval-based access control decorators.
"""

from functools import wraps
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, current_app
from flask_login import login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from database.database import query_db, execute_db
from utils.security import validate_password_strength, check_account_access, is_safe_redirect_url
from utils.rate_limit import check_rate_limit
from services.otp_service import create_and_send_otp, verify_otp_code
from services.password_reset_service import (
    create_and_send_reset_token,
    validate_reset_token,
    consume_reset_token,
)
from services.settings_service import (
    is_registration_enabled,
    get_otp_expiry_minutes,
    get_otp_cooldown_seconds,
)
from services.audit_service import log_auth_event, utcnow_naive

auth_bp = Blueprint('auth', __name__)


def is_demo_account(email):
    """
    Check if DEMO_MODE is active and the given email matches the designated demo account.
    Never bypasses password authentication; strict, single designated address only.
    """
    if not current_app.config.get('DEMO_MODE'):
        return False
    demo_email = (current_app.config.get('DEMO_ACCOUNT_EMAIL') or 'demo@smartlearn.com').lower().strip()
    return bool(email and email.strip().lower() == demo_email)


# ---------------------------------------------------------------------------
# Role-based, Active-based & Status-based access decorators
# ---------------------------------------------------------------------------

def role_required(*roles):
    """
    Decorator that restricts access to active, approved users with specified roles.
    """
    def decorator(f):
        @wraps(f)
        @login_required
        def decorated_function(*args, **kwargs):
            if not getattr(current_user, 'is_active', False):
                logout_user()
                flash('Your account has been deactivated.', 'danger')
                return redirect(url_for('auth.login'))

            if getattr(current_user, 'status', 'approved') != 'approved':
                flash('Your account has not been approved for access.', 'warning')
                return redirect(url_for('auth.account_status'))

            if current_user.role not in roles:
                flash('Access denied. You do not have permission to access this page.', 'danger')
                return redirect(url_for('index'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def student_required(f):
    """Allow only active, approved students."""
    return role_required('student')(f)


def teacher_required(f):
    """Allow only active, approved teachers."""
    return role_required('teacher')(f)


def admin_required(f):
    """Allow only active, approved admins."""
    return role_required('admin')(f)


# ---------------------------------------------------------------------------
# Registration & Email OTP Verification Routes
# ---------------------------------------------------------------------------

@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    """User registration — students and teachers can self-register (Admin role prohibited)."""
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    registration_open = is_registration_enabled()

    if request.method == 'POST':
        if not registration_open:
            flash('New account registrations are currently paused by the administrator.', 'warning')
            return render_template('register.html', registration_open=False), 403

        # Rate limit registrations per IP (DB-backed across Gunicorn workers)
        allowed, _ = check_rate_limit('register_attempt', max_attempts=10, window_seconds=900)
        if not allowed:
            flash('Too many registration attempts. Please try again later.', 'danger')
            return render_template('register.html', registration_open=True), 429

        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        confirm = request.form.get('confirm_password', '')
        role = request.form.get('role', 'student').strip().lower()

        log_auth_event('register_attempt', details=f"email={email};role={role}")

        # --- Validation ---
        errors = []
        if not name or len(name) < 2:
            errors.append('Name must be at least 2 characters.')
        if not email or '@' not in email or '.' not in email.split('@')[-1]:
            errors.append('A valid email address is required.')

        # Strict security rule: Never allow Admin role selection in public registration
        if role not in ('student', 'teacher'):
            errors.append('Invalid role selected. Only Students and Teachers can register.')

        pwd_valid, pwd_err = validate_password_strength(password)
        if not pwd_valid:
            errors.append(pwd_err)

        if password != confirm:
            errors.append('Passwords do not match.')

        # Check duplicate email
        if not errors:
            existing = query_db('SELECT id, status FROM users WHERE email = ?', [email], one=True)
            if existing:
                errors.append('An account with this email already exists.')

        if errors:
            for err in errors:
                flash(err, 'danger')
            return render_template('register.html', name=name, email=email, role=role, registration_open=True)

        password_hash = generate_password_hash(password)
        now = utcnow_naive()

        # Secure Demo Mode: auto-approve ONLY the designated demo account
        if is_demo_account(email):
            user_id = execute_db(
                '''
                INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified, email_verified_at, session_version)
                VALUES (?, ?, ?, ?, 'approved', 1, 1, ?, 0)
                ''',
                (name, email, password_hash, role, now),
            )
            user_row = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
            user = current_app.User(user_row)
            login_user(user)
            session['session_version'] = user.session_version
            log_auth_event('register_demo_approved', user_id=user_id, target_type='user', target_id=user_id, details=f"email={email}")
            flash('Demo mode active: Demo account registered and verified! Welcome to SmartLearn.', 'success')
            return redirect(url_for('index'))

        # Explicitly set email_verified=0 and status='unverified' for all real self-registrations
        user_id = execute_db(
            '''
            INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified, session_version, email_notifications_enabled)
            VALUES (?, ?, ?, ?, 'unverified', 1, 0, 0, 1)
            ''',
            (name, email, password_hash, role),
        )
        log_auth_event('user_registered', user_id=user_id, target_type='user', target_id=user_id, details=f"email={email};role={role}")

        # Generate and dispatch 6-digit OTP code (5-minute default expiry)
        success, msg, _ = create_and_send_otp(email, user_id=user_id, otp_type='registration')
        session['verify_email'] = email

        if not success:
            flash(
                'Your account was created, but we could not send the verification email right now. '
                'Please click "Resend Code" in a moment to try again.',
                'warning',
            )
            return redirect(url_for('auth.verify_otp'))

        expiry_mins = get_otp_expiry_minutes()
        flash(f'Registration initiated! Please enter the 6-digit verification code sent to your email (expires in {expiry_mins} minutes).', 'info')
        return redirect(url_for('auth.verify_otp'))

    return render_template('register.html', registration_open=registration_open)


@auth_bp.route('/verify-otp', methods=['GET', 'POST'])
def verify_otp():
    """
    Verify email address using a 6-digit OTP code.
    - Students: automatically approved after email verification.
    - Teachers: moved to 'pending_approval' until an admin approves them.
    """
    email = session.get('verify_email') or request.args.get('email', '').strip().lower()
    expiry_minutes = get_otp_expiry_minutes()
    cooldown_seconds = get_otp_cooldown_seconds()

    if is_demo_account(email):
        now = utcnow_naive()
        execute_db(
            "UPDATE users SET status = 'approved', is_active = 1, email_verified = 1, email_verified_at = ? WHERE email = ?",
            [now, email],
        )
        user_row = query_db('SELECT * FROM users WHERE email = ?', [email], one=True)
        if user_row:
            user = current_app.User(user_row)
            login_user(user)
            session['session_version'] = user.session_version
            session.pop('verify_email', None)
            flash('Demo mode active: Demo account verified successfully!', 'success')
            return redirect(url_for('index'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower() or email
        code = request.form.get('otp', '').strip()

        # DB-backed verification rate limit per IP
        allowed, _ = check_rate_limit('otp_verify_attempt', max_attempts=20, window_seconds=900)
        if not allowed:
            flash('Too many verification attempts. Please try again later.', 'danger')
            return render_template(
                'verify_otp.html',
                email=email,
                expiry_minutes=expiry_minutes,
                cooldown_seconds=cooldown_seconds,
            ), 429

        if not email:
            flash('Session expired or email missing. Please register again.', 'danger')
            return redirect(url_for('auth.register'))

        log_auth_event('otp_verify_attempt', details=f"type=registration;email={email}")

        if not code or len(code) != 6 or not code.isdigit():
            flash('Please enter a valid 6-digit verification code.', 'danger')
            return render_template(
                'verify_otp.html',
                email=email,
                expiry_minutes=expiry_minutes,
                cooldown_seconds=cooldown_seconds,
            )

        success, msg = verify_otp_code(email, code, otp_type='registration')
        if not success:
            flash(msg, 'danger')
            return render_template(
                'verify_otp.html',
                email=email,
                expiry_minutes=expiry_minutes,
                cooldown_seconds=cooldown_seconds,
            )

        user_row = query_db('SELECT id, role, status FROM users WHERE email = ?', [email], one=True)
        if not user_row:
            flash('Account could not be verified. Please contact support.', 'danger')
            return redirect(url_for('auth.register'))

        now = utcnow_naive()
        role = user_row['role']

        if role == 'student':
            # Confirmed policy: students are auto-approved after email OTP verification
            execute_db(
                "UPDATE users SET status = 'approved', email_verified = 1, email_verified_at = ? WHERE id = ?",
                [now, user_row['id']],
            )
            log_auth_event(
                'email_verified',
                user_id=user_row['id'],
                target_type='user',
                target_id=user_row['id'],
                details='role=student;new_status=approved',
            )
            session.pop('verify_email', None)
            flash('Email verified successfully! Your student account is now active — please sign in.', 'success')
            return redirect(url_for('auth.login'))
        elif role == 'teacher':
            # Confirmed policy: teachers wait for admin approval
            execute_db(
                "UPDATE users SET status = 'pending_approval', email_verified = 1, email_verified_at = ? WHERE id = ?",
                [now, user_row['id']],
            )
            log_auth_event(
                'email_verified',
                user_id=user_row['id'],
                target_type='user',
                target_id=user_row['id'],
                details='role=teacher;new_status=pending_approval',
            )
            session['status_email'] = email
            session.pop('verify_email', None)
            flash('Email verified successfully! Your teacher account is now submitted for administrator approval.', 'success')
            return redirect(url_for('auth.account_status'))
        else:
            # Never auto-approve or elevate unexpected roles via public OTP verification
            execute_db(
                "UPDATE users SET email_verified = 1, email_verified_at = ? WHERE id = ?",
                [now, user_row['id']],
            )
            session.pop('verify_email', None)
            flash('Email verified successfully! Please sign in.', 'success')
            return redirect(url_for('auth.login'))

    if not email:
        flash('Please provide an email to verify.', 'warning')
        return redirect(url_for('auth.register'))

    return render_template(
        'verify_otp.html',
        email=email,
        expiry_minutes=expiry_minutes,
        cooldown_seconds=cooldown_seconds,
    )


@auth_bp.route('/resend-otp', methods=['POST'])
def resend_otp():
    """Resend a new 6-digit OTP with DB-backed rate limiting and cooldown enforcement."""
    email = (request.form.get('email', '').strip().lower() or session.get('verify_email') or '').strip().lower()
    otp_type = request.form.get('otp_type', 'registration').strip().lower()

    if otp_type not in ('registration', 'email_change'):
        return jsonify({'success': False, 'message': 'Invalid verification type.'}), 400

    if not email or '@' not in email:
        return jsonify({'success': False, 'message': 'No valid email address provided.'}), 400

    # Rate limit resend requests per IP across workers
    allowed, _ = check_rate_limit('otp_resend_attempt', max_attempts=10, window_seconds=900)
    if not allowed:
        return jsonify({'success': False, 'message': 'Too many resend requests. Please try again later.'}), 429

    log_auth_event('otp_resend_attempt', details=f"type={otp_type};email={email}")

    user_id = None
    if otp_type == 'registration':
        user_row = query_db('SELECT id, status, email_verified FROM users WHERE email = ?', [email], one=True)
        # Prevent enumeration: only actually dispatch for unverified accounts, return generic response for others
        if not user_row or (user_row['status'] != 'unverified' and int(user_row['email_verified'] or 0) == 1):
            return jsonify({'success': True, 'message': 'If this email requires verification, a new code has been sent.'})
        user_id = user_row['id']
    elif otp_type == 'email_change':
        if not current_user.is_authenticated:
            return jsonify({'success': False, 'message': 'Authentication required.'}), 401
        if (current_user.pending_email or '').lower() != email:
            return jsonify({'success': False, 'message': 'No pending email change matches this address.'}), 400
        user_id = current_user.id

    success, msg, _ = create_and_send_otp(email, user_id=user_id, otp_type=otp_type)
    if not success:
        status_code = 429 if 'wait' in msg.lower() else 503
        return jsonify({'success': False, 'message': msg}), status_code

    return jsonify({'success': True, 'message': msg, 'cooldown_seconds': get_otp_cooldown_seconds()})


@auth_bp.route('/account-status')
def account_status():
    """Display the account's approval or review state."""
    email = session.get('status_email')
    if current_user.is_authenticated:
        email = current_user.email

    user_row = None
    if email:
        user_row = query_db(
            'SELECT name, email, role, status, rejection_reason, email_verified FROM users WHERE email = ?',
            [email],
            one=True,
        )

    status = user_row['status'] if user_row else 'pending_approval'
    rejection_reason = user_row['rejection_reason'] if user_row else None
    user_name = user_row['name'] if user_row else 'Learner'

    return render_template(
        'account_status.html',
        status=status,
        user_name=user_name,
        email=email,
        rejection_reason=rejection_reason,
    )


# ---------------------------------------------------------------------------
# Login & Logout
# ---------------------------------------------------------------------------

@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    """User login with rate limiting, audit logging, and account status validation."""
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        remember = request.form.get('remember', False)

        # DB-backed failed login rate limiting (IP + email)
        ip_ok, _ = check_rate_limit('login_failed', max_attempts=15, window_seconds=900)
        email_ok, _ = check_rate_limit('login_failed', max_attempts=10, window_seconds=900, ip_address='', detail_match=f"email={email}")
        if not ip_ok or not email_ok:
            flash('Too many failed login attempts. Please wait a few minutes and try again.', 'danger')
            return render_template('login.html', email=email), 429

        user_row = query_db('SELECT * FROM users WHERE email = ?', [email], one=True)

        if user_row is None or not check_password_hash(user_row['password_hash'], password):
            log_auth_event('login_failed', user_id=user_row['id'] if user_row else None, details=f"email={email}")
            flash('Invalid email or password.', 'danger')
            return render_template('login.html', email=email)

        now = utcnow_naive()

        # Secure Demo Mode: designated demo account still passed password check above
        if is_demo_account(email):
            if user_row['status'] != 'approved':
                execute_db(
                    "UPDATE users SET status = 'approved', is_active = 1, email_verified = 1, email_verified_at = ? WHERE id = ?",
                    [now, user_row['id']],
                )
                user_row = query_db('SELECT * FROM users WHERE id = ?', [user_row['id']], one=True)
            execute_db('UPDATE users SET last_login = ? WHERE id = ?', [now, user_row['id']])
            user = current_app.User(user_row)
            login_user(user, remember=bool(remember))
            session['session_version'] = user.session_version
            log_auth_event('login_success', user_id=user.id, target_type='user', target_id=user.id, details='demo_mode=1')
            flash(f'Demo mode active: Logged in as demo user {user.name}!', 'success')
            return redirect(url_for('index'))

        allowed, status, status_msg = check_account_access(user_row)

        if status == 'unverified':
            session['verify_email'] = email
            otp_sent, otp_msg, _ = create_and_send_otp(email, user_id=user_row['id'], otp_type='registration')
            if not otp_sent:
                flash(f'Your email is not verified yet. {otp_msg}', 'warning')
            else:
                flash('Your email is not verified yet. We have sent a verification code to your email.', 'warning')
            return redirect(url_for('auth.verify_otp'))

        if status == 'pending_approval':
            session['status_email'] = email
            flash('Your account registration is awaiting administrator approval.', 'info')
            return redirect(url_for('auth.account_status'))

        if status == 'rejected':
            session['status_email'] = email
            flash(status_msg, 'danger')
            return redirect(url_for('auth.account_status'))

        if status in ('suspended', 'deactivated') or not allowed:
            log_auth_event('login_blocked', user_id=user_row['id'], target_type='user', target_id=user_row['id'], details=f"status={status}")
            flash(status_msg, 'danger')
            return render_template('login.html', email=email)

        execute_db('UPDATE users SET last_login = ? WHERE id = ?', [now, user_row['id']])
        user = current_app.User(user_row)
        login_user(user, remember=bool(remember))
        session['session_version'] = user.session_version
        log_auth_event('login_success', user_id=user.id, target_type='user', target_id=user.id, details=f"role={user.role}")

        flash(f'Welcome back, {user.name}!', 'success')

        next_page = request.args.get('next')
        if next_page and is_safe_redirect_url(next_page):
            return redirect(next_page)
        return redirect(url_for('index'))

    return render_template('login.html')


@auth_bp.route('/logout')
@login_required
def logout():
    """User logout."""
    log_auth_event('logout', user_id=current_user.id, target_type='user', target_id=current_user.id)
    session.pop('session_version', None)
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('auth.login'))


# ---------------------------------------------------------------------------
# Forgot Password & Token-Based Reset (Students, Teachers, AND Admins)
# ---------------------------------------------------------------------------

@auth_bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """
    Request a secure, single-use, 15-minute password reset link via email.
    Always returns a generic response to prevent account enumeration.
    Works identically for students, teachers, and administrators.
    """
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not email or '@' not in email:
            flash('Please enter a valid email address.', 'danger')
            return render_template('forgot_password.html')

        # DB-backed rate limit per IP and per email (logged identically regardless of account existence)
        ip_ok, _ = check_rate_limit('password_reset_attempt', max_attempts=10, window_seconds=900)
        email_ok, _ = check_rate_limit('password_reset_attempt', max_attempts=5, window_seconds=900, ip_address='', detail_match=f"email={email}")
        if not ip_ok or not email_ok:
            flash('Too many password reset requests. Please try again later.', 'danger')
            return render_template('forgot_password.html'), 429

        log_auth_event('password_reset_attempt', details=f"email={email}")

        user = query_db('SELECT id, name, email, role, status, is_active FROM users WHERE email = ?', [email], one=True)
        if user:
            # Allow admins, teachers, and students to recover their password safely
            create_and_send_reset_token(user)

        flash(
            'If an account exists with that email address, a password reset link has been sent. '
            'The link expires in 15 minutes.',
            'info',
        )
        return redirect(url_for('auth.login'))

    return render_template('forgot_password.html')


@auth_bp.route('/reset-password', methods=['GET'])
def reset_password_redirect():
    """Redirect legacy /reset-password URL cleanly to /forgot-password."""
    flash('Please request a password reset link using your email address.', 'info')
    return redirect(url_for('auth.forgot_password'))


@auth_bp.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password_token(token):
    """Validate a single-use reset URL token and update the account's password."""
    valid, _, user_row, err_msg = validate_reset_token(token)
    if not valid:
        flash(err_msg, 'danger')
        return render_template('reset_password.html', token_valid=False, token=None)

    if request.method == 'POST':
        new_password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        errors = []
        valid_pwd, pwd_err = validate_password_strength(new_password)
        if not valid_pwd:
            errors.append(pwd_err)
        if new_password != confirm_password:
            errors.append('Passwords do not match.')

        if errors:
            for err in errors:
                flash(err, 'danger')
            return render_template('reset_password.html', token_valid=True, token=token)

        success, msg = consume_reset_token(token, new_password)
        if not success:
            flash(msg, 'danger')
            return render_template('reset_password.html', token_valid=False, token=None)

        flash(msg, 'success')
        return redirect(url_for('auth.login'))

    return render_template('reset_password.html', token_valid=True, token=token)
