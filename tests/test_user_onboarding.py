"""
ADMIN user creation + account-setup email tests (email/onboarding/
password change-set). SMTP is fully mocked via the _FakeSMTP double from
test_email_service.py — no real network connection is ever attempted.
"""

import pytest

from app.models.rbac import Role
from app.models.tool_user import ToolRole, ToolUser
from tests.test_email_service import _FakeSMTP, _configure_mail, fake_smtp  # noqa: F401


def _role_id(app, key):
    """RBAC V2 Phase 6: admin/users/new now takes role_id, not the legacy
    'role' enum value — see app/modules/admin/routes.py's
    _resolve_assignable_role()."""
    with app.app_context():
        return Role.query.filter_by(key=key, is_system=True).first().id


def _login_admin(app, db):
    admin = ToolUser(username="onboard_admin", email="onboard_admin@test.com",
                     role=ToolRole.ADMIN, is_active=True)
    admin.set_password("TestPass@1")
    db.session.add(admin)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "onboard_admin", "password": "TestPass@1"})
    return client


def _login_role(app, db, role, name="notadmin"):
    user = ToolUser(username=name, email=f"{name}@test.com", role=role, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": name, "password": "TestPass@1"})
    return client


# ── 8/9. ADMIN creates valid user, email stored correctly ────────────────

def test_admin_creates_user_with_password_stores_email(app, db, fake_smtp):
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "newdba", "email": "New.DBA@Example.com",
        "password": "SomeGoodPass1", "role_id": str(_role_id(app, "dba")), "is_active": "on",
    }, follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        user = ToolUser.query.filter_by(username="newdba").first()
        assert user is not None
        assert user.email == "new.dba@example.com"  # normalized (trim + lowercase)
        assert user.role == ToolRole.DBA
        assert user.check_password("SomeGoodPass1")
    assert fake_smtp.instances == []  # password supplied directly -> no email attempted


# ── 10. duplicate email rejected ──────────────────────────────────────────

def test_duplicate_email_rejected(app, db, fake_smtp):
    client = _login_admin(app, db)
    client.post("/admin/users/new", data={
        "username": "userone", "email": "dup@example.com",
        "password": "SomeGoodPass1", "role_id": str(_role_id(app, "readonly")),
    })
    resp = client.post("/admin/users/new", data={
        "username": "usertwo", "email": "DUP@example.com",
        "password": "SomeGoodPass1", "role_id": str(_role_id(app, "readonly")),
    })
    assert resp.status_code == 200
    with app.app_context():
        assert ToolUser.query.filter_by(username="usertwo").first() is None


# ── 11. invalid email rejected ────────────────────────────────────────────

def test_invalid_email_rejected(app, db, fake_smtp):
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "bademail", "email": "not-an-email",
        "password": "SomeGoodPass1", "role_id": str(_role_id(app, "readonly")),
    })
    assert resp.status_code == 200
    with app.app_context():
        assert ToolUser.query.filter_by(username="bademail").first() is None


# ── 12. unauthorized role cannot create user ──────────────────────────────

@pytest.mark.parametrize("role", [ToolRole.DBA, ToolRole.READONLY, ToolRole.VIEWER])
def test_non_admin_cannot_create_user(app, db, fake_smtp, role):
    client = _login_role(app, db, role, name=f"u_{role.value}")
    resp = client.post("/admin/users/new", data={
        "username": "shouldnotexist", "email": "x@example.com",
        "password": "SomeGoodPass1", "role_id": str(_role_id(app, "admin")),
    })
    assert resp.status_code == 302
    with app.app_context():
        assert ToolUser.query.filter_by(username="shouldnotexist").first() is None


# ── 13/14/15/16/17. invitation email: username, role, setup URL, no plaintext password ──

def test_blank_password_with_mail_enabled_sends_invitation(app, db, fake_smtp):
    _configure_mail(app)
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "invited", "email": "invited@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    }, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        user = ToolUser.query.filter_by(username="invited").first()
        assert user is not None
        assert user.reset_token is not None  # setup token issued
        assert not user.check_password("")   # unusable placeholder, not blank

    assert len(fake_smtp.instances) == 1
    sent = fake_smtp.instances[0].sent_message
    assert sent["To"] == "invited@example.com"
    body = sent.get_content()
    assert "invited" in body                 # username present
    assert "Readonly" in body or "readonly" in body  # role present
    assert "/reset-password/" in body        # setup URL present
    # Never emails a plaintext permanent password:
    assert "Password:" not in body
    assert "your password is" not in body.lower()


# ── 18. SMTP failure has defined transaction behavior ─────────────────────

def test_smtp_failure_still_commits_user_creation(app, db, monkeypatch):
    class _RaisingSMTP(_FakeSMTP):
        def __enter__(self):
            raise ConnectionRefusedError("smtp down")

    monkeypatch.setattr("app.services.email_service.smtplib.SMTP", _RaisingSMTP)
    _configure_mail(app)
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "willexist", "email": "willexist@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    }, follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        user = ToolUser.query.filter_by(username="willexist").first()
        assert user is not None  # account creation commits despite email failure


def test_blank_password_with_mail_disabled_rejected(app, db, fake_smtp):
    # MAIL_ENABLED defaults to False in TestingConfig — no _configure_mail call.
    client = _login_admin(app, db)
    resp = client.post("/admin/users/new", data={
        "username": "nomail", "email": "nomail@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    })
    assert resp.status_code == 200
    with app.app_context():
        assert ToolUser.query.filter_by(username="nomail").first() is None
    assert fake_smtp.instances == []


# ── resend setup email: admin-only, no duplicate user ──────────────────────

def test_resend_setup_email_reissues_token_without_duplicating_user(app, db, fake_smtp):
    _configure_mail(app)
    client = _login_admin(app, db)
    client.post("/admin/users/new", data={
        "username": "resendme", "email": "resendme@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    })
    with app.app_context():
        user = ToolUser.query.filter_by(username="resendme").first()
        first_token = user.reset_token
        uid = user.id

    resp = client.post(f"/admin/users/{uid}/resend-setup", follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        assert ToolUser.query.filter_by(username="resendme").count() == 1
        user = ToolUser.query.get(uid)
        assert user.reset_token != first_token  # fresh token, old one invalidated
    assert len(fake_smtp.instances) == 2  # one at creation, one on resend


def test_non_admin_cannot_resend_setup_email(app, db, fake_smtp):
    _configure_mail(app)
    admin_client = _login_admin(app, db)
    admin_client.post("/admin/users/new", data={
        "username": "target", "email": "target@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    })
    with app.app_context():
        uid = ToolUser.query.filter_by(username="target").first().id

    dba_client = _login_role(app, db, ToolRole.DBA, name="dba_resend")
    resp = dba_client.post(f"/admin/users/{uid}/resend-setup")
    assert resp.status_code == 302
