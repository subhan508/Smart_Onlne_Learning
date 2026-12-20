"""
User Account Settings routes for SmartLearn.
Provides Profile management, Password change (revoking other sessions),
Email change with OTP verification, Notification preferences, and Logout All Sessions.
Every endpoint requires authentication and restricts users to their own account.
"""

from flask import Blueprint, render_template, request, redirect, url_for, flash, session
from flask_login import login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from database.database import query_db, execute_db
from utils.security import validate_password_strength
from utils.rate_limit import check_rate_limit
from services.otp_service import create_and_send_otp, verify_otp_code, invalidate_pending_otps
from services.settings_service import get_otp_expiry_minutes, get_otp_cooldown_seconds
from services.audit_service import log_auth_event, utcnow_naive

settings_bp = Blueprint('settings', __name__)


def _get_current_user_row():
    return query_db('SELECT * FROM users WHERE id = ?', [current_user.id], one=True)


@settings_bp.route('/settings', methods=['GET'])
@login_required
def index():
    """Render the unified responsive account settings page."""
    user_row = _get_current_user_row()
    if not user_row:
        logout_user()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))

    return render_template(
        'settings.html',
        user_data=user_row,
        otp_expiry_minutes=get_otp_expiry_minutes(),
        otp_cooldown_seconds=get_otp_cooldown_seconds(),
    )


@settings_bp.route('/settings/profile', methods=['POST'])
@login_required
def update_profile():
    """Update permitted profile fields only (never role, status, or verification flags)."""
    name = request.form.get('name', '').strip()
    if not name or len(name) < 2:
        flash('Name must be at least 2 characters.', 'danger')
        return redirect(url_for('settings.index') + '#profile')
    if len(name) > 150:
        flash('Name must be 150 characters or fewer.', 'danger')
        return redirect(url_for('settings.index') + '#profile')

    execute_db('UPDATE users SET name = ? WHERE id = ?', [name, current_user.id])
    log_auth_event(
        'profile_updated',
        user_id=current_user.id,
        target_type='user',
        target_id=current_user.id,
        details='fields=name',
    )
    flash('Profile updated successfully.', 'success')
    return redirect(url_for('settings.index') + '#profile')


@settings_bp.route('/settings/password', methods=['POST'])
@login_required
def change_password():
    """Change password after verifying current password; revokes all other sessions."""
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    user_row = _get_current_user_row()
    if not user_row or not check_password_hash(user_row['password_hash'], current_password):
        log_auth_event('password_change_failed', user_id=current_user.id, details='reason=wrong_current_password')
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('settings.index') + '#security')

    valid, err = validate_password_strength(new_password)
    if not valid:
        flash(err, 'danger')
        return redirect(url_for('settings.index') + '#security')

    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('settings.index') + '#security')

    if check_password_hash(user_row['password_hash'], new_password):
        flash('New password must be different from your current password.', 'danger')
        return redirect(url_for('settings.index') + '#security')

    new_hash = generate_password_hash(new_password)
    new_version = int(user_row['session_version'] or 0) + 1
    execute_db(
        'UPDATE users SET password_hash = ?, session_version = ? WHERE id = ?',
        [new_hash, new_version, current_user.id],
    )
    # Keep THIS session active while revoking all other logged-in sessions
    session['session_version'] = new_version
    log_auth_event(
        'password_changed',
        user_id=current_user.id,
        target_type='user',
        target_id=current_user.id,
        details='other_sessions_revoked=1',
    )
    flash('Password updated successfully. All other active sessions have been signed out.', 'success')
    return redirect(url_for('settings.index') + '#security')


@settings_bp.route('/settings/email', methods=['POST'])
@login_required
def request_email_change():
    """Initiate an email change: requires password confirmation + OTP to new email."""
    current_password = request.form.get('current_password', '')
    new_email = request.form.get('new_email', '').strip().lower()

    allowed, _ = check_rate_limit('email_change_attempt', max_attempts=8, window_seconds=900)
    if not allowed:
        flash('Too many email change requests. Please try again later.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    user_row = _get_current_user_row()
    if not user_row or not check_password_hash(user_row['password_hash'], current_password):
        log_auth_event('email_change_failed', user_id=current_user.id, details='reason=wrong_password')
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    if not new_email or '@' not in new_email or '.' not in new_email.split('@')[-1]:
        flash('Please enter a valid new email address.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    if new_email == user_row['email'].lower():
        flash('The new email address must be different from your current email.', 'warning')
        return redirect(url_for('settings.index') + '#email')

    existing = query_db('SELECT id FROM users WHERE email = ? AND id != ?', [new_email, current_user.id], one=True)
    if existing:
        flash('That email address is already registered to another account.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    log_auth_event('email_change_attempt', user_id=current_user.id, details=f"new_email={new_email}")

    # Invalidate any prior pending email OTP if switching target address
    if user_row['pending_email'] and user_row['pending_email'].lower() != new_email:
        invalidate_pending_otps(user_row['pending_email'], 'email_change')

    execute_db('UPDATE users SET pending_email = ? WHERE id = ?', [new_email, current_user.id])

    ok, msg, _ = create_and_send_otp(new_email, user_id=current_user.id, otp_type='email_change')
    if not ok:
        flash(f'Could not send verification code to {new_email}: {msg}', 'warning')
        return redirect(url_for('settings.index') + '#email')

    expiry_mins = get_otp_expiry_minutes()
    flash(f'A 6-digit verification code has been sent to {new_email}. It expires in {expiry_mins} minutes.', 'info')
    return redirect(url_for('settings.index') + '#email')


@settings_bp.route('/settings/email/verify', methods=['POST'])
@login_required
def verify_email_change():
    """Confirm pending email address change via 6-digit OTP."""
    code = request.form.get('otp', '').strip()
    user_row = _get_current_user_row()
    pending_email = (user_row['pending_email'] or '').strip().lower() if user_row else ''

    if not pending_email:
        flash('No pending email change found. Please start a new email change request.', 'warning')
        return redirect(url_for('settings.index') + '#email')

    if not code or len(code) != 6 or not code.isdigit():
        flash('Please enter a valid 6-digit verification code.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    ok, msg = verify_otp_code(pending_email, code, otp_type='email_change')
    if not ok:
        flash(msg, 'danger')
        return redirect(url_for('settings.index') + '#email')

    # Re-check uniqueness to prevent race conditions
    conflict = query_db('SELECT id FROM users WHERE email = ? AND id != ?', [pending_email, current_user.id], one=True)
    if conflict:
        execute_db('UPDATE users SET pending_email = NULL WHERE id = ?', [current_user.id])
        flash('That email address is already in use by another account.', 'danger')
        return redirect(url_for('settings.index') + '#email')

    old_email = user_row['email']
    now = utcnow_naive()
    execute_db(
        'UPDATE users SET email = ?, pending_email = NULL, email_verified = 1, email_verified_at = ? WHERE id = ?',
        [pending_email, now, current_user.id],
    )
    log_auth_event(
        'email_changed',
        user_id=current_user.id,
        target_type='user',
        target_id=current_user.id,
        details=f"old={old_email};new={pending_email}",
    )
    flash(f'Your email address has been updated to {pending_email}.', 'success')
    return redirect(url_for('settings.index') + '#email')


@settings_bp.route('/settings/email/cancel', methods=['POST'])
@login_required
def cancel_email_change():
    """Cancel a pending email change and invalidate its OTPs."""
    user_row = _get_current_user_row()
    if user_row and user_row['pending_email']:
        invalidate_pending_otps(user_row['pending_email'], 'email_change')
        execute_db('UPDATE users SET pending_email = NULL WHERE id = ?', [current_user.id])
        log_auth_event('email_change_cancelled', user_id=current_user.id, target_type='user', target_id=current_user.id)
    flash('Pending email change cancelled.', 'info')
    return redirect(url_for('settings.index') + '#email')


@settings_bp.route('/settings/notifications', methods=['POST'])
@login_required
def update_notifications():
    """
    Update non-essential email notification preferences.
    Security emails (OTP verification, password reset, email change) are always delivered.
    """
    enabled = 1 if request.form.get('email_notifications_enabled') in ('1', 'on', 'true', 'yes') else 0
    execute_db(
        'UPDATE users SET email_notifications_enabled = ? WHERE id = ?',
        [enabled, current_user.id],
    )
    log_auth_event(
        'notification_settings_updated',
        user_id=current_user.id,
        target_type='user',
        target_id=current_user.id,
        details=f"email_notifications_enabled={enabled}",
    )
    flash('Notification preferences saved.', 'success')
    return redirect(url_for('settings.index') + '#notifications')


@settings_bp.route('/settings/logout-all', methods=['POST'])
@login_required
def logout_all_sessions():
    """Revoke all active sessions for the current user by incrementing session_version."""
    user_id = current_user.id
    execute_db(
        'UPDATE users SET session_version = COALESCE(session_version, 0) + 1 WHERE id = ?',
        [user_id],
    )
    log_auth_event(
        'sessions_revoked',
        user_id=user_id,
        target_type='user',
        target_id=user_id,
        details='scope=all_sessions',
    )
    session.pop('session_version', None)
    logout_user()
    flash('All active sessions have been signed out. Please log in again.', 'info')
    return redirect(url_for('auth.login'))
