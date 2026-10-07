"""
RBAC regression tests for Index Impact Tester (Security Change Set 03).

Per app/models/tool_user.py's documented role hierarchy (admin > dba >
readonly > viewer) and this change set's policy:
  - target profile create/delete (real host/port/credential registration)
    -> ADMIN only
  - starting/aborting a run (real DML load + real CREATE INDEX execution)
    -> DBA minimum
  - everything read-only (list servers, test connection, read schema,
    poll status, list/view/export/email past runs) -> any logged-in role

These tests never open a real database connection — destructive routes
that pass authorization are hit against an unreachable loopback port
(same pattern used throughout this test suite since Security Change Set
01/02), so an *authorized* request still completes without touching a
live server. Denial tests additionally monkeypatch the actual load-runner
functions to prove they are never invoked when a role is denied.
"""

import app.modules.index_tester.load_runner as load_runner_module
import app.modules.index_tester.routes as routes_module
from app.models.load_test_server import LoadTestServer
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole


def _make_load_test_server(db, name="lt-mysql-01", engine="mysql", port=39999):
    server = LoadTestServer(
        name=name, engine=engine, hostname="127.0.0.1", port=port,
        username="nobody", database_name="testdb", max_connections=1000,
        environment="staging",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


VALID_START_PAYLOAD_EXTRAS = {
    "database_name": "testdb", "table_name": "orders",
    "connections": 5, "duration_seconds": 60,
    "index_ddl": "CREATE INDEX idx_orders_status ON orders (status)",
    "acknowledge_index_creation": True,
    "insert_mode": "disabled", "update_mode": "disabled",
    "delete_mode": "disabled", "select_mode": "disabled",
}


def _start_payload(server_id):
    return {"server_id": server_id, **VALID_START_PAYLOAD_EXTRAS}


# ── read-only routes stay open to any logged-in role ────────────────────

def test_viewer_can_list_servers(client_as, db):
    _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).get("/index-tester/api/servers")
    assert resp.status_code == 200


def test_viewer_can_test_connection(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).post(f"/index-tester/api/servers/{server.id}/test-conn")
    assert resp.status_code == 200  # unreachable backend, but authorized


def test_viewer_can_read_schema_route(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).get(
        f"/index-tester/api/schema/{server.id}?database=testdb&table=orders")
    assert resp.status_code in (200, 502)  # unreachable backend either way — not a 302 denial


def test_viewer_can_list_runs(client_as, db):
    resp = client_as(ToolRole.VIEWER).get("/index-tester/api/runs")
    assert resp.status_code == 200


# ── target profile management: ADMIN only ───────────────────────────────

def test_viewer_cannot_create_target(client_as, db):
    resp = client_as(ToolRole.VIEWER).post(
        "/index-tester/api/servers", json={
            "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
            "port": 3306, "username": "u", "password": "p",
        })
    # RBAC V2 Phase 3B: /index-tester/api/* now uses permission_required(),
    # which returns 403 JSON for a denied API request instead of the
    # legacy 302 HTML redirect.
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_readonly_cannot_create_target(client_as, db):
    resp = client_as(ToolRole.READONLY).post(
        "/index-tester/api/servers", json={
            "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
            "port": 3306, "username": "u", "password": "p",
        })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_dba_cannot_create_target(client_as, db):
    # ADMIN-only means DBA is denied too — confirms the floor is ADMIN,
    # not DBA, for target management specifically.
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/servers", json={
            "name": "x", "engine": "mysql", "hostname": "127.0.0.1",
            "port": 3306, "username": "u", "password": "p",
        })
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_admin_can_manage_target_profiles(client_as, db):
    client = client_as(ToolRole.ADMIN)
    resp = client.post("/index-tester/api/servers", json={
        "name": "admin-created", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 201
    server_id = resp.get_json()["id"]

    resp = client.delete(f"/index-tester/api/servers/{server_id}")
    assert resp.status_code == 200
    assert resp.get_json()["deleted"] is True


def test_viewer_cannot_delete_target(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).delete(f"/index-tester/api/servers/{server.id}")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    assert LoadTestServer.query.get(server.id) is not None


# ── starting/aborting a run: DBA minimum ─────────────────────────────────

def test_viewer_cannot_start_benchmark(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_readonly_cannot_start_benchmark(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.READONLY).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_cannot_trigger_create_index(client_as, db, monkeypatch):
    # Same route as "start benchmark" — every run creates an index (see
    # routes.py), so this is the same denial, checked from the "CREATE
    # INDEX" angle the task lists separately.
    calls = []
    monkeypatch.setattr(load_runner_module.LoadRunner, "create_index",
                        lambda self, run: calls.append(1))
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert calls == []


def test_readonly_cannot_trigger_create_index(client_as, db, monkeypatch):
    calls = []
    monkeypatch.setattr(load_runner_module.LoadRunner, "create_index",
                        lambda self, run: calls.append(1))
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.READONLY).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert calls == []


def test_denied_start_never_calls_load_runner_run_phase(client_as, db, monkeypatch):
    calls = []
    monkeypatch.setattr(load_runner_module.LoadRunner, "run_phase",
                        lambda self, run, phase, abort_event=None: calls.append(phase))
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.VIEWER).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert calls == []


def test_denied_start_never_creates_a_run_row(client_as, db):
    from app.models.load_test_run import LoadTestRun
    server = _make_load_test_server(db)
    before = LoadTestRun.query.count()
    resp = client_as(ToolRole.VIEWER).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 403
    assert LoadTestRun.query.count() == before


def test_viewer_cannot_abort_run(client_as, db):
    from app.models.load_test_run import LoadTestRun
    server = _make_load_test_server(db)
    run = LoadTestRun(server_id=server.id, database_name="testdb", table_name="orders",
                      engine="mysql", status="running")
    db.session.add(run)
    db.session.commit()

    resp = client_as(ToolRole.VIEWER).patch(f"/index-tester/api/runs/{run.id}/abort")
    assert resp.status_code == 403
    db.session.refresh(run)
    assert run.status == "running"


def test_dba_can_reach_start_route(client_as, db, monkeypatch):
    # Authorized — reaches business logic. The background thread that
    # would eventually run against 127.0.0.1:39999 is never awaited here;
    # only the synchronous request/response (validation + run-row create
    # + 201) is under test.
    server = _make_load_test_server(db)
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 201
    assert "run_id" in resp.get_json()


def test_admin_can_reach_start_route(client_as, db, monkeypatch):
    server = _make_load_test_server(db)
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())
    resp = client_as(ToolRole.ADMIN).post(
        "/index-tester/api/start", json=_start_payload(server.id))
    assert resp.status_code == 201
