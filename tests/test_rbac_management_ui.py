"""
RBAC V2 Phase 5 — Roles & Permissions management UI/backend tests.

Covers: page-view authorization (rbac.view), mutation authorization
(rbac.manage), ADMIN lockout, grant/revoke, invalid-permission and
invalid-role rejection (including a non-system role, simulating a future
Phase 6 custom role this endpoint must NOT touch), transactional/atomic
apply, immediate effect without re-login (both backend route and sidebar
nav), inactive user/role denial, and no-privilege-escalation via crafted
requests (CSRF, foreign role_id, unknown keys).
"""

import json
import re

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


def _make_custom_role(db, key, display_name, permission_keys, is_active=True, is_system=False):
    role = Role(key=key, display_name=display_name, is_system=is_system, is_active=is_active)
    db.session.add(role)
    db.session.flush()
    for pkey in permission_keys:
        perm = Permission.query.filter_by(key=pkey).first()
        assert perm is not None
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


def _load_page_data(client):
    html = client.get("/admin/roles").get_data(as_text=True)
    roles = json.loads(re.search(r'const RBAC_ROLES = (.*?);', html).group(1))
    token = re.search(r'const RBAC_CSRF_TOKEN = (.*?);', html).group(1).strip('"')
    return roles, token, html


def _role_by_key(roles, key):
    return next(r for r in roles if r["key"] == key)


def _clear_login_cache():
    """
    Required before every dispatch when a test alternates requests between
    TWO different logged-in test clients: tests/conftest.py's `app`
    fixture keeps one app context pushed for the whole test, and Flask's
    RequestContext.push() reuses an already-active app context for the
    same app instead of pushing a fresh one per request — so every
    dispatch in a test shares one `g` object. Flask-Login caches the
    loaded user on `g._login_user` (flask_login.utils._get_user), so
    without clearing it here, the second client would still observe the
    first client's cached identity regardless of its own session cookie.
    This is purely a test-harness artifact (a real WSGI request always
    gets a genuinely fresh app context/`g`) — never a production concern.
    """
    from flask import g
    if "_login_user" in g:
        del g._login_user


# ── Page-view authorization (rbac.view) ─────────────────────────────────

def test_admin_can_view_roles_page(app, db):
    client = _login(app, db, "admin_view_page", ToolRole.ADMIN)
    assert client.get("/admin/roles").status_code == 200


def test_viewer_cannot_view_roles_page(app, db):
    client = _login(app, db, "viewer_view_page", ToolRole.VIEWER)
    resp = client.get("/admin/roles", follow_redirects=False)
    assert resp.status_code == 302


def test_custom_role_with_rbac_view_can_view_roles_page(app, db):
    role = _make_custom_role(db, "rbac-view-ui-role", "RBAC Viewer", ["rbac.view"])
    client = _login_with_custom_role(app, db, "rbac_view_ui_user", role)
    assert client.get("/admin/roles").status_code == 200


# ── Mutation authorization (rbac.manage) ────────────────────────────────

def test_rbac_view_only_cannot_mutate_permissions(app, db):
    role = _make_custom_role(db, "rbac-view-only-mutate", "RBAC Viewer Mutate", ["rbac.view"])
    client = _login_with_custom_role(app, db, "rbac_view_only_mutate_user", role)
    html = client.get("/admin/roles").get_data(as_text=True)
    token = re.search(r'const RBAC_CSRF_TOKEN = (.*?);', html).group(1).strip('"')

    dba_role = Role.query.filter_by(key="dba").first()
    resp = client.post(f"/admin/api/roles/{dba_role.id}/permissions",
                       json={"permission_keys": ["dashboard.view"]},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_admin_can_mutate_permissions(app, db):
    client = _login(app, db, "admin_mutate", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": viewer_role["granted"]},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


# ── ADMIN lockout protection ─────────────────────────────────────────────

def test_admin_role_cannot_be_mutated(app, db):
    client = _login(app, db, "admin_lockout", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    admin_role = _role_by_key(roles, "admin")
    resp = client.post(f"/admin/api/roles/{admin_role['id']}/permissions",
                       json={"permission_keys": []},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False
    # Confirm nothing changed — ADMIN still has every permission (implicit).
    fresh_admin = ToolUser.query.filter_by(username="admin_lockout").first()
    assert fresh_admin.has_permission("rbac.manage") is True
    assert fresh_admin.has_permission("settings.manage") is True


# ── Grant / revoke ───────────────────────────────────────────────────────

def test_grant_permission_to_editable_role(app, db):
    client = _login(app, db, "admin_grant", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    assert "index_impact.manage_targets" not in viewer_role["granted"]

    new_set = viewer_role["granted"] + ["index_impact.manage_targets"]
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": new_set},
                       headers={"X-CSRF-Token": token})
    data = resp.get_json()
    assert resp.status_code == 200
    assert data["added"] == ["index_impact.manage_targets"]
    assert data["removed"] == []


def test_revoke_permission_from_editable_role(app, db):
    client = _login(app, db, "admin_revoke", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    assert "dashboard.view" in viewer_role["granted"]

    new_set = [k for k in viewer_role["granted"] if k != "dashboard.view"]
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": new_set},
                       headers={"X-CSRF-Token": token})
    data = resp.get_json()
    assert resp.status_code == 200
    assert data["removed"] == ["dashboard.view"]
    assert data["added"] == []


# ── Invalid permission / invalid role rejection, atomicity ──────────────

def test_unknown_permission_key_rejects_entire_request(app, db):
    client = _login(app, db, "admin_bad_key", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    before = set(Role.query.get(viewer_role["id"]).permissions and
                [p.key for p in Role.query.get(viewer_role["id"]).permissions])

    # Mixed valid (a real revoke) + one bogus key — must be rejected
    # wholesale, not partially applied.
    mixed = [k for k in viewer_role["granted"] if k != "dashboard.view"] + ["totally.bogus.key"]
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": mixed},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False

    after = {p.key for p in Role.query.get(viewer_role["id"]).permissions}
    assert after == before  # unchanged — dashboard.view was NOT revoked


def test_invalid_payload_shape_rejected(app, db):
    client = _login(app, db, "admin_bad_payload", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": "not-a-list"},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400


def test_nonexistent_role_id_rejected(app, db):
    client = _login(app, db, "admin_bad_role", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles/999999/permissions",
                       json={"permission_keys": []},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_custom_role_permissions_can_now_be_mutated_through_this_endpoint(app, db):
    """
    RBAC V2 Phase 6 supersedes this test's original Phase-5-era
    expectation ("a non-system role must be rejected outright, since
    custom roles don't exist yet") — custom-role permission management is
    now this endpoint's whole point (app/services/rbac_service.py). What
    still must hold, and is what this test verifies instead: the real
    system ADMIN role remains the only one this endpoint ever refuses.
    """
    custom = _make_custom_role(db, "phase6-custom-role", "Phase 6 Custom",
                               ["dashboard.view"], is_system=False)
    client = _login(app, db, "admin_custom_role_probe", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post(f"/admin/api/roles/{custom.id}/permissions",
                       json={"permission_keys": ["dashboard.view", "health.view"]},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    granted = {p.key for p in Role.query.get(custom.id).permissions}
    assert granted == {"dashboard.view", "health.view"}


# ── CSRF ──────────────────────────────────────────────────────────────────

def test_missing_csrf_token_rejected(app, db):
    client = _login(app, db, "admin_no_csrf", ToolRole.ADMIN)
    roles, _, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": viewer_role["granted"]}, _omit_csrf=True)
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_wrong_csrf_token_rejected(app, db):
    client = _login(app, db, "admin_wrong_csrf", ToolRole.ADMIN)
    roles, _, _ = _load_page_data(client)
    viewer_role = _role_by_key(roles, "viewer")
    resp = client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                       json={"permission_keys": viewer_role["granted"]},
                       headers={"X-CSRF-Token": "totally-wrong-token"})
    assert resp.status_code == 403


# ── Immediate effect without re-login (backend route + sidebar) ────────

def test_revoked_permission_denies_backend_route_without_relogin(app, db):
    _clear_login_cache()
    admin_client = _login(app, db, "admin_live_effect", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(admin_client)
    viewer_role = _role_by_key(roles, "viewer")

    _clear_login_cache()
    viewer_client = app.test_client()
    user = ToolUser(username="viewer_live_effect", email="viewer_live_effect@example.com",
                    role=ToolRole.VIEWER, is_active=True)
    user.set_password("TestPass@1")
    _db.session.add(user)
    _db.session.commit()
    viewer_client.post("/login", data={"username": "viewer_live_effect", "password": "TestPass@1"})
    _clear_login_cache()
    assert viewer_client.get("/").status_code == 200

    new_set = [k for k in viewer_role["granted"] if k != "dashboard.view"]
    _clear_login_cache()
    admin_client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                      json={"permission_keys": new_set},
                      headers={"X-CSRF-Token": token})

    _clear_login_cache()
    resp = viewer_client.get("/", follow_redirects=False)
    assert resp.status_code == 302


def test_granted_permission_shows_sidebar_item_without_relogin(app, db):
    _clear_login_cache()
    admin_client = _login(app, db, "admin_sidebar_effect", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(admin_client)
    viewer_role = _role_by_key(roles, "viewer")
    assert "rbac.view" not in viewer_role["granted"]

    _clear_login_cache()
    viewer_client = app.test_client()
    user = ToolUser(username="viewer_sidebar_effect", email="viewer_sidebar_effect@example.com",
                    role=ToolRole.VIEWER, is_active=True)
    user.set_password("TestPass@1")
    _db.session.add(user)
    _db.session.commit()
    viewer_client.post("/login", data={"username": "viewer_sidebar_effect", "password": "TestPass@1"})

    _clear_login_cache()
    html_before = viewer_client.get("/").get_data(as_text=True)
    labels_before = re.findall(r'dba-side-link[^>]*>\s*<i[^>]*></i>\s*([^<]+?)\s*(?:<)', html_before)
    assert "Tool Users" not in [l.strip() for l in labels_before]
    assert "Roles &amp; Permissions" not in [l.strip() for l in labels_before]

    # rbac.view is admin-only by default and has a dedicated sidebar entry
    # (unlike e.g. query_monitor.explain, which gates an action, not a
    # nav item) — granting it to viewer is the clean way to prove a brand
    # new nav item appears live.
    new_set = viewer_role["granted"] + ["rbac.view"]
    _clear_login_cache()
    admin_client.post(f"/admin/api/roles/{viewer_role['id']}/permissions",
                      json={"permission_keys": new_set},
                      headers={"X-CSRF-Token": token})

    _clear_login_cache()
    html_after = viewer_client.get("/").get_data(as_text=True)
    labels_after = re.findall(r'dba-side-link[^>]*>\s*<i[^>]*></i>\s*([^<]+?)\s*(?:<)', html_after)
    assert "Tool Users" in [l.strip() for l in labels_after]
    assert "Roles &amp; Permissions" in [l.strip() for l in labels_after]


# ── Inactive user / inactive role ────────────────────────────────────────

def test_inactive_user_cannot_view_or_mutate(app, db):
    client = _login(app, db, "inactive_admin_rbac_ui", ToolRole.ADMIN, is_active=False)
    resp = client.get("/admin/roles", follow_redirects=False)
    assert resp.status_code == 302


def test_inactive_custom_role_cannot_view_page(app, db):
    role = _make_custom_role(db, "inactive-rbac-view-role", "Inactive RBAC Viewer",
                              ["rbac.view"], is_active=False)
    client = _login_with_custom_role(app, db, "inactive_role_rbac_user", role)
    resp = client.get("/admin/roles", follow_redirects=False)
    assert resp.status_code == 302


# ── No privilege escalation via crafted requests ────────────────────────

def test_direct_url_mutation_without_permission_is_denied(app, db):
    client = _login(app, db, "no_priv_escalation_user", ToolRole.VIEWER)
    dba_role = Role.query.filter_by(key="dba").first()
    resp = client.post(f"/admin/api/roles/{dba_role.id}/permissions",
                       json={"permission_keys": ["rbac.manage", "settings.manage"]},
                       headers={"X-CSRF-Token": "irrelevant-without-rbac-manage"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    # Confirm DBA's grants are untouched.
    assert "rbac.manage" not in [p.key for p in dba_role.permissions]


def test_crafted_negative_role_id_rejected(app, db):
    client = _login(app, db, "admin_negative_role_id", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles/-1/permissions",
                       json={"permission_keys": []},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code in (400, 404)
