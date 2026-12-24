#!/usr/bin/env python3
"""
One-time operator-only administrator recovery script for SmartLearn.

Safely grants the 'admin' role to an existing account using the app's configured
database (SQLite locally, PostgreSQL on Render when DATABASE_URL is set).

Usage (from project root / Render Shell):
    python scripts/promote_admin.py --email admin@smartlearn.com

Safety guarantees:
- Never creates a new account if the email does not exist.
- Never modifies password_hash, email_verified, status, is_active, or profile fields.
- Updates ONLY `role = 'admin'` and increments `session_version` (invalidating old sessions).
- Requires explicit interactive operator confirmation ('PROMOTE').
- Uses a single atomic transaction with rollback on failure (locks across Gunicorn workers).
- Records `operator_admin_role_restored` in `audit_logs`.
- Never adds a public endpoint, hardcoded password, auth bypass, or startup promotion.
"""

import argparse
import os
import sys

# Ensure project root is importable when invoked as `python scripts/promote_admin.py`
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import create_app
from database.database import get_db, is_postgres
from services.audit_service import utcnow_naive

PG_ADMIN_ROLE_LOCK_ID = 7391845202


def _format_user_state(row):
    return (
        f"  ID:              {row['id']}\n"
        f"  Name:            {row['name']}\n"
        f"  Email:           {row['email']}\n"
        f"  Role:            {row['role']}\n"
        f"  Status:          {row['status']}\n"
        f"  Active:          {bool(row['is_active'])}\n"
        f"  Email Verified:  {bool(row['email_verified'])}\n"
        f"  Session Version: {row['session_version']}"
    )


def _acquire_lock(db):
    if is_postgres():
        db.execute('SELECT pg_advisory_xact_lock(?)', (PG_ADMIN_ROLE_LOCK_ID,))
    else:
        db.commit()
        db.execute('BEGIN IMMEDIATE')


def promote_account_to_admin(email, app=None, confirm_fn=None):
    """
    Atomically promote an existing account to 'admin' after explicit operator confirmation.

    Returns dict:
        {'success': bool, 'changed': bool, 'reason': str, 'user': dict | None}
    """
    target_email = (email or '').strip().lower()
    if not target_email or '@' not in target_email:
        print('[ERROR] A valid email address is required.')
        return {'success': False, 'changed': False, 'reason': 'invalid_email', 'user': None}

    if confirm_fn is None:
        confirm_fn = input

    if app is None:
        app = create_app()

    with app.app_context():
        select_sql = (
            'SELECT id, name, email, role, status, is_active, email_verified, session_version '
            'FROM users WHERE LOWER(email) = ?'
        )
        if is_postgres():
            select_sql += ' FOR UPDATE'

        db = get_db()
        try:
            _acquire_lock(db)
            row = db.execute(select_sql, [target_email]).fetchone()

            if not row:
                db.rollback()
                print(f"[ABORT] No existing account found for '{target_email}'. No account was created.")
                return {'success': False, 'changed': False, 'reason': 'not_found', 'user': None}

            print('\nCurrent account state:')
            print(_format_user_state(row))

            if row['role'] == 'admin':
                db.rollback()
                print('\n[NO-OP] Account already has the admin role. No changes made.')
                return {'success': True, 'changed': False, 'reason': 'already_admin', 'user': dict(row)}

            prompt = (
                f"\nType 'PROMOTE' to grant the admin role to {row['email']} "
                f"(anything else cancels): "
            )
            answer = (confirm_fn(prompt) or '').strip()
            if answer != 'PROMOTE':
                db.rollback()
                print('[CANCELLED] Confirmation not provided. No changes made.')
                return {'success': False, 'changed': False, 'reason': 'cancelled', 'user': dict(row)}

            old_role = row['role']
            db.execute(
                "UPDATE users SET role = 'admin', session_version = COALESCE(session_version, 0) + 1 WHERE id = ?",
                [row['id']],
            )

            db.execute(
                '''
                INSERT INTO audit_logs (user_id, action, target_type, target_id, details, ip_address, created_at)
                VALUES (NULL, 'operator_admin_role_restored', 'user', ?, ?, 'operator-cli', ?)
                ''',
                [
                    row['id'],
                    f"old_role={old_role};new_role=admin;target_email={row['email']}",
                    utcnow_naive(),
                ],
            )

            db.commit()

            updated = db.execute(
                'SELECT id, name, email, role, status, is_active, email_verified, session_version '
                'FROM users WHERE id = ?',
                [row['id']],
            ).fetchone()

            print('\n[SUCCESS] Account promoted to admin. Previous sessions have been revoked.')
            print('Updated account state:')
            print(_format_user_state(updated))
            return {'success': True, 'changed': True, 'reason': 'promoted', 'user': dict(updated)}
        except Exception as err:
            try:
                db.rollback()
            except Exception:
                pass
            print(f'[ERROR] Promotion failed and was rolled back: {err}')
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='One-time operator recovery script to grant admin role to an existing SmartLearn account.'
    )
    parser.add_argument(
        '--email',
        default='admin@smartlearn.com',
        help='Target account email address (case-insensitive match, default: admin@smartlearn.com)',
    )
    args = parser.parse_args(argv)
    result = promote_account_to_admin(args.email)
    return 0 if result['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
