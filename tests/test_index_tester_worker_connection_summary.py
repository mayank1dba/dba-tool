"""
Phase 6b follow-up — aggregate connection auditing for Index Impact
Tester's load-test worker threads (load_runner.py::run_phase()).

Up to MAX_WORKER_THREADS=200 dml_worker threads plus 1 benchmark_worker
thread open one connection each per phase. This was explicitly left
uninstrumented in Phase 6b's Batch 4 (see
tests/test_db_connection_instrumentation_batch4.py's docstring) because
auditing each one individually would mean up to ~200 audit writes per
phase — a materially different volume/latency profile from every other
instrumented connection site in this app. This follow-up instead counts
every worker's connection outcome in memory (_ConnectionStats, a
lock-guarded aggregator with the same shape as the pre-existing _OpStats
class) and writes exactly ONE index_impact.worker_connections_summary
audit row per phase, after every worker thread has been joined.

These tests use a small, fast worker_count (connections=3) and a 1-second
phase duration so the suite doesn't slow down meaningfully — the
counting/aggregation logic exercised here does not depend on worker
count or phase length.
"""

import json
import threading
import time

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.load_test_server import LoadTestServer
from app.models.load_test_run import LoadTestRun
from app.modules.index_tester.load_runner import LoadRunner, _ConnectionStats, _ServerSnapshot
from app.modules.index_tester.schema_reader import ColumnInfo, SchemaReader


def _make_load_test_server(db, name_suffix="", port=39999):
    server = LoadTestServer(
        name=f"p6b-followup-server{name_suffix}", engine="mysql", hostname="127.0.0.1", port=port,
        username="nobody", database_name="testdb", max_connections=1000, environment="staging",
    )
    server.password = "SuperSecretWorkerPass@1"
    db.session.add(server)
    db.session.commit()
    return server


def _make_run(db, server, **overrides):
    defaults = dict(
        server_id=server.id, database_name="testdb", table_name="orders",
        engine="mysql", index_ddl="CREATE INDEX idx_x ON orders (status)",
        benchmark_query="", status="running",
        connections=3, duration_seconds=1, warmup_seconds=0,
        insert_mode="disabled", update_mode="disabled", delete_mode="disabled",
        select_mode="custom", select_query="SELECT 1", select_pct=100,
    )
    defaults.update(overrides)
    run = LoadTestRun(**defaults)
    db.session.add(run)
    db.session.commit()
    return run


def _fake_columns():
    return [ColumnInfo(name="id", data_type="int", is_primary_key=True)]


def _summary_rows_for(app, server_id):
    with app.app_context():
        return AuditLog.query.filter_by(
            event_type="index_impact.worker_connections_summary", target_id=str(server_id)).all()


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


class _FakeCursor:
    def execute(self, *a, **kw):
        pass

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


# ── _ConnectionStats (pure unit tests, no DB) ───────────────────────────

def test_connection_stats_aggregates_correctly_under_concurrent_access():
    stats = _ConnectionStats()
    threads = []

    def worker(i):
        stats.record_attempt()
        if i % 2 == 0:
            stats.record_success()
        else:
            stats.record_failure("timeout" if i % 4 == 1 else "connection_refused")

    for i in range(50):
        t = threading.Thread(target=worker, args=(i,))
        threads.append(t)
        t.start()
    for t in threads:
        t.join()

    snap = stats.snapshot()
    assert snap["attempted"] == 50
    assert snap["succeeded"] == 25
    assert snap["failed"] == 25
    assert sum(snap["failure_categories"].values()) == 25


def test_connection_stats_counter_overhead_is_negligible():
    """Measures the actual overhead of the in-memory lock-guarded
    counters that back the aggregate summary, directly addressing the
    'measure performance overhead of additional audit writes' requirement
    for the in-loop portion of the instrumentation (the one-time
    record_event() call per phase is a single write, already covered by
    every other audited-action test in this app; it is the per-connection
    counter increments, running once per worker thread, that needed their
    own overhead measurement)."""
    stats = _ConnectionStats()
    started = time.monotonic()
    for i in range(200):
        stats.record_attempt()
        if i % 10 == 0:
            stats.record_failure("timeout")
        else:
            stats.record_success()
    elapsed = time.monotonic() - started
    # 200 lock-guarded dict/int increments — generous bound, several
    # orders of magnitude below a single real connect() call's own
    # connect_timeout (seconds), which is what these counters sit beside.
    assert elapsed < 0.05, f"200 counter updates took {elapsed:.4f}s — unexpectedly slow"


# ── _record_worker_connection_summary (direct unit tests of the outcome/
#    detail logic, without spinning up real threads or waiting on a real
#    15s join timeout) ───────────────────────────────────────────────────

def test_summary_outcome_is_failure_when_no_worker_connects(app, db):
    server = _make_load_test_server(db, name_suffix="-allfail")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 0, "failed": 4, "failure_categories": {"connection_refused": 4}},
            workers_unresolved=0, workers_still_running=0, aborted=False,
            correlation_id="fixed-corr-1", actor_user_id=5, actor_username="dave",
        )
    rows = _summary_rows_for(app, server.id)
    assert len(rows) == 1
    assert rows[0].outcome == "failure"
    assert rows[0].correlation_id == "fixed-corr-1"
    assert rows[0].actor_username == "dave"
    detail = _detail(rows[0])
    assert detail["workers_attempted"] == 4
    assert detail["workers_succeeded"] == 0
    assert detail["workers_failed"] == 4
    assert detail["failure_categories"] == {"connection_refused": 4}
    assert detail["run_id"] == run.id
    assert detail["phase"] == "before"


def test_summary_outcome_is_success_when_all_workers_connect_cleanly(app, db):
    server = _make_load_test_server(db, name_suffix="-allok")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "after", "mysql",
            {"attempted": 4, "succeeded": 4, "failed": 0, "failure_categories": {}},
            workers_unresolved=0, workers_still_running=0, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    assert rows[0].outcome == "success"


def test_summary_outcome_is_partial_when_mixed_success_and_failure(app, db):
    server = _make_load_test_server(db, name_suffix="-mixed")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 2, "failed": 2, "failure_categories": {"timeout": 2}},
            workers_unresolved=0, workers_still_running=0, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    assert rows[0].outcome == "partial"


def test_summary_outcome_is_partial_when_aborted_even_if_all_succeeded(app, db):
    """A cancelled run must never be reported as a clean 'success' just
    because every worker that did connect, connected fine."""
    server = _make_load_test_server(db, name_suffix="-aborted")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 4, "failed": 0, "failure_categories": {}},
            workers_unresolved=0, workers_still_running=0, aborted=True,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    assert rows[0].outcome == "partial"
    assert _detail(rows[0])["aborted"] is True


def test_summary_outcome_is_partial_when_a_worker_has_an_unresolved_connection(app, db):
    """A worker thread that never finished joining (t.join(timeout=15)
    returned with the thread still alive) AND whose connection outcome
    was never resolved must also prevent a clean 'success' outcome --
    its own eventual outcome is simply unknown. Here attempted(4) ==
    succeeded(3) + failed(0) + unresolved(1), the invariant PART A asked
    to be verified."""
    server = _make_load_test_server(db, name_suffix="-unresolved")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 3, "failed": 0, "failure_categories": {}},
            workers_unresolved=1, workers_still_running=1, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    assert rows[0].outcome == "partial"
    detail = _detail(rows[0])
    assert detail["workers_unresolved"] == 1
    assert detail["workers_still_running"] == 1
    assert detail["workers_attempted"] == detail["workers_succeeded"] + detail["workers_failed"] + detail["workers_unresolved"]


def test_a_connected_worker_still_running_past_the_join_timeout_is_not_miscounted_as_unresolved(app, db):
    """PART A review item 1/3: a worker that already connected
    successfully and is simply still busy running DML ops past the join
    timeout must count toward workers_still_running (for lifecycle
    visibility) but NOT toward workers_unresolved (its connection outcome
    is already known -- it's already in `succeeded`). Before this fix,
    a single `workers_outstanding` counter conflated the two, which would
    have broken `attempted == succeeded + failed + unresolved` for
    exactly this (the single most common) still-running scenario."""
    server = _make_load_test_server(db, name_suffix="-stillrunning")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 4, "failed": 0, "failure_categories": {}},
            workers_unresolved=0, workers_still_running=2, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    detail = _detail(rows[0])
    assert rows[0].outcome == "partial"  # still running past the deadline is never a clean "success"
    assert detail["workers_unresolved"] == 0
    assert detail["workers_still_running"] == 2
    assert detail["workers_attempted"] == detail["workers_succeeded"] + detail["workers_failed"] + detail["workers_unresolved"]


def test_a_row_construction_failure_never_propagates_into_run_phase(app, db, monkeypatch, caplog):
    """PART A review item 2: record_event()'s own try/except only covers
    the db.session.commit() call -- row CONSTRUCTION (tier_for_event()/
    _build_detail(), inside _make_row(), called BEFORE that try/except
    even starts) was previously unprotected at this call site. Simulating
    an unexpected failure there (a future typo'd/unlisted event_type,
    or any other construction-time bug) must still never raise back into
    the caller -- the load-test's own result must never be destroyed by
    an audit bookkeeping problem."""
    import app.services.audit_service as audit_service_module
    monkeypatch.setattr(audit_service_module, "tier_for_event",
                        lambda event_type: (_ for _ in ()).throw(RuntimeError("simulated construction failure")))

    server = _make_load_test_server(db, name_suffix="-ctorfail")
    run = _make_run(db, server)
    with app.app_context():
        import logging
        with caplog.at_level(logging.ERROR):
            LoadRunner()._record_worker_connection_summary(  # must not raise
                run, server, "before", "mysql",
                {"attempted": 4, "succeeded": 4, "failed": 0, "failure_categories": {}},
                workers_unresolved=0, workers_still_running=0, aborted=False,
                correlation_id=None, actor_user_id=None, actor_username=None,
            )
    assert any("worker_connections_summary" in r.message for r in caplog.records)
    # No row was written (construction failed before anything could be
    # added to the session), but critically: nothing raised.
    assert _summary_rows_for(app, server.id) == []


def test_no_summary_event_when_no_workers_were_ever_spawned(app, db):
    """If run_phase() never reaches the worker-thread section at all
    (e.g. the schema read failed first), attempted stays 0 and no
    worker_connections_summary row should ever be written for that
    phase -- there is nothing to report."""
    server = _make_load_test_server(db, name_suffix="-nospawn")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 0, "succeeded": 0, "failed": 0, "failure_categories": {}},
            workers_unresolved=0, workers_still_running=0, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    assert _summary_rows_for(app, server.id) == []


def test_no_credentials_leak_in_worker_connection_summary(app, db):
    server = _make_load_test_server(db, name_suffix="-nocreds")
    run = _make_run(db, server)
    with app.app_context():
        LoadRunner()._record_worker_connection_summary(
            run, server, "before", "mysql",
            {"attempted": 4, "succeeded": 0, "failed": 4, "failure_categories": {"auth_failed": 4}},
            workers_unresolved=0, workers_still_running=0, aborted=False,
            correlation_id=None, actor_user_id=None, actor_username=None,
        )
    rows = _summary_rows_for(app, server.id)
    assert "SuperSecretWorkerPass" not in (rows[0].detail or "")
    assert "nobody" not in (rows[0].detail or "")


# ── Full run_phase() integration — real worker threads, real joins,
#    mocked schema read (no network needed for the one-shot schema
#    query) and mocked/real connects depending on the scenario ─────────

def test_run_phase_against_unreachable_server_records_one_failure_summary(app, db, monkeypatch):
    """Real pymysql connect attempts against an unreachable address (no
    mocking of _connect itself) — proves the full, real worker-thread
    path (not just the unit-tested helper above) produces exactly one
    summary row with every worker counted as failed."""
    monkeypatch.setattr(SchemaReader, "read_mysql", lambda self, *a, **kw: _fake_columns())
    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-realfail")
        run = _make_run(db, server)
        run_id, server_id = run.id, server.id

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        result = LoadRunner().run_phase(run, "before")
        assert result.error is None

    rows = _summary_rows_for(app, server_id)
    assert len(rows) == 1
    detail = _detail(rows[0])
    assert rows[0].outcome == "failure"
    assert detail["workers_attempted"] == 4  # 3 dml_worker + 1 benchmark_worker
    assert detail["workers_succeeded"] == 0
    assert detail["workers_failed"] == 4
    # The real, specific category (connection refused), not the generic
    # "connection_error" fallback that masked it before the _ServerSnapshot
    # id/name fix (see test_connect_with_a_server_snapshot_* below).
    assert detail["failure_categories"] == {"connection_refused": 4}
    assert "SuperSecretWorkerPass" not in (rows[0].detail or "")


def test_run_phase_with_mixed_connect_outcomes_records_partial_summary(app, db, monkeypatch):
    """Mocks LoadRunner._connect itself to control exactly which worker
    connections succeed vs fail, proving the real dml_worker/
    benchmark_worker code paths attribute outcomes correctly and that
    run_phase's own returned PhaseResult (ops/timeline/error) is
    unaffected by the instrumentation -- it still reflects exactly what
    the (mocked) connections actually did."""
    monkeypatch.setattr(SchemaReader, "read_mysql", lambda self, *a, **kw: _fake_columns())

    call_count = {"n": 0}
    lock = threading.Lock()

    def fake_connect(self, server, database=None, for_ddl=False, **kw):
        with lock:
            call_count["n"] += 1
            n = call_count["n"]
        if n <= 2:
            return _FakeConn()
        raise RuntimeError(f"Access denied for user '{server.username}'@'localhost' (using password: YES)")

    monkeypatch.setattr(LoadRunner, "_connect", fake_connect)

    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-mixedreal")
        run = _make_run(db, server)
        run_id, server_id = run.id, server.id

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        result = LoadRunner().run_phase(run, "after")
        assert result.error is None
        assert result.aborted is False

    rows = _summary_rows_for(app, server_id)
    assert len(rows) == 1
    detail = _detail(rows[0])
    assert rows[0].outcome == "partial"
    assert detail["workers_attempted"] == 4
    assert detail["workers_succeeded"] == 2
    assert detail["workers_failed"] == 2
    # The exception message deliberately contains the username and a
    # using-password flag (a realistic driver-style message) but never
    # the actual password -- classify_connection_error only ever stores
    # the coarse category, never this message itself.
    assert "nobody" not in (rows[0].detail or "")
    assert "password" not in json.dumps(detail).lower() or "using password" not in (rows[0].detail or "")


def test_run_phase_aborted_mid_flight_still_records_summary_with_aborted_true(app, db, monkeypatch):
    monkeypatch.setattr(SchemaReader, "read_mysql", lambda self, *a, **kw: _fake_columns())
    monkeypatch.setattr(LoadRunner, "_connect", lambda self, server, database=None, for_ddl=False, **kw: _FakeConn())

    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-abortreal")
        run = _make_run(db, server, duration_seconds=30)  # long enough that the abort, not the deadline, ends it
        run_id, server_id = run.id, server.id

    abort_event = threading.Event()
    abort_event.set()  # already cancelled before run_phase even starts its wait loop

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        result = LoadRunner().run_phase(run, "before", abort_event=abort_event)
        assert result.aborted is True

    rows = _summary_rows_for(app, server_id)
    assert len(rows) == 1
    assert rows[0].outcome == "partial"
    assert _detail(rows[0])["aborted"] is True
    # Every worker still got to attempt (and, with the mocked connect,
    # succeed at) its own connection before noticing abort_event -- the
    # cancellation did not prevent accurate counting of what already
    # happened.
    assert _detail(rows[0])["workers_attempted"] == 4
    assert _detail(rows[0])["workers_succeeded"] == 4


def test_connect_with_a_server_snapshot_does_not_crash_on_a_real_successful_connect(app, db, monkeypatch):
    """Regression test for a real defect caught via this follow-up's own
    live-Postgres verification: _ServerSnapshot (what dml_worker/
    benchmark_worker actually pass to _connect) previously had no `id`
    field, and audited_connection() did a direct (non-getattr) `server.id`
    access on BOTH its success and failure paths -- so a worker thread
    whose REAL connect() call succeeded still crashed with AttributeError
    while the `with audited_connection(...):` block was exiting, meaning
    _connect() never reached its own `return conn` line and the worker
    never got to run a single DML op, even against a perfectly reachable
    target. This test mocks pymysql.connect itself (not LoadRunner._connect,
    and not audited_connection) so the REAL audited_connection code path
    runs end to end against a REAL _ServerSnapshot instance."""
    import pymysql
    fake_conn = _FakeConn()
    monkeypatch.setattr(pymysql, "connect", lambda *a, **kw: fake_conn)

    snapshot = _ServerSnapshot(
        id=42, name="snapshot-server", engine="mysql", hostname="127.0.0.1", port=39999,
        username="nobody", password="irrelevant", database_name="testdb", max_connections=1000,
    )
    with app.app_context():
        conn = LoadRunner()._connect(snapshot, database="testdb")
        assert conn is fake_conn  # _connect actually returned -- did not crash on exit

        rows = AuditLog.query.filter_by(event_type="db_connection.success", target_id="42").all()
        assert len(rows) == 1
        assert _detail(rows[0])["operation_category"] == "index_impact_test"


def test_connect_with_a_server_snapshot_reports_the_real_failure_category_not_a_crash(app, db):
    """Same defect, failure side: before the fix, the recorded
    error_category for every real worker-thread connection failure was
    the generic 'connection_error' fallback (the AttributeError's own
    category), never the true category from the actual exception. A real
    connection-refused error against an unreachable address must now be
    classified correctly."""
    snapshot = _ServerSnapshot(
        id=43, name="snapshot-server-2", engine="mysql", hostname="127.0.0.1", port=39999,
        username="nobody", password="irrelevant", database_name="testdb", max_connections=1000,
    )
    with app.app_context():
        try:
            LoadRunner()._connect(snapshot, database="testdb")
        except Exception:
            pass  # a real connection-refused error is expected here

        rows = AuditLog.query.filter_by(event_type="db_connection.failure", target_id="43").all()
        assert len(rows) == 1
        # The true category (pymysql maps ECONNREFUSED to error 2003 ->
        # "connection_refused") -- NOT the generic "connection_error"
        # fallback that masked it before this fix.
        assert _detail(rows[0])["error_category"] == "connection_refused"


def test_instrumentation_does_not_alter_phase_result_shape(app, db, monkeypatch):
    """Direct regression check for 'audit instrumentation must not alter
    existing customer database operation outcomes': the returned
    PhaseResult's own fields (error, aborted, select/benchmark summaries)
    must be exactly what the (mocked) underlying operations actually
    did, with no interference from the connection-counting wrapper."""
    monkeypatch.setattr(SchemaReader, "read_mysql", lambda self, *a, **kw: _fake_columns())
    monkeypatch.setattr(LoadRunner, "_connect", lambda self, server, database=None, for_ddl=False, **kw: _FakeConn())

    with app.app_context():
        server = _make_load_test_server(db, name_suffix="-shape")
        run = _make_run(db, server)
        run_id = run.id

    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        result = LoadRunner().run_phase(run, "before")

    assert result.error is None
    assert result.aborted is False
    assert result.select is not None
    assert result.select["ops_total"] > 0
