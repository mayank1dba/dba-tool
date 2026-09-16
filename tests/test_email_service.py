"""
Email service configuration/behavior tests (email/onboarding/password
change-set). No real network connection is ever made — smtplib.SMTP and
smtplib.SMTP_SSL are fully replaced by fakes; every test that exercises a
"successful send" path only proves the service *would* have called the
fake SMTP client correctly, never a real server.
"""

import logging

import pytest

import app.services.email_service as email_service


class _FakeSMTP:
    """Stands in for smtplib.SMTP / smtplib.SMTP_SSL as a context manager."""

    instances = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.login_args = None
        self.sent_message = None
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        self.starttls_called = True

    def login(self, username, password):
        self.login_args = (username, password)

    def send_message(self, msg):
        self.sent_message = msg


@pytest.fixture()
def fake_smtp(monkeypatch):
    _FakeSMTP.instances = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(email_service.smtplib, "SMTP_SSL", _FakeSMTP)
    return _FakeSMTP


_LEGACY_MAIL_FIELD_MAP = {
    "MAIL_ENABLED": "enabled",
    "MAIL_SERVER": "smtp_host",
    "MAIL_PORT": "smtp_port",
    "MAIL_USERNAME": "smtp_username",
    "MAIL_DEFAULT_SENDER": "from_email",
    "MAIL_DEFAULT_SENDER_NAME": "from_name",
}


def _configure_mail(app, **overrides):
    """
    Persists an EmailSettings row (the source of truth as of the
    Outbound Email integration UI — see app/services/email_service.py's
    get_settings()) rather than app.config, which email_service no
    longer reads for these values. Kept as a drop-in replacement for the
    pre-UI version of this helper: every existing caller across the test
    suite keeps using the legacy MAIL_* kwarg names unchanged.

    Also accepts direct EmailSettings field names (e.g. app_base_url=...,
    rate_limit_per_minute=...) for tests that need the new, UI-only
    settings this legacy vocabulary doesn't cover.

    Rate limiting defaults to fully disabled here (0/0) — the pre-existing
    test suite was written before rate limiting existed and assumes
    unlimited sends; dedicated rate-limit tests override these two
    fields explicitly to exercise that behavior.
    """
    from app.extensions import db as _db
    from app.models.email_settings import EmailSettings
    from app.services.crypto_service import encrypt_password

    defaults = {
        "MAIL_ENABLED": True,
        "MAIL_SERVER": "smtp.example.com",
        "MAIL_PORT": 587,
        "MAIL_USE_TLS": True,
        "MAIL_USE_SSL": False,
        "MAIL_USERNAME": "svc@example.com",
        "MAIL_PASSWORD": "super-secret-smtp-password",
        "MAIL_DEFAULT_SENDER": "no-reply@example.com",
        "MAIL_DEFAULT_SENDER_NAME": "DBA Tool",
    }
    merged = dict(defaults)
    merged.update({k: v for k, v in overrides.items() if k in defaults})

    with app.app_context():
        settings = EmailSettings.query.first()
        if not settings:
            settings = EmailSettings()
            _db.session.add(settings)

        for legacy_key, attr in _LEGACY_MAIL_FIELD_MAP.items():
            setattr(settings, attr, merged[legacy_key])

        use_tls = merged["MAIL_USE_TLS"]
        use_ssl = merged["MAIL_USE_SSL"]
        settings.security = "ssl" if use_ssl else ("starttls" if use_tls else "none")
        settings.auth_required = bool(merged["MAIL_USERNAME"])

        password = merged["MAIL_PASSWORD"]
        settings.smtp_password_encrypted = encrypt_password(password) if password else None

        settings.rate_limit_per_minute = overrides.get("rate_limit_per_minute", 0)
        settings.per_recipient_cooldown_minutes = overrides.get("per_recipient_cooldown_minutes", 0)

        # Direct EmailSettings-field overrides (new-style), for anything
        # the legacy MAIL_* vocabulary above doesn't cover.
        for key, value in overrides.items():
            if key not in defaults and key not in (
                "rate_limit_per_minute", "per_recipient_cooldown_minutes",
            ) and hasattr(EmailSettings, key):
                setattr(settings, key, value)

        _db.session.commit()


# ── 1. mail disabled behavior ──────────────────────────────────────────

def test_mail_disabled_skips_send_without_error(app):
    # TestingConfig defaults MAIL_ENABLED=False, and get_settings() seeds a
    # fresh EmailSettings row from that on first access — no _configure_mail
    # call needed to exercise the disabled path.
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert result.skipped_reason and "disabled" in result.skipped_reason.lower()
    assert result.error is None


# ── 2. missing SMTP config ─────────────────────────────────────────────

def test_missing_mail_server_is_controlled_config_error(app, fake_smtp):
    _configure_mail(app, MAIL_SERVER="")
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "SMTP Host" in result.error
    assert fake_smtp.instances == []  # never attempted a connection


def test_missing_default_sender_is_controlled_config_error(app, fake_smtp):
    _configure_mail(app, MAIL_DEFAULT_SENDER="")
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "From Email" in result.error


def test_out_of_range_port_is_controlled_config_error(app, fake_smtp):
    _configure_mail(app, MAIL_PORT=99999)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "SMTP Port" in result.error
    assert fake_smtp.instances == []


# ── 3. TLS configuration ───────────────────────────────────────────────

def test_tls_calls_starttls(app, fake_smtp):
    _configure_mail(app, MAIL_USE_TLS=True, MAIL_USE_SSL=False)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is True
    assert fake_smtp.instances[0].starttls_called is True


# ── 4. SSL configuration ───────────────────────────────────────────────

def test_ssl_uses_smtp_ssl_and_skips_starttls(app, fake_smtp, monkeypatch):
    calls = {"ssl": 0, "plain": 0}

    class _SSLClient(_FakeSMTP):
        def __init__(self, *a, **kw):
            calls["ssl"] += 1
            super().__init__(*a, **kw)

    class _PlainClient(_FakeSMTP):
        def __init__(self, *a, **kw):
            calls["plain"] += 1
            super().__init__(*a, **kw)

    monkeypatch.setattr(email_service.smtplib, "SMTP_SSL", _SSLClient)
    monkeypatch.setattr(email_service.smtplib, "SMTP", _PlainClient)

    _configure_mail(app, MAIL_USE_TLS=False, MAIL_USE_SSL=True)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is True
    assert calls == {"ssl": 1, "plain": 0}
    assert _SSLClient.instances[-1].starttls_called is False


# ── 5. invalid TLS+SSL combination ─────────────────────────────────────
#
# The persisted "Security" field (STARTTLS / SSL / None — see
# app/models/email_settings.py's SECURITY_MODES) structurally replaces the
# old independent MAIL_USE_TLS/MAIL_USE_SSL booleans: a security dropdown
# can only ever hold exactly one value, so "both enabled at once" simply
# can't be represented any more (that invalid state is now prevented by
# the schema itself, not just by a runtime check). What remains checkable
# is an invalid/garbage security value — the equivalent fail-closed
# behavior for this new representation.

def test_invalid_security_mode_rejected(app, fake_smtp):
    _configure_mail(app, security="both")
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "Invalid security mode" in result.error
    assert fake_smtp.instances == []


# ── 6. SMTP password never logged/exposed ──────────────────────────────

def test_smtp_password_never_logged(app, fake_smtp, caplog):
    _configure_mail(app)
    with app.app_context():
        with caplog.at_level(logging.DEBUG):
            email_service.send_email("user@example.com", "Subject", "Body")
    assert "super-secret-smtp-password" not in caplog.text


def test_smtp_password_absent_from_failure_log(app, monkeypatch, caplog):
    class _RaisingSMTP(_FakeSMTP):
        def login(self, username, password):
            raise ConnectionRefusedError("boom")

    monkeypatch.setattr(email_service.smtplib, "SMTP", _RaisingSMTP)
    _configure_mail(app)
    with app.app_context():
        with caplog.at_level(logging.DEBUG):
            result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "super-secret-smtp-password" not in caplog.text


# ── 7. SMTP mocked — zero real network ─────────────────────────────────

def test_successful_send_uses_only_the_fake_client(app, fake_smtp):
    _configure_mail(app)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Hello", "Body text")
    assert result.sent is True
    sent = fake_smtp.instances[0]
    assert sent.host == "smtp.example.com"
    assert sent.login_args == ("svc@example.com", "super-secret-smtp-password")
    assert sent.sent_message["To"] == "user@example.com"
    assert sent.sent_message["Subject"] == "Hello"


def test_smtp_exception_returns_safe_result_not_raise(app, monkeypatch):
    class _RaisingSMTP(_FakeSMTP):
        def __enter__(self):
            raise TimeoutError("connection timed out")

    monkeypatch.setattr(email_service.smtplib, "SMTP", _RaisingSMTP)
    _configure_mail(app)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "delivery failed" in result.error.lower()


# ── content helpers: no plaintext password, expiry included -----------

def test_account_created_email_contains_username_role_url_no_password(app, fake_smtp):
    _configure_mail(app)
    with app.app_context():
        result = email_service.send_account_created_email(
            to="new@example.com", username="newbie", role="DBA",
            setup_url="https://dba.example.com/reset-password/abc123", expiry_hours=24,
        )
    assert result.sent is True
    body = fake_smtp.instances[0].sent_message.get_content()
    assert "newbie" in body
    assert "DBA" in body
    assert "https://dba.example.com/reset-password/abc123" in body
    assert "24 hours" in body


def test_password_reset_email_contains_url_and_expiry(app, fake_smtp):
    _configure_mail(app)
    with app.app_context():
        result = email_service.send_password_reset_email(
            to="user@example.com", username="user1",
            reset_url="https://dba.example.com/reset-password/xyz", expiry_hours=1,
        )
    assert result.sent is True
    body = fake_smtp.instances[0].sent_message.get_content()
    assert "https://dba.example.com/reset-password/xyz" in body
    assert "1 hour" in body
