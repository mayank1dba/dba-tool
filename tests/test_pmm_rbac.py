"""
RBAC V2 Phase 3C — permission-boundary tests for the PMM module, migrated
this phase from login_required to permission_required("pmm.view").

pmm.view is single-tier (matches the module's original login_required-only/
any-logged-in-role access exactly, including the low-risk clear-cache
action — see app/rbac_v2_seed.py). All 5 routes are under /pmm/api/*, so
every denial is JSON-shaped (403), never a redirect.

PMM itself is never actually reached by these tests — get_pmm_service()
returns None when PMM_URL/PMM_API_KEY aren't configured (the TestingConfig
default), so every route degrades to its documented "PMM not configured"
response. That's fine: these are permission-boundary tests, not PMM
integration tests.
"""

import pytest

from app.extensions import db as _db
from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolRole, ToolUser


def _login(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


def _make_custom_role(db, key, display_name, permission_keys, is_active=True):
    role = Role(key=key, display_name=display_name, is_system=False, is_active=is_active)
    db.session.add(role)
    db.session.flush()
    for pkey in permission_keys:
        perm = Permission.query.filter_by(key=pkey).first()
        assert perm is not None, f"catalog is missing permission key {pkey!r}"
        db.session.add(RolePermission(role_id=role.id, permission_id=perm.id))
    db.session.commit()
    return role


def _login_with_custom_role(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=ToolRole.VIEWER, role_id=role.id, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


PMM_GET_ROUTES = [
    "/pmm/api/status",
    "/pmm/api/metrics",
    "/pmm/api/node-metrics",
    "/pmm/api/node-names",
]


@pytest.fixture()
def no_permissions_role(app, db):
    return _make_custom_role(db, "pmm-zero-grants-probe", "Zero Grants", [])


@pytest.mark.parametrize("path", PMM_GET_ROUTES)
def test_viewer_can_reach_pmm_get_routes(app, db, path):
    client = _login(app, db, f"v_{path.replace('/', '_')}", ToolRole.VIEWER)
    assert client.get(path).status_code == 200


def test_viewer_can_clear_cache(app, db):
    client = _login(app, db, "v_clear_cache", ToolRole.VIEWER)
    resp = client.post("/pmm/api/clear-cache")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


@pytest.mark.parametrize("path", PMM_GET_ROUTES)
def test_role_without_pmm_view_is_denied_by_direct_url(app, db, no_permissions_role, path):
    client = _login_with_custom_role(app, db, f"nv_{path.replace('/', '_')}", no_permissions_role)
    resp = client.get(path)
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_role_without_pmm_view_cannot_clear_cache(app, db, no_permissions_role):
    client = _login_with_custom_role(app, db, "nv_clear_cache", no_permissions_role)
    resp = client.post("/pmm/api/clear-cache")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_inactive_user_denied_on_pmm_route(app, db):
    client = _login(app, db, "inactive_pmm_user", ToolRole.ADMIN, is_active=False)
    resp = client.get("/pmm/api/status", follow_redirects=False)
    assert resp.status_code in (302, 403)


def test_pmm_permission_revocation_takes_effect_without_relogin(app, db):
    role = _make_custom_role(db, "pmm-revoke-probe", "PMM Revoke Probe", ["pmm.view"])
    client = _login_with_custom_role(app, db, "pmm_revoke_user", role)
    assert client.get("/pmm/api/status").status_code == 200

    rp = RolePermission.query.filter_by(role_id=role.id).first()
    _db.session.delete(rp)
    _db.session.commit()

    resp = client.get("/pmm/api/status")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_system_admin_continues_to_work_on_pmm(app, db):
    client = _login(app, db, "admin_pmm", ToolRole.ADMIN)
    for path in PMM_GET_ROUTES:
        assert client.get(path).status_code == 200
    assert client.post("/pmm/api/clear-cache").status_code == 200


# ── admin.test_email, migrated this phase to settings.manage ────────────

def test_viewer_cannot_call_admin_test_email(app, db):
    client = _login(app, db, "viewer_test_email", ToolRole.VIEWER)
    resp = client.post("/admin/test-email", json={"to": "ops@example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_dba_cannot_call_admin_test_email(app, db):
    client = _login(app, db, "dba_test_email", ToolRole.DBA)
    resp = client.post("/admin/test-email", json={"to": "ops@example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_admin_can_still_call_admin_test_email(app, db):
    from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401
    client = _login(app, db, "admin_test_email_ok", ToolRole.ADMIN)
    resp = client.post("/admin/test-email", json={"to": "not-an-email"})
    # Not a 403 — reaches the route's own validation logic.
    assert resp.status_code == 400


def test_custom_role_with_settings_manage_can_call_admin_test_email(app, db):
    role = _make_custom_role(db, "settings-manage-only", "Settings Manager", ["settings.manage"])
    client = _login_with_custom_role(app, db, "settings_manage_user", role)
    resp = client.post("/admin/test-email", json={"to": "not-an-email"})
    assert resp.status_code == 400  # reached the route, not denied
