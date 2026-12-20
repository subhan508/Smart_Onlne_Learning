"""
OTP (One-Time Password) Service for SmartLearn.
Handles generation, hashing, cooldowns, expiry, invalidation, and verification for
6-digit authentication and email-change verification codes.
NEVER logs raw OTP codes.
"""

import secrets
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from flask import current_app
from database.database import query_db, execute_db
from services.email_service import send_otp_email
from services.settings_service import get_otp_expiry_minutes, get_otp_cooldown_seconds
from services.audit_service import log_auth_event, utcnow_naive

ALLOWED_OTP_TYPES = ('registration', 'password_reset', 'email_change')


def generate_otp_code():
    """Generate a cryptographically secure 6-digit numeric OTP."""
    return f"{secrets.randbelow(900000) + 100000}"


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


def create_and_send_otp(email, user_id=None, otp_type="registration"):
    """
    Generate, persist, and dispatch a 6-digit OTP code to the recipient.
    - Enforces configurable resend cooldown (default 60s, bounds 30-300s).
    - Uses configurable expiry (default 5 min, bounds 2-15 min).
    - On email delivery failure, deletes the newly created OTP so retries are safe.
    - On success, invalidates all previous unused OTPs for the same email and type.

    Returns:
        tuple (success: bool, message: str, otp_code: str or None)
    """
    email = (email or '').strip().lower()
    if otp_type not in ALLOWED_OTP_TYPES:
        return False, "Invalid verification type.", None
    if not email or '@' not in email:
        return False, "A valid email address is required.", None

    cooldown_seconds = get_otp_cooldown_seconds()
    expiry_minutes = get_otp_expiry_minutes()
    max_attempts = int(current_app.config.get('OTP_MAX_ATTEMPTS', 5))

    # 1. Check resend cooldown against the most recently delivered OTP
    last_otp = query_db('''
        SELECT created_at FROM email_otps
        WHERE email = ? AND otp_type = ?
        ORDER BY created_at DESC LIMIT 1
    ''', [email, otp_type], one=True)

    if last_otp and last_otp['created_at']:
        created_at = _parse_dt(last_otp['created_at'])
        if created_at:
            elapsed = (utcnow_naive() - created_at).total_seconds()
            if elapsed < cooldown_seconds:
                remaining = max(1, int(cooldown_seconds - elapsed))
                return False, f"Please wait {remaining} seconds before requesting another code.", None

    # 2. Generate new 6-digit code and store only its salted hash
    code = generate_otp_code()
    code_hash = generate_password_hash(code)
    now = utcnow_naive()
    expires_at = now + timedelta(minutes=expiry_minutes)

    new_otp_id = execute_db('''
        INSERT INTO email_otps (user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used, created_at)
        VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?)
    ''', [user_id, email, code_hash, otp_type, expires_at, max_attempts, now])

    # 3. Dispatch email (never include OTP in subject or logs)
    sent, send_err = send_otp_email(email, code, purpose=otp_type, expiry_minutes=expiry_minutes)
    if not sent:
        # Remove the unusable OTP row so it doesn't linger or trigger cooldown on retry
        if new_otp_id:
            execute_db('DELETE FROM email_otps WHERE id = ?', [new_otp_id])
        log_auth_event(
            'otp_send_failed',
            user_id=user_id,
            target_type='otp',
            target_id=new_otp_id,
            details=f"type={otp_type};email={email}",
        )
        return False, "Could not deliver the verification email right now. Please try again shortly.", None

    # 4. Delivery succeeded — invalidate all older unused OTPs for this email & type
    if new_otp_id:
        execute_db('''
            UPDATE email_otps SET is_used = 1
            WHERE email = ? AND otp_type = ? AND is_used = 0 AND id != ?
        ''', [email, otp_type, new_otp_id])
    else:
        execute_db('''
            UPDATE email_otps SET is_used = 1
            WHERE email = ? AND otp_type = ? AND is_used = 0 AND created_at < ?
        ''', [email, otp_type, now])

    log_auth_event(
        'otp_sent',
        user_id=user_id,
        target_type='otp',
        target_id=new_otp_id,
        details=f"type={otp_type};email={email}",
    )
    return True, f"A 6-digit verification code has been sent to {email}.", code


def verify_otp_code(email, code, otp_type="registration"):
    """
    Validate a provided 6-digit OTP code against the database.
    Checks allowed type, expiry, attempt limits, and cryptographic hash match.

    Returns:
        tuple (success: bool, message: str)
    """
    email = (email or '').strip().lower()
    code = str(code or '').strip()

    if otp_type not in ALLOWED_OTP_TYPES:
        return False, "Invalid verification type."

    otp_row = query_db('''
        SELECT * FROM email_otps
        WHERE email = ? AND otp_type = ? AND is_used = 0
        ORDER BY created_at DESC LIMIT 1
    ''', [email, otp_type], one=True)

    if not otp_row:
        return False, "No active verification code found. Please request a new code."

    # Check attempt limit
    attempts = int(otp_row['attempts'] or 0)
    max_attempts = int(otp_row['max_attempts'] or 5)
    if attempts >= max_attempts:
        execute_db('UPDATE email_otps SET is_used = 1 WHERE id = ?', [otp_row['id']])
        log_auth_event(
            'otp_failed',
            user_id=otp_row['user_id'],
            target_type='otp',
            target_id=otp_row['id'],
            details=f"reason=max_attempts;type={otp_type};email={email}",
        )
        return False, "Maximum verification attempts exceeded. Please request a new code."

    # Check expiration
    expires_at = _parse_dt(otp_row['expires_at'])
    if expires_at and utcnow_naive() > expires_at:
        execute_db('UPDATE email_otps SET is_used = 1 WHERE id = ?', [otp_row['id']])
        log_auth_event(
            'otp_failed',
            user_id=otp_row['user_id'],
            target_type='otp',
            target_id=otp_row['id'],
            details=f"reason=expired;type={otp_type};email={email}",
        )
        return False, "This verification code has expired. Please request a new code."

    # Validate code hash
    if not check_password_hash(otp_row['otp_code_hash'], code):
        new_attempts = attempts + 1
        remaining = max_attempts - new_attempts
        execute_db('UPDATE email_otps SET attempts = ? WHERE id = ?', [new_attempts, otp_row['id']])
        if remaining <= 0:
            execute_db('UPDATE email_otps SET is_used = 1 WHERE id = ?', [otp_row['id']])
            log_auth_event(
                'otp_failed',
                user_id=otp_row['user_id'],
                target_type='otp',
                target_id=otp_row['id'],
                details=f"reason=max_attempts_reached;type={otp_type};email={email}",
            )
            return False, "Invalid code. Maximum attempts reached. Please request a new code."
        log_auth_event(
            'otp_failed',
            user_id=otp_row['user_id'],
            target_type='otp',
            target_id=otp_row['id'],
            details=f"reason=mismatch;type={otp_type};email={email}",
        )
        return False, f"Incorrect verification code. {remaining} attempt(s) remaining."

    # Code is valid — mark used
    execute_db('UPDATE email_otps SET is_used = 1 WHERE id = ?', [otp_row['id']])
    log_auth_event(
        'otp_verified',
        user_id=otp_row['user_id'],
        target_type='otp',
        target_id=otp_row['id'],
        details=f"type={otp_type};email={email}",
    )
    return True, "Code verified successfully."


def invalidate_pending_otps(email, otp_type):
    """Invalidate all active unused OTPs for a given email and type."""
    email = (email or '').strip().lower()
    if otp_type not in ALLOWED_OTP_TYPES or not email:
        return
    execute_db(
        'UPDATE email_otps SET is_used = 1 WHERE email = ? AND otp_type = ? AND is_used = 0',
        [email, otp_type],
    )
