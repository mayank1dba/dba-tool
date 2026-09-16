"""
Email header/CRLF injection tests. is_valid_email() disallows whitespace
(including \\r\\n) anywhere in the address, so no attacker-controlled "to"
field can ever reach EmailMessage() with embedded header-injection
payloads. Verified both at the validator level and at every route that
accepts an admin/attacker-supplied recipient address.
"""

import pytest

from app.models.tool_user import ToolRole, ToolUser, is_valid_email
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401

_INJECTION_PAYLOADS = [
    "victim@example.com\r\nBcc: attacker@evil.com",
    "victim@example.com\nX-Injected-Header: 1",
    "victim@example.com\r\nSubject: hijacked",
    "vic tim@example.com",
]


@pytest.mark.parametrize("payload", _INJECTION_PAYLOADS)
def test_is_valid_email_rejects_crlf_and_whitespace_payloads(payload):
    assert is_valid_email(payload) is False


def _login_admin(app, db):
    admin = ToolUser(username="hdr_admin", email="hdr_admin@example.com",
                     role=ToolRole.ADMIN, is_active=True)
    admin.set_password("TestPass@1")
    db.session.add(admin)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "hdr_admin", "password": "TestPass@1"})
    return client


@pytest.mark.parametrize("payload", _INJECTION_PAYLOADS)
def test_admin_test_email_rejects_header_injection_payload(app, db, fake_smtp, payload):
    _configure_mail(app)
    client = _login_admin(app, db)
    resp = client.post("/admin/test-email", json={"to": payload})
    assert resp.status_code == 400
    assert fake_smtp.instances == []


@pytest.mark.parametrize("payload", _INJECTION_PAYLOADS)
def test_new_user_rejects_header_injection_email(app, db, fake_smtp, payload):
    _configure_mail(app)
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "hdrvictim", "email": payload,
        "password": "SomeGoodPass1", "role": "readonly",
    })
    assert resp.status_code == 200
    with app.app_context():
        assert ToolUser.query.filter_by(username="hdrvictim").first() is None
    assert fake_smtp.instances == []
