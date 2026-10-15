"""
Phase 6b — shared, lightweight instrumentation for DBA_TOOL-initiated
connections to registered customer database servers (Category B — see
the Phase 6 design report). This module is the ONLY place that writes
db_connection.success/db_connection.failure audit events; every
checks.py/killer.py/explainer.py/etc. call site wraps its existing
connect call with `with audited_connection(...):` and otherwise changes
nothing about its own logic, exceptions, or control flow.

ONE event per logical connection attempt, not two (deliberate design
decision, see "Why no db_connection.attempt row" below). Tier is
administrative (app/services/audit_events.py), same 15-day default
retention as every other operational/administrative event — Phase 6b
does not touch or extend that policy.

Connection lifecycle per driver (investigated, not assumed, before
writing this):
  pymysql.connect() / psycopg2.connect() are BLOCKING and EAGER -- the
    full TCP handshake and the engine's own auth handshake complete
    synchronously inside that one call; it raises immediately on
    failure and, by the time it returns successfully, the connection is
    live AND authenticated. For these two engines, `with
    audited_connection(...):` wraps exactly that one connect() call.

  MongoClient(...) is LAZY -- the constructor never touches the network
    or authenticates; a dead/unreachable node is NOT detected until the
    first real operation (this app's own existing code already does
    one immediately afterward at every call site -- e.g.
    `client.server_info()`, an admin command, or a real query -- to
    confirm liveness; that forcing call was already there before Phase
    6b, this phase does not add a new one). For Mongo, `with
    audited_connection(...):` must wrap BOTH the MongoClient(...)
    construction AND that existing forcing call -- wrapping
    construction alone would misreport a dead node as a successful
    connection, which is exactly the "do not assume client construction
    ... is equivalent to connection" risk this phase was told to guard
    against.

Why no db_connection.attempt row: an attempt that doesn't yet have an
outcome only matters if it can be abandoned/interrupted independently of
its own call stack (e.g. a long-lived background worker that might be
killed mid-connect with no later code ever running to record the
outcome). Every connection in this app is synchronous within one
Python call (even the index_tester background thread still runs one
blocking call per connect, never something that outlives its own
try/except) -- so "attempts" and "successes + failures" are always the
same number here, and a separate persisted attempt row would be a pure
duplicate write for every single connection, directly working against
the "avoid per-connection audit commits that introduce latency"
requirement. attempt-vs-outcome timing is still fully captured via
`duration_ms` on the one row that IS written. db_connection.attempt
remains a valid, allowlisted event_type (unused by this phase, available
if a future async/pooled architecture genuinely needs it).

Source-identity separation (never conflated, per explicit design rule):
  - AuditLog.source_ip on a db_connection.* row is the SAME column every
    other audited action already uses -- the DBA's own browser IP, for
    a synchronous request, or None for the index_tester background
    thread (no request context there, same as every other background
    event in this app). It is NOT, and must never be read as, "the IP
    the customer database observed for this connection" -- this app has
    no way to learn that (Category C, out of scope, optional-integration
    only -- see the Phase 6 design report).
  - `app_instance` (below) identifies WHICH running DBA_TOOL instance
    initiated the connection -- a completely different concept from
    source_ip, and deliberately NOT a worker PID (restarts on every
    worker respawn, so it is useless as a durable identity across gunicorn
    reloads). Configurable via APP_INSTANCE_ID; falls back to this host's
    hostname if unset.

Background threads: pass `correlation_id=` (and, where available,
`actor_user_id=`/`actor_username=`) explicitly -- captured by the caller
while still inside the real request handler and threaded through into
the thread's target function, exactly like
app/modules/index_tester/routes.py's existing `app_obj` pattern already
does for `app` itself. `with audited_connection(...):` never reads
flask.g/request itself for anything mandatory; record_event()'s own
auto-resolution (actor/correlation-id from the ambient request context)
is used only as a fallback when the caller passes nothing explicit --
the same fallback behavior every other audited action in this app
already relies on.
"""

import logging
import os
import socket
import time
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_ENGINE_LABELS = {"mysql": "mysql", "mariadb": "mariadb", "postgresql": "postgresql", "mongodb": "mongodb"}


def get_app_instance_id() -> str:
    """Stable, configurable identity for THIS running DBA_TOOL instance
    -- never a worker PID (see module docstring). Read fresh each call
    (cheap; no reason to cache across a long-lived process any more
    tightly than the env var itself might change in a config reload)."""
    configured = os.environ.get("APP_INSTANCE_ID")
    if configured:
        return configured
    return socket.gethostname()


def _classify_error(engine: str, exc: Exception) -> str:
    """Coarse, SAFE category only -- never the raw exception message or
    args beyond a bare numeric error code lookup (MySQL). psycopg2's
    OperationalError carries no structured code, so its category comes
    from matching a handful of known-safe keyword substrings in the
    lower-cased message, never storing or forwarding that message
    itself."""
    exc_type = type(exc).__name__

    if engine in ("mysql", "mariadb"):
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return "timeout"
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        if code == 2003:
            return "connection_refused"
        if code in (1045, 1044):
            return "auth_failed"
        if code == 2013:
            return "connection_lost"
        return "connection_error"

    if engine == "postgresql":
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return "timeout"
        msg = str(exc).lower()
        if "password authentication failed" in msg or "authentication failed" in msg:
            return "auth_failed"
        if "timeout" in msg:
            return "timeout"
        if "could not connect" in msg or "connection refused" in msg:
            return "connection_refused"
        return "connection_error"

    if engine == "mongodb":
        if exc_type == "ServerSelectionTimeoutError":
            return "connection_refused"
        if exc_type in ("NetworkTimeout", "ExecutionTimeout", "WTimeoutError", "WaitQueueTimeoutError"):
            return "timeout"
        if exc_type == "OperationFailure":
            code = getattr(exc, "code", None)
            if code == 18:  # AuthenticationFailed
                return "auth_failed"
            return "operation_failed"
        if exc_type == "ConnectionFailure":
            return "connection_error"
        return "connection_error"

    return "unknown"


def classify_connection_error(engine: str, exc: Exception) -> str:
    """Public entry point onto `_classify_error` for callers that need the
    same safe error-category taxonomy but record their own aggregate
    event instead of going through `audited_connection` (e.g. Index
    Impact Tester's per-worker-thread connection summary in
    load_runner.py, which counts up to 200 connections in memory and
    writes exactly one summary row per phase rather than one row per
    connection -- see load_runner.py's own docstring on why). Kept as a
    thin wrapper, never duplicated, so both call sites always agree on
    what counts as which category."""
    return _classify_error(engine, exc)


@contextmanager
def audited_connection(server, engine: str, operation_category: str,
                       correlation_id: str | None = None,
                       actor_user_id: int | None = None, actor_username: str | None = None):
    """
    Wraps exactly one physical connection attempt. Never changes control
    flow: whatever the wrapped block raises propagates unchanged after
    being recorded; whatever it returns is unaffected (nothing is
    returned by this context manager itself).

    Best-effort, never raises ITS OWN exception on top of the real one:
    if the audit write fails, that failure is logged at ERROR and
    swallowed (record_event()'s own existing contract -- see
    audit_service.py) so a dead audit table can never block or mask a
    real health check / DBA operation, exactly as required. `server.id`/
    `server.name` are read via getattr(..., None) rather than a direct
    attribute access, for the same reason -- this contract must hold for
    ANY object a caller passes as `server`, not only a full ORM Server/
    LoadTestServer row with every attribute populated (a real gap here,
    not a hypothetical one: Index Impact Tester's worker threads pass a
    plain, minimal snapshot object -- see load_runner.py's
    _ServerSnapshot -- and this function previously crashed on that
    object's missing `.id` with its own AttributeError, masking the real
    connection outcome instead of recording it).

    engine: one of "mysql"/"mariadb"/"postgresql"/"mongodb".
    operation_category: a short label such as "health_check",
      "replication_check", "query_kill" -- see the Phase 6 design
      report's connection-point inventory for the exact category per
      call site.
    """
    from app.services.audit_service import record_event

    start = time.monotonic()
    try:
        yield
    except Exception as exc:
        duration_ms = round((time.monotonic() - start) * 1000)
        record_event(
            "db_connection.failure", "failure",
            target_type="Server", target_id=getattr(server, "id", None), target_label=getattr(server, "name", None),
            correlation_id=correlation_id, actor_user_id=actor_user_id, actor_username=actor_username,
            detail_fields={
                "server_name": getattr(server, "name", None), "engine": _ENGINE_LABELS.get(engine, engine),
                "operation_category": operation_category, "error_category": _classify_error(engine, exc),
                "duration_ms": duration_ms, "app_instance": get_app_instance_id(),
            },
        )
        raise
    else:
        duration_ms = round((time.monotonic() - start) * 1000)
        record_event(
            "db_connection.success", "success",
            target_type="Server", target_id=getattr(server, "id", None), target_label=getattr(server, "name", None),
            correlation_id=correlation_id, actor_user_id=actor_user_id, actor_username=actor_username,
            detail_fields={
                "server_name": getattr(server, "name", None), "engine": _ENGINE_LABELS.get(engine, engine),
                "operation_category": operation_category, "duration_ms": duration_ms,
                "app_instance": get_app_instance_id(),
            },
        )
