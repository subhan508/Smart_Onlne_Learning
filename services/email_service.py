"""
Email Notification Service for SmartLearn.
Provider-independent delivery layer:
  1. SMTP primary (e.g., Brevo) with short connection timeout.
  2. Resend HTTPS REST API fallback (works even when outbound SMTP ports are blocked on Render).
Never logs passwords, API keys, raw OTP codes, reset tokens, or full email bodies.
"""

import html as html_lib
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr
from flask import current_app


def _extract_sender_email(from_header):
    """Extract bare email address from 'Name <addr@example.com>' or 'addr@example.com'."""
    _, addr = parseaddr(from_header or '')
    return addr.strip() or (from_header or '').strip()


def _send_via_smtp(
    host,
    port,
    username,
    password,
    from_email,
    to_email,
    subject,
    body_html,
    body_text=None,
    use_tls=True,
    use_ssl=False,
    timeout=8,
):
    """
    Send an email over SMTP with strict timeout and zero secret leakage in errors/logs.
    """
    if not host or not username or not password:
        return False, "SMTP credentials are not fully configured."

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = from_email
    msg['To'] = to_email
    msg.set_content(body_text or "Please view this email in an HTML-compatible client.")
    msg.add_alternative(body_html, subtype='html')

    envelope_from = _extract_sender_email(from_email) or username

    server = None
    try:
        tls_context = ssl.create_default_context()
        if use_ssl:
            server = smtplib.SMTP_SSL(host, int(port), timeout=timeout, context=tls_context)
            server.ehlo()
        else:
            server = smtplib.SMTP(host, int(port), timeout=timeout)
            server.ehlo()
            if use_tls:
                server.starttls(context=tls_context)
                server.ehlo()

        server.login(username, password)
        server.send_message(msg, from_addr=envelope_from, to_addrs=[to_email])
        current_app.logger.info("[SMTP] Email accepted by %s:%s for %s", host, port, to_email)
        return True, "Email sent via SMTP"
    except smtplib.SMTPAuthenticationError:
        current_app.logger.error("[SMTP Error] Authentication failed for SMTP server %s:%s", host, port)
        return False, "SMTP authentication failed. Check mail server credentials."
    except TimeoutError:
        current_app.logger.error("[SMTP Error] Connection timed out delivering to %s via %s:%s", to_email, host, port)
        return False, "SMTP connection timed out."
    except (smtplib.SMTPException, OSError) as err:
        err_name = type(err).__name__
        current_app.logger.error("[SMTP Error] %s delivering to %s via %s:%s", err_name, to_email, host, port)
        return False, f"SMTP delivery failed ({err_name})."
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def _send_via_resend(api_key, from_email, to_email, subject, body_html, body_text=None):
    """
    Send an email via the Resend REST API using urllib.request (zero extra dependencies).
    """
    url = "https://api.resend.com/emails"
    payload = {
        "from": from_email,
        "to": [to_email] if isinstance(to_email, str) else to_email,
        "subject": subject,
        "html": body_html,
    }
    if body_text:
        payload["text"] = body_text

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SmartLearn/1.0"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            res_body = response.read().decode("utf-8")
            res_data = json.loads(res_body) if res_body else {}
            email_id = res_data.get("id", "ok")
            current_app.logger.info("[Resend] Email delivered to %s (ID: %s)", to_email, email_id)
            return True, f"Email sent via Resend (ID: {email_id})"
    except urllib.error.HTTPError as e:
        error_msg = f"HTTP {e.code}: {e.reason}"
        try:
            err_body = e.read().decode("utf-8")
            err_json = json.loads(err_body)
            if "message" in err_json:
                error_msg = f"{err_json['message']} (HTTP {e.code})"
        except Exception:
            pass

        if e.code == 403:
            current_app.logger.warning(
                "[Resend 403 Restriction] Recipient rejected in Resend testing mode. "
                "Verify a custom domain at resend.com/domains and set EMAIL_FROM."
            )
            if "verify your domain" not in error_msg.lower():
                error_msg += (
                    " (Resend testing mode only permits sending to your own account email. "
                    "Please verify your domain in Resend)."
                )

        current_app.logger.error("[Resend Error] Failed to send email to %s: %s", to_email, error_msg)
        return False, error_msg
    except Exception as e:
        current_app.logger.error("[Resend Error] Network exception sending to %s: %s", to_email, type(e).__name__)
        return False, f"Resend delivery failed ({type(e).__name__})."


def _get_transport_order():
    raw = (current_app.config.get('EMAIL_TRANSPORT_ORDER') or 'smtp,resend').lower()
    order = [item.strip() for item in raw.split(',') if item.strip() in ('smtp', 'resend')]
    return order or ['smtp', 'resend']


def send_email(to_email, subject, body_html, body_text=None):
    """
    Send an email using the configured transport order (default: SMTP primary -> Resend HTTPS fallback).
    Simulates delivery safely in TESTING or local debug mode when no provider is configured.
    Never logs raw email bodies, OTPs, reset tokens, or credentials.

    Returns:
        tuple (success: bool, message: str)
    """
    # 1. Automated test mode
    if current_app.config.get('TESTING'):
        return True, "Simulated email dispatch (test mode)"

    from_email = (
        current_app.config.get('EMAIL_FROM')
        or current_app.config.get('RESEND_FROM_EMAIL')
        or current_app.config.get('MAIL_DEFAULT_SENDER')
        or 'SmartLearn <onboarding@resend.dev>'
    ).strip('\'"') or 'SmartLearn <onboarding@resend.dev>'

    smtp_host = (current_app.config.get('SMTP_HOST') or current_app.config.get('MAIL_SERVER') or '').strip()
    smtp_port = int(current_app.config.get('SMTP_PORT') or current_app.config.get('MAIL_PORT') or 587)
    smtp_user = (current_app.config.get('SMTP_USERNAME') or current_app.config.get('MAIL_USERNAME') or '').strip()
    smtp_pass = current_app.config.get('SMTP_PASSWORD') or current_app.config.get('MAIL_PASSWORD') or ''
    smtp_tls = bool(current_app.config.get('SMTP_USE_TLS', current_app.config.get('MAIL_USE_TLS', True)))
    smtp_ssl = bool(current_app.config.get('SMTP_USE_SSL', current_app.config.get('MAIL_USE_SSL', False)))
    smtp_timeout = int(current_app.config.get('SMTP_TIMEOUT', 8))
    smtp_ready = bool(smtp_host and smtp_user and smtp_pass)

    api_key = (current_app.config.get('RESEND_API_KEY') or '').strip()
    resend_ready = bool(api_key)

    transport_order = _get_transport_order()
    errors = []
    attempted_any = False

    for idx, transport in enumerate(transport_order):
        if transport == 'smtp' and smtp_ready:
            attempted_any = True
            ok, msg = _send_via_smtp(
                host=smtp_host,
                port=smtp_port,
                username=smtp_user,
                password=smtp_pass,
                from_email=from_email,
                to_email=to_email,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
                use_tls=smtp_tls,
                use_ssl=smtp_ssl,
                timeout=smtp_timeout,
            )
            if ok:
                return True, msg
            errors.append(msg)
            has_fallback = any(t == 'resend' and resend_ready for t in transport_order[idx + 1:])
            if has_fallback:
                current_app.logger.warning("[Email Fallback] SMTP failed; attempting Resend HTTPS fallback.")

        elif transport == 'resend' and resend_ready:
            attempted_any = True
            if 'onboarding@resend.dev' in from_email:
                current_app.logger.warning(
                    "[Resend Sandbox Warning] Sender '%s' is sandbox-only. "
                    "Verify your domain in Resend (resend.com/domains) and set EMAIL_FROM.",
                    from_email,
                )
            ok, msg = _send_via_resend(
                api_key=api_key,
                from_email=from_email,
                to_email=to_email,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
            )
            if ok:
                return True, msg
            errors.append(msg)

    if attempted_any:
        return False, "Email delivery failed via configured providers." if len(errors) > 1 else errors[0]

    # 3. No provider configured at all
    is_cloud_or_prod = (
        current_app.config.get('ENV') == 'production'
        or os.environ.get('RENDER') == 'true'
        or os.environ.get('FLASK_ENV') == 'production'
        or not current_app.debug
    )
    if is_cloud_or_prod:
        if transport_order == ['smtp']:
            err = (
                "Email delivery failed: SMTP credentials are not configured. "
                "Set SMTP_HOST, SMTP_USERNAME, and SMTP_PASSWORD in the Render Dashboard."
            )
        else:
            err = (
                "Email delivery failed: SMTP credentials and RESEND_API_KEY is not configured. "
                "Please configure SMTP or RESEND_API_KEY in the Render Dashboard."
            )
        current_app.logger.error("[Email Error] No outbound email transport configured in production.")
        return False, err

    # 4. Local development mode: log metadata ONLY (never OTP codes, links, or message bodies)
    current_app.logger.info(
        "[LOCAL DEV EMAIL] Simulated dispatch to=%s subject='%s' (configure SMTP or RESEND_API_KEY to send real mail)",
        to_email,
        subject,
    )
    return True, "Simulated email dispatch (local dev mode: no mail provider configured)"


def _email_shell(title, body_inner_html):
    """Consistent dark-glass SmartLearn email HTML wrapper."""
    safe_title = html_lib.escape(title)
    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{safe_title}</title>
</head>
<body style="font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif; background-color: #0f1117; color: #e2e8f0; margin: 0; padding: 20px;">
    <div style="max-width: 520px; margin: 0 auto; background: #1a1d29; border: 1px solid rgba(108,99,255,0.25); border-radius: 12px; padding: 32px;">
        <div style="font-size: 24px; font-weight: 700; color: #6c63ff; text-align: center; margin-bottom: 24px;">
            Smart<span style="color: #00d4aa;">Learn</span>
        </div>
        {body_inner_html}
        <div style="font-size: 12px; color: #94a3b8; text-align: center; margin-top: 28px; padding-top: 16px; border-top: 1px solid rgba(255,255,255,0.08);">
            &copy; SmartLearn Platform. This is an automated security email.
        </div>
    </div>
</body>
</html>"""


def send_otp_email(to_email, otp_code, purpose="registration", expiry_minutes=None):
    """
    Send a 6-digit OTP verification email.
    Security: Never includes the raw OTP in the subject line.
    """
    if expiry_minutes is None:
        try:
            from services.settings_service import get_otp_expiry_minutes
            expiry_minutes = get_otp_expiry_minutes()
        except Exception:
            expiry_minutes = int(current_app.config.get('OTP_EXPIRY_MINUTES', 5))

    if purpose == "registration":
        subject = "SmartLearn — Verify Your Email Address"
        action_desc = "verify your new SmartLearn account"
    elif purpose == "email_change":
        subject = "SmartLearn — Confirm Your New Email Address"
        action_desc = "confirm your email address change on SmartLearn"
    else:
        subject = "SmartLearn — Verification Code"
        action_desc = "complete your SmartLearn security verification"

    safe_code = html_lib.escape(str(otp_code))
    inner = f"""
        <p style="margin-top: 0;">Hello,</p>
        <p>Use the one-time verification code below to {html_lib.escape(action_desc)}:</p>
        <div style="text-align: center; margin: 28px 0;">
            <span style="font-size: 34px; font-weight: 800; letter-spacing: 8px; color: #6c63ff; background: rgba(108,99,255,0.12); padding: 14px 24px; border-radius: 8px; display: inline-block; border: 1px dashed #6c63ff;">
                {safe_code}
            </span>
        </div>
        <p>This code expires in <strong>{int(expiry_minutes)} minutes</strong> and can only be used once.</p>
        <p style="color: #fbbf24; font-size: 13px;">
            Security warning: Never share this code with anyone. SmartLearn staff will never ask for it.
        </p>
        <p style="color: #94a3b8; font-size: 13px;">If you did not request this code, you can safely ignore this email.</p>
    """

    text = (
        f"SmartLearn Platform\n"
        f"-------------------\n"
        f"Your one-time verification code to {action_desc} is: {otp_code}\n\n"
        f"This code expires in {int(expiry_minutes)} minutes and is single-use.\n"
        f"Security warning: Never share this code with anyone.\n"
        f"If you did not request this, please ignore this email.\n"
    )
    return send_email(to_email, subject, _email_shell(subject, inner), text)


def send_password_reset_email(to_email, reset_url, expiry_minutes=15, user_name=None):
    """Send a secure single-use password reset link email."""
    subject = "SmartLearn — Reset Your Password"
    greeting = f"Hello {html_lib.escape(user_name)}," if user_name else "Hello,"
    plain_greeting = f"Hello {user_name}," if user_name else "Hello,"
    safe_url = html_lib.escape(reset_url, quote=True)

    inner = f"""
        <p style="margin-top: 0;">{greeting}</p>
        <p>We received a request to reset the password for your SmartLearn account. Click the button below to choose a new password:</p>
        <div style="text-align: center; margin: 28px 0;">
            <a href="{safe_url}" style="background: linear-gradient(135deg, #6c63ff, #4f46e5); color: #ffffff; padding: 12px 26px; text-decoration: none; border-radius: 8px; font-weight: 600; display: inline-block;">
                Reset Password
            </a>
        </div>
        <p style="font-size: 13px; color: #94a3b8;">If the button doesn't work, copy and paste this link into your browser:</p>
        <p style="font-size: 12px; word-break: break-all; color: #a5b4fc; background: rgba(15,23,42,0.7); padding: 10px; border-radius: 6px;">{safe_url}</p>
        <p>This link is single-use and expires in <strong>{int(expiry_minutes)} minutes</strong>.</p>
        <p style="color: #fbbf24; font-size: 13px;">
            If you did not request a password reset, you can safely ignore this email — your current password remains unchanged.
        </p>
    """

    text = (
        f"{plain_greeting}\n\n"
        f"We received a request to reset your SmartLearn password.\n"
        f"Open the link below to set a new password (expires in {int(expiry_minutes)} minutes, single-use):\n\n"
        f"{reset_url}\n\n"
        f"If you did not request this, safely ignore this email.\n"
    )
    return send_email(to_email, subject, _email_shell(subject, inner), text)


def send_account_approved_email(to_email, user_name):
    """Notify user that their account was approved by an administrator."""
    subject = "SmartLearn: Your Account Has Been Approved!"
    base_url = current_app.config.get('APP_URL', 'http://localhost:5000').rstrip('/')
    login_url = f"{base_url}/login"
    safe_name = html_lib.escape(user_name or 'User')
    safe_login = html_lib.escape(login_url, quote=True)

    inner = f"""
        <h2 style="color: #10b981; margin-top: 0;">Account Approved</h2>
        <p>Hello {safe_name},</p>
        <p>Great news! Your registration request has been reviewed and approved by the SmartLearn administrator.</p>
        <p>You can now log in and access your courses and learning dashboard.</p>
        <div style="text-align: center; margin: 26px 0;">
            <a href="{safe_login}" style="background: #6c63ff; color: #fff; padding: 11px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">
                Log In Now
            </a>
        </div>
    """
    text = f"Hello {user_name},\nYour SmartLearn registration has been approved! You can now log in at: {login_url}"
    return send_email(to_email, subject, _email_shell(subject, inner), text)


def send_account_rejected_email(to_email, user_name, reason=None):
    """Notify user that their account was rejected by an administrator."""
    subject = "SmartLearn: Registration Update"
    safe_name = html_lib.escape(user_name or 'User')
    reason_html = f"<p><strong>Reason provided:</strong> {html_lib.escape(reason)}</p>" if reason else ""
    inner = f"""
        <h2 style="color: #ef4444; margin-top: 0;">Registration Update</h2>
        <p>Hello {safe_name},</p>
        <p>Thank you for your interest in SmartLearn. After reviewing your registration, your account request was not approved at this time.</p>
        {reason_html}
        <p>If you believe this was an error, please contact the administrator.</p>
    """
    text = f"Hello {user_name},\nYour SmartLearn registration was not approved. {f'Reason: {reason}' if reason else ''}"
    return send_email(to_email, subject, _email_shell(subject, inner), text)
