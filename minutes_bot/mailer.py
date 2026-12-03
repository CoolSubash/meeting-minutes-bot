"""Transactional email through Azure Communication Services (about $0.00025 per email)."""
from __future__ import annotations

import html as html_lib
import logging
import os

from .events import log_event


def email_configured() -> bool:
    return bool(os.environ.get("ACS_CONNECTION_STRING") and os.environ.get("EMAIL_SENDER"))


def send_email(to: str, subject: str, text: str, html: str) -> bool:
    """Send one email. Returns False (and logs) instead of raising, so callers never leak errors."""
    if not email_configured():
        log_event("email.not_configured", logging.WARNING, subject=subject)
        return False
    from azure.communication.email import EmailClient

    client = EmailClient.from_connection_string(os.environ["ACS_CONNECTION_STRING"])
    message = {
        "senderAddress": os.environ["EMAIL_SENDER"],
        "recipients": {"to": [{"address": to}]},
        "content": {"subject": subject, "plainText": text, "html": html},
    }
    try:
        result = client.begin_send(message).result(timeout=30)
    except Exception as error:  # noqa: BLE001
        log_event("email.failed", logging.WARNING, subject=subject, error=type(error).__name__)
        return False
    ok = (result or {}).get("status") == "Succeeded"
    log_event("email.sent" if ok else "email.failed", logging.INFO if ok else logging.WARNING,
              subject=subject)
    return ok


def send_password_reset(to: str, name: str, link: str, minutes: int) -> bool:
    safe_name, safe_link = html_lib.escape(name), html_lib.escape(link, quote=True)
    text = (f"Hi {name},\n\nSomeone asked to reset the password for your Meeting Minutes Bot account.\n"
            f"Open this link within {minutes} minutes to choose a new password:\n\n{link}\n\n"
            "If this wasn't you, ignore this email. Your password won't change.\n")
    html = (f"<p>Hi {safe_name},</p><p>Someone asked to reset the password for your Meeting Minutes Bot "
            f"account. This link works once, for {minutes} minutes:</p>"
            f'<p><a href="{safe_link}" style="background:#0f5c4d;color:#fff;padding:10px 16px;'
            f'border-radius:8px;text-decoration:none">Choose a new password</a></p>'
            "<p>If this wasn't you, ignore this email. Your password won't change.</p>")
    return send_email(to, "Reset your Meeting Minutes Bot password", text, html)
