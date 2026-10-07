"""
RBAC V2 Phase 3B — permission-boundary tests for every module migrated
from login_required/role_required/min_role_required to permission_required()
in this phase: Dashboard, Health, Replication, Storage, Slow Queries,
Schema Diff, Service Management, Index Impact Tester, Projects, Servers,
Slow Log, Slow Log Insights, Log Insight Manually, Users & Privileges, and
the RBAC/admin user-management routes.

These are permission-BOUNDARY tests, not business-logic tests (those
already exist per-module elsewhere) — each checks only "does the right
permission let this request through, and does its absence deny it,"
exercised via direct HTTP requests through a real test client (never by
calling a view function directly), so a route's own internal logic is
irrelevant here; unreachable/mocked backends are expected and fine, same
convention used throughout this suite since Security Change Set 01.

Also includes the Phase 3B-required composition proof: a custom "Intern"
role built from individual permission grants (not a seeded system role),
proving its exact granted/denied set end-to-end — this is a TEST ROLE
only, no UI is implied or built for it.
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


# ── Per-module view/denial boundary checks ──────────────────────────────
# (method, path, permission module) — a custom role granted exactly
# "<module>.view" proves the presence case for each; a bare-bones custom
# role with zero grants proves the absence case. Deliberately NOT using
# the system VIEWER/READONLY roles here: this file tests the
# PERMISSION boundary itself (does holding this exact key let the
# request through), which is independent of which system role happens
# to carry that key under the current role contract (see
# app/rbac_v2_seed.py's ROLE_PERMISSIONS — VIEWER's own grant set is
# deliberately much narrower than "every view permission" today).

MODULE_VIEW_ROUTES = [
    ("GET", "/", "dashboard"),
    ("GET", "/health/", "health"),
    ("GET", "/replication/", "replication"),
    ("GET", "/storage/", "storage"),
    ("GET", "/slow-queries/", "slow_queries"),
    ("GET", "/schema-diff/", "schema_diff"),
    ("GET", "/service-management/", "service_management"),
    ("GET", "/index-tester/", "index_impact"),
    ("GET", "/projects/", "projects"),
    ("GET", "/servers/", "servers"),
    ("GET", "/slow-log-insights/", "slow_log_insights"),
    ("GET", "/log-manual/", "log_manual"),
    ("GET", "/users/", "users_privileges"),
]


@pytest.fixture()
def no_permissions_role(app, db):
    return _make_custom_role(db, "zero-grants-probe", "Zero Grants", [])


@pytest.mark.parametrize("method,path,module", MODULE_VIEW_ROUTES)
def test_role_with_view_permission_can_open_module(app, db, method, path, module):
    role = _make_custom_role(db, f"view-only-{module}", f"{module} Viewer", [f"{module}.view"])
    client = _login_with_custom_role(app, db, f"v_{module}", role)
    resp = client.open(path, method=method)
    assert resp.status_code == 200


@pytest.mark.parametrize("method,path,module", MODULE_VIEW_ROUTES)
def test_role_without_view_permission_cannot_open_module_by_direct_url(
    app, db, no_permissions_role, method, path, module
):
    client = _login_with_custom_role(app, db, f"nv_{module}", no_permissions_role)
    resp = client.open(path, method=method, follow_redirects=False)
    # Every one of these routes is HTML-shaped (no "/api/" in the path),
    # so denial takes the flash+redirect shape, not 403 JSON — see
    # app/auth.py::_wants_json_response().
    assert resp.status_code == 302


# slow_log is intentionally excluded from the table above: its view tier
# is readonly+ (min_role_required(READONLY) originally), NOT in
# _BASE_VIEW_PERMISSIONS, so VIEWER is correctly denied there — tested
# separately below instead of asserting the opposite of every other row.

def test_viewer_cannot_open_slow_log_wizard(app, db):
    viewer = _login(app, db, "v_slow_log", ToolRole.VIEWER)
    assert viewer.get("/slow-log/", follow_redirects=False).status_code == 302


def test_readonly_can_open_slow_log_wizard(app, db):
    # Deliberately its own test function, not combined with the VIEWER
    # case above: Flask-Login caches the loaded user on the ambient app
    # context that tests/conftest.py's `app` fixture keeps pushed for the
    # whole test, so two different logged-in test clients exercised in
    # ONE test function can observe each other's cached identity — a
    # test-harness artifact (this never happens in production, where
    # every request gets a genuinely fresh app context), consistent with
    # why every other RBAC test file in this suite also uses one
    # logged-in role per test function rather than switching clients
    # mid-test.
    readonly = _login(app, db, "ro_slow_log", ToolRole.READONLY)
    assert readonly.get("/slow-log/").status_code == 200


# ── View vs. mutation independence ───────────────────────────────────────

def test_storage_view_permission_does_not_grant_export(app, db):
    """storage.view and storage.export are both in _BASE_VIEW_PERMISSIONS
    for every seeded role today, so this proves the independence at the
    permission-catalog level instead: a custom role with only
    storage.view cannot hit an export.csv route."""
    role = _make_custom_role(db, "storage-view-only", "Storage Viewer", ["storage.view"])
    client = _login_with_custom_role(app, db, "storage_view_only_user", role)

    from app.models.project import Project
    from app.models.server import DatabaseType, Environment, Server, ServerRole
    project = Project(name="Storage view/export split test")
    db.session.add(project)
    db.session.commit()
    server = Server(project_id=project.id, name="storage-split-srv",
                    environment=Environment.PRODUCTION, db_type=DatabaseType.MYSQL,
                    role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
                    username="nobody")
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()

    assert client.get(f"/storage/check/{server.id}").status_code == 200
    resp = client.get(f"/storage/server/{server.id}/databases/export.csv", follow_redirects=False)
    assert resp.status_code == 302


def test_schema_diff_view_permission_does_not_grant_run_or_export(app, db):
    role = _make_custom_role(db, "schema-diff-view-only", "Schema Diff Viewer", ["schema_diff.view"])
    client = _login_with_custom_role(app, db, "schema_diff_view_only_user", role)

    assert client.get("/schema-diff/").status_code == 200
    resp = client.post("/schema-diff/api/compare", json={}, follow_redirects=False)
    assert resp.status_code == 403  # /api/ path -> JSON shape
    assert resp.get_json()["ok"] is False


def test_index_impact_view_permission_does_not_grant_run_or_manage_targets(app, db):
    role = _make_custom_role(db, "index-impact-view-only", "Index Impact Viewer", ["index_impact.view"])
    client = _login_with_custom_role(app, db, "idx_view_only_user", role)

    assert client.get("/index-tester/api/servers").status_code == 200
    resp = client.post("/index-tester/api/servers", json={
        "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False

    resp2 = client.post("/index-tester/api/start", json={"server_id": 1})
    assert resp2.status_code == 403
    assert resp2.get_json()["ok"] is False


def test_servers_view_permission_does_not_grant_export_credentials(app, db):
    """servers.export_credentials is its own dedicated permission,
    deliberately never combined with servers.view."""
    role = _make_custom_role(db, "servers-view-only", "Servers Viewer",
                              ["servers.view", "projects.view"])
    client = _login_with_custom_role(app, db, "servers_view_only_user", role)

    from app.models.project import Project
    from app.models.server import DatabaseType, Environment, Server, ServerRole
    project = Project(name="Servers export_credentials split test")
    db.session.add(project)
    db.session.commit()
    server = Server(project_id=project.id, name="export-split-srv",
                    environment=Environment.PRODUCTION, db_type=DatabaseType.MYSQL,
                    role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
                    username="nobody")
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()

    assert client.get(f"/servers/{server.id}/detail").status_code == 200
    resp = client.get(f"/servers/{server.id}/export-schema-diff-config", follow_redirects=False)
    assert resp.status_code == 302


def test_rbac_view_permission_does_not_grant_rbac_manage(app, db):
    role = _make_custom_role(db, "rbac-view-only", "RBAC Viewer", ["rbac.view"])
    client = _login_with_custom_role(app, db, "rbac_view_only_user", role)

    assert client.get("/admin/users").status_code == 200
    resp = client.post("/admin/users/new", data={
        "username": "whoever", "email": "whoever@example.com",
        "password": "Sup3rSecure!2", "role": "viewer",
    }, follow_redirects=False)
    assert resp.status_code == 302
    assert ToolUser.query.filter_by(username="whoever").first() is None


# ── Lifecycle: revocation, inactive user, inactive custom role ─────────

def test_permission_revocation_takes_effect_without_relogin_on_real_route(app, db):
    role = _make_custom_role(db, "revoke-probe-role", "Revoke Probe", ["health.view"])
    client = _login_with_custom_role(app, db, "revoke_probe_user", role)
    assert client.get("/health/").status_code == 200

    rp = RolePermission.query.filter_by(role_id=role.id).first()
    _db.session.delete(rp)
    _db.session.commit()

    resp = client.get("/health/", follow_redirects=False)
    assert resp.status_code == 302


def test_inactive_user_denied_on_real_migrated_route(app, db):
    client = _login(app, db, "inactive_dashboard_user", ToolRole.ADMIN, is_active=False)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 302


def test_inactive_custom_role_denied_on_real_migrated_route(app, db):
    role = _make_custom_role(db, "inactive-role-probe", "Inactive Probe",
                              ["health.view"], is_active=False)
    client = _login_with_custom_role(app, db, "inactive_role_user", role)
    resp = client.get("/health/", follow_redirects=False)
    assert resp.status_code == 302


def test_system_admin_continues_to_work_on_every_migrated_module(app, db):
    client = _login(app, db, "phase3b_admin", ToolRole.ADMIN)
    for method, path, _module in MODULE_VIEW_ROUTES:
        resp = client.open(path, method=method)
        assert resp.status_code == 200, f"ADMIN denied on {method} {path}"
    assert client.get("/admin/users").status_code == 200
    assert client.get("/slow-log/").status_code == 200


def test_custom_role_named_admin_has_no_implicit_privilege_on_real_route(app, db):
    role = _make_custom_role(db, "fake-admin-phase3b", "Admin", [])
    client = _login_with_custom_role(app, db, "fake_admin_phase3b_user", role)
    resp = client.get("/admin/users", follow_redirects=False)
    assert resp.status_code == 302


# ── Required composition proof: a custom "Intern" role ──────────────────

INTERN_GRANTS = [
    "dashboard.view", "health.view", "replication.view", "servers.view",
    "query_monitor.view",
]
# Deliberately NOT granted: servers.create/edit/delete/export_credentials,
# query_monitor.explain/kill, settings.manage, rbac.manage — exactly the
# Phase 3B "Intern" spec.


@pytest.fixture()
def intern_role(app, db):
    return _make_custom_role(db, "intern-test-role", "Intern", INTERN_GRANTS)


def test_intern_role_can_reach_every_granted_permission(app, db, intern_role):
    client = _login_with_custom_role(app, db, "intern_user_allow", intern_role)

    assert client.get("/").status_code == 200
    assert client.get("/health/").status_code == 200
    assert client.get("/replication/").status_code == 200
    assert client.get("/servers/").status_code == 200
    assert client.get("/query-monitor/").status_code == 200


def test_intern_role_is_denied_every_ungranted_permission(app, db, intern_role):
    client = _login_with_custom_role(app, db, "intern_user_deny", intern_role)

    from app.models.project import Project
    from app.models.server import DatabaseType, Environment, Server, ServerRole
    project = Project(name="Intern role test project")
    db.session.add(project)
    db.session.commit()
    server = Server(project_id=project.id, name="intern-test-srv",
                    environment=Environment.PRODUCTION, db_type=DatabaseType.MYSQL,
                    role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
                    username="nobody")
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()

    # servers.create/edit/delete/export_credentials -> NO
    resp = client.post("/servers/new", data={
        "name": "x", "project_id": project.id, "environment": "production",
        "db_type": "mysql", "role": "primary", "hostname": "127.0.0.1",
        "port": "3306", "username": "u", "password": "p",
    }, follow_redirects=False)
    assert resp.status_code == 302
    resp = client.post(f"/servers/{server.id}/edit", data={"name": "y"}, follow_redirects=False)
    assert resp.status_code == 302
    resp = client.post(f"/servers/{server.id}/delete", follow_redirects=False)
    assert resp.status_code == 302
    resp = client.get(f"/servers/{server.id}/export-schema-diff-config", follow_redirects=False)
    assert resp.status_code == 302
    assert Server.query.get(server.id) is not None  # delete never went through

    # query_monitor.explain / query_monitor.kill -> NO
    resp = client.post("/query-monitor/api/explain", json={
        "server_id": server.id, "query": "SELECT 1", "explain_mode": "explain",
    })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    resp = client.post("/query-monitor/api/kill", json={
        "server_id": server.id, "thread_id": 1, "kill_mode": "soft",
    })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False

    # settings.manage -> NO
    resp = client.post("/settings/api/email", json={"smtp_host": "x"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False

    # rbac.manage -> NO (and rbac.view also NOT granted, so even the list is denied)
    resp = client.get("/admin/users", follow_redirects=False)
    assert resp.status_code == 302
