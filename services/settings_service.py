"""
Runtime System Settings Service for SmartLearn.
Stores non-secret authentication configuration in `system_settings`
with strict server-side validation and safe bounds.
"""

from flask import current_app
from database.database import query_db, execute_db
from services.audit_service import utcnow_naive

# Safe server-side bounds
OTP_EXPIRY_MIN = 2
OTP_EXPIRY_MAX = 15
OTP_COOLDOWN_MIN = 30
OTP_COOLDOWN_MAX = 300

DEFAULT_SETTINGS = {
    'registration_enabled': '1',
    'otp_expiry_minutes': '5',
    'otp_cooldown_seconds': '60',
}


def get_setting(key, default=None):
    """Fetch a single setting value from system_settings, falling back to default."""
    try:
        row = query_db('SELECT value FROM system_settings WHERE key = ?', [key], one=True)
        if row and row['value'] is not None:
            return row['value']
    except Exception:
        pass
    return default if default is not None else DEFAULT_SETTINGS.get(key)


def set_setting(key, value, updated_by=None):
    """Upsert a setting value safely on both SQLite and PostgreSQL."""
    now = utcnow_naive()
    existing = query_db('SELECT key FROM system_settings WHERE key = ?', [key], one=True)
    if existing:
        execute_db(
            'UPDATE system_settings SET value = ?, updated_at = ?, updated_by = ? WHERE key = ?',
            [str(value), now, updated_by, key],
        )
    else:
        execute_db(
            'INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)',
            [key, str(value), now, updated_by],
        )


def _clamp_int(raw_val, low, high, fallback):
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, val))


def is_registration_enabled():
    """Return True if public self-registration is currently enabled."""
    val = get_setting('registration_enabled', '1')
    return str(val).strip().lower() in ('1', 'true', 'yes', 'on')


def get_otp_expiry_minutes():
    """Return active OTP expiry duration in minutes, clamped to safe bounds [2, 15]."""
    fallback = _clamp_int(current_app.config.get('OTP_EXPIRY_MINUTES', 5), OTP_EXPIRY_MIN, OTP_EXPIRY_MAX, 5)
    raw = get_setting('otp_expiry_minutes', fallback)
    return _clamp_int(raw, OTP_EXPIRY_MIN, OTP_EXPIRY_MAX, fallback)


def get_otp_cooldown_seconds():
    """Return active OTP resend cooldown in seconds, clamped to safe bounds [30, 300]."""
    fallback = _clamp_int(current_app.config.get('OTP_COOLDOWN_SECONDS', 60), OTP_COOLDOWN_MIN, OTP_COOLDOWN_MAX, 60)
    raw = get_setting('otp_cooldown_seconds', fallback)
    return _clamp_int(raw, OTP_COOLDOWN_MIN, OTP_COOLDOWN_MAX, fallback)


def get_auth_settings():
    """Return normalized authentication settings dict for admin UI and services."""
    return {
        'registration_enabled': is_registration_enabled(),
        'otp_expiry_minutes': get_otp_expiry_minutes(),
        'otp_cooldown_seconds': get_otp_cooldown_seconds(),
    }


def validate_and_update_auth_settings(registration_enabled, otp_expiry_minutes, otp_cooldown_seconds, updated_by=None):
    """
    Validate bounds strictly on the server and persist auth settings.
    Returns (success: bool, errors: list[str], updated_dict: dict).
    """
    errors = []

    try:
        expiry = int(otp_expiry_minutes)
        if expiry < OTP_EXPIRY_MIN or expiry > OTP_EXPIRY_MAX:
            errors.append(f'OTP expiry must be between {OTP_EXPIRY_MIN} and {OTP_EXPIRY_MAX} minutes.')
    except (TypeError, ValueError):
        errors.append('OTP expiry must be a whole number of minutes.')
        expiry = None

    try:
        cooldown = int(otp_cooldown_seconds)
        if cooldown < OTP_COOLDOWN_MIN or cooldown > OTP_COOLDOWN_MAX:
            errors.append(f'OTP resend cooldown must be between {OTP_COOLDOWN_MIN} and {OTP_COOLDOWN_MAX} seconds.')
    except (TypeError, ValueError):
        errors.append('OTP resend cooldown must be a whole number of seconds.')
        cooldown = None

    if errors:
        return False, errors, get_auth_settings()

    reg_str = '1' if bool(registration_enabled) else '0'
    set_setting('registration_enabled', reg_str, updated_by=updated_by)
    set_setting('otp_expiry_minutes', str(expiry), updated_by=updated_by)
    set_setting('otp_cooldown_seconds', str(cooldown), updated_by=updated_by)

    return True, [], {
        'registration_enabled': bool(registration_enabled),
        'otp_expiry_minutes': expiry,
        'otp_cooldown_seconds': cooldown,
    }
