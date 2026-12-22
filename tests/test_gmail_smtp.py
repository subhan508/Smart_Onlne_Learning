"""
Mocked Gmail SMTP tests for SmartLearn (SSL port 465, TLS disabled, timeout 8s).
Verifies:
- Exact Gmail SSL configuration handling (SMTP_SSL, no STARTTLS, timeout=8)
- EMAIL_TRANSPORT_ORDER=smtp does NOT fall back to Resend
- Authentication errors, timeouts, and SMTP exceptions return failure (never false success)
- Missing SMTP_PASSWORD fails cleanly in production
- No plaintext OTPs, passwords, or reset tokens appear in logs or email subjects
- All email helpers route through send_email (registration OTP, email-change OTP,
  password reset, teacher approval/rejection)
"""

import logging
import smtplib
from unittest.mock import MagicMock, patch
import pytest

from app import create_app
from config import Config
from services.email_service import (
    _send_via_smtp,
    send_email,
    send_otp_email,
    send_password_reset_email,
    send_account_approved_email,
    send_account_rejected_email,
)


def _gmail_app():
    class GmailTestConfig(Config):
        TESTING = False
        DEBUG = False
        FLASK_ENV = 'production'
        EMAIL_TRANSPORT_ORDER = 'smtp'
        SMTP_HOST = 'smtp.gmail.com'
        SMTP_PORT = 465
        SMTP_USE_SSL = True
        SMTP_USE_TLS = False
        SMTP_USERNAME = 'talha.zaid9606@gmail.com'
        SMTP_PASSWORD = 'fake-app-password-for-test'
        EMAIL_FROM = 'talha.zaid9606@gmail.com'
        SMTP_TIMEOUT = 8
        RESEND_API_KEY = 're_should_not_be_used'

    app = create_app(GmailTestConfig)
    return app


@pytest.fixture
def gmail_app(tmp_path):
    class GmailTestConfig(Config):
        TESTING = True
        DATABASE = str(tmp_path / 'gmail_test.db')
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'gmail_test.db'}"
        DEBUG = False
        FLASK_ENV = 'production'
        EMAIL_TRANSPORT_ORDER = 'smtp'
        SMTP_HOST = 'smtp.gmail.com'
        SMTP_PORT = 465
        SMTP_USE_SSL = True
        SMTP_USE_TLS = False
        SMTP_USERNAME = 'talha.zaid9606@gmail.com'
        SMTP_PASSWORD = 'fake-app-password-for-test'
        EMAIL_FROM = 'talha.zaid9606@gmail.com'
        SMTP_TIMEOUT = 8
        RESEND_API_KEY = 're_should_not_be_used'

    app = create_app(GmailTestConfig)
    app.config['TESTING'] = False
    return app


class TestGmailSMTPDelivery:
    def test_uses_smtp_ssl_port_465_without_starttls_and_timeout_8(self, gmail_app):
        mock_server = MagicMock()
        with gmail_app.app_context(), \
             patch('services.email_service.smtplib.SMTP_SSL', return_value=mock_server) as mock_ssl, \
             patch('services.email_service.smtplib.SMTP') as mock_plain, \
             patch('services.email_service._send_via_resend') as mock_resend:
            ok, msg = send_email('recipient@example.com', 'Subject', '<p>Body</p>', 'Body')

        assert ok is True
        assert msg == 'Email sent via SMTP'
        mock_ssl.assert_called_once()
        call_args = mock_ssl.call_args
        assert call_args[0] == ('smtp.gmail.com', 465)
        assert call_args[1]['timeout'] == 8
        assert call_args[1]['context'] is not None
        mock_plain.assert_not_called()
        mock_server.starttls.assert_not_called()
        mock_server.login.assert_called_once_with('talha.zaid9606@gmail.com', 'fake-app-password-for-test')
        mock_server.send_message.assert_called_once()
        sent_kwargs = mock_server.send_message.call_args[1]
        assert sent_kwargs['from_addr'] == 'talha.zaid9606@gmail.com'
        assert sent_kwargs['to_addrs'] == ['recipient@example.com']
        mock_server.quit.assert_called_once()
        mock_resend.assert_not_called()

    def test_smtp_only_does_not_fallback_to_resend_on_failure(self, gmail_app, caplog):
        caplog.set_level(logging.WARNING)
        with gmail_app.app_context(), \
             patch('services.email_service.smtplib.SMTP_SSL', side_effect=smtplib.SMTPConnectError(421, b'down')), \
             patch('services.email_service._send_via_resend') as mock_resend:
            ok, msg = send_email('recipient@example.com', 'Subject', '<p>Body</p>', 'Body')

        assert ok is False
        assert 'SMTP delivery failed' in msg
        mock_resend.assert_not_called()
        assert 'attempting Resend HTTPS fallback' not in caplog.text

    def test_smtp_auth_error_returns_failure_and_does_not_log_password(self, gmail_app, caplog):
        caplog.set_level(logging.DEBUG)
        mock_server = MagicMock()
        mock_server.login.side_effect = smtplib.SMTPAuthenticationError(535, b'Bad credentials')
        with gmail_app.app_context(), \
             patch('services.email_service.smtplib.SMTP_SSL', return_value=mock_server):
            ok, msg = _send_via_smtp(
                host='smtp.gmail.com',
                port=465,
                username='talha.zaid9606@gmail.com',
                password='super-secret-app-password',
                from_email='talha.zaid9606@gmail.com',
                to_email='user@example.com',
                subject='Test',
                body_html='<p>Hi</p>',
                use_tls=False,
                use_ssl=True,
                timeout=8,
            )

        assert ok is False
        assert 'authentication failed' in msg.lower()
        assert 'super-secret-app-password' not in msg
        assert 'super-secret-app-password' not in caplog.text
        mock_server.quit.assert_called_once()

    def test_smtp_timeout_returns_failure(self, gmail_app):
        with gmail_app.app_context(), \
             patch('services.email_service.smtplib.SMTP_SSL', side_effect=TimeoutError('timed out')):
            ok, msg = send_email('user@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'timed out' in msg.lower()

    def test_missing_smtp_password_fails_cleanly_in_production(self, gmail_app):
        gmail_app.config['SMTP_PASSWORD'] = ''
        gmail_app.config['MAIL_PASSWORD'] = ''
        with gmail_app.app_context(), \
             patch('services.email_service._send_via_resend') as mock_resend:
            ok, msg = send_email('user@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'SMTP_PASSWORD' in msg
        mock_resend.assert_not_called()

    def test_all_email_templates_route_through_smtp_without_leaking_secrets(self, gmail_app, caplog):
        caplog.set_level(logging.DEBUG)
        mock_server = MagicMock()
        secret_otp = '847291'
        secret_token = 'tok_super_secret_reset_value_xyz'

        with gmail_app.app_context(), \
             patch('services.email_service.smtplib.SMTP_SSL', return_value=mock_server):
            results = [
                send_otp_email('student@example.com', secret_otp, purpose='registration', expiry_minutes=5),
                send_otp_email('teacher@example.com', secret_otp, purpose='email_change', expiry_minutes=5),
                send_password_reset_email('user@example.com', f'https://smartlearn.example/reset-password/{secret_token}', expiry_minutes=15, user_name='Alice'),
                send_account_approved_email('teacher@example.com', 'Prof. Alice'),
                send_account_rejected_email('teacher@example.com', 'Prof. Bob', reason='Incomplete profile'),
            ]

        assert all(ok for ok, _ in results)
        assert mock_server.send_message.call_count == 5
        for call in mock_server.send_message.call_args_list:
            sent_msg = call[0][0]
            assert secret_otp not in sent_msg['Subject']
            assert secret_token not in sent_msg['Subject']
        assert secret_otp not in caplog.text
        assert secret_token not in caplog.text
        assert 'fake-app-password-for-test' not in caplog.text
