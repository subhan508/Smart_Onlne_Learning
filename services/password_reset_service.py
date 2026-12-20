"""
Password Reset Token Service for SmartLearn.
Generates cryptographically secure single-use reset URL tokens valid for 15 minutes.
Stores ONLY the SHA-256 hash of each token in `password_reset_tokens`.
NEVER logs raw tokens or passwords.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from flask import current_app, has_request_context, url_for
from werkzeug.security import generate_password_hash
from database.database import query_db, execute_db
from services.audit_service import log_auth_event, get_client_ip, utcnow_naive
from services.email_service import send_password_reset_email


def hash_reset_token(raw_token):
    """Compute SHA-256 hex digest of a raw reset token."""
    return hashlib.sha256((raw_token or '').encode('utf-8')).hexdigest()


def _parse_dt(val):
    if isinstance(val, datetime):
        return val.replace(tzinfo=None) if val.tzinfo else val
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except Exception:
            return None
    return None


def _build_reset_url(raw_token):
    """Build absolute reset link using configured APP_URL or current request host."""
    configured_base = (current_app.config.get('APP_URL') or '').strip().rstrip('/')
    if has_request_context() and (not configured_base or 'localhost' in configured_base):
        return url_for('auth.reset_password_token', token=raw_token, _external=True)
    if configured_base:
        return f"{configured_base}/reset-password/{raw_token}"
    return f"/reset-password/{raw_token}"


def create_and_send_reset_token(user_row, ip_address=None, initiated_by_admin_id=None):
    """
    Create a single-use 15-minute reset token, persist its SHA-256 hash,
    and email the reset link. Works identically for students, teachers, and admins.

    Returns:
        tuple (success: bool, message: str)
    """
    expiry_minutes = int(current_app.config.get('RESET_TOKEN_EXPIRY_MINUTES', 15))
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_reset_token(raw_token)
    now = utcnow_naive()
    expires_at = now + timedelta(minutes=expiry_minutes)
    resolved_ip = ip_address if ip_address is not None else get_client_ip()

    token_id = execute_db(
        '''
        INSERT INTO password_reset_tokens (user_id, token_hash, expires_at, is_used, ip_address, created_at)
        VALUES (?, ?, ?, 0, ?, ?)
        ''',
        [user_row['id'], token_hash, expires_at, resolved_ip, now],
    )

    reset_url = _build_reset_url(raw_token)
    sent, send_err = send_password_reset_email(
        to_email=user_row['email'],
        reset_url=reset_url,
        expiry_minutes=expiry_minutes,
        user_name=user_row['name'],
    )

    if not sent:
        if token_id:
            execute_db('DELETE FROM password_reset_tokens WHERE id = ?', [token_id])
        log_auth_event(
            'password_reset_email_failed',
            user_id=initiated_by_admin_id or user_row['id'],
            target_type='user',
            target_id=user_row['id'],
            details=f"email={user_row['email']}",
            ip_address=resolved_ip,
        )
        return False, "Could not deliver password reset email at this time."

    # Invalidate older unused reset tokens for the same user now that the new email succeeded
    if token_id:
        execute_db(
            'UPDATE password_reset_tokens SET is_used = 1 WHERE user_id = ? AND is_used = 0 AND id != ?',
            [user_row['id'], token_id],
        )
    else:
        execute_db(
            'UPDATE password_reset_tokens SET is_used = 1 WHERE user_id = ? AND is_used = 0 AND created_at < ?',
            [user_row['id'], now],
        )

    event_action = 'admin_reset_initiated' if initiated_by_admin_id else 'password_reset_requested'
    log_auth_event(
        event_action,
        user_id=initiated_by_admin_id or user_row['id'],
        target_type='user',
        target_id=user_row['id'],
        details=f"email={user_row['email']};role={user_row['role']}",
        ip_address=resolved_ip,
    )
    return True, "Password reset link sent."


def validate_reset_token(raw_token):
    """
    Validate a raw reset token against stored SHA-256 hashes.
    Returns (valid: bool, token_row, user_row, error_message: str or None).
    Uses a generic message so account/token details are not leaked.
    """
    generic_err = "This password reset link is invalid or has expired. Please request a new one."
    if not raw_token or len(raw_token) < 20:
        return False, None, None, generic_err

    token_hash = hash_reset_token(raw_token)
    token_row = query_db(
        'SELECT * FROM password_reset_tokens WHERE token_hash = ?',
        [token_hash],
        one=True,
    )
    if not token_row or not hmac.compare_digest(str(token_row['token_hash']), token_hash):
        return False, None, None, generic_err

    if int(token_row['is_used'] or 0) != 0:
        return False, None, None, generic_err

    expires_at = _parse_dt(token_row['expires_at'])
    if not expires_at or utcnow_naive() > expires_at:
        execute_db('UPDATE password_reset_tokens SET is_used = 1 WHERE id = ?', [token_row['id']])
        return False, None, None, generic_err

    user_row = query_db('SELECT * FROM users WHERE id = ?', [token_row['user_id']], one=True)
    if not user_row:
        return False, None, None, generic_err

    return True, token_row, user_row, None


def consume_reset_token(raw_token, new_password):
    """
    Consume a valid reset token:
    - Updates password hash securely.
    - Increments session_version to revoke all existing sessions.
    - Marks this and all other unused reset tokens for the user as used.
    - Preserves user's role, status, and is_active unchanged (including admins).
    - Records audit event without secrets.

    Returns:
        tuple (success: bool, message: str)
    """
    valid, token_row, user_row, err = validate_reset_token(raw_token)
    if not valid:
        log_auth_event(
            'password_reset_failed',
            target_type='password_reset_token',
            details='reason=invalid_or_expired_token',
        )
        return False, err

    now = utcnow_naive()
    new_hash = generate_password_hash(new_password)
    execute_db(
        'UPDATE users SET password_hash = ?, session_version = COALESCE(session_version, 0) + 1 WHERE id = ?',
        [new_hash, user_row['id']],
    )
    execute_db(
        'UPDATE password_reset_tokens SET is_used = 1, used_at = ? WHERE user_id = ? AND is_used = 0',
        [now, user_row['id']],
    )
    log_auth_event(
        'password_reset_completed',
        user_id=user_row['id'],
        target_type='user',
        target_id=user_row['id'],
        details=f"email={user_row['email']};role={user_row['role']};sessions_revoked=1",
    )
    return True, "Your password has been successfully reset! Please log in with your new credentials."
