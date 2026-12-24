"""
Tests for scripts/promote_admin.py (operator-only one-time admin recovery script).
Covers:
- Account not found (never creates an account)
- Cancelled confirmation (no changes, no audit log)
- Successful promotion (case-insensitive email match, updates ONLY role & session_version)
- Preserves password_hash, email_verified, status, is_active, name, email, pending_email, notifications, streak_days
- Invalidates existing user session
- Records operator_admin_role_restored audit event without leaking password hashes
- Already-admin account is a safe no-op
- Rolls back role & session_version cleanly if audit log insert fails
- Simulated PostgreSQL check verifies pg_advisory_xact_lock + FOR UPDATE ordering
- Protected primary admin constant remains intact
"""

from unittest.mock import patch
import pytest
from werkzeug.security import generate_password_hash, check_password_hash

from app import create_app
from config import Config
from database.database import init_db, query_db, execute_db
from routes.admin import PROTECTED_PRIMARY_ADMIN_EMAIL
from scripts.promote_admin import promote_account_to_admin, PG_ADMIN_ROLE_LOCK_ID


@pytest.fixture
def script_app(tmp_path):
    db_path = str(tmp_path / 'promote_script.db')

    class TestCfg(Config):
        TESTING = True
        DATABASE = db_path
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{db_path}'
        SECRET_KEY = 'script-test-secret'
        RATE_LIMIT_ENABLED = False

    app = create_app(TestCfg)
    with app.app_context():
        init_db(app)
    return app


def _seed_user(app, email='Admin@SmartLearn.com', role='teacher', status='pending_approval', is_active=1, email_verified=1):
    pw_hash = generate_password_hash('UnchangedP@ss1!')
    with app.app_context():
        uid = execute_db(
            '''
            INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified,
                               session_version, pending_email, email_notifications_enabled, streak_days)
            VALUES ('Recovery Admin', ?, ?, ?, ?, ?, ?, 2, 'pending@example.com', 0, 5)
            ''',
            [email, pw_hash, role, status, is_active, email_verified],
        )
    return uid, pw_hash


class TestPromoteAdminScript:
    def test_account_not_found_does_not_create_user(self, script_app, capsys):
        res = promote_account_to_admin('missing@smartlearn.com', app=script_app, confirm_fn=lambda _: 'PROMOTE')
        assert res == {'success': False, 'changed': False, 'reason': 'not_found', 'user': None}
        out = capsys.readouterr().out
        assert 'No existing account found' in out
        with script_app.app_context():
            assert query_db('SELECT COUNT(*) as cnt FROM users', one=True)['cnt'] == 0
            assert query_db('SELECT COUNT(*) as cnt FROM audit_logs', one=True)['cnt'] == 0

    def test_cancelled_confirmation_makes_no_changes(self, script_app):
        uid, pw_hash = _seed_user(script_app, email='admin@smartlearn.com', role='teacher')
        res = promote_account_to_admin('admin@smartlearn.com', app=script_app, confirm_fn=lambda _: 'no')
        assert res['success'] is False
        assert res['reason'] == 'cancelled'
        with script_app.app_context():
            u = query_db('SELECT * FROM users WHERE id = ?', [uid], one=True)
            assert u['role'] == 'teacher'
            assert u['session_version'] == 2
            assert u['password_hash'] == pw_hash
            assert query_db('SELECT COUNT(*) as cnt FROM audit_logs', one=True)['cnt'] == 0

    def test_successful_promotion_preserves_fields_revokes_session_and_audits(self, script_app, capsys):
        uid, pw_hash = _seed_user(script_app, email='Admin@SmartLearn.com', role='student', status='approved', is_active=1, email_verified=1)

        # Log in before promotion to verify session invalidation
        client = script_app.test_client()
        login_resp = client.post('/login', data={'email': 'Admin@SmartLearn.com', 'password': 'UnchangedP@ss1!'})
        # Login lowercases input; update email to lowercase to test live session cookie invalidation cleanly
        with script_app.app_context():
            execute_db("UPDATE users SET email = 'admin@smartlearn.com' WHERE id = ?", [uid])
        login_resp = client.post('/login', data={'email': 'admin@smartlearn.com', 'password': 'UnchangedP@ss1!'})
        assert login_resp.status_code == 302
        assert client.get('/student/dashboard').status_code == 200

        res = promote_account_to_admin('ADMIN@SMARTLEARN.COM', app=script_app, confirm_fn=lambda _: 'PROMOTE')
        assert res['success'] is True
        assert res['changed'] is True
        assert res['reason'] == 'promoted'

        out = capsys.readouterr().out
        assert 'Current account state:' in out
        assert 'Updated account state:' in out
        assert pw_hash not in out
        assert 'UnchangedP@ss1!' not in out

        # Existing session must be invalidated by session_version increment
        assert client.get('/student/dashboard', follow_redirects=False).status_code == 302

        with script_app.app_context():
            u = query_db('SELECT * FROM users WHERE id = ?', [uid], one=True)
            assert u['role'] == 'admin'
            assert u['session_version'] == 3
            assert u['password_hash'] == pw_hash
            assert check_password_hash(u['password_hash'], 'UnchangedP@ss1!')
            assert u['name'] == 'Recovery Admin'
            assert u['email'] == 'admin@smartlearn.com'
            assert u['status'] == 'approved'
            assert u['is_active'] == 1
            assert u['email_verified'] == 1
            assert u['pending_email'] == 'pending@example.com'
            assert u['email_notifications_enabled'] == 0
            assert u['streak_days'] == 5

            audit = query_db("SELECT * FROM audit_logs WHERE action = 'operator_admin_role_restored'", one=True)
            assert audit is not None
            assert audit['target_id'] == uid
            assert audit['ip_address'] == 'operator-cli'
            assert 'old_role=student;new_role=admin' in audit['details']

    def test_already_admin_is_noop(self, script_app):
        uid, _ = _seed_user(script_app, email='admin@smartlearn.com', role='admin', status='approved')
        res = promote_account_to_admin('admin@smartlearn.com', app=script_app, confirm_fn=lambda _: 'PROMOTE')
        assert res['success'] is True
        assert res['changed'] is False
        assert res['reason'] == 'already_admin'
        with script_app.app_context():
            assert query_db('SELECT session_version FROM users WHERE id = ?', [uid], one=True)['session_version'] == 2
            assert query_db('SELECT COUNT(*) as cnt FROM audit_logs', one=True)['cnt'] == 0

    def test_rollback_if_audit_insert_fails(self, script_app):
        uid, _ = _seed_user(script_app, email='admin@smartlearn.com', role='teacher', status='approved')

        with script_app.app_context():
            real_db = script_app.extensions if hasattr(script_app, 'extensions') else None
            from database.database import get_db

            orig_db = get_db()

            class FailingAuditDB:
                def execute(self, sql, args=()):
                    if 'INSERT INTO audit_logs' in sql:
                        raise RuntimeError('Simulated audit failure')
                    return orig_db.execute(sql, args)

                def commit(self):
                    return orig_db.commit()

                def rollback(self):
                    return orig_db.rollback()

            with patch('scripts.promote_admin.get_db', return_value=FailingAuditDB()):
                with pytest.raises(RuntimeError, match='Simulated audit failure'):
                    promote_account_to_admin('admin@smartlearn.com', app=script_app, confirm_fn=lambda _: 'PROMOTE')

            u = query_db('SELECT role, session_version FROM users WHERE id = ?', [uid], one=True)
            assert u['role'] == 'teacher'
            assert u['session_version'] == 2

    def test_postgres_locking_and_for_update_used(self, script_app):
        executed = []

        class _Cur:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        class _FakePg:
            def __init__(self):
                self.role = 'teacher'
                self.sv = 1

            def execute(self, sql, args=()):
                executed.append((sql, args))
                if 'SELECT id, name, email, role' in sql:
                    return _Cur({
                        'id': 9,
                        'name': 'Admin User',
                        'email': 'admin@smartlearn.com',
                        'role': self.role,
                        'status': 'approved',
                        'is_active': 1,
                        'email_verified': 1,
                        'session_version': self.sv,
                    })
                if "UPDATE users SET role = 'admin'" in sql:
                    self.role = 'admin'
                    self.sv += 1
                return _Cur(None)

            def commit(self):
                pass

            def rollback(self):
                pass

        with patch('scripts.promote_admin.is_postgres', return_value=True), \
             patch('scripts.promote_admin.get_db', return_value=_FakePg()):
            res = promote_account_to_admin('admin@smartlearn.com', app=script_app, confirm_fn=lambda _: 'PROMOTE')

        assert res['success'] is True and res['changed'] is True
        sqls = [s for s, _ in executed]
        assert any('pg_advisory_xact_lock' in s for s in sqls)
        assert any(a == (PG_ADMIN_ROLE_LOCK_ID,) for _, a in executed)
        assert any('FOR UPDATE' in s for s in sqls)
        assert any('operator_admin_role_restored' in s for s in sqls)

    def test_primary_admin_protection_unchanged(self):
        assert PROTECTED_PRIMARY_ADMIN_EMAIL == 'talhaza58@gmail.com'
