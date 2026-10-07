"""
Target-isolation regression tests for Index Impact Tester (Security
Change Set 03).

Confirms LoadTestRun/execution routes resolve targets exclusively through
LoadTestServer — never through the ordinary (production-monitoring)
Server model, and never with one as a fallback for the other. See the
comment in _validate_start_payload (routes.py) for the code-level
guarantee this exercises.
"""

from app.models.load_test_server import LoadTestServer
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole


def _make_ordinary_server(db, name="prod-mysql-01"):
    """A row in the main (production-monitoring) Server inventory —
    the model Index Impact Tester must never be able to target."""
    project = Project(name=f"Isolation Test {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY,
        hostname="127.0.0.1", port=39999, username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _make_load_test_server(db, name="lt-mysql-01"):
    server = LoadTestServer(
        name=name, engine="mysql", hostname="127.0.0.1", port=39999,
        username="nobody", database_name="testdb", max_connections=1000,
        environment="staging",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _payload(server_id):
    return {
        "server_id": server_id, "database_name": "testdb", "table_name": "orders",
        "connections": 5, "duration_seconds": 60,
        "index_ddl": "CREATE INDEX idx_orders_status ON orders (status)",
        "acknowledge_index_creation": True,
        "insert_mode": "disabled", "update_mode": "disabled",
        "delete_mode": "disabled", "select_mode": "disabled",
    }


def test_loadtestserver_target_accepted(client_as, db, monkeypatch):
    import app.modules.index_tester.routes as routes_module
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())
    lt_server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=_payload(lt_server.id))
    assert resp.status_code == 201


def test_ordinary_server_id_rejected_for_start(client_as, db):
    """The real regression test: an ordinary Server's id, submitted as
    server_id, must never resolve to a runnable target — even though
    Server and LoadTestServer are both valid, existing rows."""
    ordinary = _make_ordinary_server(db)
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=_payload(ordinary.id))
    assert resp.status_code == 400
    assert "Unknown or inactive" in resp.get_json()["error"]


def test_ordinary_server_id_rejected_for_test_connection(client_as, db):
    ordinary = _make_ordinary_server(db)
    resp = client_as(ToolRole.READONLY).post(f"/index-tester/api/servers/{ordinary.id}/test-conn")
    assert resp.status_code == 404


def test_ordinary_server_id_rejected_for_schema_read(client_as, db):
    ordinary = _make_ordinary_server(db)
    resp = client_as(ToolRole.READONLY).get(
        f"/index-tester/api/schema/{ordinary.id}?database=testdb&table=orders")
    assert resp.status_code == 404


def test_ordinary_server_id_rejected_for_delete(client_as, db):
    ordinary = _make_ordinary_server(db)
    resp = client_as(ToolRole.ADMIN).delete(f"/index-tester/api/servers/{ordinary.id}")
    assert resp.status_code == 404
    # The ordinary Server row must survive untouched.
    assert Server.query.get(ordinary.id) is not None


def test_colliding_ids_still_resolve_only_the_loadtestserver(client_as, db, monkeypatch):
    """Server and LoadTestServer are independent primary-key sequences —
    force them to share the same numeric id and confirm the code path
    still only ever consults LoadTestServer for it (it does — there is no
    Server.query fallback anywhere in this module; see routes.py), not
    that it somehow "prefers" one table over the other by luck."""
    import app.modules.index_tester.routes as routes_module

    ordinary = _make_ordinary_server(db, name="prod-collide")
    lt_server = _make_load_test_server(db, name="lt-collide")
    # Force a real ID collision between the two independent tables.
    lt_server.id = ordinary.id
    db.session.commit()

    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=_payload(ordinary.id))
    # Succeeds — because LoadTestServer.query.get(id) resolved the
    # LoadTestServer row at that id, never the Server row.
    assert resp.status_code == 201


def test_nonexistent_target_safely_rejected(client_as, db):
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=_payload(999999))
    assert resp.status_code == 400
    assert "Unknown or inactive" in resp.get_json()["error"]


def test_no_server_fallback_import_exists():
    """Static guarantee, not just a behavioral one: routes.py must not
    import the production Server model at all — there is nothing to
    accidentally fall back to."""
    import inspect

    import app.modules.index_tester.routes as routes_module
    source = inspect.getsource(routes_module)
    assert "from app.models.server import" not in source
    assert "models.server " not in source


def test_credentials_absent_from_list_servers_response(client_as, db):
    _make_load_test_server(db)
    resp = client_as(ToolRole.READONLY).get("/index-tester/api/servers")
    body = resp.get_data(as_text=True)
    assert "irrelevant" not in body  # the plaintext password used in this test
    assert "password" not in resp.get_json()[0]


def test_credentials_absent_from_run_detail_response(client_as, db):
    from app.models.load_test_run import LoadTestRun
    lt_server = _make_load_test_server(db)
    run = LoadTestRun(server_id=lt_server.id, database_name="testdb", table_name="orders",
                      engine="mysql", status="pending")
    db.session.add(run)
    db.session.commit()

    resp = client_as(ToolRole.READONLY).get(f"/index-tester/api/runs/{run.id}")
    body = resp.get_data(as_text=True)
    assert "irrelevant" not in body
