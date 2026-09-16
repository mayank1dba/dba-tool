"""
Outbound Email Service
=======================

Centralized SMTP sending for account onboarding / password reset emails,
plus the ADMIN-editable "Outbound Email" integration
(Settings -> Integrations). Configuration is persisted in the single-row
`EmailSettings` table (see app/models/email_settings.py) rather than only
in Flask config — that's what lets an ADMIN edit SMTP/SES settings from
the UI and have them take effect immediately, with no restart. A fresh
install with only MAIL_*/APP_BASE_URL/*_EXPIRY_MINUTES set in .env still
works unchanged: get_settings() seeds the row from that legacy Flask
config exactly once, on first access, and the DB row is authoritative
from then on.

Design choices, mirroring crypto_service.py's "small, dependency-light,
auditable top-to-bottom" philosophy:
  - stdlib smtplib/email.message only — no new dependency.
  - The stored SMTP password is a Fernet token (crypto_service, the same
    mechanism used for Server/LoadTestServer credentials), never
    plaintext at rest, and never rendered back to the browser.
  - "disabled" (EmailSettings.enabled=False, the default) is a fully
    supported mode for dev/test/air-gapped installs — send_email()-family
    functions become a documented, logged no-op that still returns a
    MailResult; nothing here ever lets a caller believe an email went out
    when it didn't. Test Connection / Send Test Email deliberately bypass
    this gate — an admin must be able to validate SMTP config *before*
    flipping delivery on.
  - Application-generated email (account setup / password reset) is rate
    limited (global per-minute cap + per-recipient cooldown, both
    configurable, both optional via 0=disabled); admin-triggered test
    email always bypasses both limits.
  - Never logs MAIL_PASSWORD/SMTP password, a reset token, or a setup
    token — only the recipient address and subject line, on both success
    and failure.
"""

import logging
import smtplib
import time
from dataclasses import dataclass
from email.message import EmailMessage

from flask import current_app

from app.extensions import db
from app.models.email_settings import EmailSettings, SECURITY_MODES
from app.services.crypto_service import (
    CredentialEncryptionError, decrypt_password, encrypt_password,
)

logger = logging.getLogger(__name__)


class EmailConfigError(Exception):
    """Raised when the SMTP configuration is invalid or incomplete — a
    controlled, caller-visible failure, never a silent "pretend it sent"
    outcome."""


@dataclass
class MailResult:
    sent: bool
    skipped_reason: str | None = None   # set only when delivery is disabled/blocked
    error: str | None = None            # set only on a real delivery/config failure


@dataclass
class ConnectionTestResult:
    ok: bool
    error: str | None = None


# ── Settings persistence ────────────────────────────────────────────────

def get_settings(create_if_missing: bool = True) -> EmailSettings | None:
    """
    Return the single EmailSettings row, creating and seeding it from
    legacy Flask MAIL_*/APP_BASE_URL/*_EXPIRY_MINUTES config on first
    access if it doesn't exist yet. After that first call the DB row is
    authoritative — later changes to those Flask config values (e.g. a
    stale .env) have no further effect, by design.
    """
    settings = EmailSettings.query.first()
    if settings or not create_if_missing:
        return settings

    cfg = current_app.config
    use_ssl = bool(cfg.get("MAIL_USE_SSL"))
    use_tls = bool(cfg.get("MAIL_USE_TLS", True))
    security = "ssl" if use_ssl else ("starttls" if use_tls else "none")
    username = cfg.get("MAIL_USERNAME") or ""

    settings = EmailSettings(
        enabled=bool(cfg.get("MAIL_ENABLED", False)),
        provider="custom",
        smtp_host=cfg.get("MAIL_SERVER") or "",
        smtp_port=int(cfg.get("MAIL_PORT", 587)),
        security=security,
        auth_required=bool(username),
        smtp_username=username,
        from_email=cfg.get("MAIL_DEFAULT_SENDER") or "",
        from_name=cfg.get("MAIL_DEFAULT_SENDER_NAME") or "DBA Tool",
        app_base_url=cfg.get("APP_BASE_URL") or "",
        password_reset_expiry_minutes=int(cfg.get("PASSWORD_RESET_EXPIRY_MINUTES", 60)),
        account_setup_expiry_minutes=int(cfg.get("ACCOUNT_SETUP_EXPIRY_MINUTES", 1440)),
    )
    env_password = cfg.get("MAIL_PASSWORD")
    if env_password:
        settings.smtp_password_encrypted = encrypt_password(env_password)
    db.session.add(settings)
    db.session.commit()
    return settings


def mail_enabled() -> bool:
    settings = get_settings()
    return bool(settings and settings.enabled)


def get_app_base_url() -> str:
    return get_settings().app_base_url or ""


def get_password_reset_expiry_minutes() -> int:
    return get_settings().password_reset_expiry_minutes


def get_account_setup_expiry_minutes() -> int:
    return get_settings().account_setup_expiry_minutes


def _resolve_config(settings: EmailSettings) -> dict:
    if settings.security not in SECURITY_MODES:
        raise EmailConfigError(f"Invalid security mode '{settings.security}'.")
    use_tls = settings.security == "starttls"
    use_ssl = settings.security == "ssl"

    if not settings.smtp_host:
        raise EmailConfigError("SMTP Host is not configured.")
    if not settings.from_email:
        raise EmailConfigError("From Email is not configured.")
    port = settings.smtp_port
    if not (0 < port <= 65535):
        raise EmailConfigError(f"SMTP Port is out of range (got {port}).")

    password = ""
    if settings.auth_required:
        if not settings.smtp_username:
            raise EmailConfigError("SMTP authentication is enabled but SMTP Username is not set.")
        if not settings.has_credential:
            raise EmailConfigError("SMTP authentication is enabled but no SMTP Password is stored.")
        try:
            password = decrypt_password(settings.smtp_password_encrypted)
        except CredentialEncryptionError as exc:
            raise EmailConfigError(
                "Stored SMTP password could not be decrypted (FERNET_KEY may have changed)."
            ) from exc

    return {
        "server": settings.smtp_host,
        "port": port,
        "use_tls": use_tls,
        "use_ssl": use_ssl,
        "username": settings.smtp_username if settings.auth_required else None,
        "password": password,
        "sender": settings.from_email,
        "sender_name": settings.from_name or "DBA Tool",
        "timeout": int(current_app.config.get("MAIL_CONNECT_TIMEOUT_SECONDS", 10)),
    }


def is_configured(settings: EmailSettings | None = None) -> bool:
    settings = settings or get_settings()
    try:
        _resolve_config(settings)
        return True
    except EmailConfigError:
        return False


def get_status(settings: EmailSettings | None = None) -> str:
    """One of: 'off', 'configured', 'config_error' — 'off' takes priority
    over a config problem (an admin who hasn't enabled it yet doesn't need
    to be told the half-finished config is broken)."""
    settings = settings or get_settings()
    if not settings.enabled:
        return "off"
    return "configured" if is_configured(settings) else "config_error"


def describe_status(settings: EmailSettings | None = None) -> tuple[str, str, bool]:
    """
    (label, variant, configured) for the Outbound Email integration
    card/modal badge — four possible labels:

      "Not configured"      — no valid config saved yet; the card toggle
                               opens the setup modal instead of enabling.
      "Configured"           — a valid config is saved AND delivery is on.
      "Configured • Disabled" — a valid config is saved but delivery is
                               currently switched off; config/credentials
                               are preserved, not deleted.
      "Configuration error"  — delivery is turned on but the saved config
                               is no longer resolvable (e.g. FERNET_KEY
                               rotated, or an existing config broken via
                               direct API use).

    variant is one of 'neutral' | 'ok' | 'error', for badge styling.
    """
    settings = settings or get_settings()
    configured = is_configured(settings)
    if not configured:
        if settings.enabled:
            return "Configuration error", "error", False
        return "Not configured", "neutral", False
    if settings.enabled:
        return "Configured", "ok", True
    return "Configured • Disabled", "neutral", True


def get_config_error(settings: EmailSettings | None = None) -> str | None:
    """The specific validation error message if `settings` doesn't
    resolve to a usable SMTP config, else None. Used to gate "Save &
    Enable" (an incomplete config must never be persisted as enabled)
    and the card's direct enable-toggle path."""
    settings = settings or get_settings()
    try:
        _resolve_config(settings)
        return None
    except EmailConfigError as exc:
        return str(exc)


# ── Rate limiting (application-generated email only) ────────────────────
#
# In-memory, single-process state — same "fine for a single-DBA internal
# tool" reasoning already used for slow_log's in-memory _jobs dict. Never
# applied to admin-triggered Test Connection / Send Test Email.

_rate_state = {"window_start": 0.0, "window_count": 0, "recipient_last_sent": {}}


def _check_rate_limit(to: str, settings: EmailSettings) -> str | None:
    now = time.time()
    per_minute = settings.rate_limit_per_minute or 0
    cooldown_minutes = settings.per_recipient_cooldown_minutes or 0

    if per_minute > 0:
        if now - _rate_state["window_start"] >= 60:
            _rate_state["window_start"] = now
            _rate_state["window_count"] = 0
        if _rate_state["window_count"] >= per_minute:
            return "Global outbound email rate limit reached — try again shortly."

    if cooldown_minutes > 0:
        last_sent = _rate_state["recipient_last_sent"].get(to)
        if last_sent is not None and (now - last_sent) < cooldown_minutes * 60:
            return "An email was already sent to this address recently — try again later."

    return None


def _record_send(to: str) -> None:
    now = time.time()
    _rate_state["window_count"] += 1
    _rate_state["recipient_last_sent"][to] = now


def reset_rate_limit_state() -> None:
    """Test-only helper — the rate limiter is module-level/in-memory and
    must not leak between test functions."""
    _rate_state["window_start"] = 0.0
    _rate_state["window_count"] = 0
    _rate_state["recipient_last_sent"] = {}


# ── Sending ───────────────────────────────────────────────────────────

def _send_raw(to: str, subject: str, body: str, settings: EmailSettings) -> MailResult:
    """Attempt delivery using `settings` regardless of settings.enabled —
    the enabled gate is the application-email caller's job (see
    _send_application_email), not this function's. Test Connection/Send
    Test Email call this (via send_test_email/test_connection) precisely
    so an admin can validate config before turning delivery on."""
    try:
        cfg = _resolve_config(settings)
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
        # Deliberately log only the exception text, recipient, and subject
        # — never cfg["password"] and never msg's body (which may carry a
        # reset/setup token) — and never return exc's text to the caller.
        logger.error("Failed to send email to %s (%s): %s", to, subject, exc)
        return MailResult(sent=False,
                          error="Email delivery failed. Check the server's SMTP configuration.")

    logger.info("Email sent to %s (%s)", to, subject)
    return MailResult(sent=True)


def _send_application_email(to: str, subject: str, body: str) -> MailResult:
    """Used by account-setup/password-reset email — gated on
    settings.enabled and subject to rate limiting, unlike test email."""
    settings = get_settings()
    if not settings.enabled:
        logger.info("Outbound email disabled — skipped email to %s (%s)", to, subject)
        return MailResult(sent=False, skipped_reason="Email delivery is disabled.")

    block_reason = _check_rate_limit(to, settings)
    if block_reason:
        logger.warning("Email to %s blocked by rate limit (%s): %s", to, subject, block_reason)
        return MailResult(sent=False, error=block_reason)

    result = _send_raw(to, subject, body, settings)
    if result.sent:
        _record_send(to)
    return result


def send_email(to: str, subject: str, body: str) -> MailResult:
    """Back-compat/general entry point: sends through the application
    path (gated + rate limited). Prefer the send_*_email() helpers below
    for real call sites; this exists for direct/manual use."""
    return _send_application_email(to, subject, body)


def test_connection(settings: EmailSettings | None = None) -> ConnectionTestResult:
    """
    ADMIN-only SMTP connectivity check — connects, STARTTLS/SSL-
    negotiates, authenticates if configured, then closes without sending
    a message. Bypasses the enabled gate and the rate limiter (not an
    application email).

    `settings` defaults to the saved row, but callers (the Outbound
    Email config modal) may pass a transient, never-persisted draft built
    from the form's current values — so an admin can test a brand-new,
    not-yet-saved configuration before committing to it.
    """
    settings = settings or get_settings()
    try:
        cfg = _resolve_config(settings)
    except EmailConfigError as exc:
        return ConnectionTestResult(ok=False, error=str(exc))

    try:
        smtp_cls = smtplib.SMTP_SSL if cfg["use_ssl"] else smtplib.SMTP
        with smtp_cls(cfg["server"], cfg["port"], timeout=cfg["timeout"]) as smtp:
            if cfg["use_tls"]:
                smtp.starttls()
            if cfg["username"]:
                smtp.login(cfg["username"], cfg["password"])
    except Exception as exc:  # noqa: BLE001
        logger.error("SMTP connection test failed: %s", exc)
        return ConnectionTestResult(ok=False, error="Could not connect/authenticate. Check the SMTP configuration.")

    return ConnectionTestResult(ok=True)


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
    return _send_application_email(to, subject, body)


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
    return _send_application_email(to, subject, body)


def send_test_email(to: str, settings: EmailSettings | None = None) -> MailResult:
    """ADMIN-only test send — bypasses the enabled gate and the rate
    limiter. `settings` defaults to the saved row; see test_connection's
    docstring for the draft/dry-run use case."""
    subject = "DBA Tool — test email"
    body = (
        "This is a test email confirming your DBA Tool SMTP configuration "
        "is working correctly."
    )
    return _send_raw(to, subject, body, settings or get_settings())
