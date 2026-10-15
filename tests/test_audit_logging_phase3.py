"""
Audit Logging Phase 3 — administrative and DBA operation audit capture.

Covers: Project CRUD, Server CRUD + credentials export, Query Monitor
kill/bulk-kill, Index Impact Tester run start/abort, Service Management
CRUD. Every test goes through the real HTTP routes, not the service
layer in isolation (that's tests/test_audit_logging_phase1.py).
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.service import Service
from app.models.tool_user import ToolRole


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


def _make_project(name="P3 Project"):
    project = Project(name=name)
    _db.session.add(project)
    _db.session.commit()
    return project


def _make_server(project_id, name="p3-server", port=39999, db_type=DatabaseType.MYSQL):
    server = Server(
        project_id=project_id, name=name, environment=Environment.PRODUCTION,
        db_type=db_type, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=port,
        username="nobody",
    )
    server.password = "irrelevant"
    _db.session.add(server)
    _db.session.commit()
    return server


# ── Project CRUD ──────────────────────────────────────────────────────

def test_project_created_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.post("/projects/new", data={"name": "P3 New Project", "description": "", "owner": ""})
    assert rv.status_code == 302
    with app.app_context():
        project = Project.query.filter_by(name="P3 New Project").first()
        row = AuditLog.query.filter_by(event_type="project.created", target_id=str(project.id)).first()
        assert row is not None
        assert row.outcome == "success"
        assert _detail(row)["name"] == "P3 New Project"


def test_project_edited_is_audited_with_changed_fields(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Edit Me")
        project_id = project.id

    rv = admin.post(f"/projects/{project_id}/edit", data={
        "name": "P3 Edit Me", "description": "new description", "owner": "", "is_active": "on",
    })
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="project.edited", target_id=str(project_id)).first()
        assert row is not None
        assert "description" in _detail(row)["changed_fields"]


def test_project_edit_with_no_changes_emits_no_event(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Noop Edit")
        project_id = project.id

    admin.post(f"/projects/{project_id}/edit", data={
        "name": "P3 Noop Edit", "description": "", "owner": "", "is_active": "on",
    })
    with app.app_context():
        assert AuditLog.query.filter_by(
            event_type="project.edited", target_id=str(project_id)).count() == 0


def test_project_deleted_is_audited_and_survives_the_deletion(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Delete Me")
        project_id = project.id

    rv = admin.post(f"/projects/{project_id}/delete")
    assert rv.status_code == 302
    with app.app_context():
        assert Project.query.get(project_id) is None
        row = AuditLog.query.filter_by(event_type="project.deleted", target_id=str(project_id)).first()
        assert row is not None
        assert row.target_label == "P3 Delete Me"


def test_failed_project_creation_is_not_audited(app, db, client_as):
    """A duplicate-name rejection never reaches db.session.commit() --
    nothing happened, so nothing should be logged as having happened.
    (_make_project() itself creates its row directly via the ORM, not
    through the audited route, so zero audit rows is the correct
    expectation here, not one.)"""
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _make_project("P3 Duplicate")
    admin.post("/projects/new", data={"name": "P3 Duplicate", "description": "", "owner": ""})
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="project.created").filter(
            AuditLog.detail.contains("P3 Duplicate")).count() == 0


# ── Server CRUD + credentials export ─────────────────────────────────

def test_server_created_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Server Project")
        project_id = project.id

    rv = admin.post("/servers/new", data={
        "project_id": str(project_id), "name": "p3-new-server", "environment": "production",
        "db_type": "mysql", "role": "primary", "hostname": "127.0.0.1", "port": "3306",
        "username": "nobody", "password": "irrelevant",
    })
    assert rv.status_code == 302
    with app.app_context():
        server = Server.query.filter_by(name="p3-new-server").first()
        assert server is not None
        row = AuditLog.query.filter_by(event_type="server.created", target_id=str(server.id)).first()
        assert row is not None
        detail = _detail(row)
        assert detail["hostname"] == "127.0.0.1"
        assert detail["db_type"] == "mysql"
        assert "irrelevant" not in (row.detail or "")  # never the password


def test_server_edited_is_audited_with_password_flagged_not_leaked(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Server Edit Project")
        server = _make_server(project.id, name="p3-edit-server")
        project_id, server_id = project.id, server.id

    rv = admin.post(f"/servers/{server_id}/edit", data={
        "project_id": str(project_id), "name": "p3-edit-server", "environment": "production",
        "db_type": "mysql", "role": "primary", "hostname": "127.0.0.1", "port": "3306",
        "username": "nobody", "password": "NewSecretPass123", "is_active": "on",
    })
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="server.edited", target_id=str(server_id)).first()
        assert row is not None
        detail = _detail(row)
        assert "password" in detail["changed_fields"]
        assert "port" in detail["changed_fields"]
        assert "NewSecretPass123" not in (row.detail or "")


def test_server_deleted_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Server Delete Project")
        server = _make_server(project.id, name="p3-delete-server")
        server_id = server.id

    rv = admin.post(f"/servers/{server_id}/delete")
    assert rv.status_code == 302
    with app.app_context():
        assert Server.query.get(server_id) is None
        row = AuditLog.query.filter_by(event_type="server.deleted", target_id=str(server_id)).first()
        assert row is not None


def test_credentials_export_is_audited_as_security_critical_without_leaking_password(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Export Project")
        server = _make_server(project.id, name="p3-export-server")
        service = Service(name="P3 Export Service", engine=DatabaseType.MYSQL, is_active=True)
        _db.session.add(service)
        _db.session.commit()
        server.service_id = service.id
        _db.session.commit()
        server_id = server.id

    rv = admin.get(f"/servers/{server_id}/export-schema-diff-config")
    assert rv.status_code == 200
    assert b"irrelevant" in rv.data  # the route DOES return the real password in the file...

    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="server.credentials_exported", target_id=str(server_id)).first()
        assert row is not None
        assert row.event_tier == "security_critical"
        assert "irrelevant" not in (row.detail or "")  # ...but the AUDIT ROW never contains it


def test_credentials_export_without_service_tag_is_not_audited(app, db, client_as):
    """The route's own early-return (no Service tagged yet) means nothing
    was actually exported -- nothing should be logged."""
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 No Export Project")
        server = _make_server(project.id, name="p3-no-export-server")
        server_id = server.id

    rv = admin.get(f"/servers/{server_id}/export-schema-diff-config")
    assert rv.status_code == 302  # redirected away, nothing exported
    with app.app_context():
        assert AuditLog.query.filter_by(
            event_type="server.credentials_exported", target_id=str(server_id)).count() == 0


# ── Query Monitor kill / bulk-kill ────────────────────────────────────

def test_kill_against_unreachable_server_is_audited_as_failure_never_leaking_sql(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 QM Project")
        server = _make_server(project.id, name="p3-qm-server")
        server_id = server.id

    rv = admin.post("/query-monitor/api/kill",
                    json={"server_id": server_id, "thread_id": 42, "kill_mode": "soft"})
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is False  # unreachable 127.0.0.1:39999

    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="query_monitor.kill", target_id=str(server_id)).first()
        assert row is not None
        assert row.outcome == "failure"
        detail = _detail(row)
        assert detail["thread_id"] == 42
        assert detail["kill_mode"] == "soft"
        assert "SELECT" not in (row.detail or "").upper()  # no SQL text ever stored


def test_kill_missing_params_is_not_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.post("/query-monitor/api/kill", json={"server_id": 1})
    assert rv.get_json()["ok"] is False
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="query_monitor.kill").count() == 0


def test_bulk_kill_is_audited_with_count_not_individual_thread_ids(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        project = _make_project("P3 Bulk QM Project")
        server = _make_server(project.id, name="p3-bulk-qm-server")
        server_id = server.id

    rv = admin.post("/query-monitor/api/bulk-kill",
                    json={"server_id": server_id, "thread_ids": [1, 2, 3], "kill_mode": "hard"})
    assert rv.status_code == 200

    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="query_monitor.bulk_kill", target_id=str(server_id)).first()
        assert row is not None
        assert _detail(row)["count"] == 3


# ── Index Impact Tester ───────────────────────────────────────────────

def test_run_started_is_audited_as_accepted_not_as_completion(app, db, client_as, monkeypatch):
    import app.modules.index_tester.routes as routes_module
    from app.models.load_test_server import LoadTestServer

    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())

    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        lt_server = LoadTestServer(
            name="p3-lt-server", engine="mysql", hostname="127.0.0.1", port=39999,
            username="nobody", database_name="testdb", max_connections=1000,
            environment="staging",
        )
        lt_server.password = "irrelevant"
        _db.session.add(lt_server)
        _db.session.commit()
        lt_server_id = lt_server.id

    rv = admin.post("/index-tester/api/start", json={
        "server_id": lt_server_id, "database_name": "testdb", "table_name": "orders",
        "connections": 5, "duration_seconds": 60,
        "index_ddl": "CREATE INDEX idx_orders_status ON orders (status)",
        "acknowledge_index_creation": True,
        "insert_mode": "disabled", "update_mode": "disabled",
        "delete_mode": "disabled", "select_mode": "disabled",
    })
    assert rv.status_code == 201
    run_id = rv.get_json()["run_id"]

    with app.app_context():
        row = AuditLog.query.filter_by(event_type="index_impact.run_started").filter(
            AuditLog.detail.contains(f'"run_id": {run_id}')).first()
        assert row is not None
        assert row.outcome == "success"  # "accepted", not a claim the run itself succeeded


def test_run_aborted_is_audited_from_the_request_not_the_background_thread(app, db, client_as):
    from app.models.load_test_run import LoadTestRun
    from app.models.load_test_server import LoadTestServer

    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        lt_server = LoadTestServer(
            name="p3-lt-abort-server", engine="mysql", hostname="127.0.0.1", port=39999,
            username="nobody", database_name="testdb", max_connections=1000,
            environment="staging",
        )
        lt_server.password = "irrelevant"
        _db.session.add(lt_server)
        _db.session.commit()
        run = LoadTestRun(
            server_id=lt_server.id, database_name="testdb", table_name="orders",
            engine="mysql", index_ddl="", benchmark_query="", status="running",
        )
        _db.session.add(run)
        _db.session.commit()
        run_id = run.id

    rv = admin.patch(f"/index-tester/api/runs/{run_id}/abort")
    assert rv.status_code == 200
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="index_impact.run_aborted", target_id=str(run_id)).first()
        assert row is not None
        assert row.outcome == "success"


def test_abort_of_already_finished_run_is_not_audited(app, db, client_as):
    from app.models.load_test_run import LoadTestRun
    from app.models.load_test_server import LoadTestServer

    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        lt_server = LoadTestServer(
            name="p3-lt-done-server", engine="mysql", hostname="127.0.0.1", port=39999,
            username="nobody", database_name="testdb", max_connections=1000,
            environment="staging",
        )
        lt_server.password = "irrelevant"
        _db.session.add(lt_server)
        _db.session.commit()
        run = LoadTestRun(
            server_id=lt_server.id, database_name="testdb", table_name="orders",
            engine="mysql", index_ddl="", benchmark_query="", status="done",
        )
        _db.session.add(run)
        _db.session.commit()
        run_id = run.id

    rv = admin.patch(f"/index-tester/api/runs/{run_id}/abort")
    assert rv.status_code == 400  # rejected -- already done
    with app.app_context():
        assert AuditLog.query.filter_by(
            event_type="index_impact.run_aborted", target_id=str(run_id)).count() == 0


# ── Index Impact Tester — load-test target CRUD (Phase 3 follow-up) ───

def test_manage_target_created_is_audited_without_leaking_password(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.post("/index-tester/api/servers", json={
        "name": "p3f-lt-target", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "nobody", "password": "SuperSecret@1",
    })
    assert rv.status_code == 201
    server_id = rv.get_json()["id"]
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="index_impact.manage_target_created", target_id=str(server_id)).first()
        assert row is not None
        assert row.outcome == "success"
        detail = _detail(row)
        assert detail["name"] == "p3f-lt-target"
        assert detail["engine"] == "mysql"
        assert "SuperSecret@1" not in (row.detail or "")


def test_manage_target_creation_rejected_payload_is_not_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.post("/index-tester/api/servers", json={
        "name": "", "engine": "mysql", "hostname": "127.0.0.1", "port": 3306, "username": "nobody",
    })
    assert rv.status_code == 400
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="index_impact.manage_target_created").count() == 0


def test_manage_target_deleted_is_audited_and_survives_the_deletion(app, db, client_as):
    from app.models.load_test_server import LoadTestServer
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        lt_server = LoadTestServer(
            name="p3f-lt-delete-target", engine="mysql", hostname="127.0.0.1", port=39999,
            username="nobody", database_name="testdb", max_connections=1000, environment="staging",
        )
        lt_server.password = "irrelevant"
        _db.session.add(lt_server)
        _db.session.commit()
        server_id = lt_server.id

    rv = admin.delete(f"/index-tester/api/servers/{server_id}")
    assert rv.status_code == 200
    with app.app_context():
        from app.models.load_test_server import LoadTestServer as LTS
        assert LTS.query.get(server_id) is None
        row = AuditLog.query.filter_by(
            event_type="index_impact.manage_target_deleted", target_id=str(server_id)).first()
        assert row is not None
        assert row.target_label == "p3f-lt-delete-target"


def test_manage_target_delete_of_unknown_id_is_not_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.delete("/index-tester/api/servers/999999")
    assert rv.status_code == 404
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="index_impact.manage_target_deleted").count() == 0


# ── Service Management ────────────────────────────────────────────────

def test_service_created_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.post("/service-management/new", data={
        "name": "P3 New Service", "engine": "mysql", "description": "", "display_order": "0",
        "is_active": "on",
    })
    assert rv.status_code == 302
    with app.app_context():
        service = Service.query.filter_by(name="P3 New Service").first()
        row = AuditLog.query.filter_by(
            event_type="service_management.created", target_id=str(service.id)).first()
        assert row is not None


def test_service_edited_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        service = Service(name="P3 Edit Service", engine=DatabaseType.MYSQL, is_active=True)
        _db.session.add(service)
        _db.session.commit()
        service_id = service.id

    rv = admin.post(f"/service-management/{service_id}/edit", data={
        "name": "P3 Edit Service", "engine": "mysql", "description": "updated", "display_order": "0",
        "is_active": "on",
    })
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="service_management.edited", target_id=str(service_id)).first()
        assert row is not None
        assert "description" in _detail(row)["changed_fields"]


def test_service_toggle_is_audited_as_edited_with_is_active_flag(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        service = Service(name="P3 Toggle Service", engine=DatabaseType.MYSQL, is_active=True)
        _db.session.add(service)
        _db.session.commit()
        service_id = service.id

    rv = admin.post(f"/service-management/{service_id}/toggle")
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="service_management.edited", target_id=str(service_id)).first()
        assert row is not None
        assert _detail(row)["changed_fields"] == ["is_active"]


def test_service_deleted_is_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        service = Service(name="P3 Delete Service", engine=DatabaseType.MYSQL, is_active=True)
        _db.session.add(service)
        _db.session.commit()
        service_id = service.id

    rv = admin.post(f"/service-management/{service_id}/delete")
    assert rv.status_code == 302
    with app.app_context():
        assert Service.query.get(service_id) is None
        row = AuditLog.query.filter_by(
            event_type="service_management.deleted", target_id=str(service_id)).first()
        assert row is not None
