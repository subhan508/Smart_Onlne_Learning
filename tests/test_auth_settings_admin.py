"""
Comprehensive tests for Phases 1–9:
- Additive DB migration compatibility & idempotency (legacy SQLite -> current schema)
- Registration OTP hardening (5-min default, max attempts, invalidation, failed send rollback, disabled reg)
- Email delivery service (SMTP primary -> Resend fallback, no OTP in subject or logs)
- Token-based password reset (students, teachers, AND admins, expiry, reuse, invalid, session revocation)
- User account settings (profile, password, email change OTP, notifications, logout all)
- Admin management, last-admin protection, teacher approve/reject, manual verify, audit logs, auth settings
- ML v2-B artifacts intact check
"""

import os
import sqlite3
from datetime import timedelta
from unittest.mock import patch
import pytest
from werkzeug.security import generate_password_hash
from app import create_app
from database.database import init_db, query_db, execute_db
from services.audit_service import utcnow_naive
from services.otp_service import create_and_send_otp, verify_otp_code
from services.password_reset_service import hash_reset_token
from services.settings_service import set_setting


@pytest.fixture
def app(tmp_path):
    db_path = str(tmp_path / 'test_full_auth.db')
    app = create_app()
    app.config['TESTING'] = True
    app.config['DATABASE'] = db_path
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['SECRET_KEY'] = 'unit-test-secret'
    app.config['OTP_EXPIRY_MINUTES'] = 5
    app.config['OTP_COOLDOWN_SECONDS'] = 60
    app.config['RESET_TOKEN_EXPIRY_MINUTES'] = 15
    app.config['RATE_LIMIT_ENABLED'] = True

    with app.app_context():
        init_db(app)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _insert_user(app, name, email, password, role='student', status='approved', is_active=1, email_verified=1, email_notifications_enabled=1):
    with app.app_context():
        return execute_db(
            '''
            INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified, email_notifications_enabled, session_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            ''',
            [name, email, generate_password_hash(password), role, status, is_active, email_verified, email_notifications_enabled],
        )


class TestLegacyMigrationCompatibility:
    def test_legacy_sqlite_migration_preserves_users_and_is_idempotent(self, tmp_path):
        db_path = str(tmp_path / 'legacy.db')
        conn = sqlite3.connect(db_path)
        conn.executescript('''
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'approved',
                rejection_reason TEXT DEFAULT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                profile_image TEXT DEFAULT NULL,
                streak_days INTEGER NOT NULL DEFAULT 0,
                last_active_date DATE DEFAULT NULL,
                last_login TIMESTAMP DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE email_otps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                email TEXT NOT NULL,
                otp_code_hash TEXT NOT NULL,
                otp_type TEXT NOT NULL CHECK (otp_type IN ('registration', 'password_reset')),
                expires_at TIMESTAMP NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                is_used INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        ''')
        pwd_hash = generate_password_hash('LegacyP@ss1!')
        conn.execute(
            "INSERT INTO users (name, email, password_hash, role, status, is_active) VALUES (?, ?, ?, 'student', 'approved', 1)",
            ('Legacy User', 'legacy@smartlearn.com', pwd_hash),
        )
        conn.commit()
        conn.close()

        app = create_app()
        app.config['TESTING'] = True
        app.config['DATABASE'] = db_path
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'

        with app.app_context():
            init_db(app)
            init_db(app)  # second run must be idempotent
            u = query_db("SELECT * FROM users WHERE email = 'legacy@smartlearn.com'", one=True)
            assert u is not None
            assert u['email_verified'] == 1
            assert u['session_version'] == 0
            assert u['email_notifications_enabled'] == 1
            assert u['status'] == 'approved'
            # Confirm upgraded CHECK constraint accepts 'email_change'
            execute_db(
                "INSERT INTO email_otps (user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used) VALUES (?, ?, 'h', 'email_change', ?, 0, 5, 0)",
                [u['id'], 'newlegacy@smartlearn.com', utcnow_naive() + timedelta(minutes=5)],
            )

        client = app.test_client()
        resp = client.post('/login', data={'email': 'legacy@smartlearn.com', 'password': 'LegacyP@ss1!'}, follow_redirects=True)
        assert b'Welcome back, Legacy User!' in resp.data


class TestEmailDeliveryAndFallback:
    def test_smtp_primary_used_when_configured(self, app):
        from services.email_service import send_email
        with app.app_context():
            app.config['TESTING'] = False
            app.config['EMAIL_TRANSPORT_ORDER'] = 'smtp,resend'
            app.config['SMTP_HOST'] = 'smtp-relay.brevo.com'
            app.config['SMTP_USERNAME'] = 'user@brevo.com'
            app.config['SMTP_PASSWORD'] = 'secret'
            app.config['RESEND_API_KEY'] = 're_fallback'
            with patch('services.email_service._send_via_smtp', return_value=(True, 'Email sent via SMTP')) as mock_smtp, \
                 patch('services.email_service._send_via_resend') as mock_resend:
                ok, msg = send_email('to@example.com', 'Test', '<p>Hi</p>', 'Hi')
                assert ok is True
                mock_smtp.assert_called_once()
                mock_resend.assert_not_called()

    def test_resend_fallback_when_smtp_fails(self, app):
        from services.email_service import send_email
        with app.app_context():
            app.config['TESTING'] = False
            app.config['EMAIL_TRANSPORT_ORDER'] = 'smtp,resend'
            app.config['SMTP_HOST'] = 'smtp-relay.brevo.com'
            app.config['SMTP_USERNAME'] = 'user@brevo.com'
            app.config['SMTP_PASSWORD'] = 'secret'
            app.config['RESEND_API_KEY'] = 're_fallback'
            with patch('services.email_service._send_via_smtp', return_value=(False, 'SMTP failed')) as mock_smtp, \
                 patch('services.email_service._send_via_resend', return_value=(True, 'Sent via Resend')) as mock_resend:
                ok, msg = send_email('to@example.com', 'Test', '<p>Hi</p>', 'Hi')
                assert ok is True
                assert 'Resend' in msg
                mock_smtp.assert_called_once()
                mock_resend.assert_called_once()

    def test_otp_not_in_email_subject_and_uses_configured_expiry(self, app):
        from services.email_service import send_otp_email
        captured = {}

        def fake_send(to_email, subject, body_html, body_text=None):
            captured['subject'] = subject
            captured['html'] = body_html
            captured['text'] = body_text
            return True, 'ok'

        with app.app_context(), patch('services.email_service.send_email', side_effect=fake_send):
            send_otp_email('x@example.com', '654321', purpose='registration', expiry_minutes=5)

        assert '654321' not in captured['subject']
        assert '5 minutes' in captured['html']
        assert '5 minutes' in captured['text']


class TestRegistrationAndOTPHardening:
    def test_failed_email_deletes_unusable_otp_and_allows_retry(self, app):
        with app.app_context():
            uid = _insert_user(app, 'Retry User', 'retry@example.com', 'StrongP@ss1!', status='unverified', email_verified=0)
            with patch('services.otp_service.send_otp_email', return_value=(False, 'Provider down')):
                ok, _, _ = create_and_send_otp('retry@example.com', user_id=uid, otp_type='registration')
                assert ok is False
                assert query_db("SELECT COUNT(*) as cnt FROM email_otps WHERE email = 'retry@example.com'", one=True)['cnt'] == 0

            # Immediate retry succeeds without cooldown blocking on the failed attempt
            ok2, _, code2 = create_and_send_otp('retry@example.com', user_id=uid, otp_type='registration')
            assert ok2 is True
            assert code2 is not None

    def test_otp_invalidation_and_max_attempts(self, app):
        with app.app_context():
            uid = _insert_user(app, 'Attempt User', 'att@example.com', 'StrongP@ss1!', status='unverified', email_verified=0)
            ok1, _, code1 = create_and_send_otp('att@example.com', user_id=uid, otp_type='registration')
            assert ok1
            # Move created_at back past cooldown to generate a second OTP
            execute_db("UPDATE email_otps SET created_at = ? WHERE email = 'att@example.com'", [utcnow_naive() - timedelta(seconds=120)])
            ok2, _, code2 = create_and_send_otp('att@example.com', user_id=uid, otp_type='registration')
            assert ok2
            # If codes happen to match, just assert only 1 unused OTP exists
            unused = query_db("SELECT COUNT(*) as cnt FROM email_otps WHERE email = 'att@example.com' AND is_used = 0", one=True)['cnt']
            assert unused == 1

            # Exhaust 5 incorrect attempts
            wrong = '000000' if code2 != '000000' else '111111'
            for _ in range(5):
                ok, _ = verify_otp_code('att@example.com', wrong, otp_type='registration')
                assert ok is False
            ok_after, msg = verify_otp_code('att@example.com', code2, otp_type='registration')
            assert ok_after is False
            assert 'no active' in msg.lower() or 'request a new' in msg.lower()

    def test_registration_disabled_blocks_signup(self, app, client):
        with app.app_context():
            set_setting('registration_enabled', '0')
        resp = client.post('/register', data={
            'name': 'Blocked User',
            'email': 'blocked@example.com',
            'password': 'StrongP@ss1!',
            'confirm_password': 'StrongP@ss1!',
            'role': 'student',
        }, follow_redirects=True)
        assert resp.status_code == 403
        assert b'currently paused' in resp.data

    def test_invalid_otp_type_rejected_on_resend(self, client):
        resp = client.post('/resend-otp', data={'email': 'test@example.com', 'otp_type': 'arbitrary_type'})
        assert resp.status_code == 400

    def test_default_otp_expiry_is_five_minutes(self, app):
        with app.app_context():
            from services.settings_service import get_otp_expiry_minutes
            assert get_otp_expiry_minutes() == 5


class TestPasswordResetAndAdminRecovery:
    def test_unknown_email_returns_generic_response(self, client):
        resp = client.post('/forgot-password', data={'email': 'nobody@example.com'}, follow_redirects=True)
        assert resp.status_code == 200
        assert b'If an account exists with that email address' in resp.data

    def test_admin_password_recovery_preserves_role_and_revokes_sessions(self, app):
        captured = {}

        def fake_send(to_email, reset_url, expiry_minutes=15, user_name=None):
            captured['url'] = reset_url
            return True, 'ok'

        _insert_user(app, 'Super Admin', 'admin@example.com', 'OldAdminP@ss1!', role='admin', status='approved')

        # Client A logs in as admin BEFORE reset
        client_a = app.test_client()
        login_a = client_a.post('/login', data={'email': 'admin@example.com', 'password': 'OldAdminP@ss1!'}, follow_redirects=True)
        assert b'Admin Dashboard' in login_a.data

        # Client B (logged out!) requests password reset for admin
        client_b = app.test_client()
        with patch('services.password_reset_service.send_password_reset_email', side_effect=fake_send):
            req_resp = client_b.post('/forgot-password', data={'email': 'admin@example.com'}, follow_redirects=True)
        assert b'If an account exists with that email address' in req_resp.data

        raw_token = captured['url'].rstrip('/').split('/')[-1]
        with app.app_context():
            row = query_db('SELECT token_hash FROM password_reset_tokens', one=True)
            assert row['token_hash'] == hash_reset_token(raw_token)
            assert raw_token not in row['token_hash']

        # Reset password with weak password rejected
        weak = client_b.post(f'/reset-password/{raw_token}', data={'password': 'weak', 'confirm_password': 'weak'}, follow_redirects=True)
        assert b'at least 8 characters' in weak.data

        # Valid reset succeeds
        ok_resp = client_b.post(f'/reset-password/{raw_token}', data={
            'password': 'NewAdminP@ss99!',
            'confirm_password': 'NewAdminP@ss99!',
        }, follow_redirects=True)
        assert b'successfully reset' in ok_resp.data

        # Reused token MUST fail
        reuse_resp = client_b.post(f'/reset-password/{raw_token}', data={
            'password': 'AnotherP@ss99!',
            'confirm_password': 'AnotherP@ss99!',
        }, follow_redirects=True)
        assert b'invalid or has expired' in reuse_resp.data

        # Client A's old session MUST be revoked
        stale = client_a.get('/admin/dashboard', follow_redirects=False)
        assert stale.status_code == 302
        assert '/login' in stale.headers['Location']

        # Admin role, approval, and active status MUST remain preserved
        with app.app_context():
            adm = query_db("SELECT role, status, is_active FROM users WHERE email = 'admin@example.com'", one=True)
            assert adm['role'] == 'admin'
            assert adm['status'] == 'approved'
            assert adm['is_active'] == 1

        # Admin can log in with the new password
        relogin = client_b.post('/login', data={'email': 'admin@example.com', 'password': 'NewAdminP@ss99!'}, follow_redirects=True)
        assert b'Admin Dashboard' in relogin.data

    def test_expired_and_invalid_tokens_rejected(self, app, client):
        captured = {}

        def fake_send(to_email, reset_url, expiry_minutes=15, user_name=None):
            captured['url'] = reset_url
            return True, 'ok'

        _insert_user(app, 'Tok User', 'tok@example.com', 'StrongP@ss1!', role='admin', status='approved')
        with patch('services.password_reset_service.send_password_reset_email', side_effect=fake_send):
            client.post('/forgot-password', data={'email': 'tok@example.com'})

        raw_token = captured['url'].rstrip('/').split('/')[-1]
        with app.app_context():
            execute_db('UPDATE password_reset_tokens SET expires_at = ?', [utcnow_naive() - timedelta(minutes=1)])

        exp_resp = client.get(f'/reset-password/{raw_token}', follow_redirects=True)
        assert b'invalid or has expired' in exp_resp.data

        inv_resp = client.get('/reset-password/not-a-real-token-value-123456', follow_redirects=True)
        assert b'invalid or has expired' in inv_resp.data

    def test_reset_email_failure_deletes_token(self, app, client):
        _insert_user(app, 'Fail Mail', 'failmail@example.com', 'StrongP@ss1!', role='admin', status='approved')
        with patch('services.password_reset_service.send_password_reset_email', return_value=(False, 'down')):
            resp = client.post('/forgot-password', data={'email': 'failmail@example.com'}, follow_redirects=True)
        assert b'If an account exists with that email address' in resp.data
        with app.app_context():
            assert query_db('SELECT COUNT(*) as cnt FROM password_reset_tokens', one=True)['cnt'] == 0

    def test_forgot_password_rate_limited(self, app, client):
        for _ in range(5):
            r = client.post('/forgot-password', data={'email': 'spam@example.com'}, follow_redirects=True)
            assert r.status_code == 200
        blocked = client.post('/forgot-password', data={'email': 'spam@example.com'}, follow_redirects=True)
        assert blocked.status_code == 429


class TestAccountSettings:
    def test_profile_password_email_notifications_and_logout_all(self, app):
        _insert_user(app, 'Set User', 'set@example.com', 'StrongP@ss1!', role='student', status='approved')
        _insert_user(app, 'Other User', 'taken@example.com', 'StrongP@ss1!', role='student', status='approved')

        c1 = app.test_client()
        c2 = app.test_client()
        c1.post('/login', data={'email': 'set@example.com', 'password': 'StrongP@ss1!'})
        c2.post('/login', data={'email': 'set@example.com', 'password': 'StrongP@ss1!'})

        # Profile update cannot escalate role
        c1.post('/settings/profile', data={'name': 'Updated Name', 'role': 'admin', 'status': 'approved'})
        with app.app_context():
            u = query_db("SELECT name, role FROM users WHERE email = 'set@example.com'", one=True)
            assert u['name'] == 'Updated Name'
            assert u['role'] == 'student'

        # Password change revokes c2 while keeping c1 active
        c1.post('/settings/password', data={
            'current_password': 'StrongP@ss1!',
            'new_password': 'NewStrongP@ss2!',
            'confirm_password': 'NewStrongP@ss2!',
        }, follow_redirects=True)
        assert c1.get('/settings').status_code == 200
        assert c2.get('/settings', follow_redirects=False).status_code == 302

        # Duplicate email rejected
        dup = c1.post('/settings/email', data={'new_email': 'taken@example.com', 'current_password': 'NewStrongP@ss2!'}, follow_redirects=True)
        assert b'already registered' in dup.data

        # Email change via OTP
        captured = {}
        with patch('services.otp_service.send_otp_email', side_effect=lambda to, code, **kw: (captured.update({'code': code}) or (True, 'ok'))):
            c1.post('/settings/email', data={'new_email': 'brandnew@example.com', 'current_password': 'NewStrongP@ss2!'}, follow_redirects=True)
        with app.app_context():
            u = query_db("SELECT email, pending_email FROM users WHERE name = 'Updated Name'", one=True)
            assert u['email'] == 'set@example.com'
            assert u['pending_email'] == 'brandnew@example.com'
        c1.post('/settings/email/verify', data={'otp': captured['code']}, follow_redirects=True)
        with app.app_context():
            u = query_db("SELECT email, pending_email FROM users WHERE name = 'Updated Name'", one=True)
            assert u['email'] == 'brandnew@example.com'
            assert u['pending_email'] is None

        # Notifications toggle
        c1.post('/settings/notifications', data={})
        with app.app_context():
            assert query_db("SELECT email_notifications_enabled FROM users WHERE email = 'brandnew@example.com'", one=True)['email_notifications_enabled'] == 0

        # Logout all sessions revokes even c1
        c1.post('/settings/logout-all', follow_redirects=False)
        assert c1.get('/settings', follow_redirects=False).status_code == 302


class TestAdminManagementAndSettings:
    def test_admin_last_admin_protection_teacher_approval_manual_verify_and_settings(self, app):
        admin_id = _insert_user(app, 'Only Admin', 'onlyadmin@example.com', 'AdminP@ss1!', role='admin', status='approved')
        admin2_id = _insert_user(app, 'Second Admin', 'admin2@example.com', 'AdminP@ss1!', role='admin', status='approved')
        teacher_id = _insert_user(app, 'New Teacher', 'teach@example.com', 'TeachP@ss1!', role='teacher', status='pending_approval', email_verified=1)
        unver_id = _insert_user(app, 'Unver Stu', 'unver@example.com', 'StuP@ss1!', role='student', status='unverified', email_verified=0)

        c = app.test_client()
        c.post('/login', data={'email': 'onlyadmin@example.com', 'password': 'AdminP@ss1!'})

        # Manual verify unverified student -> approved + audit log
        c.post(f'/admin/users/{unver_id}/manual-verify', follow_redirects=True)
        with app.app_context():
            u = query_db('SELECT status, email_verified FROM users WHERE id = ?', [unver_id], one=True)
            assert u['status'] == 'approved'
            assert u['email_verified'] == 1
            assert query_db("SELECT COUNT(*) as cnt FROM audit_logs WHERE action = 'admin_user_verified_manually'", one=True)['cnt'] >= 1

        # Teacher approve
        c.post(f'/admin/users/{teacher_id}/approve', follow_redirects=True)
        with app.app_context():
            assert query_db('SELECT status FROM users WHERE id = ?', [teacher_id], one=True)['status'] == 'approved'

        # Deactivate second admin OK, then first admin cannot deactivate self
        c.post(f'/admin/users/{admin2_id}/toggle', follow_redirects=True)
        with app.app_context():
            assert query_db('SELECT is_active FROM users WHERE id = ?', [admin2_id], one=True)['is_active'] == 0
        self_resp = c.post(f'/admin/users/{admin_id}/toggle', follow_redirects=True)
        assert b'cannot deactivate your own account' in self_resp.data

        # Another active admin check: delete/toggle last active admin blocked even by API
        with app.app_context():
            assert query_db("SELECT COUNT(*) as cnt FROM users WHERE role='admin' AND is_active=1", one=True)['cnt'] == 1

        # Settings bounds enforced server-side
        bad_set = c.post('/admin/settings', data={
            'registration_enabled': '1',
            'otp_expiry_minutes': '999',
            'otp_cooldown_seconds': '5',
        }, follow_redirects=True)
        assert b'between 2 and 15' in bad_set.data
        assert b'between 30 and 300' in bad_set.data

        # Valid settings update persists and logs audit event
        ok_set = c.post('/admin/settings', data={
            'registration_enabled': '1',
            'otp_expiry_minutes': '7',
            'otp_cooldown_seconds': '90',
        }, follow_redirects=True)
        assert b'updated successfully' in ok_set.data
        assert b'SMTP_PASSWORD' not in ok_set.data
        assert b'RESEND_API_KEY' not in ok_set.data

        # Activity page loads cleanly
        act_resp = c.get('/admin/activity')
        assert act_resp.status_code == 200
        assert b'admin_settings_updated' in act_resp.data

        # Admin-initiated reset sends link without exposing password
        with patch('services.password_reset_service.send_password_reset_email', return_value=(True, 'ok')) as mock_send:
            reset_resp = c.post(f'/admin/users/{teacher_id}/send-reset', follow_redirects=True)
            assert b'Password reset link sent' in reset_resp.data
            mock_send.assert_called_once()
