"""
Admin routes — User management, teacher approval, manual verification,
password-reset initiation, authentication audit logs, system auth settings, and course oversight.
All routes enforce active, approved administrator access via routes.auth.admin_required.
"""

from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app
from flask_login import current_user
from database.database import query_db, execute_db
from routes.auth import admin_required
from services.otp_service import create_and_send_otp
from services.password_reset_service import create_and_send_reset_token
from services.email_service import send_account_approved_email, send_account_rejected_email
from services.settings_service import (
    get_auth_settings,
    validate_and_update_auth_settings,
    OTP_EXPIRY_MIN,
    OTP_EXPIRY_MAX,
    OTP_COOLDOWN_MIN,
    OTP_COOLDOWN_MAX,
)
from services.audit_service import log_auth_event, utcnow_naive

admin_bp = Blueprint('admin', __name__)


def _count_active_admins():
    row = query_db(
        "SELECT COUNT(*) as cnt FROM users WHERE role = 'admin' AND is_active = 1 AND status = 'approved'",
        one=True,
    )
    return int(row['cnt']) if row and row['cnt'] is not None else 0


@admin_bp.route('/dashboard')
@admin_required
def dashboard():
    """Admin dashboard — system-wide statistics and pending approvals."""
    user_stats = query_db('SELECT role, COUNT(*) as count FROM users GROUP BY role')
    user_counts = {row['role']: row['count'] for row in user_stats}

    total_users = sum(user_counts.values())
    total_students = user_counts.get('student', 0)
    total_teachers = user_counts.get('teacher', 0)
    total_admins = user_counts.get('admin', 0)

    pending_teachers_row = query_db(
        "SELECT COUNT(*) as cnt FROM users WHERE role = 'teacher' AND status = 'pending_approval'",
        one=True,
    )
    pending_teachers = int(pending_teachers_row['cnt']) if pending_teachers_row else 0

    unverified_row = query_db(
        "SELECT COUNT(*) as cnt FROM users WHERE email_verified = 0",
        one=True,
    )
    unverified_users = int(unverified_row['cnt']) if unverified_row else 0

    total_courses = query_db('SELECT COUNT(*) as cnt FROM courses', one=True)['cnt']
    total_lessons = query_db('SELECT COUNT(*) as cnt FROM lessons', one=True)['cnt']
    total_quizzes = query_db('SELECT COUNT(*) as cnt FROM quizzes', one=True)['cnt']
    total_enrollments = query_db('SELECT COUNT(*) as cnt FROM enrollments', one=True)['cnt']

    total_emotion_logs = query_db('SELECT COUNT(*) as cnt FROM emotion_logs', one=True)['cnt']
    emotion_dist = query_db('''
        SELECT emotion, COUNT(*) as count FROM emotion_logs GROUP BY emotion ORDER BY count DESC
    ''')

    recent_users = query_db('SELECT * FROM users ORDER BY created_at DESC LIMIT 5')
    recent_attempts = query_db('''
        SELECT qa.*, u.name as student_name, q.title as quiz_title
        FROM quiz_attempts qa
        JOIN users u ON qa.student_id = u.id
        JOIN quizzes q ON qa.quiz_id = q.id
        ORDER BY qa.attempted_at DESC
        LIMIT 5
    ''')

    return render_template(
        'admin_dashboard.html',
        total_users=total_users,
        total_students=total_students,
        total_teachers=total_teachers,
        total_admins=total_admins,
        pending_teachers=pending_teachers,
        unverified_users=unverified_users,
        total_courses=total_courses,
        total_lessons=total_lessons,
        total_quizzes=total_quizzes,
        total_enrollments=total_enrollments,
        total_emotion_logs=total_emotion_logs,
        emotion_dist=emotion_dist,
        recent_users=recent_users,
        recent_attempts=recent_attempts,
    )


@admin_bp.route('/users')
@admin_required
def manage_users():
    """List, search, filter, and manage all users."""
    role_filter = request.args.get('role', '').strip().lower()
    verified_filter = request.args.get('verified', '').strip().lower()
    status_filter = request.args.get('status', '').strip().lower()
    search = request.args.get('search', '').strip()

    query = 'SELECT * FROM users WHERE 1=1'
    params = []

    if role_filter in ('student', 'teacher', 'admin'):
        query += ' AND role = ?'
        params.append(role_filter)

    if verified_filter == 'verified':
        query += ' AND email_verified = 1'
    elif verified_filter == 'unverified':
        query += ' AND email_verified = 0'

    if status_filter in ('unverified', 'pending_approval', 'approved', 'rejected', 'suspended'):
        query += ' AND status = ?'
        params.append(status_filter)

    if search:
        query += ' AND (name LIKE ? OR email LIKE ?)'
        params.extend([f'%{search}%', f'%{search}%'])

    query += ' ORDER BY created_at DESC'
    users = query_db(query, params)

    pending_teachers_count = query_db(
        "SELECT COUNT(*) as cnt FROM users WHERE role = 'teacher' AND status = 'pending_approval'",
        one=True,
    )['cnt']

    return render_template(
        'admin_users.html',
        users=users,
        role_filter=role_filter,
        verified_filter=verified_filter,
        status_filter=status_filter,
        search=search,
        pending_teachers_count=pending_teachers_count,
    )


@admin_bp.route('/users/<int:user_id>/toggle', methods=['POST'])
@admin_required
def toggle_user(user_id):
    """Activate or deactivate a user with self- and last-admin protection."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    if user['id'] == current_user.id:
        flash('You cannot deactivate your own account.', 'warning')
        return redirect(url_for('admin.manage_users'))

    if user['is_active'] and user['role'] == 'admin' and _count_active_admins() <= 1:
        flash('Cannot deactivate the last active administrator account.', 'danger')
        return redirect(url_for('admin.manage_users'))

    new_active = 0 if user['is_active'] else 1
    if new_active == 0:
        execute_db(
            'UPDATE users SET is_active = 0, session_version = COALESCE(session_version, 0) + 1 WHERE id = ?',
            [user_id],
        )
    else:
        execute_db('UPDATE users SET is_active = 1 WHERE id = ?', [user_id])

    action = 'activated' if new_active else 'deactivated'
    log_auth_event(
        'admin_user_toggled',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"action={action};target_email={user['email']};role={user['role']}",
    )
    flash(f'User "{user["name"]}" has been {action}.', 'success')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def delete_user(user_id):
    """Delete a user with self- and last-admin protection."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    if user['id'] == current_user.id:
        flash('You cannot delete your own account.', 'warning')
        return redirect(url_for('admin.manage_users'))

    if user['role'] == 'admin' and user['is_active'] and _count_active_admins() <= 1:
        flash('Cannot delete the last active administrator account.', 'danger')
        return redirect(url_for('admin.manage_users'))

    execute_db('DELETE FROM users WHERE id = ?', [user_id])
    log_auth_event(
        'admin_user_deleted',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"target_email={user['email']};role={user['role']}",
    )
    flash(f'User "{user["name"]}" has been deleted.', 'info')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/resend-verification', methods=['POST'])
@admin_required
def resend_verification(user_id):
    """Resend an email verification OTP to an unverified user."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    if int(user['email_verified'] or 0) == 1 and user['status'] != 'unverified':
        flash(f'User "{user["email"]}" is already verified.', 'info')
        return redirect(url_for('admin.manage_users'))

    ok, msg, _ = create_and_send_otp(user['email'], user_id=user['id'], otp_type='registration')
    log_auth_event(
        'admin_resend_verification',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"target_email={user['email']};sent={int(ok)}",
    )
    if ok:
        flash(f'Verification code sent to {user["email"]}.', 'success')
    else:
        flash(f'Could not send verification email: {msg}', 'warning')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/manual-verify', methods=['POST'])
@admin_required
def manual_verify(user_id):
    """Manually verify a user's email address with an audit record."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    now = utcnow_naive()
    new_status = user['status']
    if user['status'] == 'unverified':
        new_status = 'approved' if user['role'] == 'student' else 'pending_approval'

    execute_db(
        'UPDATE users SET email_verified = 1, email_verified_at = ?, status = ? WHERE id = ?',
        [now, new_status, user_id],
    )
    log_auth_event(
        'admin_user_verified_manually',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"target_email={user['email']};new_status={new_status}",
    )
    flash(f'Manually verified email for "{user["name"]}" (status: {new_status}).', 'success')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/approve', methods=['POST'])
@admin_required
def approve_user(user_id):
    """Approve a pending teacher (or non-admin pending account)."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    if user['role'] == 'admin':
        flash('Admin role status cannot be modified through teacher approval.', 'danger')
        return redirect(url_for('admin.manage_users'))

    execute_db(
        "UPDATE users SET status = 'approved', rejection_reason = NULL WHERE id = ?",
        [user_id],
    )
    log_auth_event(
        'admin_user_approved',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"target_email={user['email']};role={user['role']}",
    )
    if int(user['email_notifications_enabled'] if user['email_notifications_enabled'] is not None else 1):
        send_account_approved_email(user['email'], user['name'])

    flash(f'Approved account for "{user["name"]}".', 'success')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/reject', methods=['POST'])
@admin_required
def reject_user(user_id):
    """Reject a pending teacher (or non-admin pending account)."""
    user = query_db('SELECT * FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    if user['role'] == 'admin':
        flash('Administrator accounts cannot be rejected here.', 'danger')
        return redirect(url_for('admin.manage_users'))

    reason = request.form.get('rejection_reason', '').strip()[:400] or None
    execute_db(
        "UPDATE users SET status = 'rejected', rejection_reason = ?, session_version = COALESCE(session_version, 0) + 1 WHERE id = ?",
        [reason, user_id],
    )
    log_auth_event(
        'admin_user_rejected',
        user_id=current_user.id,
        target_type='user',
        target_id=user_id,
        details=f"target_email={user['email']};role={user['role']}",
    )
    if int(user['email_notifications_enabled'] if user['email_notifications_enabled'] is not None else 1):
        send_account_rejected_email(user['email'], user['name'], reason=reason)

    flash(f'Rejected account for "{user["name"]}".', 'info')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/users/<int:user_id>/send-reset', methods=['POST'])
@admin_required
def send_user_password_reset(user_id):
    """Send a secure single-use password reset link to a user. Never exposes passwords."""
    user = query_db('SELECT id, name, email, role FROM users WHERE id = ?', [user_id], one=True)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('admin.manage_users'))

    ok, msg = create_and_send_reset_token(user, initiated_by_admin_id=current_user.id)
    if ok:
        flash(f'Password reset link sent to {user["email"]}.', 'success')
    else:
        flash(f'Failed to send password reset link: {msg}', 'warning')
    return redirect(url_for('admin.manage_users'))


@admin_bp.route('/activity')
@admin_required
def activity_log():
    """View recent authentication and administrative audit events (no secrets ever stored)."""
    action_filter = request.args.get('action', '').strip()
    search = request.args.get('search', '').strip()

    sql = '''
        SELECT a.*, u.name as actor_name, u.email as actor_email
        FROM audit_logs a
        LEFT JOIN users u ON a.user_id = u.id
        WHERE 1=1
    '''
    params = []

    if action_filter:
        sql += ' AND a.action = ?'
        params.append(action_filter)
    if search:
        sql += ' AND (a.details LIKE ? OR u.email LIKE ? OR a.ip_address LIKE ?)'
        params.extend([f'%{search}%', f'%{search}%', f'%{search}%'])

    sql += ' ORDER BY a.created_at DESC LIMIT 200'
    events = query_db(sql, params)
    distinct_actions = [
        r['action'] for r in query_db('SELECT DISTINCT action FROM audit_logs ORDER BY action ASC')
    ]
    return render_template(
        'admin_activity.html',
        events=events,
        distinct_actions=distinct_actions,
        action_filter=action_filter,
        search=search,
    )


@admin_bp.route('/settings', methods=['GET', 'POST'])
@admin_required
def auth_settings():
    """Admin-only runtime authentication settings (never exposes email secrets)."""
    if request.method == 'POST':
        registration_enabled = request.form.get('registration_enabled') in ('1', 'on', 'true', 'yes')
        otp_expiry_minutes = request.form.get('otp_expiry_minutes', '')
        otp_cooldown_seconds = request.form.get('otp_cooldown_seconds', '')

        ok, errors, updated = validate_and_update_auth_settings(
            registration_enabled=registration_enabled,
            otp_expiry_minutes=otp_expiry_minutes,
            otp_cooldown_seconds=otp_cooldown_seconds,
            updated_by=current_user.id,
        )
        if not ok:
            for err in errors:
                flash(err, 'danger')
        else:
            log_auth_event(
                'admin_settings_updated',
                user_id=current_user.id,
                target_type='system_settings',
                details=(
                    f"registration_enabled={int(updated['registration_enabled'])};"
                    f"otp_expiry={updated['otp_expiry_minutes']};"
                    f"otp_cooldown={updated['otp_cooldown_seconds']}"
                ),
            )
            flash('Authentication settings updated successfully.', 'success')
            return redirect(url_for('admin.auth_settings'))

    settings_data = get_auth_settings()
    # Non-secret status indicators only
    smtp_configured = bool(
        (current_app.config.get('SMTP_HOST') or '').strip()
        and (current_app.config.get('SMTP_USERNAME') or '').strip()
        and (current_app.config.get('SMTP_PASSWORD') or '')
    )
    resend_configured = bool((current_app.config.get('RESEND_API_KEY') or '').strip())

    return render_template(
        'admin_settings.html',
        settings=settings_data,
        otp_expiry_min=OTP_EXPIRY_MIN,
        otp_expiry_max=OTP_EXPIRY_MAX,
        otp_cooldown_min=OTP_COOLDOWN_MIN,
        otp_cooldown_max=OTP_COOLDOWN_MAX,
        smtp_configured=smtp_configured,
        resend_configured=resend_configured,
    )


@admin_bp.route('/courses')
@admin_required
def manage_courses():
    """List and manage all courses."""
    courses = query_db('''
        SELECT c.*, u.name as teacher_name,
               (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as student_count,
               (SELECT COUNT(*) FROM lessons WHERE course_id = c.id) as lesson_count
        FROM courses c
        JOIN users u ON c.teacher_id = u.id
        ORDER BY c.created_at DESC
    ''')
    return render_template('admin_courses.html', courses=courses)


@admin_bp.route('/courses/<int:course_id>/toggle', methods=['POST'])
@admin_required
def toggle_course(course_id):
    """Publish or unpublish a course."""
    course = query_db('SELECT * FROM courses WHERE id = ?', [course_id], one=True)
    if not course:
        flash('Course not found.', 'danger')
        return redirect(url_for('admin.manage_courses'))

    new_status = 0 if course['is_published'] else 1
    execute_db('UPDATE courses SET is_published = ? WHERE id = ?', [new_status, course_id])

    action = 'published' if new_status else 'unpublished'
    log_auth_event(
        'admin_course_toggled',
        user_id=current_user.id,
        target_type='course',
        target_id=course_id,
        details=f"action={action}",
    )
    flash(f'Course "{course["title"]}" has been {action}.', 'success')
    return redirect(url_for('admin.manage_courses'))


@admin_bp.route('/courses/<int:course_id>/delete', methods=['POST'])
@admin_required
def delete_course(course_id):
    """Delete a course."""
    course = query_db('SELECT * FROM courses WHERE id = ?', [course_id], one=True)
    if not course:
        flash('Course not found.', 'danger')
        return redirect(url_for('admin.manage_courses'))

    execute_db('DELETE FROM courses WHERE id = ?', [course_id])
    log_auth_event(
        'admin_course_deleted',
        user_id=current_user.id,
        target_type='course',
        target_id=course_id,
        details=f"title={course['title']}",
    )
    flash(f'Course "{course["title"]}" has been deleted.', 'info')
    return redirect(url_for('admin.manage_courses'))
