"""
Mocked Brevo Transactional Email API tests for SmartLearn (HTTPS v3/smtp/email).
Covers:
1. Successful delivery (HTTP 201 + messageId)
2. Exact API endpoint, api-key header, Content-Type, POST method
3. Exact sender, recipient array, subject, htmlContent, textContent payload
4. API rejection responses (HTTP 401, 400, 429)
5. Connection timeout (TimeoutError)
6. Network failure (URLError)
7. Missing BREVO_API_KEY (and no silent SMTP fallback)
8. Missing/invalid EMAIL_FROM sender configuration
9. Zero API key, auth header, OTP, or reset token leakage in logs or error messages
10. Registration OTP, email-change OTP, password reset, and approval/rejection emails via Brevo
"""

import io
import json
import logging
import urllib.error
from unittest.mock import MagicMock, patch
import pytest

from app import create_app
from config import Config
from services.email_service import (
    BREVO_API_URL,
    send_email,
    send_otp_email,
    send_password_reset_email,
    send_account_approved_email,
    send_account_rejected_email,
)


@pytest.fixture
def brevo_app(tmp_path):
    class BrevoTestConfig(Config):
        TESTING = True
        DATABASE = str(tmp_path / 'brevo_test.db')
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'brevo_test.db'}"
        DEBUG = False
        FLASK_ENV = 'production'
        EMAIL_PROVIDER = 'brevo'
        BREVO_API_KEY = 'xkeysib-test-secret-api-key-12345'
        EMAIL_FROM = 'talha.zaid9606@gmail.com'
        EMAIL_FROM_NAME = 'SmartLearn'
        BREVO_TIMEOUT = 15
        # Ensure SMTP is configured so tests prove NO silent fallback happens
        SMTP_HOST = 'smtp.gmail.com'
        SMTP_PORT = 465
        SMTP_USE_SSL = True
        SMTP_USE_TLS = False
        SMTP_USERNAME = 'should-not-be-used@gmail.com'
        SMTP_PASSWORD = 'should-not-be-used'
        MAIL_SERVER = 'smtp.gmail.com'
        MAIL_USERNAME = 'should-not-be-used@gmail.com'
        MAIL_PASSWORD = 'should-not-be-used'

    app = create_app(BrevoTestConfig)
    app.config['TESTING'] = False
    return app


def _mock_json_response(payload_dict):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload_dict).encode('utf-8')
    resp.__enter__.return_value = resp
    return resp


class TestBrevoTransactionalAPI:
    def test_successful_delivery_and_exact_request_contract(self, brevo_app):
        mock_resp = _mock_json_response({'messageId': '<msg-brevo-001@smtp-relay.mailin.fr>'})
        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen', return_value=mock_resp) as mock_open, \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email(
                'student@example.com',
                'Welcome Subject',
                '<p>Hello HTML</p>',
                'Hello Plain',
            )

        assert ok is True
        assert 'Brevo' in msg
        assert 'msg-brevo-001' in msg
        mock_smtp.assert_not_called()
        mock_open.assert_called_once()

        req = mock_open.call_args[0][0]
        assert mock_open.call_args[1]['timeout'] == 15
        assert req.get_full_url() == BREVO_API_URL
        assert req.get_method() == 'POST'
        assert req.get_header('Api-key') == 'xkeysib-test-secret-api-key-12345'
        assert req.get_header('Content-type') == 'application/json'

        body = json.loads(req.data.decode('utf-8'))
        assert body['sender'] == {'email': 'talha.zaid9606@gmail.com', 'name': 'SmartLearn'}
        assert body['to'] == [{'email': 'student@example.com'}]
        assert body['subject'] == 'Welcome Subject'
        assert body['htmlContent'] == '<p>Hello HTML</p>'
        assert body['textContent'] == 'Hello Plain'

    @pytest.mark.parametrize('status_code,err_json', [
        (401, {'code': 'unauthorized', 'message': 'Key not found'}),
        (400, {'code': 'invalid_parameter', 'message': 'sender email invalid'}),
        (429, {'code': 'too_many_requests', 'message': 'Rate limit exceeded'}),
    ])
    def test_api_rejection_returns_failure_without_smtp_fallback(self, brevo_app, status_code, err_json, caplog):
        caplog.set_level(logging.DEBUG)
        stream = io.BytesIO(json.dumps(err_json).encode('utf-8'))
        http_err = urllib.error.HTTPError(BREVO_API_URL, status_code, 'Error', {}, stream)

        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen', side_effect=http_err), \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email('student@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert f'HTTP {status_code}' in msg
        assert 'xkeysib-test-secret-api-key-12345' not in msg
        assert 'xkeysib-test-secret-api-key-12345' not in caplog.text
        mock_smtp.assert_not_called()

    def test_timeout_returns_failure_without_smtp_fallback(self, brevo_app):
        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen', side_effect=TimeoutError('timed out')), \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email('student@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'timed out' in msg.lower()
        mock_smtp.assert_not_called()

    def test_network_failure_returns_failure_without_smtp_fallback(self, brevo_app):
        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen', side_effect=urllib.error.URLError('no route')), \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email('student@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'URLError' in msg
        mock_smtp.assert_not_called()

    def test_missing_api_key_fails_without_smtp_fallback(self, brevo_app):
        brevo_app.config['BREVO_API_KEY'] = ''
        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen') as mock_open, \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email('student@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'BREVO_API_KEY' in msg
        mock_open.assert_not_called()
        mock_smtp.assert_not_called()

    @pytest.mark.parametrize('bad_sender', ['', 'not-an-email', 'SmartLearn <onboarding@resend.dev>'])
    def test_missing_or_invalid_sender_fails_cleanly(self, brevo_app, bad_sender):
        brevo_app.config['EMAIL_FROM'] = bad_sender
        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen') as mock_open, \
             patch('services.email_service._send_via_smtp') as mock_smtp:
            ok, msg = send_email('student@example.com', 'Test', '<p>Hi</p>', 'Hi')

        assert ok is False
        assert 'EMAIL_FROM' in msg
        mock_open.assert_not_called()
        mock_smtp.assert_not_called()

    def test_auth_templates_use_brevo_with_no_secret_leakage_in_logs(self, brevo_app, caplog):
        caplog.set_level(logging.DEBUG)
        mock_resp = _mock_json_response({'messageId': 'ok-123'})
        otp = '918273'
        reset_token = 'tok_brevo_secret_reset_999'

        with brevo_app.app_context(), \
             patch('services.email_service.urllib.request.urlopen', return_value=mock_resp) as mock_open:
            results = [
                send_otp_email('student@example.com', otp, purpose='registration', expiry_minutes=5),
                send_otp_email('teacher@example.com', otp, purpose='email_change', expiry_minutes=5),
                send_password_reset_email('user@example.com', f'https://smartlearn.example/reset-password/{reset_token}', expiry_minutes=15, user_name='Sam'),
                send_account_approved_email('teacher@example.com', 'Prof. Sam'),
                send_account_rejected_email('teacher@example.com', 'Prof. Lee', reason='Missing ID'),
            ]

        assert all(ok for ok, _ in results)
        assert mock_open.call_count == 5
        for call in mock_open.call_args_list:
            payload = json.loads(call[0][0].data.decode('utf-8'))
            assert otp not in payload['subject']
            assert reset_token not in payload['subject']
        assert 'xkeysib-test-secret-api-key-12345' not in caplog.text
        assert 'api-key' not in caplog.text.lower()
        assert otp not in caplog.text
        assert reset_token not in caplog.text
