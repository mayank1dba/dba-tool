"""
Index-lifecycle / acknowledgement regression tests for Index Impact
Tester (Security Change Set 03).

The review found real CREATE INDEX/createIndex execution with no DROP
INDEX rollback. Per the task's explicit instruction, no automatic
rollback was added (that could itself be destructive) — instead, the
already-true "index is created and retained" behavior is now made an
explicit, server-side-enforced choice: /api/start requires
`acknowledge_index_creation: true` in the request body, checked in
_validate_start_payload (routes.py) before a LoadTestRun row is even
created. A client-side confirm()/checkbox alone would not be sufficient
(see app/static/js/index_tester.js's own comment on this) — every test
here goes through the real Flask route, never just the frontend.
"""

import app.modules.index_tester.load_runner as load_runner_module
import app.modules.index_tester.routes as routes_module
from app.models.load_test_run import LoadTestRun
from app.models.load_test_server import LoadTestServer
from app.models.tool_user import ToolRole


def _make_load_test_server(db):
    server = LoadTestServer(
        name="lt-ack-test", engine="mysql", hostname="127.0.0.1", port=39999,
        username="nobody", database_name="testdb", max_connections=1000,
        environment="staging",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _payload(server_id, **overrides):
    base = {
        "server_id": server_id, "database_name": "testdb", "table_name": "orders",
        "connections": 5, "duration_seconds": 60,
        "index_ddl": "CREATE INDEX idx_orders_status ON orders (status)",
        "acknowledge_index_creation": True,
        "insert_mode": "disabled", "update_mode": "disabled",
        "delete_mode": "disabled", "select_mode": "disabled",
    }
    base.update(overrides)
    return base


def _no_op_thread(monkeypatch):
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())


def test_missing_acknowledgement_rejected(client_as, db):
    server = _make_load_test_server(db)
    payload = _payload(server.id)
    del payload["acknowledge_index_creation"]
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=payload)
    assert resp.status_code == 400
    assert "acknowledge_index_creation" in resp.get_json()["error"]


def test_false_acknowledgement_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, acknowledge_index_creation=False))
    assert resp.status_code == 400
    assert "acknowledge_index_creation" in resp.get_json()["error"]


def test_truthy_but_non_boolean_acknowledgement_rejected(client_as, db):
    # Strict `is True` check — a string "true" must not slip through a
    # looser truthiness check.
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, acknowledge_index_creation="true"))
    assert resp.status_code == 400


def test_missing_acknowledgement_creates_no_run_row(client_as, db):
    server = _make_load_test_server(db)
    before = LoadTestRun.query.count()
    payload = _payload(server.id)
    del payload["acknowledge_index_creation"]
    client_as(ToolRole.DBA).post("/index-tester/api/start", json=payload)
    assert LoadTestRun.query.count() == before


def test_missing_acknowledgement_never_calls_create_index(client_as, db, monkeypatch):
    calls = []
    monkeypatch.setattr(load_runner_module.LoadRunner, "create_index",
                        lambda self, run: calls.append(1))
    server = _make_load_test_server(db)
    payload = _payload(server.id)
    del payload["acknowledge_index_creation"]
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=payload)
    assert resp.status_code == 400
    assert calls == []


def test_valid_acknowledgement_and_authorized_role_reaches_mocked_creation(client_as, db, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post("/index-tester/api/start", json=_payload(server.id))
    assert resp.status_code == 201
    run_id = resp.get_json()["run_id"]

    # Now actually exercise create_index() directly (mocked connection),
    # simulating what the background thread would have done, to prove the
    # acknowledged+authorized path really does reach it — without opening
    # any real connection.
    import app.modules.index_tester.load_runner as lr

    class _FakeCursor:
        def execute(self, *a, **kw):
            pass
        def fetchone(self):
            return None
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()
        def commit(self):
            pass
        def close(self):
            pass

    run = LoadTestRun.query.get(run_id)
    # Phase 6b added optional operation_category/correlation_id/actor_*
    # kwargs to the real _connect() for connection-audit instrumentation
    # (see app/services/db_connection_audit.py) -- this mock accepts and
    # ignores them via **kw, same as it already did for for_ddl.
    monkeypatch.setattr(lr.LoadRunner, "_connect",
                        lambda self, server, database=None, for_ddl=False, **kw: _FakeConn())
    success, build_seconds, size_mb, error = lr.LoadRunner().create_index(run)
    assert success is True
    assert error is None


def test_db_error_during_create_index_does_not_leak_traceback_or_credentials(client_as, db, monkeypatch):
    import app.modules.index_tester.load_runner as lr

    server = _make_load_test_server(db)
    run = LoadTestRun(server_id=server.id, database_name="testdb", table_name="orders",
                      engine="mysql", index_ddl="CREATE INDEX idx_x ON orders (status)",
                      status="running")
    db.session.add(run)
    db.session.commit()

    # A realistic driver-style failure message — real pymysql/psycopg2
    # connection errors report the username and a using-password flag,
    # never the literal password value.
    def boom(self, server, database=None, for_ddl=False):
        raise RuntimeError(
            f"Access denied for user '{server.username}'@'localhost' (using password: YES)")

    monkeypatch.setattr(lr.LoadRunner, "_connect", boom)
    success, build_seconds, size_mb, error = lr.LoadRunner().create_index(run)
    assert success is False
    assert "Traceback" not in error
    assert "File \"" not in error
    assert server.password not in error  # "irrelevant" (this test's plaintext password) never appears
