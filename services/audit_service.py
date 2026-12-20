"""
Audit Logging Service for SmartLearn.
Records authentication, security, and administrative events in the `audit_logs` table.
NEVER stores passwords, raw OTP values, raw reset tokens, or email provider credentials.
"""

from datetime import datetime, timezone
from flask import has_request_context, request
from database.database import execute_db


def utcnow_naive():
    """Return current UTC time as naive datetime for consistent SQLite/PostgreSQL storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_client_ip():
    """Best-effort client IP respecting reverse-proxy headers processed by ProxyFix."""
    if not has_request_context():
        return None
    ip = (request.remote_addr or '').strip()
    return ip[:45] if ip else None


def log_auth_event(action, user_id=None, target_type=None, target_id=None, details=None, ip_address=None):
    """
    Safely persist an audit event. Never raises to avoid interrupting auth flows.
    Callers must never pass raw OTPs, passwords, reset tokens, or provider secrets.
    """
    try:
        resolved_ip = ip_address if ip_address is not None else get_client_ip()
        safe_details = str(details)[:500] if details is not None else None
        execute_db(
            '''
            INSERT INTO audit_logs (user_id, action, target_type, target_id, details, ip_address, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''',
            [user_id, str(action)[:100], target_type, target_id, safe_details, resolved_ip, utcnow_naive()],
        )
    except Exception:
        # Audit failures must never break authentication or leak sensitive state
        pass
