"""
RBAC matrix for the new/changed admin + email endpoints introduced by the
email/onboarding/password change-set. All SMTP access is mocked.
"""

import pytest

from app.models.tool_user import ToolRole, ToolUser
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401


def _login_role(app, db, role, name):
    user = ToolUser(username=name, email=f"{name}@test.com", role=role, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": name, "password": "TestPass@1"})
    return client


# ── 44/45. VIEWER / READONLY cannot manage users ──────────────────────────

@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY])
def test_non_admin_roles_cannot_list_users(app, db, role):
    client = _login_role(app, db, role, f"u_{role.value}_list")
    resp = client.get("/admin/users")
    assert resp.status_code == 302


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY])
def test_non_admin_roles_cannot_reach_admin_users_new(app, db, fake_smtp, role):
    client = _login_role(app, db, role, f"u_{role.value}_users_new")
    resp = client.get("/admin/users/new")
    assert resp.status_code == 302


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY])
def test_non_admin_roles_cannot_reach_admin_test_email(app, db, fake_smtp, role):
    # RBAC V2 Phase 3C: /admin/test-email now uses
    # permission_required("settings.manage") (migrated from the legacy
    # role_required(ADMIN) because it's functionally equivalent to
    # Settings' own test-send action). A JSON-bodied POST denial takes
    # the 403 JSON shape per app/auth.py::_wants_json_response(), not the
    # legacy 302 redirect.
    client = _login_role(app, db, role, f"u_{role.value}_test_email")
    resp = client.post("/admin/test-email", json={"to": "x@example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 46. DBA behavior matches existing intended RBAC (no user-mgmt access) ──

def test_dba_cannot_manage_users_or_test_email(app, db, fake_smtp):
    client = _login_role(app, db, ToolRole.DBA, "dba_user")
    assert client.get("/admin/users").status_code == 302
    assert client.get("/admin/users/new").status_code == 302
    resp = client.post("/admin/test-email", json={"to": "x@example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 47. ADMIN user-management capability preserved ────────────────────────

def test_admin_retains_full_user_management_and_test_email(app, db, fake_smtp):
    _configure_mail(app)
    client = _login_role(app, db, ToolRole.ADMIN, "admin_full")
    assert client.get("/admin/users").status_code == 200
    assert client.get("/admin/users/new").status_code == 200

    resp = client.post("/admin/test-email", json={"to": "ops@example.com"})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_admin_test_email_rejects_invalid_address(app, db, fake_smtp):
    _configure_mail(app)
    client = _login_role(app, db, ToolRole.ADMIN, "admin_bad_addr")
    resp = client.post("/admin/test-email", json={"to": "not-an-email"})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_admin_test_email_never_exposes_smtp_password(app, db, fake_smtp):
    _configure_mail(app, MAIL_PASSWORD="super-secret-smtp-password")
    client = _login_role(app, db, ToolRole.ADMIN, "admin_no_leak")
    resp = client.post("/admin/test-email", json={"to": "ops@example.com"})
    assert "super-secret-smtp-password" not in resp.get_data(as_text=True)
