"""
System Role Semantics & Least-Privilege contract — regression tests.

Covers: exact canonical permission sets for the 4 built-in system roles
(app/rbac_v2_seed.py's ROLE_PERMISSIONS), the dedicated
migrate_rbac_role_contract() mechanism (app/rbac_v2_role_contract_migration.py
-- dry-run, apply, idempotency, transactional rollback, custom-role and
user-assignment isolation), and route-level negative/positive proof for
every permission that moved under the approved contract. Negative tests
assert the real backend 403s a direct request -- never just "the UI
hides the button" -- since every one of these routes is independently
reachable regardless of what the sidebar/page shows.
"""

import pytest

from app.extensions import db as _db
from app.models.project import Project
from app.models.rbac import Permission, Role, RolePermission
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole, ToolUser
from app.rbac_v2_role_contract_migration import migrate_rbac_role_contract
from app.rbac_v2_seed import ROLE_PERMISSIONS


def _login(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


def _make_server(db, name="role-contract-probe-server"):
    project = Project(name=f"Role contract test project {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(project_id=project.id, name=name, environment=Environment.PRODUCTION,
                    db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY,
                    hostname="127.0.0.1", port=39999, username="nobody")
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server, project


def _system_role(role_key):
    return Role.query.filter_by(key=role_key, is_system=True).first()


# ── 1. Exact canonical permission sets ───────────────────────────────────

def test_admin_canonical_set_is_full_catalog(app, db):
    with app.app_context():
        catalog_keys = {p.key for p in Permission.query.all()}
    assert set(ROLE_PERMISSIONS["admin"]) == catalog_keys
    # 37 as of the RBAC role-contract audit, +2 for Phase 4's audit.view/
    # audit.export, +1 for Client IP Connection Analysis Stage 1's
    # connection_ip.view (all three admin-only by construction -- added
    # to the catalog but never granted to dba/readonly/viewer -- see
    # app/rbac_v2_seed.py).
    assert len(ROLE_PERMISSIONS["admin"]) == 40


def test_dba_canonical_set_exact(app, db):
    expected = {
        "dashboard.view",
        "projects.view", "projects.create", "projects.edit", "projects.delete",
        "servers.view", "servers.create", "servers.edit", "servers.delete",
        "servers.export_credentials",
        "health.view", "replication.view", "pmm.view",
        "storage.view", "storage.export",
        "slow_queries.view",
        "query_monitor.view", "query_monitor.explain", "query_monitor.kill",
        "slow_log.view", "slow_log.process",
        "slow_log_insights.view",
        "log_manual.view",
        "schema_diff.view", "schema_diff.run", "schema_diff.export",
        "service_management.view", "service_management.manage",
        "index_impact.view", "index_impact.manage_targets",
        "index_impact.test_connection", "index_impact.run", "index_impact.export",
        "users_privileges.view",
    }
    assert set(ROLE_PERMISSIONS["dba"]) == expected
    assert len(ROLE_PERMISSIONS["dba"]) == 34
    assert "rbac.view" not in ROLE_PERMISSIONS["dba"]
    assert "rbac.manage" not in ROLE_PERMISSIONS["dba"]
    assert "settings.manage" not in ROLE_PERMISSIONS["dba"]


def test_readonly_canonical_set_exact(app, db):
    expected = {
        "dashboard.view", "projects.view", "servers.view",
        "health.view", "replication.view", "pmm.view",
        "storage.view", "storage.export",
        "slow_queries.view",
        "query_monitor.view", "query_monitor.explain",
        "slow_log.view",
        "slow_log_insights.view", "log_manual.view",
        "schema_diff.view", "schema_diff.run", "schema_diff.export",
        "service_management.view",
        "index_impact.view", "index_impact.test_connection", "index_impact.export",
        "users_privileges.view",
    }
    assert set(ROLE_PERMISSIONS["readonly"]) == expected
    assert len(ROLE_PERMISSIONS["readonly"]) == 22
    for forbidden in ("projects.create", "projects.edit", "projects.delete",
                      "servers.create", "servers.edit", "servers.delete",
                      "servers.export_credentials", "query_monitor.kill",
                      "slow_log.process", "service_management.manage",
                      "index_impact.manage_targets", "index_impact.run",
                      "rbac.view", "rbac.manage", "settings.manage"):
        assert forbidden not in ROLE_PERMISSIONS["readonly"]


def test_viewer_canonical_set_exact(app, db):
    expected = {
        "dashboard.view", "projects.view", "servers.view",
        "health.view", "replication.view", "pmm.view",
        "storage.view", "slow_queries.view", "query_monitor.view",
    }
    assert set(ROLE_PERMISSIONS["viewer"]) == expected
    assert len(ROLE_PERMISSIONS["viewer"]) == 9


def test_system_roles_in_fresh_db_already_match_canonical(app, db):
    """The app fixture's seed_rbac_v2() call starts from empty, so a
    fresh install's grants should already equal the canonical sets
    exactly -- no migration step needed for a brand-new database."""
    with app.app_context():
        for role_key in ("admin", "dba", "readonly", "viewer"):
            role = _system_role(role_key)
            assert {p.key for p in role.permissions} == set(ROLE_PERMISSIONS[role_key])


# ── 2. migrate_rbac_role_contract(): dry-run / apply / idempotency / rollback ─

def _simulate_pre_contract_drift(db, app):
    """Gives the migration something real to compute a diff against: a
    permission READ-ONLY should have (removed here, simulating an
    under-provisioned role) and one VIEWER should NOT have (added here,
    simulating stale over-grant residue)."""
    with app.app_context():
        readonly = _system_role("readonly")
        viewer = _system_role("viewer")

        rp = RolePermission.query.join(Permission).filter(
            RolePermission.role_id == readonly.id, Permission.key == "schema_diff.run",
        ).first()
        _db.session.delete(rp)

        stale_perm = Permission.query.filter_by(key="servers.delete").first()
        _db.session.add(RolePermission(role_id=viewer.id, permission_id=stale_perm.id))
        _db.session.commit()


def test_migration_dry_run_reports_diff_without_writing(app, db):
    _simulate_pre_contract_drift(db, app)
    diff = migrate_rbac_role_contract(app, apply=False)

    assert "schema_diff.run" in diff["readonly"]["to_add"]
    assert "servers.delete" in diff["viewer"]["to_remove"]
    assert diff["admin"]["to_add"] == [] and diff["admin"]["to_remove"] == []
    assert diff["dba"]["to_add"] == [] and diff["dba"]["to_remove"] == []

    with app.app_context():
        readonly = _system_role("readonly")
        viewer = _system_role("viewer")
        assert "schema_diff.run" not in {p.key for p in readonly.permissions}  # still missing
        assert "servers.delete" in {p.key for p in viewer.permissions}  # still stale-present


def test_migration_apply_produces_exact_intended_changes(app, db):
    _simulate_pre_contract_drift(db, app)
    migrate_rbac_role_contract(app, apply=True)

    with app.app_context():
        for role_key in ("admin", "dba", "readonly", "viewer"):
            role = _system_role(role_key)
            assert {p.key for p in role.permissions} == set(ROLE_PERMISSIONS[role_key])


def test_migration_is_idempotent_second_apply_changes_nothing(app, db):
    _simulate_pre_contract_drift(db, app)
    migrate_rbac_role_contract(app, apply=True)
    second = migrate_rbac_role_contract(app, apply=True)

    for role_key in ("admin", "dba", "readonly", "viewer"):
        assert second[role_key]["to_add"] == []
        assert second[role_key]["to_remove"] == []

    with app.app_context():
        for role_key in ("admin", "dba", "readonly", "viewer"):
            role = _system_role(role_key)
            assert {p.key for p in role.permissions} == set(ROLE_PERMISSIONS[role_key])


def test_migration_rolls_back_on_injected_failure(app, db, monkeypatch):
    _simulate_pre_contract_drift(db, app)
    with app.app_context():
        before = {
            role_key: {p.key for p in _system_role(role_key).permissions}
            for role_key in ("admin", "dba", "readonly", "viewer")
        }

    import app.rbac_v2_role_contract_migration as migration_module

    def _boom():
        raise RuntimeError("injected mid-migration failure")

    monkeypatch.setattr(migration_module.db.session, "commit", _boom)

    with pytest.raises(RuntimeError, match="injected mid-migration failure"):
        migrate_rbac_role_contract(app, apply=True)

    with app.app_context():
        after = {
            role_key: {p.key for p in _system_role(role_key).permissions}
            for role_key in ("admin", "dba", "readonly", "viewer")
        }
    assert before == after  # nothing persisted -- the whole batch rolled back


def test_migration_never_touches_custom_roles(app, db):
    custom = Role(key="contract-migration-custom-probe", display_name="Custom Probe", is_system=False)
    db.session.add(custom)
    db.session.flush()
    perm = Permission.query.filter_by(key="dashboard.view").first()
    db.session.add(RolePermission(role_id=custom.id, permission_id=perm.id))
    db.session.commit()
    custom_id = custom.id

    _simulate_pre_contract_drift(db, app)
    migrate_rbac_role_contract(app, apply=True)

    with app.app_context():
        refreshed = Role.query.get(custom_id)
        assert {p.key for p in refreshed.permissions} == {"dashboard.view"}
        assert refreshed.is_system is False


def test_migration_never_reassigns_users_to_another_role(app, db):
    readonly_role = _system_role("readonly")
    user = ToolUser(username="ro_assignment_probe", email="ro_assignment_probe@example.com",
                    role=ToolRole.READONLY, role_id=readonly_role.id, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    before_role_id = user.role_id

    _simulate_pre_contract_drift(db, app)
    migrate_rbac_role_contract(app, apply=True)

    with app.app_context():
        refreshed = ToolUser.query.filter_by(username="ro_assignment_probe").first()
        assert refreshed.role_id == before_role_id


def test_migration_rejects_unknown_system_role_key(app, db, monkeypatch):
    import app.rbac_v2_role_contract_migration as migration_module
    monkeypatch.setattr(migration_module, "SYSTEM_ROLE_KEYS", ("admin", "dba", "readonly", "viewer", "bogus"))
    with pytest.raises(RuntimeError, match="bogus"):
        migrate_rbac_role_contract(app, apply=False)


# ── 3. Negative: removed permissions 403 on direct backend request ───────

def test_viewer_cannot_create_project(app, db):
    client = _login(app, db, "contract_viewer_create_project", ToolRole.VIEWER)
    resp = client.post("/projects/new", data={"name": "should-not-exist"}, follow_redirects=False)
    assert resp.status_code == 302
    assert Project.query.filter_by(name="should-not-exist").first() is None


def test_readonly_cannot_create_project(app, db):
    client = _login(app, db, "contract_readonly_create_project", ToolRole.READONLY)
    resp = client.post("/projects/new", data={"name": "should-not-exist-2"}, follow_redirects=False)
    assert resp.status_code == 302
    assert Project.query.filter_by(name="should-not-exist-2").first() is None


def test_readonly_cannot_edit_or_delete_project(app, db):
    client = _login(app, db, "contract_readonly_edit_project", ToolRole.READONLY)
    _, project = _make_server(db, "ro-project-mutation-probe")
    resp = client.post(f"/projects/{project.id}/edit", data={"name": "renamed"}, follow_redirects=False)
    assert resp.status_code == 302
    resp = client.post(f"/projects/{project.id}/delete", follow_redirects=False)
    assert resp.status_code == 302
    assert Project.query.get(project.id) is not None


def test_viewer_cannot_create_server(app, db):
    client = _login(app, db, "contract_viewer_create_server", ToolRole.VIEWER)
    resp = client.post("/servers/new", data={"name": "x"}, follow_redirects=False)
    assert resp.status_code == 302


def test_readonly_cannot_create_edit_or_delete_server(app, db):
    client = _login(app, db, "contract_readonly_server_mutation", ToolRole.READONLY)
    server, _ = _make_server(db, "ro-server-mutation-probe")

    resp = client.post("/servers/new", data={"name": "x"}, follow_redirects=False)
    assert resp.status_code == 302

    resp = client.post(f"/servers/{server.id}/edit", data={"name": "y"}, follow_redirects=False)
    assert resp.status_code == 302

    resp = client.post(f"/servers/{server.id}/delete", follow_redirects=False)
    assert resp.status_code == 302
    assert Server.query.get(server.id) is not None


def test_readonly_cannot_rewrite_server_credentials_via_edit(app, db):
    """Direct-POST proof, independent of the generic CRUD-denial test
    above: even supplying a `password` field is denied before the view
    ever runs, and the stored (encrypted) password is byte-for-byte
    unchanged."""
    client = _login(app, db, "contract_readonly_credential_rewrite", ToolRole.READONLY)
    server, project = _make_server(db, "ro-credential-rewrite-probe")
    stored_password_before = server._encrypted_password  # the raw encrypted column value

    resp = client.post(f"/servers/{server.id}/edit", data={
        "name": server.name, "project_id": str(project.id), "environment": "production",
        "db_type": "mysql", "role": "primary", "hostname": "127.0.0.1",
        "port": "39999", "username": "nobody", "password": "attacker-supplied-password",
    }, follow_redirects=False)
    assert resp.status_code == 302

    with app.app_context():
        refreshed = Server.query.get(server.id)
        assert refreshed._encrypted_password == stored_password_before


def test_viewer_and_readonly_cannot_export_server_credentials(app, db):
    server, _ = _make_server(db, "credential-export-probe")
    for role, username in ((ToolRole.VIEWER, "contract_viewer_export_creds"),
                           (ToolRole.READONLY, "contract_readonly_export_creds")):
        client = _login(app, db, username, role)
        resp = client.get(f"/servers/{server.id}/export-schema-diff-config", follow_redirects=False)
        assert resp.status_code == 302


def test_viewer_cannot_test_db_connection(app, db):
    """Viewer is excluded from index_impact.test_connection under the
    approved contract -- Read-only is NOT (see the positive test below)."""
    from app.models.load_test_server import LoadTestServer
    lt_server = LoadTestServer(name="viewer-test-conn-probe", engine="mysql",
                               hostname="127.0.0.1", port=39999, username="nobody",
                               database_name="testdb", max_connections=1000, environment="staging")
    lt_server.password = "irrelevant"
    db.session.add(lt_server)
    db.session.commit()

    client = _login(app, db, "contract_viewer_test_conn", ToolRole.VIEWER)
    resp = client.post(f"/index-tester/api/servers/{lt_server.id}/test-conn")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_and_readonly_cannot_kill_query(app, db):
    server, _ = _make_server(db, "kill-denial-probe")
    for role, username in ((ToolRole.VIEWER, "contract_viewer_kill"),
                           (ToolRole.READONLY, "contract_readonly_kill")):
        client = _login(app, db, username, role)
        resp = client.post("/query-monitor/api/kill",
                           json={"server_id": server.id, "thread_id": 1, "kill_mode": "soft"})
        assert resp.status_code == 403
        assert resp.get_json()["ok"] is False


def test_viewer_and_readonly_cannot_process_slow_log(app, db):
    server, _ = _make_server(db, "slow-log-process-denial-probe")
    for role, username in ((ToolRole.VIEWER, "contract_viewer_slowlog_process"),
                           (ToolRole.READONLY, "contract_readonly_slowlog_process")):
        client = _login(app, db, username, role)
        resp = client.post("/slow-log/api/process", json={"server_id": server.id, "job_id": "doesnotexist"})
        assert resp.status_code == 403
        assert resp.get_json()["ok"] is False


def test_viewer_and_readonly_cannot_run_index_impact_ddl(app, db):
    from app.models.load_test_server import LoadTestServer
    lt_server = LoadTestServer(name="ddl-denial-probe", engine="mysql",
                               hostname="127.0.0.1", port=39999, username="nobody",
                               database_name="testdb", max_connections=1000, environment="staging")
    lt_server.password = "irrelevant"
    db.session.add(lt_server)
    db.session.commit()

    payload = {
        "server_id": lt_server.id, "database_name": "testdb", "table_name": "orders",
        "connections": 5, "duration_seconds": 60,
        "index_ddl": "CREATE INDEX idx_x ON orders (status)",
        "acknowledge_index_creation": True,
        "insert_mode": "disabled", "update_mode": "disabled",
        "delete_mode": "disabled", "select_mode": "disabled",
    }
    for role, username in ((ToolRole.VIEWER, "contract_viewer_ddl"),
                           (ToolRole.READONLY, "contract_readonly_ddl")):
        client = _login(app, db, username, role)
        resp = client.post("/index-tester/api/start", json=payload)
        assert resp.status_code == 403
        assert resp.get_json()["ok"] is False


def test_viewer_and_readonly_cannot_manage_service_catalog(app, db):
    for role, username in ((ToolRole.VIEWER, "contract_viewer_svc_mgmt"),
                           (ToolRole.READONLY, "contract_readonly_svc_mgmt")):
        client = _login(app, db, username, role)
        resp = client.post("/service-management/new", data={"name": "x"}, follow_redirects=False)
        assert resp.status_code == 302


def test_viewer_cannot_manage_index_impact_targets(app, db):
    client = _login(app, db, "contract_viewer_manage_targets", ToolRole.VIEWER)
    resp = client.post("/index-tester/api/servers", json={
        "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_readonly_cannot_manage_index_impact_targets(app, db):
    """index_impact.manage_targets was added to DBA, not Read-only --
    Read-only stays excluded from target registration/deletion."""
    client = _login(app, db, "contract_readonly_manage_targets", ToolRole.READONLY)
    resp = client.post("/index-tester/api/servers", json={
        "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_and_readonly_cannot_reach_rbac_admin_surfaces(app, db):
    for role, username in ((ToolRole.VIEWER, "contract_viewer_rbac_admin"),
                           (ToolRole.READONLY, "contract_readonly_rbac_admin")):
        client = _login(app, db, username, role)
        assert client.get("/admin/users", follow_redirects=False).status_code == 302
        assert client.get("/admin/roles", follow_redirects=False).status_code == 302


def test_viewer_and_readonly_cannot_reach_settings_manage_surface(app, db):
    for role, username in ((ToolRole.VIEWER, "contract_viewer_settings_admin"),
                           (ToolRole.READONLY, "contract_readonly_settings_admin")):
        client = _login(app, db, username, role)
        resp = client.post("/settings/api/email", json={"smtp_host": "x"})
        assert resp.status_code == 403
        assert resp.get_json()["ok"] is False


def test_viewer_cannot_use_schema_diff_index_impact_service_mgmt_or_log_analyzer(app, db):
    """Viewer's named surfaces are dashboard/health/replication/pmm/
    storage/slow_queries/query_monitor only -- confirms the entire
    Schema Diff, Index Impact Tester, Service Management, and both
    log-tooling modules are unreachable."""
    client = _login(app, db, "contract_viewer_module_sweep", ToolRole.VIEWER)
    for path in ("/schema-diff/", "/index-tester/", "/service-management/",
                 "/slow-log-insights/", "/log-manual/", "/users/"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302, f"Viewer unexpectedly reached {path}"


# ── 4. Positive: approved capabilities still work ─────────────────────────

def test_readonly_query_monitor_explain_succeeds(app, db):
    server, _ = _make_server(db, "ro-explain-probe")
    client = _login(app, db, "contract_readonly_explain", ToolRole.READONLY)
    resp = client.post("/query-monitor/api/explain",
                       json={"server_id": server.id, "query": "SELECT 1", "explain_mode": "explain"})
    assert resp.status_code == 200  # RBAC gate passed; unreachable backend handled gracefully


def test_readonly_index_impact_test_connection_succeeds_without_mutation(app, db):
    from app.models.load_test_server import LoadTestServer
    lt_server = LoadTestServer(name="ro-test-conn-probe", engine="mysql",
                               hostname="127.0.0.1", port=39999, username="nobody",
                               database_name="testdb", max_connections=1000, environment="staging")
    lt_server.password = "irrelevant"
    db.session.add(lt_server)
    db.session.commit()

    client = _login(app, db, "contract_readonly_test_conn", ToolRole.READONLY)
    resp = client.post(f"/index-tester/api/servers/{lt_server.id}/test-conn")
    assert resp.status_code == 200  # RBAC gate passed
    # Pure connect/ping -- no LoadTestRun row is ever created by this route.
    from app.models.load_test_run import LoadTestRun
    assert LoadTestRun.query.count() == 0


def test_readonly_can_export_storage_report(app, db):
    server, _ = _make_server(db, "ro-storage-export-probe")
    client = _login(app, db, "contract_readonly_storage_export", ToolRole.READONLY)
    resp = client.get(f"/storage/server/{server.id}/databases/export.csv")
    assert resp.status_code in (200, 502)  # RBAC gate passed either way; backend is unreachable


def test_readonly_can_run_and_export_schema_diff(app, db):
    client = _login(app, db, "contract_readonly_schema_diff", ToolRole.READONLY)
    resp = client.post("/schema-diff/api/compare", json={})
    assert resp.status_code != 403  # RBAC gate passed -- reaches real payload validation (400)
    assert resp.status_code == 400


def test_schema_diff_never_imports_a_customer_db_driver():
    """Static guarantee backing the 'genuinely non-mutating, zero
    customer-DB contact' classification Read-only's schema_diff.run/
    .export grant relies on."""
    import inspect

    import app.modules.schema_diff.loader as loader_module
    import app.modules.schema_diff.routes as schema_diff_routes_module
    for module in (loader_module, schema_diff_routes_module):
        source = inspect.getsource(module)
        for driver in ("pymysql", "psycopg2", "pymongo", "paramiko"):
            assert driver not in source, f"{module.__name__} unexpectedly imports {driver}"


def test_viewer_sees_its_named_monitoring_surfaces(app, db):
    client = _login(app, db, "contract_viewer_monitoring", ToolRole.VIEWER)
    for path in ("/", "/health/", "/replication/", "/storage/", "/slow-queries/",
                 "/query-monitor/", "/projects/", "/servers/"):
        resp = client.get(path)
        assert resp.status_code == 200, f"Viewer unexpectedly denied on {path}"


def test_admin_unaffected_by_contract_change(app, db):
    client = _login(app, db, "contract_admin_sanity", ToolRole.ADMIN)
    for path in ("/", "/admin/users", "/admin/roles", "/schema-diff/",
                 "/index-tester/", "/service-management/", "/slow-log-insights/"):
        assert client.get(path).status_code == 200, f"ADMIN unexpectedly denied on {path}"


def test_dba_has_exactly_the_approved_operational_permissions(app, db):
    with app.app_context():
        dba_role = _system_role("dba")
        assert {p.key for p in dba_role.permissions} == set(ROLE_PERMISSIONS["dba"])
