"""
Index Impact Tester — load runner.

Drives a mixed INSERT/UPDATE/DELETE/SELECT workload against a target
table/collection on a dedicated LoadTestServer, before and after creating
a candidate index, so the two phases can be compared. This is the "basic
version" called for by the implementation plan — a thread-per-connection
design using stdlib `concurrent.futures`, not a full async/multi-process
engine. See MAX_WORKER_THREADS below for why real concurrency is capped
well below whatever `run.connections` requests.

Threading model: worker threads only ever do raw engine I/O (pymysql/
psycopg2/pymongo) and append latencies to a lock-guarded `_PhaseState` —
they never touch the Flask-SQLAlchemy session, which isn't safe to use
from multiple threads. The thread that calls run_phase() is the only one
that ever reads `LoadTestRun`/writes progress back to it, waking every
SNAPSHOT_INTERVAL_SECONDS to snapshot stats and commit — callers (e.g.
routes.py's background run thread) must have an app context active
around this call for that commit to work.

The benchmark_query is deliberately NOT part of the INSERT/UPDATE/DELETE/
SELECT weighted mix — it is the DBA's specific query of interest, and runs
on its own dedicated thread throughout the phase so its latency
distribution is measured cleanly, unmixed with the general DML load.
"""

import json
import logging
import random
import statistics
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from app.extensions import db
from app.modules.index_tester.data_generator import DataGenerator
from app.modules.index_tester.schema_reader import SchemaReader

logger = logging.getLogger(__name__)

OP_TYPES = ("insert", "update", "delete", "select")

# Hard safety ceiling on real OS threads/connections this thread-per-
# connection implementation will actually open, regardless of how many
# "connections" the run config requests (up to 40,000 per the UI) — a
# future async/multi-process load engine can raise this; this basic
# version must not be able to fork thousands of threads on a shared host.
MAX_WORKER_THREADS = 200
SNAPSHOT_INTERVAL_SECONDS = 5


@dataclass
class _OpStats:
    """Lock-guarded latency collector for one op type, shared across
    worker threads."""
    latencies_ms: list = field(default_factory=list)
    ops_total: int = 0
    _window: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, ms: float) -> None:
        with self._lock:
            self.latencies_ms.append(ms)
            self.ops_total += 1

    def snapshot_and_reset_window(self):
        """Returns (ops_since_last_snapshot, avg_ms_since_last_snapshot)
        without discarding the full history used for final percentiles —
        only the "since last snapshot" window used for the 5s timeline
        and live ops/s is reset."""
        with self._lock:
            window, self._window = self._window, []
            return len(window), (round(statistics.mean(window), 3) if window else None)

    def track_window(self, ms: float) -> None:
        with self._lock:
            self._window.append(ms)

    def cumulative_avg(self) -> Optional[float]:
        """Average across the whole phase so far (not just the last
        snapshot window) — what the status endpoint's partial_comparison
        needs to compare against the other phase's finalized average."""
        with self._lock:
            return round(statistics.mean(self.latencies_ms), 3) if self.latencies_ms else None

    def summarize(self, duration_seconds: float) -> Optional[dict]:
        with self._lock:
            if not self.latencies_ms:
                return None
            sorted_lat = sorted(self.latencies_ms)

            def pct(p):
                idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * p))
                return round(sorted_lat[idx], 3)

            return {
                "avg_ms": round(statistics.mean(self.latencies_ms), 3),
                "p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99),
                "ops_total": self.ops_total,
                "ops_per_sec": round(self.ops_total / duration_seconds, 2) if duration_seconds else 0,
            }


@dataclass
class _ConnectionStats:
    """Lock-guarded aggregate connection outcome counter shared across
    worker threads within ONE phase -- Phase 6b follow-up. Deliberately
    in-memory only: nothing here ever touches db.session or writes an
    audit row itself. run_phase() reads one snapshot() of this AFTER all
    worker threads have been joined and writes exactly ONE
    index_impact.worker_connections_summary audit row for the whole
    phase, never one row per worker connection -- see this module's
    docstring and the Phase 6b report for why up to MAX_WORKER_THREADS=200
    per-connection audit rows would be the wrong shape (audit-write
    volume burst, explicitly flagged and left unwired until this
    follow-up).

    `attempted` is incremented at the moment a worker BEGINS its connect
    call, before the call itself returns -- so a worker whose connect is
    still in flight when the phase ends (see run_phase()'s join-timeout
    handling) is still counted as attempted, distinguishing "we don't
    know the outcome yet" from "this worker was never asked to connect"."""
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    failure_categories: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record_attempt(self) -> None:
        with self._lock:
            self.attempted += 1

    def record_success(self) -> None:
        with self._lock:
            self.succeeded += 1

    def record_failure(self, category: str) -> None:
        with self._lock:
            self.failed += 1
            self.failure_categories[category] = self.failure_categories.get(category, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "attempted": self.attempted, "succeeded": self.succeeded,
                "failed": self.failed, "failure_categories": dict(self.failure_categories),
            }


@dataclass
class _ServerSnapshot:
    """Plain (non-ORM) copy of everything a worker thread needs from a
    LoadTestServer. Workers must NEVER touch the ORM object directly —
    see run_phase()'s module-level docstring for why: the calling
    thread's periodic db.session.commit() expires ORM objects by
    default, and any attribute access on an expired object triggers a
    lazy DB reload that requires Flask app context — which a plain
    threading.Thread never has. This bit real: every op in every worker
    thread failed with "Working outside of application context" the
    moment the first progress commit happened.

    `id`/`name`: added as part of the Phase 6b follow-up -- audited_
    connection() (app/services/db_connection_audit.py) unconditionally
    reads `server.id` (a direct attribute access, not getattr) on both
    its success and failure paths. Before this fix, every worker-thread
    connection -- success OR failure -- raised
    AttributeError("'_ServerSnapshot' object has no attribute 'id'")
    from INSIDE audited_connection's context-manager exit: on a real
    failure this masked the true error category (observed directly
    against the real dev Postgres DB: the recorded category was the
    generic 'connection_error' fallback, never the actual
    'connection_refused'), and on a real SUCCESS it was worse -- the
    AttributeError fired while the `with audited_connection(...):` block
    was exiting cleanly, which meant `_connect()` never reached its own
    `return conn` line at all, so a worker thread that successfully
    connected to a reachable target still never got to use that
    connection or run a single DML op. This was a real, silent defect
    from Phase 6b Batch 4, not something intentionally scoped as
    'best-effort' -- found via this follow-up's own live-Postgres
    verification, not by any of Batch 4's tests (which, by the same
    unreachable-address convention every batch uses, never exercised a
    worker thread's SUCCESS path)."""
    id: int
    name: str
    engine: str
    hostname: str
    port: int
    username: str
    password: str
    database_name: str
    max_connections: int


@dataclass
class _RunSnapshot:
    """Plain (non-ORM) copy of everything a worker thread needs from a
    LoadTestRun — same rationale as _ServerSnapshot."""
    id: int
    table_name: str
    database_name: str
    benchmark_query: Optional[str]
    insert_mode: str
    insert_query: Optional[str]
    update_mode: str
    update_query: Optional[str]
    delete_mode: str
    delete_query: Optional[str]
    select_mode: str
    select_query: Optional[str]

    @classmethod
    def from_run(cls, run):
        return cls(
            id=run.id, table_name=run.table_name, database_name=run.database_name,
            benchmark_query=run.benchmark_query,
            insert_mode=run.insert_mode, insert_query=run.insert_query,
            update_mode=run.update_mode, update_query=run.update_query,
            delete_mode=run.delete_mode, delete_query=run.delete_query,
            select_mode=run.select_mode, select_query=run.select_query,
        )


@dataclass
class PhaseResult:
    insert: Optional[dict] = None
    update: Optional[dict] = None
    delete: Optional[dict] = None
    select: Optional[dict] = None
    benchmark: Optional[dict] = None
    timeline: list = field(default_factory=list)
    aborted: bool = False
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "insert": self.insert, "update": self.update, "delete": self.delete,
            "select": self.select, "benchmark": self.benchmark,
            "timeline": self.timeline, "aborted": self.aborted, "error": self.error,
        }


class LoadRunner:
    """One instance per run — holds no cross-run state, so multiple runs
    can execute concurrently in separate background threads safely."""

    def __init__(self):
        self.schema_reader = SchemaReader()
        self.data_generator = DataGenerator()

    # ── connections ──────────────────────────────────────────────────────

    def test_connection(self, server, database: str = None):
        """Returns (success, message) — a one-shot connect-and-disconnect,
        never raises. Used by the Setup page's "Test connection" button;
        never runs any load."""
        conn = None
        try:
            conn = self._connect(server, database=database, operation_category="index_test_connection_check")
            if server.engine == "mongodb":
                conn.admin.command("ping")
            else:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            return True, "Connection successful."
        except Exception as exc:  # noqa: BLE001
            logger.warning("test_connection failed for server %s: %s", server.name, exc)
            return False, str(exc)
        finally:
            if conn:
                conn.close()

    def _connect(self, server, database: str = None, for_ddl: bool = False,
                operation_category: str = "index_impact_test",
                correlation_id: str | None = None,
                actor_user_id: int | None = None, actor_username: str | None = None,
                audit_connection: bool = True):
        """`database` is the actual target database to connect to — the
        caller should pass the *run's* database_name, not just rely on
        server.database_name (that's only a fallback, e.g. for a "test
        connection" check that doesn't target any specific run).

        correlation_id/actor_user_id/actor_username: explicit pass-
        through for callers running inside the background thread
        _execute_run spawns (app/modules/index_tester/routes.py) --
        flask.g/request do not exist there, so these must be captured by
        the route handler while still in a real request and threaded
        down through run_phase/create_index/get_explain into here,
        exactly like that thread already receives `app` itself
        explicitly. None (the default) falls back to
        record_event()'s own auto-resolution, correct for test_connection
        (always called synchronously from a real request).

        audit_connection: when True (the default -- unchanged behavior
        for every pre-existing caller: test_connection/create_index/
        get_explain, all of which run on a thread that genuinely has a
        Flask app context), wraps the connect with audited_connection()
        exactly as before. Must be False for dml_worker/benchmark_worker
        (run_phase()'s own per-worker-thread callers) -- a REAL, found-
        via-live-verification defect: audited_connection() ultimately
        calls record_event(), which touches db.session, which requires
        an app context -- and worker threads NEVER have one (see
        _ServerSnapshot's own docstring: "any attribute access on an
        expired object triggers a lazy DB reload that requires Flask app
        context -- which a plain threading.Thread never has"). Before
        this was understood, EVERY worker-thread connection -- success
        or failure -- crashed inside audited_connection's context-manager
        exit (first observed as an AttributeError from a missing
        _ServerSnapshot.id field; fixing that only exposed the deeper
        "Working outside of application context" RuntimeError
        underneath), meaning _connect() never reached its own `return
        conn` and a worker thread could never run a single DML op, even
        against a perfectly reachable target, since Batch 4 shipped. The
        fix is architectural, not cosmetic: worker-thread connections
        must never attempt a per-connection audit write at all -- their
        outcomes are counted in memory instead (_ConnectionStats) and
        reported as ONE aggregate event per phase by the calling thread,
        which DOES have app context (see run_phase()'s own
        _record_worker_connection_summary call)."""
        from contextlib import nullcontext
        from app.services.db_connection_audit import audited_connection

        def _audit_ctx(engine_label: str):
            if not audit_connection:
                return nullcontext()
            return audited_connection(server, engine_label, operation_category,
                                      correlation_id=correlation_id,
                                      actor_user_id=actor_user_id, actor_username=actor_username)

        database = database or server.database_name
        if server.engine in ("mysql", "mariadb"):
            import pymysql
            with _audit_ctx(server.engine):
                conn = pymysql.connect(
                    host=server.hostname, port=server.port, user=server.username,
                    password=server.password, database=database,
                    connect_timeout=10, read_timeout=30, write_timeout=30,
                )
            return conn
        if server.engine == "postgresql":
            import psycopg2
            with _audit_ctx("postgresql"):
                conn = psycopg2.connect(
                    host=server.hostname, port=server.port, user=server.username,
                    password=server.password, dbname=database, connect_timeout=10,
                )
            if for_ddl:
                conn.autocommit = True
            return conn
        if server.engine == "mongodb":
            from pymongo import MongoClient
            # MongoClient(...) is lazy -- a dedicated ping (same already-
            # open socket, not a second connection) confirms liveness
            # centrally here so every one of this method's several
            # callers gets a correctly-timed "success" without each
            # needing its own forcing call. This ping is NOT auditing --
            # it runs regardless of audit_connection, same as before.
            with _audit_ctx("mongodb"):
                client = MongoClient(
                    host=server.hostname, port=server.port,
                    username=server.username or None, password=server.password or None,
                    serverSelectionTimeoutMS=10000, connectTimeoutMS=10000, directConnection=True,
                )
                client.admin.command("ping")
            return client
        raise ValueError(f"Unsupported engine: {server.engine}")

    # ── single-operation execution ──────────────────────────────────────

    def _execute_sql_op(self, op_type, run, columns, conn) -> float:
        mode = getattr(run, f"{op_type}_mode")
        custom_query = getattr(run, f"{op_type}_query")

        if mode == "custom" and custom_query:
            sql = custom_query
            placeholder_count = sql.count("%s")
            params = [self.data_generator.generate_value(random.choice(columns))
                      for _ in range(placeholder_count)]
        else:
            sql, params = getattr(self.data_generator, f"generate_{op_type}")(run.table_name, columns)

        started = time.monotonic()
        with conn.cursor() as cur:
            cur.execute(sql, params)
        if not getattr(conn, "autocommit", False):
            conn.commit()
        return (time.monotonic() - started) * 1000

    def _execute_mongo_op(self, op_type, run, columns, client) -> Optional[float]:
        mode = getattr(run, f"{op_type}_mode")
        if mode == "custom":
            logger.warning("Custom-mode Mongo ops are not supported in this version of "
                            "the load runner (run %s, op %s) — skipping.", run.id, op_type)
            return None

        coll = client[run.database_name][run.table_name]
        started = time.monotonic()

        if op_type == "insert":
            doc = {c.name: self.data_generator.generate_value(c)
                   for c in columns if not c.is_primary_key}
            coll.insert_one(doc)
        elif op_type == "update":
            target = next((c for c in columns if not c.is_primary_key), columns[0])
            coll.update_one({}, {"$set": {target.name: self.data_generator.generate_value(target)}})
        elif op_type == "delete":
            date_col = next((c for c in columns if c.data_type == "date"), None)
            if date_col:
                cutoff = datetime.utcnow() - timedelta(days=random.uniform(60, 89))
                coll.delete_many({date_col.name: {"$lt": cutoff}})
            else:
                coll.delete_one({})
        elif op_type == "select":
            col = random.choice(columns)
            value = self.data_generator.generate_value(col)
            list(coll.find({col.name: value}).limit(50))

        return (time.monotonic() - started) * 1000

    def _execute_op(self, op_type, run, columns, conn, engine) -> Optional[float]:
        if engine in ("mysql", "mariadb", "postgresql"):
            return self._execute_sql_op(op_type, run, columns, conn)
        if engine == "mongodb":
            return self._execute_mongo_op(op_type, run, columns, conn)
        raise ValueError(f"Unsupported engine: {engine}")

    def _execute_benchmark(self, run, conn, engine) -> Optional[float]:
        if not run.benchmark_query:
            return None
        started = time.monotonic()
        if engine in ("mysql", "mariadb", "postgresql"):
            with conn.cursor() as cur:
                cur.execute(run.benchmark_query)
                cur.fetchall()
        elif engine == "mongodb":
            try:
                filt = json.loads(run.benchmark_query) if run.benchmark_query.strip() else {}
            except json.JSONDecodeError:
                filt = {}
            list(conn[run.database_name][run.table_name].find(filt).limit(100))
        return (time.monotonic() - started) * 1000

    # ── phase execution ──────────────────────────────────────────────────

    def run_phase(self, run, phase: str, abort_event: threading.Event = None,
                 correlation_id: str | None = None,
                 actor_user_id: int | None = None, actor_username: str | None = None) -> PhaseResult:
        """phase: 'before' or 'after'. Blocks for run.duration_seconds
        (or until abort_event is set) — call from a background thread.
        correlation_id/actor_*: see _connect()'s own docstring -- threaded
        into the single-connect schema read below (_read_columns) AND
        into the one aggregate index_impact.worker_connections_summary
        event this method writes at the end of the phase (Phase 6b
        follow-up).

        The per-worker-thread connections themselves (up to
        MAX_WORKER_THREADS=200 of them per phase, in dml_worker/
        benchmark_worker below) are deliberately NOT individually
        audited -- each one's outcome is counted in memory only, by the
        lock-guarded `conn_stats` aggregator (_ConnectionStats), and
        exactly ONE summary audit row is written per phase via
        _record_worker_connection_summary() after every worker thread has
        been joined (or timed out — see workers_unresolved/
        workers_still_running below). This
        was an explicitly flagged, approved decision (not a default
        choice) specifically to avoid writing up to 200 audit rows per
        phase, which would be a materially different write-volume/
        latency profile from every other instrumented connection site in
        this app."""
        abort_event = abort_event or threading.Event()
        server = run.server
        result = PhaseResult()

        try:
            columns = self._read_columns(server, run, correlation_id=correlation_id,
                                         actor_user_id=actor_user_id, actor_username=actor_username)
        except Exception as exc:  # noqa: BLE001
            logger.exception("run_phase(%s): failed to read schema for run %s", phase, run.id)
            result.error = f"Could not read schema: {exc}"
            return result

        weights = {op: getattr(run, f"{op}_pct") or 0 for op in OP_TYPES
                   if getattr(run, f"{op}_mode") != "disabled"}
        if not weights:
            result.error = "All operation types are disabled — nothing to run."
            return result

        stats = {op: _OpStats() for op in OP_TYPES}
        benchmark_stats = _OpStats()
        worker_count = min(run.connections or 1, server.max_connections or run.connections, MAX_WORKER_THREADS)

        # Everything workers touch from here on is a plain snapshot, never
        # the ORM run/server objects — see _ServerSnapshot's docstring.
        server_snapshot = _ServerSnapshot(
            id=server.id, name=server.name,
            engine=server.engine, hostname=server.hostname, port=server.port,
            username=server.username, password=server.password,
            database_name=server.database_name, max_connections=server.max_connections,
        )
        run_snapshot = _RunSnapshot.from_run(run)
        engine = server_snapshot.engine

        stop_flag = threading.Event()
        conn_stats = _ConnectionStats()
        # One per worker thread (dml workers + the benchmark worker),
        # created before any thread starts so the join loop below can
        # tell apart "this thread's connection outcome is still unknown"
        # from "this thread already connected fine and is simply still
        # busy running DML ops" -- see the PART A review fix: a thread
        # still alive after the join timeout does NOT necessarily mean
        # its connection outcome is unresolved (in fact the overwhelming
        # majority of the time it already succeeded, since connect_timeout
        # is a few seconds and a phase runs for minutes) -- conflating the
        # two broke the attempted == succeeded + failed + unresolved
        # invariant whenever a connected worker outlasted the join
        # timeout, which is the common case, not an edge case.
        resolved_events = [threading.Event() for _ in range(worker_count + 1)]

        def dml_worker(resolved_event: threading.Event):
            from app.services.db_connection_audit import classify_connection_error
            conn = None
            connected = False
            conn_stats.record_attempt()
            try:
                conn = self._connect(server_snapshot, database=run_snapshot.database_name, audit_connection=False)
                connected = True
                conn_stats.record_success()
                resolved_event.set()
                while not stop_flag.is_set() and not abort_event.is_set():
                    op_type = random.choices(list(weights.keys()), weights=list(weights.values()), k=1)[0]
                    try:
                        latency = self._execute_op(op_type, run_snapshot, columns, conn, engine)
                    except Exception:  # noqa: BLE001
                        logger.exception("run_phase(%s): op %s failed for run %s", phase, op_type, run_snapshot.id)
                        continue
                    if latency is not None:
                        stats[op_type].record(latency)
                        stats[op_type].track_window(latency)
            except Exception as exc:  # noqa: BLE001
                logger.exception("run_phase(%s): worker connection failed for run %s", phase, run_snapshot.id)
                # Only a failure of the connect call itself counts toward
                # the connection-outcome aggregate -- a worker that
                # connected fine and then hit some other unexpected error
                # is not a connection failure, and must not be miscounted
                # as one.
                if not connected:
                    conn_stats.record_failure(classify_connection_error(engine, exc))
                    resolved_event.set()
            finally:
                if conn:
                    conn.close()

        def benchmark_worker(resolved_event: threading.Event):
            from app.services.db_connection_audit import classify_connection_error
            conn = None
            connected = False
            conn_stats.record_attempt()
            try:
                conn = self._connect(server_snapshot, database=run_snapshot.database_name, audit_connection=False)
                connected = True
                conn_stats.record_success()
                resolved_event.set()
                while not stop_flag.is_set() and not abort_event.is_set():
                    try:
                        latency = self._execute_benchmark(run_snapshot, conn, engine)
                    except Exception:  # noqa: BLE001
                        logger.exception("run_phase(%s): benchmark query failed for run %s", phase, run_snapshot.id)
                        time.sleep(1)
                        continue
                    if latency is not None:
                        benchmark_stats.record(latency)
                        benchmark_stats.track_window(latency)
                    else:
                        time.sleep(1)  # no benchmark_query configured — idle
            except Exception as exc:  # noqa: BLE001
                logger.exception("run_phase(%s): benchmark worker connection failed for run %s", phase, run_snapshot.id)
                if not connected:
                    conn_stats.record_failure(classify_connection_error(engine, exc))
                    resolved_event.set()
            finally:
                if conn:
                    conn.close()

        threads = [threading.Thread(target=dml_worker, args=(resolved_events[i],), daemon=True)
                  for i in range(worker_count)]
        threads.append(threading.Thread(target=benchmark_worker, args=(resolved_events[worker_count],), daemon=True))
        for t in threads:
            t.start()

        # Only this (calling) thread ever touches db.session / run's ORM
        # attributes — see module docstring.
        started = time.monotonic()
        warmup_deadline = started + (run.warmup_seconds or 0)
        end_deadline = started + (run.duration_seconds or 0)
        try:
            while time.monotonic() < end_deadline:
                if abort_event.is_set():
                    result.aborted = True
                    break
                time.sleep(min(SNAPSHOT_INTERVAL_SECONDS, max(0, end_deadline - time.monotonic())))
                if time.monotonic() < warmup_deadline:
                    continue  # don't record snapshots during warmup
                self._record_snapshot(result, stats, benchmark_stats)
                self._persist_progress(run, phase, result, started, end_deadline)
        finally:
            stop_flag.set()
            workers_unresolved = 0
            workers_still_running = 0
            for t, resolved_event in zip(threads, resolved_events):
                t.join(timeout=15)
                if t.is_alive():
                    # Thread did not finish within the join timeout. A
                    # daemon thread (these are all daemon=True) is never
                    # forcibly killed by this code -- Python has no safe
                    # way to terminate a thread that might be mid-syscall
                    # -- so it keeps running in the background after
                    # run_phase() returns, for as long as it takes to
                    # notice stop_flag/abort_event on its own. That is an
                    # inherent limitation of thread-based cancellation,
                    # not something fixed here; what IS fixed here is
                    # VISIBILITY: workers_still_running makes this state
                    # explicit in the summary event and this log line,
                    # rather than silently indistinguishable from a clean
                    # finish. workers_unresolved is a DIFFERENT, narrower
                    # count: only threads whose connection outcome itself
                    # (resolved_event) is still unknown -- see
                    # resolved_events' own comment above for why these
                    # two must not be conflated.
                    workers_still_running += 1
                    if not resolved_event.is_set():
                        workers_unresolved += 1
            if workers_still_running:
                logger.warning(
                    "run_phase(%s): %d worker thread(s) for run %s did not finish within "
                    "the join timeout and may continue running in the background "
                    "(%d with a still-unresolved connection outcome); see this phase's "
                    "index_impact.worker_connections_summary audit row.",
                    phase, workers_still_running, run_snapshot.id, workers_unresolved,
                )
            self._record_worker_connection_summary(
                run, server, phase, engine, conn_stats.snapshot(),
                workers_unresolved=workers_unresolved, workers_still_running=workers_still_running,
                aborted=result.aborted, correlation_id=correlation_id,
                actor_user_id=actor_user_id, actor_username=actor_username,
            )

        recorded_duration = max(1.0, (time.monotonic() - started) - (run.warmup_seconds or 0))
        for op in OP_TYPES:
            setattr(result, op, stats[op].summarize(recorded_duration))
        result.benchmark = benchmark_stats.summarize(recorded_duration)
        return result

    def _record_worker_connection_summary(self, run, server, phase: str, engine: str,
                                          stats: dict, *, workers_unresolved: int,
                                          workers_still_running: int, aborted: bool,
                                          correlation_id: str | None, actor_user_id: int | None,
                                          actor_username: str | None) -> None:
        """Writes exactly ONE index_impact.worker_connections_summary audit
        row per phase, aggregating up to MAX_WORKER_THREADS+1 per-worker
        connection outcomes that were counted in memory by `stats` --
        never one row per worker connection.

        Best-effort, wrapped in its own try/except: a failure here must
        never affect the load test's own result. This is a correctness
        fix, not a restatement of an existing guarantee -- record_event()
        only swallows a failed db.session.commit(); row CONSTRUCTION
        (_make_row -> tier_for_event()/_build_detail(), called BEFORE
        record_event()'s own try/except even starts) is not covered by
        that guarantee at all, so an unprotected call here could, in
        principle, propagate out of run_phase()'s surrounding `finally:`
        block and destroy the real, already-computed load-test result
        over nothing more than an audit bookkeeping problem. Found during
        review, not observed in practice (today's fixed event_type/
        allowlist combination does not actually raise), but the call site
        must not depend on that staying true forever.

        workers_unresolved vs workers_still_running: see run_phase()'s
        own resolved_events comment -- the two are deliberately distinct.
        A thread that already connected successfully and is simply still
        busy running DML ops past the join timeout counts toward
        workers_still_running but NOT workers_unresolved (its connection
        outcome is already known and already counted in `succeeded`).
        Only a thread whose connection outcome is still genuinely unknown
        at join time counts toward workers_unresolved. This keeps
        `workers_attempted == workers_succeeded + workers_failed +
        workers_unresolved` a true invariant for every phase, in every
        outcome."""
        try:
            attempted, succeeded, failed = stats["attempted"], stats["succeeded"], stats["failed"]
            if attempted == 0:
                return  # no workers were ever spawned for this phase (nothing to report)

            if succeeded == 0:
                outcome = "failure"
            elif aborted or workers_unresolved > 0 or workers_still_running > 0 or failed > 0:
                outcome = "partial"
            else:
                outcome = "success"

            from app.services.audit_service import record_event
            record_event(
                "index_impact.worker_connections_summary", outcome,
                target_type="Server", target_id=getattr(server, "id", None),
                target_label=getattr(server, "name", None),
                correlation_id=correlation_id, actor_user_id=actor_user_id, actor_username=actor_username,
                detail_fields={
                    "server_name": getattr(server, "name", None), "engine": engine,
                    "operation_category": "index_impact_test_workers", "phase": phase,
                    "run_id": getattr(run, "id", None),
                    "workers_attempted": attempted, "workers_succeeded": succeeded,
                    "workers_failed": failed, "workers_unresolved": workers_unresolved,
                    "workers_still_running": workers_still_running,
                    "aborted": aborted, "failure_categories": stats["failure_categories"],
                },
            )
        except Exception:  # noqa: BLE001 -- must never affect the caller's own load-test result
            logger.error(
                "Failed to record index_impact.worker_connections_summary for run %s phase %s "
                "(the load-test result itself is unaffected by this failure)",
                getattr(run, "id", None), phase, exc_info=True,
            )

    def _read_columns(self, server, run, correlation_id: str | None = None,
                      actor_user_id: int | None = None, actor_username: str | None = None):
        kwargs = dict(correlation_id=correlation_id, actor_user_id=actor_user_id,
                     actor_username=actor_username)
        if server.engine in ("mysql", "mariadb"):
            return self.schema_reader.read_mysql(server, run.database_name, run.table_name, **kwargs)
        if server.engine == "postgresql":
            return self.schema_reader.read_postgresql(server, run.database_name, run.table_name, **kwargs)
        if server.engine == "mongodb":
            return self.schema_reader.read_mongodb(server, run.database_name, run.table_name, **kwargs)
        raise ValueError(f"Unsupported engine: {server.engine}")

    def _record_snapshot(self, result: PhaseResult, stats, benchmark_stats) -> None:
        snapshot = {"timestamp": datetime.utcnow().isoformat(), "total_tps": 0}
        for op in OP_TYPES:
            ops_count, avg_ms = stats[op].snapshot_and_reset_window()
            snapshot[f"{op}_ops"] = ops_count
            snapshot[f"{op}_avg_ms"] = avg_ms  # instantaneous — last SNAPSHOT_INTERVAL_SECONDS window
            snapshot[f"{op}_cumulative_avg_ms"] = stats[op].cumulative_avg()  # whole phase so far
            snapshot["total_tps"] += round(ops_count / SNAPSHOT_INTERVAL_SECONDS, 2)
        snapshot["benchmark_cumulative_avg_ms"] = benchmark_stats.cumulative_avg()
        result.timeline.append(snapshot)

    def _persist_progress(self, run, phase, result, started, end_deadline) -> None:
        try:
            elapsed = time.monotonic() - started
            total = max(1.0, end_deadline - started)
            progress = {
                "phase": phase,
                "elapsed_seconds": int(elapsed),
                "total_seconds": int(total),
                "progress_pct": min(100, round(elapsed / total * 100)),
                "timeline": result.timeline[-1] if result.timeline else None,
            }
            run.status = "running"
            field_name = "before_results" if phase == "before" else "after_results"
            setattr(run, field_name, json.dumps({"_progress": progress, "timeline": result.timeline}))
            db.session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("Failed to persist progress for run %s", run.id)
            try:
                db.session.rollback()
            except Exception:  # noqa: BLE001
                pass

    # ── index creation ───────────────────────────────────────────────────

    def create_index(self, run, correlation_id: str | None = None,
                     actor_user_id: int | None = None, actor_username: str | None = None):
        """Returns (success, build_seconds, size_mb, error). correlation_id/
        actor_*: see _connect()'s own docstring -- threaded in from
        _execute_run's background thread."""
        server = run.server
        started = time.monotonic()
        conn = None
        try:
            conn = self._connect(server, database=run.database_name, for_ddl=True,
                                 correlation_id=correlation_id,
                                 actor_user_id=actor_user_id, actor_username=actor_username)
            if server.engine in ("mysql", "mariadb"):
                with conn.cursor() as cur:
                    cur.execute(run.index_ddl)
                conn.commit()
                size_mb = self._mysql_index_size(conn, run)
            elif server.engine == "postgresql":
                with conn.cursor() as cur:
                    cur.execute(run.index_ddl)
                size_mb = self._postgres_index_size(conn, run)
            elif server.engine == "mongodb":
                size_mb = self._create_mongo_index(conn, run)
            else:
                raise ValueError(f"Unsupported engine: {server.engine}")
            build_seconds = int(time.monotonic() - started)
            return True, build_seconds, size_mb, None
        except Exception as exc:  # noqa: BLE001
            logger.exception("create_index failed for run %s", run.id)
            return False, int(time.monotonic() - started), None, str(exc)
        finally:
            if conn:
                conn.close()

    def _mysql_index_size(self, conn, run) -> Optional[float]:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT ROUND(SUM(stat_value * @@innodb_page_size) / 1024 / 1024, 2) "
                    "FROM mysql.innodb_index_stats "
                    "WHERE database_name=%s AND table_name=%s AND stat_name='size'",
                    (run.database_name, run.table_name),
                )
                row = cur.fetchone()
                return float(row[0]) if row and row[0] is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("Could not read MySQL index size for run %s", run.id)
            return None

    def _postgres_index_size(self, conn, run) -> Optional[float]:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_indexes_size(%s::regclass) / 1024.0 / 1024.0",
                    (run.table_name,),
                )
                row = cur.fetchone()
                return round(float(row[0]), 2) if row and row[0] is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("Could not read PostgreSQL index size for run %s", run.id)
            return None

    def _create_mongo_index(self, client, run) -> Optional[float]:
        """run.index_ddl for Mongo is a small JSON spec, not DDL text —
        Mongo has no DDL syntax:
            {"keys": [["field", 1]], "unique": false, "name": "optional"}
        """
        spec = json.loads(run.index_ddl)
        coll = client[run.database_name][run.table_name]
        keys = [tuple(k) for k in spec["keys"]]
        kwargs = {k: v for k, v in spec.items() if k not in ("keys",)}
        coll.create_index(keys, **kwargs)
        try:
            stats = client[run.database_name].command("collStats", run.table_name)
            return round(stats.get("totalIndexSize", 0) / 1024 / 1024, 2)
        except Exception:  # noqa: BLE001
            return None

    # ── explain plans ────────────────────────────────────────────────────

    def get_explain(self, server, query: str, params: Optional[list] = None,
                     database: str = None, collection: str = None,
                     correlation_id: str | None = None,
                     actor_user_id: int | None = None, actor_username: str | None = None) -> str:
        """Returns the raw explain output as a string (JSON where the
        engine supports it) — never raises; an error is embedded in the
        returned JSON so the caller always has something to display.
        `database` targets the actual database to explain against — pass
        run.database_name; without it this falls back to
        server.database_name, which is only a sane default for ad-hoc use.
        `collection` + `database` are both required for MongoDB (there's
        no way to explain a bare filter without knowing which collection
        it targets) — `query` is a JSON filter string for Mongo.
        correlation_id/actor_*: see _connect()'s own docstring."""
        conn = None
        try:
            if server.engine in ("mysql", "mariadb"):
                conn = self._connect(server, database=database,
                                     correlation_id=correlation_id,
                                     actor_user_id=actor_user_id, actor_username=actor_username)
                with conn.cursor() as cur:
                    cur.execute(f"EXPLAIN FORMAT=JSON {query}", params or [])
                    row = cur.fetchone()
                return row[0] if row else "{}"
            if server.engine == "postgresql":
                conn = self._connect(server, database=database, for_ddl=True,
                                     correlation_id=correlation_id,
                                     actor_user_id=actor_user_id, actor_username=actor_username)
                with conn.cursor() as cur:
                    cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params or [])
                    row = cur.fetchone()
                return json.dumps(row[0]) if row else "[]"
            if server.engine == "mongodb":
                if not database or not collection:
                    return json.dumps({"error": "database and collection are required to explain a Mongo query"})
                conn = self._connect(server, correlation_id=correlation_id,
                                     actor_user_id=actor_user_id, actor_username=actor_username)
                try:
                    filt = json.loads(query) if query.strip() else {}
                except json.JSONDecodeError:
                    filt = {}
                plan = conn[database][collection].find(filt).explain()
                return json.dumps(plan, default=str)
            raise ValueError(f"Unsupported engine: {server.engine}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("get_explain failed")
            return json.dumps({"error": str(exc)})
        finally:
            if conn:
                conn.close()

    @staticmethod
    def extract_rows_examined(engine: str, explain_text: str) -> Optional[int]:
        """Best-effort single number pulled out of an explain plan for a
        quick "rows/docs examined" summary — returns None on any shape
        mismatch rather than raising, since explain output structure
        varies by server version and this is a display convenience, not
        something anything else depends on."""
        try:
            parsed = json.loads(explain_text)
        except (ValueError, TypeError):
            return None

        try:
            if engine in ("mysql", "mariadb"):
                qb = parsed.get("query_block", {})
                table = qb.get("table") or next(iter(qb.get("nested_loop", [{}])[0].values()), {})
                return int(table.get("rows_examined_per_scan")) if table.get("rows_examined_per_scan") else None
            if engine == "postgresql":
                plan = parsed[0]["Plan"] if isinstance(parsed, list) else parsed.get("Plan", {})
                return int(plan.get("Actual Rows")) if plan.get("Actual Rows") is not None else None
            if engine == "mongodb":
                stats = parsed.get("executionStats", {})
                return int(stats.get("totalDocsExamined")) if stats.get("totalDocsExamined") is not None else None
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return None

    # ── verdict ──────────────────────────────────────────────────────────

    def calculate_verdict(self, before: PhaseResult, after: PhaseResult) -> str:
        if not before.benchmark or not after.benchmark:
            return "rejected"

        benchmark_before = before.benchmark.get("avg_ms")
        benchmark_after = after.benchmark.get("avg_ms")
        if benchmark_before is None or benchmark_after is None or benchmark_after >= benchmark_before:
            return "rejected"

        max_degradation_pct = 0.0
        for op in OP_TYPES:
            b, a = getattr(before, op), getattr(after, op)
            if not b or not a or not b.get("avg_ms"):
                continue
            degrade_pct = ((a["avg_ms"] - b["avg_ms"]) / b["avg_ms"]) * 100
            max_degradation_pct = max(max_degradation_pct, degrade_pct)

        if max_degradation_pct > 50:
            return "rejected"
        if max_degradation_pct >= 15:
            return "conditional"
        return "approved"
