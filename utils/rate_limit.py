"""
Database-backed Rate Limiting Utility for SmartLearn.
Uses `audit_logs` so limits are enforced consistently across multiple Gunicorn workers
on both SQLite and PostgreSQL without introducing external dependencies like Redis.
"""

from datetime import timedelta
from flask import current_app
from database.database import query_db
from services.audit_service import get_client_ip, utcnow_naive


def check_rate_limit(action, max_attempts, window_seconds, ip_address=None, detail_match=None):
    """
    Check whether the number of recent matching events in `audit_logs` is below `max_attempts`.

    Args:
        action: audit_logs.action string to count (e.g. 'rate_limit_login_fail').
        max_attempts: Maximum permitted events within window_seconds.
        window_seconds: Rolling time window length in seconds.
        ip_address: Optional IP filter; defaults to current request IP when detail_match is None.
        detail_match: Optional exact substring/email key matched via details column.

    Returns:
        tuple (allowed: bool, retry_after_seconds: int)
    """
    if not current_app.config.get('RATE_LIMIT_ENABLED', True):
        return True, 0

    try:
        cutoff = utcnow_naive() - timedelta(seconds=window_seconds)
        sql = 'SELECT COUNT(*) as cnt FROM audit_logs WHERE action = ? AND created_at >= ?'
        params = [action, cutoff]

        if ip_address is None and detail_match is None:
            ip_address = get_client_ip()

        if ip_address:
            sql += ' AND ip_address = ?'
            params.append(ip_address)

        if detail_match:
            sql += ' AND details LIKE ?'
            params.append(f'%{detail_match}%')

        row = query_db(sql, params, one=True)
        count = int(row['cnt']) if row and row['cnt'] is not None else 0
        if count >= max_attempts:
            return False, max(1, int(window_seconds))
        return True, 0
    except Exception:
        # Fail open gracefully if audit table isn't ready yet during bootstrap
        return True, 0
