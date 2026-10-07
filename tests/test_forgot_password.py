"""
Forgot-password flow tests: account-enumeration prevention, trusted
APP_BASE_URL vs. attacker-controlled Host header, and email-mocked
generation of the reset link. No real SMTP network connection is made.
"""

import secrets

from app.models.tool_user import ToolRole, ToolUser
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401


def _csrf_token_for_host(client, host):
    """Seeds a CSRF token whose session cookie is scoped to `host` --
    needed only because these two tests deliberately send a spoofed Host
    header (to test APP_BASE_URL trust), and Werkzeug's test-client
    cookiejar (unlike a real browser) keys cookies by the Host header of
    the request that set them, not by actual network destination. A real
    browser's cookie store doesn't work this way -- Host-header spoofing
    doesn't change which cookies get attached -- so this is a test-client
    quirk to work around, not a production concern."""
    token = secrets.token_urlsafe(32)
    with client.session_transaction(headers={"Host": host}) as sess:
        sess["_csrf_token"] = token
    return token


def _make_user(app, db, **overrides):
    kwargs = dict(username="fpuser", email="fpuser@example.com",
                 role=ToolRole.READONLY, is_active=True)
    kwargs.update(overrides)
    with app.app_context():
        user = ToolUser(**kwargs)
        user.set_password("TestPass@1")
        db.session.add(user)
        db.session.commit()
    return kwargs["username"]


# ── 19/20. existing vs nonexistent email — identical generic response ────

def test_existing_and_nonexistent_email_get_identical_response(app, db, fake_smtp):
    _make_user(app, db)
    client = app.test_client()

    r1 = client.post("/forgot-password", data={"email": "fpuser@example.com"}, follow_redirects=True)
    r2 = client.post("/forgot-password", data={"email": "doesnotexist@example.com"}, follow_redirects=True)

    assert r1.status_code == r2.status_code == 200
    body1 = r1.get_data(as_text=True)
    body2 = r2.get_data(as_text=True)
    assert "password reset link has been sent" in body1
    assert "password reset link has been sent" in body2


# ── 21/22. reset email generated only for a valid account ────────────────

def test_reset_email_generated_for_valid_account(app, db, fake_smtp):
    _configure_mail(app)
    _make_user(app, db)
    client = app.test_client()
    client.post("/forgot-password", data={"email": "fpuser@example.com"})

    assert len(fake_smtp.instances) == 1
    with app.app_context():
        user = ToolUser.query.filter_by(username="fpuser").first()
        assert user.reset_token is not None
        assert user.reset_token_expiry is not None


def test_no_email_for_nonexistent_account(app, db, fake_smtp):
    _configure_mail(app)
    client = app.test_client()
    client.post("/forgot-password", data={"email": "ghost@example.com"})
    assert fake_smtp.instances == []


# ── 23. reset token never logged ──────────────────────────────────────────

def test_reset_token_not_logged(app, db, fake_smtp, caplog):
    import logging
    _configure_mail(app)
    _make_user(app, db)
    client = app.test_client()
    with caplog.at_level(logging.DEBUG):
        client.post("/forgot-password", data={"email": "fpuser@example.com"})

    with app.app_context():
        token = ToolUser.query.filter_by(username="fpuser").first().reset_token
    assert token not in caplog.text


# ── 24. Host-header manipulation cannot alter a trusted reset URL ────────

def test_host_header_cannot_override_configured_app_base_url(app, db, fake_smtp):
    _configure_mail(app, app_base_url="https://trusted.dba-tool.example.com")
    _make_user(app, db)
    client = app.test_client()
    token = _csrf_token_for_host(client, "evil.attacker.example.com")
    client.post("/forgot-password", data={"email": "fpuser@example.com"},
               headers={"Host": "evil.attacker.example.com", "X-CSRF-Token": token})

    assert len(fake_smtp.instances) == 1
    body = fake_smtp.instances[0].sent_message.get_content()
    assert "https://trusted.dba-tool.example.com/reset-password/" in body
    assert "evil.attacker.example.com" not in body


def test_malformed_app_base_url_falls_back_to_request_host(app, db, fake_smtp):
    _configure_mail(app, app_base_url="evil.example.com")  # no scheme — not a trusted absolute URL
    _make_user(app, db)
    client = app.test_client()
    client.post("/forgot-password", data={"email": "fpuser@example.com"})
    body = fake_smtp.instances[0].sent_message.get_content()
    assert "evil.example.com" not in body
    assert "localhost/reset-password/" in body


def test_host_header_used_only_when_app_base_url_unset(app, db, fake_smtp):
    _configure_mail(app, app_base_url="")
    _make_user(app, db)
    client = app.test_client()
    token = _csrf_token_for_host(client, "dev.local")
    client.post("/forgot-password", data={"email": "fpuser@example.com"},
               headers={"Host": "dev.local", "X-CSRF-Token": token})
    body = fake_smtp.instances[0].sent_message.get_content()
    assert "dev.local" in body  # documented fallback-only-when-unset behavior


# ── inactive account: also generic, no email ──────────────────────────────

def test_inactive_account_gets_generic_response_and_no_email(app, db, fake_smtp):
    _configure_mail(app)
    _make_user(app, db, username="inactiveuser", email="inactive@example.com", is_active=False)
    client = app.test_client()
    resp = client.post("/forgot-password", data={"email": "inactive@example.com"}, follow_redirects=True)
    assert "password reset link has been sent" in resp.get_data(as_text=True)
    assert fake_smtp.instances == []
