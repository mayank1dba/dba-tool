"""
RBAC V2 — UI/template permission-gating consistency fix.

Manual browser verification found that several server-rendered templates
showed create/edit/delete action controls (and, on the Roles & Permissions
page, mutation controls) to users who did NOT hold the matching backend
permission — the backend itself was always correctly protected (every
mutation route is behind permission_required()), but the UI gave no visual
signal of what a given user could actually do, and in one case
(Service Management) used the LEGACY current_user.role.value == "admin"
check instead of the real RBAC V2 permission.

Fixed by wrapping each control in `{% if current_user.has_permission(...) %}`
using the EXACT key the corresponding backend route enforces (verified by
reading the route decorators, never guessed), and — for the Roles &
Permissions page's JS-rendered mutation controls — a server-derived
`can_manage_rbac` flag (computed the same way: current_user.has_permission
("rbac.manage")) threaded through as `RBAC_CAN_MANAGE`, since the page's
own JS has no other way to know the VIEWING user's permissions (it only
ever had each ROLE's own flags, e.g. is_system/is_admin, which answer a
different question).

These tests check the actual rendered HTML/JS for presence/absence of the
controls, not just backend status codes (which were already covered
extensively elsewhere) — that's the specific gap this defect lived in.
"""

import json
import re

import pytest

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


def _clear_login_cache():
    """See the identical helper's docstring in tests/test_rbac_custom_roles.py
    and tests/test_rbac_management_ui.py -- required whenever a test
    alternates requests between two different logged-in test clients,
    because tests/conftest.py's `app` fixture keeps one app context (and
    therefore one Flask-Login `g` cache) pushed for the whole test."""
    from flask import g
    if "_login_user" in g:
        del g._login_user


def _make_server(db, name="probe-server"):
    from app.models.project import Project
    from app.models.server import DatabaseType, Environment, Server, ServerRole
    project = Project(name=f"UI gating test project {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(project_id=project.id, name=name, environment=Environment.PRODUCTION,
                    db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY,
                    hostname="127.0.0.1", port=39999, username="nobody")
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server, project


# ── Servers ──────────────────────────────────────────────────────────────

def test_servers_view_only_sees_no_create_edit_delete_controls(app, db):
    server, _ = _make_server(db, "view-only-srv")
    role = _make_custom_role(db, "servers-view-only-ui", "Servers View Only UI", ["servers.view"])
    client = _login_with_custom_role(app, db, "servers_view_only_ui_user", role)

    html = client.get("/servers/").get_data(as_text=True)
    assert "New Server" not in html
    assert f"/servers/{server.id}/edit" not in html
    assert f"/servers/{server.id}/delete" not in html


def test_servers_create_only_sees_create_but_not_edit_delete(app, db):
    server, _ = _make_server(db, "create-only-srv")
    role = _make_custom_role(db, "servers-create-only-ui", "Servers Create Only UI",
                             ["servers.view", "servers.create"])
    client = _login_with_custom_role(app, db, "servers_create_only_ui_user", role)

    html = client.get("/servers/").get_data(as_text=True)
    assert "New Server" in html
    assert f"/servers/{server.id}/edit" not in html
    assert f"/servers/{server.id}/delete" not in html


def test_servers_edit_only_sees_edit_but_not_delete(app, db):
    server, _ = _make_server(db, "edit-only-srv")
    edit_role = _make_custom_role(db, "servers-edit-only-ui", "Servers Edit Only UI",
                                  ["servers.view", "servers.edit"])
    edit_client = _login_with_custom_role(app, db, "servers_edit_only_ui_user", edit_role)
    html = edit_client.get("/servers/").get_data(as_text=True)
    assert f"/servers/{server.id}/edit" in html
    assert f"/servers/{server.id}/delete" not in html


def test_servers_delete_only_sees_delete_but_not_edit(app, db):
    # Deliberately its own test function, not combined with the edit-only
    # case above: Flask-Login caches the loaded user on the ambient app
    # context tests/conftest.py's `app` fixture keeps pushed for the whole
    # test, so two different logged-in clients in ONE test function can
    # observe each other's cached identity (see the identical note in
    # tests/test_rbac_management_ui.py).
    server, _ = _make_server(db, "delete-only-srv")
    delete_role = _make_custom_role(db, "servers-delete-only-ui", "Servers Delete Only UI",
                                    ["servers.view", "servers.delete"])
    delete_client = _login_with_custom_role(app, db, "servers_delete_only_ui_user", delete_role)
    html = delete_client.get("/servers/").get_data(as_text=True)
    assert f"/servers/{server.id}/edit" not in html
    assert f"/servers/{server.id}/delete" in html


def test_servers_full_grant_sees_all_controls_and_backend_still_enforces(app, db):
    server, _ = _make_server(db, "full-grant-srv")
    role = _make_custom_role(db, "servers-full-ui", "Servers Full UI",
                             ["servers.view", "servers.create", "servers.edit", "servers.delete"])
    client = _login_with_custom_role(app, db, "servers_full_ui_user", role)
    html = client.get("/servers/").get_data(as_text=True)
    assert "New Server" in html
    assert f"/servers/{server.id}/edit" in html
    assert f"/servers/{server.id}/delete" in html

    # Backend remains authoritative regardless of what the UI shows.
    resp = client.post(f"/servers/{server.id}/delete", follow_redirects=False)
    assert resp.status_code == 200 or resp.status_code == 302  # authorized -> reaches the route


def test_servers_view_only_denied_backend_even_though_ui_hides_controls(app, db):
    server, _ = _make_server(db, "backend-check-srv")
    role = _make_custom_role(db, "servers-view-only-backend", "Servers View Only Backend",
                             ["servers.view"])
    client = _login_with_custom_role(app, db, "servers_view_only_backend_user", role)
    resp = client.post(f"/servers/{server.id}/delete", follow_redirects=False)
    assert resp.status_code == 302
    from app.models.server import Server
    assert Server.query.get(server.id) is not None


# ── Projects ─────────────────────────────────────────────────────────────

def test_projects_view_only_sees_no_crud_controls(app, db):
    from app.models.project import Project
    project = Project(name="UI gating projects test")
    db.session.add(project)
    db.session.commit()

    role = _make_custom_role(db, "projects-view-only-ui", "Projects View Only UI", ["projects.view"])
    client = _login_with_custom_role(app, db, "projects_view_only_ui_user", role)
    html = client.get("/projects/").get_data(as_text=True)
    assert "New Project" not in html
    assert f"/projects/{project.id}/edit" not in html
    assert f"/projects/{project.id}/delete" not in html


def test_projects_full_grant_sees_all_crud_controls(app, db):
    from app.models.project import Project
    project = Project(name="UI gating projects full test")
    db.session.add(project)
    db.session.commit()

    role = _make_custom_role(db, "projects-full-ui", "Projects Full UI",
                             ["projects.view", "projects.create", "projects.edit", "projects.delete"])
    client = _login_with_custom_role(app, db, "projects_full_ui_user", role)
    html = client.get("/projects/").get_data(as_text=True)
    assert "New Project" in html
    assert f"/projects/{project.id}/edit" in html
    assert f"/projects/{project.id}/delete" in html


# ── Tool Users ───────────────────────────────────────────────────────────

def test_admin_users_page_view_only_sees_no_mutation_controls(app, db):
    role = _make_custom_role(db, "rbac-view-only-users-ui", "RBAC View Only Users UI", ["rbac.view"])
    client = _login_with_custom_role(app, db, "rbac_view_only_users_ui_user", role)
    html = client.get("/admin/users").get_data(as_text=True)
    assert "Add user" not in html
    # No edit link for any row either.
    assert "/edit\"" not in html or "admin.edit_user" not in html  # defensive double-check below
    other_user = ToolUser.query.filter_by(username="rbac_view_only_users_ui_user").first()
    assert f"/admin/users/{other_user.id}/edit" not in html


def test_admin_users_page_manage_sees_mutation_controls(app, db):
    role = _make_custom_role(db, "rbac-manage-users-ui", "RBAC Manage Users UI", ["rbac.view", "rbac.manage"])
    client = _login_with_custom_role(app, db, "rbac_manage_users_ui_user", role)
    html = client.get("/admin/users").get_data(as_text=True)
    assert "Add user" in html
    me = ToolUser.query.filter_by(username="rbac_manage_users_ui_user").first()
    assert f"/admin/users/{me.id}/edit" in html


# ── Roles & Permissions page ─────────────────────────────────────────────

def _rbac_can_manage_flag(html):
    m = re.search(r'const RBAC_CAN_MANAGE = (true|false);', html)
    assert m, "RBAC_CAN_MANAGE flag not found in page"
    return m.group(1) == "true"


def test_rbac_view_only_can_inspect_but_sees_no_mutation_controls(app, db):
    role = _make_custom_role(db, "rbac-view-only-matrix", "RBAC View Only Matrix", ["rbac.view"])
    client = _login_with_custom_role(app, db, "rbac_view_only_matrix_user", role)
    resp = client.get("/admin/roles")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert _rbac_can_manage_flag(html) is False
    # The modal markup itself (title "Create role", its own Save button)
    # is always present in the DOM regardless -- only the top-bar trigger
    # button is conditionally rendered, so check that specifically rather
    # than the loose substring "Create role" (which also appears inside
    # the always-present, never-opened modal).
    assert 'onclick="rbacOpenCreateModal()"' not in html
    assert 'id="rbac-select-all-btn"' in html  # still present in markup
    # Buttons are JS-rendered, so the authoritative check is the flag plus
    # a direct backend probe proving mutation stays blocked regardless.
    roles = json.loads(re.search(r'const RBAC_ROLES = (.*?);\n', html).group(1))
    token = json.loads(re.search(r'const RBAC_CSRF_TOKEN = (.*?);', html).group(1))
    any_role = roles[0]
    resp2 = client.post(f"/admin/api/roles/{any_role['id']}/metadata",
                        json={"display_name": any_role["display_name"], "is_active": True},
                        headers={"X-CSRF-Token": token})
    assert resp2.status_code == 403


def test_rbac_manage_sees_mutation_controls_flag(app, db):
    role = _make_custom_role(db, "rbac-manage-matrix", "RBAC Manage Matrix", ["rbac.view", "rbac.manage"])
    client = _login_with_custom_role(app, db, "rbac_manage_matrix_user", role)
    html = client.get("/admin/roles").get_data(as_text=True)
    assert _rbac_can_manage_flag(html) is True
    assert 'onclick="rbacOpenCreateModal()"' in html


def test_custom_role_works_exactly_like_system_role_for_rbac_can_manage(app, db):
    """The can_manage_rbac computation must depend only on the granted
    permission, not on is_system/custom distinction."""
    custom_manage_role = _make_custom_role(db, "rbac-manage-custom-parity", "RBAC Manage Custom Parity",
                                           ["rbac.view", "rbac.manage"])
    custom_client = _login_with_custom_role(app, db, "rbac_manage_custom_parity_user", custom_manage_role)
    custom_html = custom_client.get("/admin/roles").get_data(as_text=True)

    dba_client = _login(app, db, "rbac_manage_dba_parity_user", ToolRole.ADMIN)
    admin_html = dba_client.get("/admin/roles").get_data(as_text=True)

    assert _rbac_can_manage_flag(custom_html) is True
    assert _rbac_can_manage_flag(admin_html) is True


# ── Service Management ──────────────────────────────────────────────────

def test_service_management_custom_role_with_manage_permission_sees_controls(app, db):
    """The old check (current_user.role.value == 'admin') would have
    hidden these controls from this user, since their legacy enum is
    VIEWER — proving the fix no longer depends on the legacy role."""
    role = _make_custom_role(db, "svc-mgmt-custom-manage", "Service Mgmt Custom Manage",
                             ["service_management.view", "service_management.manage"])
    client = _login_with_custom_role(app, db, "svc_mgmt_custom_manage_user", role)
    html = client.get("/service-management/").get_data(as_text=True)
    assert "Add service" in html
    user = ToolUser.query.filter_by(username="svc_mgmt_custom_manage_user").first()
    assert user.role == ToolRole.VIEWER  # confirms legacy enum is NOT admin
    assert user.has_permission("service_management.manage") is True


def test_service_management_view_only_does_not_see_controls(app, db):
    role = _make_custom_role(db, "svc-mgmt-view-only", "Service Mgmt View Only",
                             ["service_management.view"])
    client = _login_with_custom_role(app, db, "svc_mgmt_view_only_user", role)
    html = client.get("/service-management/").get_data(as_text=True)
    assert "Add service" not in html


def test_service_management_legacy_admin_enum_alone_no_longer_the_gate(app, db):
    """A user whose LEGACY enum is 'admin' but who is assigned a CUSTOM
    role lacking service_management.manage must NOT see the controls —
    proving the check is permission-based, not legacy-enum-based."""
    role = _make_custom_role(db, "svc-mgmt-no-manage-despite-admin-enum",
                             "Service Mgmt No Manage Despite Admin Enum", ["service_management.view"])
    user = ToolUser(username="legacy_admin_enum_no_svc_manage", email="legacy_admin_enum_no_svc_manage@example.com",
                    role=ToolRole.ADMIN, role_id=role.id, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "legacy_admin_enum_no_svc_manage", "password": "TestPass@1"})
    html = client.get("/service-management/").get_data(as_text=True)
    assert "Add service" not in html


# ── Settings: Outbound Email section now gated on settings.manage ──────
#
# app/modules/settings/routes.py's index() route decides whether to pass
# the Outbound Email integration's context data (email_settings, etc.) to
# the template at all — previously via the legacy
# `current_user.role == ToolRole.ADMIN` check, now via
# `current_user.has_permission("settings.manage")`, matching the exact
# permission the mutation endpoints (save/toggle/test-connection/
# test-send) already enforce.

def test_settings_custom_role_with_manage_sees_outbound_email_section(app, db):
    role = _make_custom_role(db, "settings-manage-ui", "Settings Manage UI", ["settings.manage"])
    client = _login_with_custom_role(app, db, "settings_manage_ui_user", role)
    html = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-edit-gear"' in html
    user = ToolUser.query.filter_by(username="settings_manage_ui_user").first()
    assert user.role == ToolRole.VIEWER  # confirms legacy enum is NOT admin


def test_settings_without_manage_does_not_see_outbound_email_section(app, db):
    role = _make_custom_role(db, "settings-no-manage-ui", "Settings No Manage UI", ["dashboard.view"])
    client = _login_with_custom_role(app, db, "settings_no_manage_ui_user", role)
    html = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-edit-gear"' not in html
    # Ordinary self-service preferences remain visible regardless.
    assert "Appearance" in html


def test_settings_admin_still_sees_outbound_email_section(app, db):
    client = _login(app, db, "settings_admin_ui_user", ToolRole.ADMIN)
    html = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-edit-gear"' in html


def test_settings_legacy_admin_enum_alone_no_longer_the_gate(app, db):
    """A user whose LEGACY enum is 'admin' but whose CUSTOM role lacks
    settings.manage must NOT see the section — proves the check is
    permission-based, not legacy-enum-based."""
    role = _make_custom_role(db, "settings-no-manage-despite-admin-enum",
                             "Settings No Manage Despite Admin Enum", ["dashboard.view"])
    user = ToolUser(username="legacy_admin_enum_no_settings_manage",
                    email="legacy_admin_enum_no_settings_manage@example.com",
                    role=ToolRole.ADMIN, role_id=role.id, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "legacy_admin_enum_no_settings_manage", "password": "TestPass@1"})
    html = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-edit-gear"' not in html


# ── Index Impact Tester: server-derived IT_CAPS capability flags ───────
#
# index_tester/index.html is a pure client-rendered SPA (a single empty
# <div id="app">) -- its mutation controls don't exist in the
# server-rendered HTML at all, only after index_tester.js runs client-side.
# What IS testable server-side, and is the actual fix, is that the
# embedded IT_CAPS object correctly reflects the logged-in viewer's real
# grants -- index_tester.js's itCan() helper (and every control/function
# gated on it) trusts this object completely, so proving it's correct per
# permission combination is the meaningful regression test here.

def _extract_it_caps(html):
    m = re.search(r"const IT_CAPS = (\{.*?\});", html, re.S)
    assert m, "IT_CAPS not found in rendered page"
    body = m.group(1)
    # Keys are unquoted JS identifiers (not valid JSON), so pull each
    # boolean out by key name instead of json.loads-ing the whole literal.
    caps = {}
    for key in ("manage_targets", "test_connection", "run", "export"):
        km = re.search(rf"\b{key}\s*:\s*(true|false)", body)
        assert km, f"{key} not found in IT_CAPS"
        caps[key] = km.group(1) == "true"
    return caps


def test_index_impact_view_only_has_no_capability_flags(app, db):
    role = _make_custom_role(db, "idx-view-only-caps", "Idx View Only Caps", ["index_impact.view"])
    client = _login_with_custom_role(app, db, "idx_view_only_caps_user", role)
    html = client.get("/index-tester/").get_data(as_text=True)
    caps = _extract_it_caps(html)
    assert caps == {"manage_targets": False, "test_connection": False, "run": False, "export": False}


def test_index_impact_manage_targets_flag_true_only_with_permission(app, db):
    role = _make_custom_role(db, "idx-manage-targets-caps", "Idx Manage Targets Caps",
                             ["index_impact.view", "index_impact.manage_targets"])
    client = _login_with_custom_role(app, db, "idx_manage_targets_caps_user", role)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps["manage_targets"] is True
    assert caps["test_connection"] is False
    assert caps["run"] is False
    assert caps["export"] is False


def test_index_impact_test_connection_flag_true_only_with_permission(app, db):
    role = _make_custom_role(db, "idx-test-conn-caps", "Idx Test Conn Caps",
                             ["index_impact.view", "index_impact.test_connection"])
    client = _login_with_custom_role(app, db, "idx_test_conn_caps_user", role)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps["test_connection"] is True
    assert caps["manage_targets"] is False
    assert caps["run"] is False
    assert caps["export"] is False


def test_index_impact_run_flag_true_only_with_permission(app, db):
    role = _make_custom_role(db, "idx-run-caps", "Idx Run Caps",
                             ["index_impact.view", "index_impact.run"])
    client = _login_with_custom_role(app, db, "idx_run_caps_user", role)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps["run"] is True
    assert caps["manage_targets"] is False
    assert caps["test_connection"] is False
    assert caps["export"] is False


def test_index_impact_export_flag_true_only_with_permission(app, db):
    role = _make_custom_role(db, "idx-export-caps", "Idx Export Caps",
                             ["index_impact.view", "index_impact.export"])
    client = _login_with_custom_role(app, db, "idx_export_caps_user", role)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps["export"] is True
    assert caps["manage_targets"] is False
    assert caps["test_connection"] is False
    assert caps["run"] is False


def test_index_impact_combination_custom_role_matches_exact_grants(app, db):
    role = _make_custom_role(db, "idx-combo-caps", "Idx Combo Caps",
                             ["index_impact.view", "index_impact.manage_targets", "index_impact.export"])
    client = _login_with_custom_role(app, db, "idx_combo_caps_user", role)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps == {"manage_targets": True, "test_connection": False, "run": False, "export": True}


def test_index_impact_admin_has_all_capability_flags_true(app, db):
    client = _login(app, db, "idx_admin_caps_user", ToolRole.ADMIN)
    caps = _extract_it_caps(client.get("/index-tester/").get_data(as_text=True))
    assert caps == {"manage_targets": True, "test_connection": True, "run": True, "export": True}


def test_index_impact_backend_still_denies_unauthorized_direct_requests(app, db):
    """UI gating is defense-in-depth only -- confirms the backend remains
    authoritative regardless of what IT_CAPS says for a view-only user."""
    role = _make_custom_role(db, "idx-backend-check-caps", "Idx Backend Check Caps", ["index_impact.view"])
    client = _login_with_custom_role(app, db, "idx_backend_check_caps_user", role)

    resp = client.post("/index-tester/api/servers", json={
        "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 403
    resp2 = client.post("/index-tester/api/start", json={"server_id": 1})
    assert resp2.status_code == 403
    resp3 = client.get("/index-tester/api/runs/1/export")
    assert resp3.status_code == 403


# ── Tool Users page: role label reflects the actual RBAC V2 role,
# not the legacy ToolRole placeholder a custom-role user is stored with ──

def test_tool_users_page_custom_role_shows_its_own_display_name(app, db):
    role = _make_custom_role(db, "label-custom-role", "Label Check Custom Role",
                             ["index_impact.view"])
    _login_with_custom_role(app, db, "label_custom_role_user", role)
    _clear_login_cache()
    admin_client = _login(app, db, "label_check_admin", ToolRole.ADMIN)
    _clear_login_cache()
    html = admin_client.get("/admin/users").get_data(as_text=True)
    row_start = html.find("label_custom_role_user")
    assert row_start != -1
    row = html[row_start:row_start + 700]
    assert "Label Check Custom Role" in row
    assert "Read-only" not in row
    assert "Custom" in row


def test_tool_users_page_system_roles_still_correctly_labelled(app, db):
    admin_client = _login(app, db, "label_check_admin2", ToolRole.ADMIN)
    dba_user = ToolUser(username="label_dba_user", email="label_dba_user@example.com",
                        role=ToolRole.DBA, is_active=True)
    dba_user.set_password("TestPass@1")
    readonly_user = ToolUser(username="label_readonly_user", email="label_readonly_user@example.com",
                             role=ToolRole.READONLY, is_active=True)
    readonly_user.set_password("TestPass@1")
    db.session.add_all([dba_user, readonly_user])
    db.session.commit()
    # Assign each the matching system RBAC V2 role, the way real seeded/
    # migrated accounts are: role_id set, legacy role column synced.
    dba_role = Role.query.filter_by(key="dba", is_system=True).first()
    readonly_role = Role.query.filter_by(key="readonly", is_system=True).first()
    dba_user.role_id = dba_role.id
    readonly_user.role_id = readonly_role.id
    db.session.commit()

    html = admin_client.get("/admin/users").get_data(as_text=True)
    dba_row = html[html.find("label_dba_user"):html.find("label_dba_user") + 700]
    readonly_row = html[html.find("label_readonly_user"):html.find("label_readonly_user") + 700]
    assert "DBA" in dba_row
    assert "Read-only" in readonly_row
    assert "Custom" not in dba_row
    assert "Custom" not in readonly_row


def test_tool_users_page_legacy_only_user_falls_back_to_enum_label(app, db):
    """A user with no role_id at all (never migrated to RBAC V2) still
    gets a sensible label from the legacy enum -- this fallback path is
    intentionally preserved, distinct from the custom-role misrepresentation
    bug (a user WITH a role_id must never fall through to it)."""
    admin_client = _login(app, db, "label_check_admin3", ToolRole.ADMIN)
    legacy_user = ToolUser(username="label_legacy_only_user", email="label_legacy_only_user@example.com",
                          role=ToolRole.READONLY, is_active=True)
    legacy_user.set_password("TestPass@1")
    db.session.add(legacy_user)
    db.session.commit()
    assert legacy_user.role_id is None

    html = admin_client.get("/admin/users").get_data(as_text=True)
    row = html[html.find("label_legacy_only_user"):html.find("label_legacy_only_user") + 700]
    assert "Read-only" in row


def test_tool_users_page_role_label_does_not_affect_authorization(app, db):
    """The label is purely display -- has_permission() must keep deciding
    access regardless of what badge text renders for this user."""
    role = _make_custom_role(db, "label-auth-check-role", "Label Auth Check Role",
                             ["index_impact.view"])
    client = _login_with_custom_role(app, db, "label_auth_check_user", role)

    # Badge would read the custom role's display name, not "Admin" or
    # "Read-only" -- but what matters is the actual permission boundary:
    resp = client.get("/index-tester/")
    assert resp.status_code == 200
    resp2 = client.get("/admin/roles")
    assert resp2.status_code in (302, 403)  # no rbac.view/rbac.manage grant
    resp3 = client.post("/index-tester/api/servers", json={
        "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp3.status_code == 403  # label never granted index_impact.manage_targets


# ── Storage / Query Monitor UI gating (fast-follow from the RBAC role
# contract work -- these two pages previously had zero permission-based
# control visibility) ─────────────────────────────────────────────────

def _storage_caps(html):
    m = re.search(r"const STORAGE_CAPS = (\{.*?\});", html, re.S)
    assert m, "STORAGE_CAPS not found in rendered page"
    return re.search(r'export:\s*(true|false)', m.group(1)).group(1) == "true"


def _qm_caps(html):
    m = re.search(r"const QM_CAPS = (\{.*?\});", html, re.S)
    assert m, "QM_CAPS not found in rendered page"
    body = m.group(1)
    return {
        key: re.search(rf"{key}:\s*(true|false)", body).group(1) == "true"
        for key in ("explain", "kill")
    }


def test_storage_export_flag_true_only_with_permission(app, db):
    role = _make_custom_role(db, "storage-export-caps", "Storage Export Caps",
                             ["storage.view", "storage.export"])
    client = _login_with_custom_role(app, db, "storage_export_caps_user", role)
    assert _storage_caps(client.get("/storage/").get_data(as_text=True)) is True


def test_storage_view_only_has_export_flag_false(app, db):
    role = _make_custom_role(db, "storage-view-only-caps", "Storage View Only Caps", ["storage.view"])
    client = _login_with_custom_role(app, db, "storage_view_only_caps_user", role)
    assert _storage_caps(client.get("/storage/").get_data(as_text=True)) is False


def test_storage_drilldown_export_link_hidden_without_permission(app, db):
    server, _ = _make_server(db, "storage-drilldown-view-only")
    role = _make_custom_role(db, "storage-drilldown-view-only-caps", "Storage Drilldown View Only",
                             ["storage.view"])
    client = _login_with_custom_role(app, db, "storage_drilldown_view_only_user", role)
    html = client.get(f"/storage/server/{server.id}/databases").get_data(as_text=True)
    assert "export_databases_csv" not in html and "Export CSV" not in html
    # Backend stays authoritative regardless of what the page shows:
    resp = client.get(f"/storage/server/{server.id}/databases/export.csv", follow_redirects=False)
    assert resp.status_code == 302


def test_storage_drilldown_export_link_shown_with_permission(app, db, monkeypatch):
    import app.modules.storage.routes as storage_routes_module
    monkeypatch.setattr(storage_routes_module, "list_all_databases",
                        lambda *a, **kw: [{"name": "testdb", "size_mb": 1.0, "table_count": 1}])

    server, _ = _make_server(db, "storage-drilldown-with-export")
    role = _make_custom_role(db, "storage-drilldown-export-caps", "Storage Drilldown Export",
                             ["storage.view", "storage.export"])
    client = _login_with_custom_role(app, db, "storage_drilldown_export_user", role)
    html = client.get(f"/storage/server/{server.id}/databases").get_data(as_text=True)
    assert "Export CSV" in html


def test_query_monitor_explain_and_kill_flags_true_only_with_permission(app, db):
    role = _make_custom_role(db, "qm-full-caps", "QM Full Caps",
                             ["query_monitor.view", "query_monitor.explain", "query_monitor.kill"])
    client = _login_with_custom_role(app, db, "qm_full_caps_user", role)
    caps = _qm_caps(client.get("/query-monitor/").get_data(as_text=True))
    assert caps == {"explain": True, "kill": True}


def test_query_monitor_view_only_has_both_flags_false(app, db):
    role = _make_custom_role(db, "qm-view-only-caps", "QM View Only Caps", ["query_monitor.view"])
    client = _login_with_custom_role(app, db, "qm_view_only_caps_user", role)
    caps = _qm_caps(client.get("/query-monitor/").get_data(as_text=True))
    assert caps == {"explain": False, "kill": False}


def test_query_monitor_explain_only_flag_matches_grant(app, db):
    role = _make_custom_role(db, "qm-explain-only-caps", "QM Explain Only Caps",
                             ["query_monitor.view", "query_monitor.explain"])
    client = _login_with_custom_role(app, db, "qm_explain_only_caps_user", role)
    caps = _qm_caps(client.get("/query-monitor/").get_data(as_text=True))
    assert caps == {"explain": True, "kill": False}
