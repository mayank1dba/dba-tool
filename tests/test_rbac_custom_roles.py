"""
RBAC V2 Phase 6 — custom role management: creation, copy-from, metadata
edit, activate/deactivate, safe deletion, system-role protection,
custom-role user assignment (create/edit user), deactivated-role denial,
no legacy-enum fallback for custom-role users, direct URL/API protection,
CSRF, IDOR/mass-assignment attempts, audit logging, and last-active-ADMIN
protection extended to custom-role reassignment.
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


def _clear_login_cache():
    """See the identical helper's docstring in tests/test_rbac_management_ui.py
    — required whenever a test alternates requests between two different
    logged-in test clients, because tests/conftest.py's `app` fixture
    keeps one app context (and therefore one Flask-Login `g` cache)
    pushed for the whole test."""
    from flask import g
    if "_login_user" in g:
        del g._login_user


def _load_page_data(client):
    html = client.get("/admin/roles").get_data(as_text=True)
    roles = json.loads(re.search(r'const RBAC_ROLES = (.*?);', html).group(1))
    token = re.search(r'const RBAC_CSRF_TOKEN = (.*?);', html).group(1).strip('"')
    return roles, token, html


def _role_by_key(roles, key):
    return next(r for r in roles if r["key"] == key)


# ── Creation ──────────────────────────────────────────────────────────

def test_create_custom_role_basic(app, db):
    client = _login(app, db, "admin_create_basic", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Monitoring Only", "description": "View-only",
                             "is_active": True, "copy_from_role_id": None},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["ok"] is True
    assert data["role"]["key"] == "monitoring-only"
    assert data["role"]["is_system"] is False
    assert data["role"]["granted"] == []


def test_create_custom_role_with_is_active_true_persists_true(app, db):
    """
    Regression test added after a manual-browser-verification report of an
    'inactive' banner shown for a role created with Active checked. Root
    cause investigation (static trace + empirical execution of the real
    deployed JS against real server data via a Node harness) found no
    reproducible inconsistency — both the create endpoint and a fresh
    page reload correctly report is_active=True end-to-end. This test
    pins the backend half of that chain: is_active=True in the request
    must persist as True in the DB and in the create response.
    """
    client = _login(app, db, "admin_create_active_true", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Active True Role", "is_active": True},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    data = resp.get_json()["role"]
    assert data["is_active"] is True
    role = Role.query.get(data["id"])
    assert role.is_active is True


def test_create_custom_role_with_is_active_false_persists_false(app, db):
    client = _login(app, db, "admin_create_active_false", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Active False Role", "is_active": False},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    data = resp.get_json()["role"]
    assert data["is_active"] is False
    role = Role.query.get(data["id"])
    assert role.is_active is False


def test_create_custom_role_requires_display_name(app, db):
    client = _login(app, db, "admin_create_blank", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles", json={"display_name": "  "},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_duplicate_display_name_gets_unique_key_case_insensitively(app, db):
    client = _login(app, db, "admin_dup_name", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    r1 = client.post("/admin/api/roles", json={"display_name": "L1 DBA"},
                     headers={"X-CSRF-Token": token})
    r2 = client.post("/admin/api/roles", json={"display_name": "l1 dba"},
                     headers={"X-CSRF-Token": token})  # case-insensitive collision
    assert r1.status_code == 201 and r2.status_code == 201
    k1 = r1.get_json()["role"]["key"]
    k2 = r2.get_json()["role"]["key"]
    assert k1 != k2
    assert k1 == "l1-dba"
    assert k2 == "l1-dba-2"


def test_duplicate_display_names_remain_independently_usable_in_roles_payload(app, db):
    """
    Covers the manual-verification report's 'Browser Test Role appears
    twice' observation: confirmed root cause is two genuinely distinct DB
    rows (two separate real create actions, ~7 minutes apart in the
    report, not a double-submit race), which is allowed by design — key
    uniqueness is authoritative, display_name is not required to be
    unique (per instruction, not changed here). This test pins that the
    roles() view's payload lists both rows distinctly, with distinct ids
    and keys, and that each remains independently selectable/deletable
    without affecting the other — i.e., the duplicate display name never
    corrupts role selection or identity.
    """
    client = _login(app, db, "admin_dup_independent", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    r1 = client.post("/admin/api/roles", json={"display_name": "Browser Test Role"},
                     headers={"X-CSRF-Token": token})
    r2 = client.post("/admin/api/roles", json={"display_name": "Browser Test Role"},
                     headers={"X-CSRF-Token": token})
    id1, id2 = r1.get_json()["role"]["id"], r2.get_json()["role"]["id"]
    assert id1 != id2

    roles, _, _ = _load_page_data(client)
    matches = [r for r in roles if r["display_name"] == "Browser Test Role"]
    assert len(matches) == 2
    assert {m["id"] for m in matches} == {id1, id2}
    assert len({m["key"] for m in matches}) == 2  # distinct keys despite same display_name

    # Deleting one must not affect the other.
    del1 = client.post(f"/admin/api/roles/{id1}/delete", headers={"X-CSRF-Token": token})
    assert del1.status_code == 200
    assert Role.query.get(id1) is None
    assert Role.query.get(id2) is not None
    roles_after, _, _ = _load_page_data(client)
    remaining = [r for r in roles_after if r["display_name"] == "Browser Test Role"]
    assert len(remaining) == 1 and remaining[0]["id"] == id2


def test_roles_payload_has_no_duplicate_entries_and_matches_db_row_count(app, db):
    """
    The role tabs are rendered client-side by iterating RBAC_ROLES once
    (RBAC_ROLES.forEach in app/templates/admin/roles.html) with no
    de-duplication or re-rendering logic — so a 'role appears twice in
    the tabs' symptom can only come from either (a) two real DB rows
    (see the test above — allowed by design) or (b) the server emitting
    the same role id more than once in roles_payload. This test rules
    out (b): one payload entry per actual Role row, no duplicate ids.
    """
    client = _login(app, db, "admin_payload_integrity", ToolRole.ADMIN)
    _make_custom_role(db, "payload-integrity-role", "Payload Integrity Role", ["dashboard.view"])
    roles, _, _ = _load_page_data(client)
    ids = [r["id"] for r in roles]
    assert len(ids) == len(set(ids))  # no duplicate ids in the payload
    assert len(roles) == Role.query.count()


def test_slugified_key_cannot_collide_with_or_shadow_system_admin(app, db):
    client = _login(app, db, "admin_fake_admin_key", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles", json={"display_name": "Admin"},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    new_role = resp.get_json()["role"]
    assert new_role["key"] != "admin"  # real system admin already owns that key
    assert new_role["is_admin"] is False
    # And it genuinely has none of ADMIN's implicit access.
    u = ToolUser(username="fake_admin_user", email="fake_admin_user@example.com",
                role=ToolRole.VIEWER, role_id=new_role["id"], is_active=True)
    u.set_password("TestPass@1")
    db.session.add(u)
    db.session.commit()
    assert u.has_permission("rbac.manage") is False


def test_copy_permissions_from_existing_role(app, db):
    client = _login(app, db, "admin_copy_from", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    readonly_role = _role_by_key(roles, "readonly")
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Readonly Clone", "copy_from_role_id": readonly_role["id"]},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    assert set(resp.get_json()["role"]["granted"]) == set(readonly_role["granted"])


def test_copy_permissions_from_admin_is_rejected(app, db):
    client = _login(app, db, "admin_copy_from_admin", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    admin_role = _role_by_key(roles, "admin")
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Sneaky Admin Clone", "copy_from_role_id": admin_role["id"]},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False
    assert Role.query.filter_by(key="sneaky-admin-clone").first() is None  # nothing created


def test_copy_permissions_from_nonexistent_role_rejected(app, db):
    client = _login(app, db, "admin_copy_bad_source", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Orphan Copy", "copy_from_role_id": 999999},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 400


def test_client_supplied_key_field_is_ignored(app, db):
    """The role key is always server-derived — any 'key' field in the
    request body is simply not read."""
    client = _login(app, db, "admin_crafted_key", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles",
                       json={"display_name": "Totally Normal Role", "key": "admin"},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 201
    assert resp.get_json()["role"]["key"] == "totally-normal-role"


# ── Metadata edit / activate-deactivate ─────────────────────────────────

def test_edit_custom_role_metadata(app, db):
    role = _make_custom_role(db, "l2-dba", "L2 DBA", ["dashboard.view"])
    client = _login(app, db, "admin_edit_meta", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post(f"/admin/api/roles/{role.id}/metadata",
                       json={"display_name": "L2 DBA (Senior)", "description": "Updated", "is_active": True},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.get_json()["role"]["display_name"] == "L2 DBA (Senior)"
    assert Role.query.get(role.id).description == "Updated"


def test_toggle_custom_role_active(app, db):
    role = _make_custom_role(db, "ops-role", "Operations", ["dashboard.view"], is_active=True)
    client = _login(app, db, "admin_toggle", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post(f"/admin/api/roles/{role.id}/toggle", headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.get_json()["is_active"] is False
    assert Role.query.get(role.id).is_active is False

    resp2 = client.post(f"/admin/api/roles/{role.id}/toggle", headers={"X-CSRF-Token": token})
    assert resp2.get_json()["is_active"] is True


# ── Deletion ─────────────────────────────────────────────────────────────

def test_delete_unassigned_custom_role(app, db):
    role = _make_custom_role(db, "throwaway-role", "Throwaway", ["dashboard.view"])
    role_id = role.id
    client = _login(app, db, "admin_delete_unassigned", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post(f"/admin/api/roles/{role_id}/delete", headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert Role.query.get(role_id) is None
    assert RolePermission.query.filter_by(role_id=role_id).count() == 0


def test_delete_assigned_custom_role_is_blocked_with_clear_message(app, db):
    role = _make_custom_role(db, "assigned-role", "Assigned Role", ["dashboard.view"])
    u = ToolUser(username="assigned_user", email="assigned_user@example.com",
                role=ToolRole.VIEWER, role_id=role.id, is_active=True)
    u.set_password("TestPass@1")
    db.session.add(u)
    db.session.commit()

    client = _login(app, db, "admin_delete_blocked", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post(f"/admin/api/roles/{role.id}/delete", headers={"X-CSRF-Token": token})
    assert resp.status_code == 400
    message = resp.get_json()["message"]
    assert "1" in message and "user" in message.lower()
    assert Role.query.get(role.id) is not None  # still exists


# ── System-role protection (create/edit/toggle/delete all refuse) ──────

@pytest.mark.parametrize("role_key", ["admin", "dba", "readonly", "viewer"])
def test_system_roles_cannot_be_edited_toggled_or_deleted(app, db, role_key):
    client = _login(app, db, f"admin_sys_protect_{role_key}", ToolRole.ADMIN)
    roles, token, _ = _load_page_data(client)
    sys_role = _role_by_key(roles, role_key)

    r_meta = client.post(f"/admin/api/roles/{sys_role['id']}/metadata",
                         json={"display_name": "Hacked", "is_active": True},
                         headers={"X-CSRF-Token": token})
    assert r_meta.status_code == 400

    r_toggle = client.post(f"/admin/api/roles/{sys_role['id']}/toggle",
                           headers={"X-CSRF-Token": token})
    assert r_toggle.status_code == 400

    r_delete = client.post(f"/admin/api/roles/{sys_role['id']}/delete",
                           headers={"X-CSRF-Token": token})
    assert r_delete.status_code == 400

    fresh = Role.query.filter_by(key=role_key).first()
    assert fresh.display_name != "Hacked"
    assert fresh.is_active is True
    assert fresh is not None  # never deleted


# ── Custom-role user assignment (create/edit user) ──────────────────────

def test_create_user_with_custom_role_assignment(app, db):
    role = _make_custom_role(db, "intern-assign", "Intern", ["dashboard.view", "health.view"])
    client = _login(app, db, "admin_assign_new", ToolRole.ADMIN)
    resp = client.post("/admin/users/new", data={
        "username": "new_intern", "email": "new_intern@example.com",
        "password": "Sup3rSecure!2", "role_id": str(role.id), "is_active": "on",
    }, follow_redirects=False)
    assert resp.status_code == 302
    u = ToolUser.query.filter_by(username="new_intern").first()
    assert u is not None
    assert u.role_id == role.id


def test_new_user_gets_exactly_custom_roles_permissions_no_legacy_inheritance(app, db):
    """
    The custom role deliberately does NOT include slow_log.view (which
    the legacy VIEWER placeholder stored in ToolUser.role would never
    grant anyway) but ALSO deliberately excludes replication.view (which
    legacy VIEWER-equivalent base-view permissions WOULD include) — this
    proves the new user's permissions come exactly from the custom role,
    never topped up by anything the placeholder legacy enum implies.
    """
    role = _make_custom_role(db, "intern-no-inherit", "Intern No Inherit", ["dashboard.view"])
    client = _login(app, db, "admin_assign_no_inherit", ToolRole.ADMIN)
    client.post("/admin/users/new", data={
        "username": "intern_no_inherit", "email": "intern_no_inherit@example.com",
        "password": "Sup3rSecure!2", "role_id": str(role.id), "is_active": "on",
    })
    u = ToolUser.query.filter_by(username="intern_no_inherit").first()
    assert u.role == ToolRole.VIEWER  # the inert legacy placeholder
    assert u.has_permission("dashboard.view") is True       # from the custom role
    assert u.has_permission("replication.view") is False    # NOT inherited from legacy VIEWER
    assert u.has_permission("health.view") is False


def test_edit_user_reassign_to_custom_role(app, db):
    role = _make_custom_role(db, "l1-dba-assign", "L1 DBA", ["dashboard.view", "servers.view"])
    client = _login(app, db, "admin_reassign", ToolRole.ADMIN)
    target = ToolUser(username="reassign_target", email="reassign_target@example.com",
                      role=ToolRole.READONLY, is_active=True)
    target.set_password("TestPass@1")
    db.session.add(target)
    db.session.commit()

    resp = client.post(f"/admin/users/{target.id}/edit", data={
        "username": "reassign_target", "email": "reassign_target@example.com",
        "role_id": str(role.id), "is_active": "on",
    }, follow_redirects=False)
    assert resp.status_code == 302
    refreshed = ToolUser.query.filter_by(username="reassign_target").first()
    assert refreshed.role_id == role.id
    assert refreshed.has_permission("servers.view") is True
    assert refreshed.has_permission("slow_queries.view") is False  # readonly no longer applies


def test_invalid_role_id_rejected_on_create_user(app, db):
    client = _login(app, db, "admin_bad_role_create", ToolRole.ADMIN)
    resp = client.post("/admin/users/new", data={
        "username": "should_not_exist", "email": "should_not_exist@example.com",
        "password": "Sup3rSecure!2", "role_id": "999999", "is_active": "on",
    })
    assert resp.status_code == 200  # re-renders form with error, not a redirect
    assert ToolUser.query.filter_by(username="should_not_exist").first() is None


def test_inactive_role_id_rejected_on_create_user(app, db):
    role = _make_custom_role(db, "inactive-for-assign", "Inactive For Assign",
                             ["dashboard.view"], is_active=False)
    client = _login(app, db, "admin_inactive_role_create", ToolRole.ADMIN)
    resp = client.post("/admin/users/new", data={
        "username": "should_not_exist2", "email": "should_not_exist2@example.com",
        "password": "Sup3rSecure!2", "role_id": str(role.id), "is_active": "on",
    })
    assert resp.status_code == 200
    assert ToolUser.query.filter_by(username="should_not_exist2").first() is None


def test_invalid_role_id_rejected_on_edit_user(app, db):
    client = _login(app, db, "admin_bad_role_edit", ToolRole.ADMIN)
    target = ToolUser(username="edit_bad_role_target", email="edit_bad_role_target@example.com",
                      role=ToolRole.READONLY, is_active=True)
    target.set_password("TestPass@1")
    db.session.add(target)
    db.session.commit()
    original_role_id = target.role_id

    resp = client.post(f"/admin/users/{target.id}/edit", data={
        "username": "edit_bad_role_target", "email": "edit_bad_role_target@example.com",
        "role_id": "999999", "is_active": "on",
    })
    assert resp.status_code == 200
    refreshed = ToolUser.query.filter_by(username="edit_bad_role_target").first()
    assert refreshed.role_id == original_role_id  # unchanged


# ── Immediate effect without re-login (custom role) ─────────────────────

def test_custom_role_permission_grant_takes_effect_without_relogin(app, db):
    _clear_login_cache()
    role = _make_custom_role(db, "live-grant-role", "Live Grant Role", ["dashboard.view"])
    assigned_client = app.test_client()
    u = ToolUser(username="live_grant_user", email="live_grant_user@example.com",
                role=ToolRole.VIEWER, role_id=role.id, is_active=True)
    u.set_password("TestPass@1")
    db.session.add(u)
    db.session.commit()
    assigned_client.post("/login", data={"username": "live_grant_user", "password": "TestPass@1"})

    _clear_login_cache()
    assert assigned_client.get("/health/", follow_redirects=False).status_code == 302

    _clear_login_cache()
    admin_client = _login(app, db, "admin_live_grant", ToolRole.ADMIN)
    _, token, _ = _load_page_data(admin_client)
    _clear_login_cache()
    admin_client.post(f"/admin/api/roles/{role.id}/permissions",
                      json={"permission_keys": ["dashboard.view", "health.view"]},
                      headers={"X-CSRF-Token": token})

    _clear_login_cache()
    assert assigned_client.get("/health/").status_code == 200


def test_custom_role_deactivation_denies_all_permissions_without_relogin(app, db):
    _clear_login_cache()
    role = _make_custom_role(db, "live-deactivate-role", "Live Deactivate Role",
                             ["dashboard.view", "health.view"])
    assigned_client = app.test_client()
    u = ToolUser(username="live_deactivate_user", email="live_deactivate_user@example.com",
                role=ToolRole.VIEWER, role_id=role.id, is_active=True)
    u.set_password("TestPass@1")
    db.session.add(u)
    db.session.commit()
    assigned_client.post("/login", data={"username": "live_deactivate_user", "password": "TestPass@1"})

    _clear_login_cache()
    assert assigned_client.get("/").status_code == 200

    _clear_login_cache()
    admin_client = _login(app, db, "admin_live_deactivate", ToolRole.ADMIN)
    _, token, _ = _load_page_data(admin_client)
    _clear_login_cache()
    admin_client.post(f"/admin/api/roles/{role.id}/toggle", headers={"X-CSRF-Token": token})

    _clear_login_cache()
    resp = assigned_client.get("/", follow_redirects=False)
    assert resp.status_code == 302


def test_deactivated_custom_role_grants_zero_permissions_directly(app, db):
    """Model-level proof, independent of HTTP/test-client quirks: a
    deactivated custom role denies every permission, with no fallback to
    the legacy enum (role_id stays set throughout)."""
    role = _make_custom_role(db, "direct-deactivate-check", "Direct Deactivate Check",
                             ["dashboard.view", "health.view", "replication.view"],
                             is_active=True)
    u = ToolUser(username="direct_deactivate_user", email="direct_deactivate_user@example.com",
                role=ToolRole.VIEWER, role_id=role.id, is_active=True)
    u.set_password("TestPass@1")
    db.session.add(u)
    db.session.commit()

    assert u.has_permission("dashboard.view") is True
    role.is_active = False
    db.session.commit()
    assert u.role_id == role.id  # role_id unchanged — not cleared, not reassigned
    assert u.has_permission("dashboard.view") is False
    assert u.has_permission("health.view") is False
    assert u.has_permission("replication.view") is False


# ── Direct URL/API protection on the 4 new endpoints ────────────────────

@pytest.mark.parametrize("make_request", [
    lambda c, rid, tok: c.post("/admin/api/roles", json={"display_name": "x"},
                               headers={"X-CSRF-Token": tok}),
    lambda c, rid, tok: c.post(f"/admin/api/roles/{rid}/metadata",
                               json={"display_name": "x", "is_active": True},
                               headers={"X-CSRF-Token": tok}),
    lambda c, rid, tok: c.post(f"/admin/api/roles/{rid}/toggle", headers={"X-CSRF-Token": tok}),
    lambda c, rid, tok: c.post(f"/admin/api/roles/{rid}/delete", headers={"X-CSRF-Token": tok}),
])
def test_non_rbac_manage_user_denied_on_every_new_endpoint(app, db, make_request):
    role = _make_custom_role(db, "probe-target-role", "Probe Target", ["dashboard.view"])
    client = _login(app, db, f"viewer_probe_{id(make_request)}", ToolRole.VIEWER)
    resp = make_request(client, role.id, "irrelevant-without-permission")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── CSRF rejection on every new mutation endpoint ───────────────────────

@pytest.mark.parametrize("make_request", [
    lambda c, rid: c.post("/admin/api/roles", json={"display_name": "csrf-probe"}, _omit_csrf=True),
    lambda c, rid: c.post(f"/admin/api/roles/{rid}/metadata",
                          json={"display_name": "x", "is_active": True}, _omit_csrf=True),
    lambda c, rid: c.post(f"/admin/api/roles/{rid}/toggle", _omit_csrf=True),
    lambda c, rid: c.post(f"/admin/api/roles/{rid}/delete", _omit_csrf=True),
])
def test_missing_csrf_token_rejected_on_every_new_endpoint(app, db, make_request):
    role = _make_custom_role(db, "csrf-target-role", "CSRF Target", ["dashboard.view"])
    client = _login(app, db, f"admin_csrf_probe_{id(make_request)}", ToolRole.ADMIN)
    resp = make_request(client, role.id)
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    assert Role.query.filter_by(key="csrf-probe").first() is None


# ── IDOR / mass assignment ──────────────────────────────────────────────

def test_metadata_endpoint_rejects_nonexistent_role_id(app, db):
    client = _login(app, db, "admin_idor_meta", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles/999999/metadata",
                       json={"display_name": "x", "is_active": True},
                       headers={"X-CSRF-Token": token})
    assert resp.status_code == 404


def test_toggle_endpoint_rejects_nonexistent_role_id(app, db):
    client = _login(app, db, "admin_idor_toggle", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles/999999/toggle", headers={"X-CSRF-Token": token})
    assert resp.status_code == 404


def test_delete_endpoint_rejects_nonexistent_role_id(app, db):
    client = _login(app, db, "admin_idor_delete", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    resp = client.post("/admin/api/roles/999999/delete", headers={"X-CSRF-Token": token})
    assert resp.status_code == 404


# ── Audit logging ────────────────────────────────────────────────────────

def test_role_creation_and_deletion_are_logged_with_actor_and_role(app, db, caplog):
    import logging
    client = _login(app, db, "admin_audit_log", ToolRole.ADMIN)
    _, token, _ = _load_page_data(client)
    with caplog.at_level(logging.WARNING, logger="app.modules.admin.routes"):
        resp = client.post("/admin/api/roles", json={"display_name": "Audit Probe Role"},
                           headers={"X-CSRF-Token": token})
        role_id = resp.get_json()["role"]["id"]
        client.post(f"/admin/api/roles/{role_id}/delete", headers={"X-CSRF-Token": token})

    messages = " ".join(r.message for r in caplog.records)
    assert "admin_audit_log" in messages
    assert "audit-probe-role" in messages
    assert "RBAC role created" in messages
    assert "RBAC role deleted" in messages
    # Never a password/secret in these log lines.
    assert "TestPass" not in messages


# ── Last-active-ADMIN protection extended to custom-role reassignment ──

def test_cannot_reassign_sole_admin_to_a_custom_role(app, db):
    role = _make_custom_role(db, "demotion-target-role", "Demotion Target", ["dashboard.view"])
    client = _login(app, db, "sole_admin", ToolRole.ADMIN)
    sole_admin = ToolUser.query.filter_by(username="sole_admin").first()

    resp = client.post(f"/admin/users/{sole_admin.id}/edit", data={
        "username": "sole_admin", "email": "sole_admin@example.com",
        "role_id": str(role.id), "is_active": "on",
    })
    assert resp.status_code == 200  # re-renders with error, not a redirect
    refreshed = ToolUser.query.filter_by(username="sole_admin").first()
    assert refreshed.role == ToolRole.ADMIN  # unchanged


def test_can_reassign_admin_to_custom_role_when_another_admin_remains(app, db):
    role = _make_custom_role(db, "demotion-ok-role", "Demotion OK", ["dashboard.view"])
    client = _login(app, db, "admin_one", ToolRole.ADMIN)
    admin_two = ToolUser(username="admin_two", email="admin_two@example.com",
                        role=ToolRole.ADMIN, is_active=True)
    admin_two.set_password("TestPass@1")
    db.session.add(admin_two)
    db.session.commit()

    resp = client.post(f"/admin/users/{admin_two.id}/edit", data={
        "username": "admin_two", "email": "admin_two@example.com",
        "role_id": str(role.id), "is_active": "on",
    }, follow_redirects=False)
    assert resp.status_code == 302
    refreshed = ToolUser.query.filter_by(username="admin_two").first()
    assert refreshed.role_id == role.id
    assert refreshed.role == ToolRole.VIEWER  # inert legacy placeholder for a custom role
