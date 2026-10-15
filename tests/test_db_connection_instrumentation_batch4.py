"""
Phase 6b Batch 4 — connection instrumentation wired into Index Impact
Tester: test_connection, create_index, get_explain, and schema_reader.py
(read_mysql/read_postgresql/read_mongodb). All point at an unreachable
address, same convention as Batches 1-3.

The per-worker-thread connections inside load_runner.py's run_phase()
(dml_worker/benchmark_worker, up to MAX_WORKER_THREADS=200 of them per
phase) were deliberately left uninstrumented in this batch (audit-write
volume/burst risk, not a correctness concern) and are instead covered by
the Phase 6b follow-up's aggregate-auditing tests in
tests/test_index_tester_worker_connection_summary.py.
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.load_test_server import LoadTestServer
from app.models.load_test_run import LoadTestRun
from app.models.tool_user import ToolRole


def _make_load_test_server(db, name_suffix="", port=39999):
    server = LoadTestServer(
        name=f"p6b-batch4-server{name_suffix}", engine="mysql", hostname="127.0.0.1", port=port,
        username="nobody", database_name="testdb", max_connections=1000, environment="staging",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _make_run(db, server, engine="mysql"):
    run = LoadTestRun(
        server_id=server.id, database_name="testdb", table_name="orders",
        engine=engine, index_ddl="CREATE INDEX idx_x ON orders (status)",
        benchmark_query="", status="running",
    )
    db.session.add(run)
    db.session.commit()
    return run


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


def _failures_for(app, server_id):
    with app.app_context():
        return AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server_id)).all()


# ── test_connection (sync route) ───────────────────────────────────────

def test_test_connection_records_failure_with_correct_category(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        server = _make_load_test_server(db)
        server_id = server.id

    rv = admin.post(f"/index-tester/api/servers/{server_id}/test-conn")
    assert rv.status_code == 200
    assert rv.get_json()["success"] is False

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    detail = _detail(rows[0])
    assert detail["engine"] == "mysql"
    assert detail["operation_category"] == "index_test_connection_check"
    assert "irrelevant" not in (rows[0].detail or "")


def test_test_connection_actor_resolves_from_the_real_request(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-actor")
        server_id = server.id
    admin.post(f"/index-tester/api/servers/{server_id}/test-conn")
    rows = _failures_for(app, server_id)
    assert rows[0].actor_username is not None


# ── create_index / get_explain (called directly, mirroring what the
#    background thread does, without actually spawning a real thread) ──

def test_create_index_records_failure_with_explicit_correlation_id(app, db):
    """Proves the background-thread pass-through works: calling
    create_index() with an explicit correlation_id (exactly as
    _execute_run's thread does, never via flask.g) produces an audit row
    carrying THAT exact id -- not a randomly auto-generated one, which
    is what would happen if the explicit value were silently ignored."""
    from app.modules.index_tester.load_runner import LoadRunner
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-createidx")
        run = _make_run(db, server)
        run_id, server_id = run.id, server.id

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        LoadRunner().create_index(run, correlation_id="fixed-thread-correlation-id",
                                  actor_user_id=7, actor_username="alice")

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert rows[0].correlation_id == "fixed-thread-correlation-id"
    assert rows[0].actor_user_id == 7
    assert rows[0].actor_username == "alice"
    assert _detail(rows[0])["operation_category"] == "index_impact_test"


def test_get_explain_records_failure_with_explicit_correlation_id(app, db):
    from app.modules.index_tester.load_runner import LoadRunner
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-explain")
        server_id = server.id

    with app.app_context():
        server = LoadTestServer.query.get(server_id)
        LoadRunner().get_explain(server, "SELECT 1", database="testdb",
                                 correlation_id="fixed-explain-correlation-id",
                                 actor_user_id=9, actor_username="bob")

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert rows[0].correlation_id == "fixed-explain-correlation-id"
    assert rows[0].actor_username == "bob"


# ── schema_reader.py (used by BOTH a sync route and the background
#    thread via run_phase -> _read_columns) ───────────────────────────

def test_schema_reader_mysql_records_failure(app, db):
    """read_mysql re-raises by design (see schema_reader.py's module
    docstring -- unlike checks.py's swallow-and-report pattern)."""
    import pytest
    from app.modules.index_tester.schema_reader import SchemaReader
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-schema-mysql")
        server_id = server.id
        with pytest.raises(Exception):
            SchemaReader().read_mysql(server, "testdb", "orders")

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "index_test_schema_read"


def test_schema_reader_postgresql_records_failure(app, db):
    import pytest
    from app.modules.index_tester.schema_reader import SchemaReader
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-schema-pg")
        server.engine = "postgresql"
        _db.session.commit()
        server_id = server.id
        with pytest.raises(Exception):
            SchemaReader().read_postgresql(server, "testdb", "orders")

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "postgresql"


def test_schema_reader_mongodb_records_failure(app, db):
    import pytest
    from app.modules.index_tester.schema_reader import SchemaReader
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-schema-mongo")
        server.engine = "mongodb"
        _db.session.commit()
        server_id = server.id
        with pytest.raises(Exception):
            SchemaReader().read_mongodb(server, "testdb", "orders")

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mongodb"


def test_run_phase_schema_read_failure_carries_explicit_correlation_id(app, db):
    """run_phase()'s own first step (_read_columns) is the ONE connect
    inside it that IS instrumented in this batch -- confirms the
    correlation_id threaded all the way from run_phase's own signature
    down through _read_columns into schema_reader."""
    from app.modules.index_tester.load_runner import LoadRunner
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-runphase")
        run = _make_run(db, server)
        run_id, server_id = run.id, server.id

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        result = LoadRunner().run_phase(run, "before", correlation_id="fixed-runphase-correlation-id",
                                        actor_user_id=3, actor_username="carol")
        assert result.error  # schema read failed -- expected for an unreachable server

    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert rows[0].correlation_id == "fixed-runphase-correlation-id"
    assert rows[0].actor_username == "carol"


# ── No credential leakage ───────────────────────────────────────────────

def test_no_credentials_leak_across_index_tester_sites(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-nocreds4")
        server_id = server.id
    admin.post(f"/index-tester/api/servers/{server_id}/test-conn")
    rows = _failures_for(app, server_id)
    assert len(rows) == 1
    assert "irrelevant" not in (rows[0].detail or "")
    assert "nobody" not in (rows[0].detail or "")
