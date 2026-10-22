"""
Client IP Connection Analysis — Stage 1 persistence.

The ONLY place that writes ClientIpSampleRun / ClientIpConnectionSample /
ClientIpHourlyStat / ClientIpKnown rows (Stage 2 background sampling,
should it ever be built, must also funnel through this same function --
see app/models/client_ip_pattern.py's module docstring for the schema
rationale).

Called from app/modules/health/routes.py::connections_api(), once, right
after the existing app.modules.health.connections.get_connection_details()
call already made for that request -- this module adds NO new connection
to any customer database. It only persists what that call already
computed.

Best-effort, exactly like app/services/db_connection_audit.py's own
record_event() contract: on any failure here (a bad row, a rare unique-
constraint collision, a dead inventory DB), the error is logged and
swallowed. The Health -> Connections page's response is built from
`result` BEFORE this function is ever called and is returned completely
unchanged regardless of what happens in here.

Self-connection exclusion: `result["self_ip"]` (see connections.py) is
the one exact_ip entry, if any, that is this very check's own connection
-- it is excluded from every one of the four tables below. If self_ip is
None (self-identification wasn't possible, e.g. a transient failure on
the extra CONNECTION_ID()/pg_backend_pid()/whatsmyuri query), nothing is
excluded; this is the same fail-safe-by-doing-less posture as everything
else in this module, not a hard failure.

ClientIpHourlyStat/ClientIpKnown concurrency: unlike
app/models/connection_pattern.py's ConnectionHourlyStat (written exactly
ONCE per already-fully-elapsed hour by one scheduled job), these two
tables are genuinely live counters that can be incremented many times
DURING a still-elapsing hour by concurrent on-demand requests (two DBAs,
or one DBA with two tabs, both checking the same server). A naive
SELECT-then-mutate-then-flush (the shape every other upsert-like table in
this app uses, safely, because none of them are ever truly concurrently
written) would lose updates under real concurrent writers -- two
transactions both reading the same stale row and both writing back a
value computed from it. _upsert_hourly_stat()/_upsert_known_ip() instead
use an UPDATE-first, INSERT-on-miss, retry-on-conflict pattern: the
UPDATE's arithmetic (`x = x + :delta`, `GREATEST`-via-CASE) is evaluated
by the database engine itself against the row's current value as part of
one atomic statement, so two concurrent UPDATEs against the same row
never lose each other's contribution regardless of isolation level or
which one physically runs first. The only race window -- "does a row for
this (server, hour, ip) exist yet" -- is closed by retrying through a
SAVEPOINT (`db.session.begin_nested()`) on a unique-constraint
IntegrityError from the INSERT branch, never by rolling back the whole
in-progress snapshot's transaction. This is plain, portable SQL (UPDATE,
INSERT, a CASE expression) -- no PostgreSQL-specific `ON CONFLICT`
syntax, so it behaves identically whether the inventory database is
PostgreSQL (this deployment), MySQL (a different deployment, per
CLAUDE.md), or SQLite (this test suite).
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.client_ip_pattern import (
    ClientIpConnectionSample,
    ClientIpHourlyStat,
    ClientIpKnown,
    ClientIpSampleRun,
)
from app.services.db_connection_audit import get_app_instance_id

logger = logging.getLogger(__name__)

# Bounded retry count for the upsert race window described above -- one
# retry resolves the realistic two-concurrent-writers case; a small extra
# margin covers a longer chain of simultaneous first-ever-insert races
# without ever looping unboundedly.
_MAX_UPSERT_ATTEMPTS = 3

# A result this lopsided against Mongo's own serverStatus cross-check is
# treated as "partial" rather than "success_with_ips" -- currentOp is
# known (per connections.py's own existing comment) to be able to
# undercount on a heavily loaded node. Not applicable to MySQL/MariaDB/
# PostgreSQL, which have no equivalent independent cross-check available
# in this result.
_PARTIAL_MONGO_DISAGREEMENT_FLOOR = 5
_PARTIAL_MONGO_DISAGREEMENT_RATIO = 0.2


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _floor_to_hour(ts: datetime) -> datetime:
    return ts.replace(minute=0, second=0, microsecond=0)


def _is_partial_mongo_result(result: dict) -> bool:
    ss_current = result.get("server_status_current")
    if ss_current is None:
        return False
    observed_total = result.get("total", 0)
    disagreement = abs(ss_current - observed_total)
    threshold = max(_PARTIAL_MONGO_DISAGREEMENT_FLOOR,
                     _PARTIAL_MONGO_DISAGREEMENT_RATIO * max(ss_current, observed_total))
    return disagreement > threshold


def _determine_status(engine: str, result: dict, has_real_ips: bool) -> tuple[str, str | None]:
    """Returns (status, error_category). error_category is only ever a
    short fixed label, never the raw driver/exception text that
    get_connection_details() may have put in result["message"] on
    failure -- that text has already been logged once, at WARNING, by
    connections.py itself; it is deliberately not persisted a second
    time here, where it would sit in a table scoped to a feature whose
    whole purpose is to be browsed by a wider audience than a server log
    file.

    `has_real_ips` reflects the SELF-EXCLUDED entry list, not
    result["exact_ip"] directly -- a snapshot whose only connection was
    this check's own self_ip must be reported "success_empty", never
    "success_with_ips", since nothing real actually remains after
    exclusion."""
    if not result.get("ok"):
        return "failed", "connection_detail_view_failed"
    if engine == "mongodb" and _is_partial_mongo_result(result):
        return "partial", None
    if has_real_ips:
        return "success_with_ips", None
    return "success_empty", None


def _upsert_hourly_stat(server_id: int, hour_start: datetime, client_ip: str, count: int) -> None:
    """Atomically increments (or creates) one ClientIpHourlyStat row.
    Safe under real concurrent writers -- see module docstring."""
    for attempt in range(_MAX_UPSERT_ATTEMPTS):
        result = db.session.execute(text("""
            UPDATE client_ip_hourly_stats
            SET max_observed_connections = CASE
                    WHEN max_observed_connections < :count THEN :count
                    ELSE max_observed_connections
                END,
                total_observed_connections = total_observed_connections + :count,
                sample_count = sample_count + 1
            WHERE server_id = :server_id AND hour_start = :hour_start AND client_ip = :client_ip
        """), {"server_id": server_id, "hour_start": hour_start,
               "client_ip": client_ip, "count": count})
        if result.rowcount > 0:
            return

        try:
            with db.session.begin_nested():
                db.session.execute(text("""
                    INSERT INTO client_ip_hourly_stats
                        (server_id, hour_start, client_ip, max_observed_connections,
                         total_observed_connections, sample_count, rolled_up_at)
                    VALUES (:server_id, :hour_start, :client_ip, :count, :count, 1, :now)
                """), {"server_id": server_id, "hour_start": hour_start,
                       "client_ip": client_ip, "count": count, "now": _utcnow()})
            return
        except IntegrityError:
            # Another concurrent writer inserted the same (server_id,
            # hour_start, client_ip) row between our UPDATE miss and our
            # INSERT attempt -- only this nested SAVEPOINT was rolled
            # back (by the `with` block), not the whole snapshot's
            # transaction. Retry the UPDATE, which will now find that
            # row.
            continue

    raise RuntimeError(
        f"_upsert_hourly_stat exhausted {_MAX_UPSERT_ATTEMPTS} attempts for "
        f"server_id={server_id} hour_start={hour_start} client_ip={client_ip}")


def _upsert_known_ip(server_id: int, client_ip: str, now: datetime) -> None:
    """Atomically bumps (or creates) one ClientIpKnown row's
    last_seen_at. Same UPDATE-first/INSERT-on-miss/retry pattern as
    _upsert_hourly_stat() -- first_seen_at is only ever set once, on the
    INSERT branch, and is never touched again."""
    for attempt in range(_MAX_UPSERT_ATTEMPTS):
        result = db.session.execute(text("""
            UPDATE client_ip_known
            SET last_seen_at = CASE WHEN last_seen_at < :now THEN :now ELSE last_seen_at END
            WHERE server_id = :server_id AND client_ip = :client_ip
        """), {"server_id": server_id, "client_ip": client_ip, "now": now})
        if result.rowcount > 0:
            return

        try:
            with db.session.begin_nested():
                db.session.execute(text("""
                    INSERT INTO client_ip_known (server_id, client_ip, first_seen_at, last_seen_at)
                    VALUES (:server_id, :client_ip, :now, :now)
                """), {"server_id": server_id, "client_ip": client_ip, "now": now})
            return
        except IntegrityError:
            continue

    raise RuntimeError(
        f"_upsert_known_ip exhausted {_MAX_UPSERT_ATTEMPTS} attempts for "
        f"server_id={server_id} client_ip={client_ip}")


def record_client_ip_snapshot(server, engine: str, result: dict,
                              triggered_by_user_id: int | None = None) -> None:
    """Persists one Stage 1 on-demand snapshot. Never raises -- any
    failure is logged at WARNING and swallowed, exactly like every other
    best-effort audit write in this app."""
    try:
        _record(server, engine, result, triggered_by_user_id)
    except Exception:  # noqa: BLE001 — must never break the real check
        db.session.rollback()
        logger.warning(
            "Client IP snapshot persistence failed for server id=%s (engine=%s) — "
            "the Health -> Connections response itself is unaffected.",
            getattr(server, "id", None), engine, exc_info=True,
        )


def _record(server, engine: str, result: dict, triggered_by_user_id: int | None) -> None:
    now = _utcnow()
    hour_start = _floor_to_hour(now)
    self_ip = result.get("self_ip")

    exact_ip_entries = [
        (entry["ip"], entry["count"])
        for entry in (result.get("exact_ip") or [])
        if entry["ip"] != self_ip
    ]

    status, error_category = _determine_status(engine, result, has_real_ips=bool(exact_ip_entries))

    run = ClientIpSampleRun(
        server_id=server.id,
        sampled_at=now,
        hour_start=hour_start,
        engine=engine,
        sample_source="on_demand",
        status=status,
        ip_count=len(exact_ip_entries),
        total_observed_connections=sum(count for _, count in exact_ip_entries),
        error_category=error_category,
        app_instance=get_app_instance_id(),
        triggered_by_user_id=triggered_by_user_id,
    )
    db.session.add(run)
    db.session.flush()  # assigns run.id for the samples below, no commit yet

    if not exact_ip_entries:
        db.session.commit()
        return

    for ip, count in exact_ip_entries:
        try:
            with db.session.begin_nested():
                db.session.add(ClientIpConnectionSample(
                    run_id=run.id, server_id=server.id,
                    sampled_at=now, hour_start=hour_start,
                    client_ip=ip, observed_connections=count,
                ))
        except IntegrityError:
            # An astronomically rare exact (server_id, sampled_at,
            # client_ip) collision on the raw drill-down log -- only this
            # one row's SAVEPOINT is rolled back (by the `with` block
            # above), never the run row or any other IP already
            # processed in this same snapshot. The hourly/known tables
            # below are the real source of truth and are still updated
            # regardless -- this IP was genuinely observed even though
            # its raw debug-log row happened to collide.
            pass

        _upsert_hourly_stat(server.id, hour_start, ip, count)
        _upsert_known_ip(server.id, ip, now)

    db.session.commit()
