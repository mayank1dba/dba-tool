"""
Outbound Email Service
=======================

Centralized SMTP sending for account onboarding / password reset emails
(Security/Functional Change Set — email delivery, user onboarding,
password change/reset). All configuration comes from Flask's app.config
(MAIL_* — see app/config.py's BaseConfig), itself sourced only from
environment variables; nothing here is hardcoded.

Design choices, mirroring crypto_service.py's "small, dependency-light,
auditable top-to-bottom" philosophy:
  - stdlib smtplib/email.message only — no new dependency, and the same
    approach app/auth.py already used ad hoc before this module
    centralized it into one place.
  - MAIL_ENABLED=false (the default, and a fully-supported mode for dev/
    test/air-gapped installs) makes send_email() a documented, logged
    no-op that still returns a MailResult — callers always know whether
    mail was actually sent, skipped, or failed; nothing here ever lets a
    caller believe an email went out when it didn't.
  - Never logs MAIL_PASSWORD, a reset token, or a setup token — only the
    recipient address and subject line, on both success and failure.
"""

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage

from flask import current_app

logger = logging.getLogger(__name__)


class EmailConfigError(Exception):
    """Raised when MAIL_ENABLED=true but the SMTP configuration is invalid
    or incomplete — a controlled, caller-visible failure, never a silent
    "pretend it sent" outcome."""


@dataclass
class MailResult:
    sent: bool
    skipped_reason: str | None = None   # set only when MAIL_ENABLED=false
    error: str | None = None            # set only on a real delivery/config failure


def mail_enabled() -> bool:
    return bool(current_app.config.get("MAIL_ENABLED"))


def _load_and_validate_config() -> dict:
    cfg = current_app.config
    use_tls = bool(cfg.get("MAIL_USE_TLS"))
    use_ssl = bool(cfg.get("MAIL_USE_SSL"))
    if use_tls and use_ssl:
        raise EmailConfigError(
            "MAIL_USE_TLS and MAIL_USE_SSL cannot both be enabled — pick one "
            "transport (STARTTLS on the plain SMTP port, or implicit TLS on "
            "the SMTPS port)."
        )
    server = cfg.get("MAIL_SERVER")
    if not server:
        raise EmailConfigError("MAIL_SERVER is not configured.")
    sender = cfg.get("MAIL_DEFAULT_SENDER")
    if not sender:
        raise EmailConfigError("MAIL_DEFAULT_SENDER is not configured.")
    port = int(cfg.get("MAIL_PORT", 587))
    if not (0 < port <= 65535):
        raise EmailConfigError(f"MAIL_PORT is out of range (got {port}).")
    return {
        "server": server,
        "port": port,
        "use_tls": use_tls,
        "use_ssl": use_ssl,
        "username": cfg.get("MAIL_USERNAME") or None,
        "password": cfg.get("MAIL_PASSWORD") or "",
        "sender": sender,
        "sender_name": cfg.get("MAIL_DEFAULT_SENDER_NAME") or "DBA Tool",
        "timeout": int(cfg.get("MAIL_CONNECT_TIMEOUT_SECONDS", 10)),
    }


def send_email(to: str, subject: str, body: str) -> MailResult:
    """
    Send a plain-text email. Never raises for an expected/handled
    condition (mail disabled, bad config, SMTP/network failure) — always
    returns a MailResult so the caller (a route) can decide what to tell
    the user/admin. Only a genuine programming bug would raise past here.
    """
    if not mail_enabled():
        logger.info("MAIL_ENABLED=false — skipped email to %s (%s)", to, subject)
        return MailResult(sent=False,
                          skipped_reason="Email delivery is disabled (MAIL_ENABLED=false).")

    try:
        cfg = _load_and_validate_config()
    except EmailConfigError as exc:
        logger.error("Email not sent to %s — configuration error: %s", to, exc)
        return MailResult(sent=False, error=str(exc))

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{cfg['sender_name']} <{cfg['sender']}>"
    msg["To"] = to
    msg.set_content(body)

    try:
        smtp_cls = smtplib.SMTP_SSL if cfg["use_ssl"] else smtplib.SMTP
        with smtp_cls(cfg["server"], cfg["port"], timeout=cfg["timeout"]) as smtp:
            if cfg["use_tls"]:
                smtp.starttls()
            if cfg["username"]:
                smtp.login(cfg["username"], cfg["password"])
            smtp.send_message(msg)
    except Exception as exc:  # noqa: BLE001 — any SMTP/network failure
        # Deliberately log only the exception text, recipient, and subject —
        # never cfg["password"] and never msg's body (which may carry a
        # reset/setup token).
        logger.error("Failed to send email to %s (%s): %s", to, subject, exc)
        return MailResult(sent=False,
                          error="Email delivery failed. Check the server's SMTP configuration.")

    logger.info("Email sent to %s (%s)", to, subject)
    return MailResult(sent=True)


def _format_expiry(hours: float) -> str:
    if hours < 1:
        return f"{round(hours * 60)} minutes"
    if hours == int(hours):
        n = int(hours)
        return f"{n} hour" + ("s" if n != 1 else "")
    return f"{hours:.1f} hours"


def send_account_created_email(*, to: str, username: str, role: str,
                                setup_url: str, expiry_hours: float) -> MailResult:
    subject = "Your DBA Tool account has been created"
    body = (
        f"Your DBA Tool account has been created.\n\n"
        f"Username: {username}\n"
        f"Role: {role}\n\n"
        f"Set your password using the secure link below. This link expires "
        f"in {_format_expiry(expiry_hours)}:\n\n{setup_url}\n\n"
        f"If you were not expecting this account, contact your administrator."
    )
    return send_email(to, subject, body)


def send_password_reset_email(*, to: str, username: str, reset_url: str,
                              expiry_hours: float) -> MailResult:
    subject = "DBA Tool password reset"
    body = (
        f"Hi {username},\n\n"
        f"A password reset was requested for your DBA Tool account.\n"
        f"Reset your password using the link below. This link expires in "
        f"{_format_expiry(expiry_hours)}:\n\n{reset_url}\n\n"
        f"If you didn't request this, you can safely ignore this email — "
        f"your password will not change."
    )
    return send_email(to, subject, body)


def send_test_email(to: str) -> MailResult:
    subject = "DBA Tool — test email"
    body = (
        "This is a test email confirming your DBA Tool SMTP configuration "
        "is working correctly."
    )
    return send_email(to, subject, body)
