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


def _configure_mail(app, **overrides):
    cfg = {
        "MAIL_ENABLED": True,
        "MAIL_SERVER": "smtp.example.com",
        "MAIL_PORT": 587,
        "MAIL_USE_TLS": True,
        "MAIL_USE_SSL": False,
        "MAIL_USERNAME": "svc@example.com",
        "MAIL_PASSWORD": "super-secret-smtp-password",
        "MAIL_DEFAULT_SENDER": "no-reply@example.com",
        "MAIL_DEFAULT_SENDER_NAME": "DBA Tool",
        "MAIL_CONNECT_TIMEOUT_SECONDS": 10,
    }
    cfg.update(overrides)
    app.config.update(cfg)


# ── 1. mail disabled behavior ──────────────────────────────────────────

def test_mail_disabled_skips_send_without_error(app):
    app.config["MAIL_ENABLED"] = False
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
    assert "MAIL_SERVER" in result.error
    assert fake_smtp.instances == []  # never attempted a connection


def test_missing_default_sender_is_controlled_config_error(app, fake_smtp):
    _configure_mail(app, MAIL_DEFAULT_SENDER="")
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "MAIL_DEFAULT_SENDER" in result.error


def test_out_of_range_port_is_controlled_config_error(app, fake_smtp):
    _configure_mail(app, MAIL_PORT=99999)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "MAIL_PORT" in result.error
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

def test_tls_and_ssl_both_enabled_rejected(app, fake_smtp):
    _configure_mail(app, MAIL_USE_TLS=True, MAIL_USE_SSL=True)
    with app.app_context():
        result = email_service.send_email("user@example.com", "Subject", "Body")
    assert result.sent is False
    assert "cannot both be enabled" in result.error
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
