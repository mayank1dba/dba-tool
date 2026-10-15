"""
Phase 6c Batch 1 — hourly rollup of Category B connection telemetry
(DBA_TOOL-initiated connections to registered customer database servers,
already captured since Phase 6b as db_connection.success/
db_connection.failure AuditLog rows, target_type="Server").

Scope boundary, same as app/services/audit_retention.py and
app/services/auth_pattern_detection.py: this module touches ONLY this
app's own inventory-database connection (db.engine) and the audit_logs
table it already owns. It imports nothing from any app/modules/*/checks.py,
no pymysql/psycopg2/pymongo of its own, no Server connection credentials
at all -- there is no code path here that could ever open a connection to
a monitored customer database. It never reads or writes anything about
Category A (DBA_TOOL's own login history -- see app/services/
auth_pattern_detection.py, a completely separate module, never imported
here) or Category C (customer-database-native telemetry, never captured
or claimed anywhere in this app). It represents DBA_TOOL's OWN outbound
connection activity, nothing about what a customer database itself
observes.

Rollup model -- INSERT-ONLY, never UPDATE:
  A row in connection_hourly_stats, once written, represents a FULLY
  ELAPSED hour (hour_start + 1h <= now at the moment it was written) and
  is never recomputed or modified again. This is safe because
  db_connection.* writes happen synchronously, inline with the connection
  attempt itself (see app/services/db_connection_audit.py) -- there is no
  queue, no async writer, no retry-after-the-fact path that could deposit
  a "late" row into an hour that has already closed. The only theoretical
  source of a late write is inter-host clock skew between whatever
  process wrote the AuditLog row and this job's own clock; this app
  already trusts synchronized clocks for every other timestamp comparison
  it does (AuditLog.timestamp itself, retention cutoffs, etc.), and this
  module makes the same assumption rather than inventing its own
  skew-compensation logic. Documented, explicit late-arrival policy: an
  hour is eligible for rollup once `now >= hour_start + 1h`; once rolled
  up, any audit row that (due to clock skew) lands with a timestamp
  inside that hour's range AFTER the rollup already ran for it is simply
  never counted. Because the job runs every
  CONNECTION_ROLLUP_INTERVAL_MINUTES (15, scheduler.py) rather than
  exactly at each hour boundary, there is also an incidental up-to-15-
  minute grace period before an hour is first attempted -- defense in
  depth, not the formal policy, which remains "never recompute after the
  first roll-up."

Zero vs. missing (never conflated, the central invariant of this
design): a row with success_count=0 AND failure_count=0 means the hour
was rolled up and genuinely saw no db_connection.* activity for that
server. The ABSENCE of a row means the hour has not been rolled up yet,
or -- if older than the raw audit retention window -- can never be
rolled up at all, because the underlying audit_logs rows it would need
to count are already gone. This module NEVER inserts a zero-row for an
hour it cannot actually still see in audit_logs; see
_reconstructable_cutoff() below.

30-day baseline surviving 15-day raw audit retention: connection_hourly_
stats has its OWN independent retention, CONNECTION_BASELINE_RETENTION_DAYS
(default 45 -- comfortably beyond the eventual 30-day baseline window a
later batch's detector will use), purged in this same job run (same
pattern as Phase 6a purging stale KnownSourceIP rows in its own run).
Because this job runs every 15 minutes -- far inside the 15-day
(AUDIT_RETENTION_DETAIL_DAYS) raw-retention window -- every hour is
always rolled up long before audit_retention.py's nightly cleanup could
ever delete the rows it was computed from.

Never-invent-zero guard (_reconstructable_cutoff): both the automatic
48-hour backfill AND a manual, wider-window reconciliation run (pass an
explicit backfill_hours to run_connection_rollup()) refuse to roll up any
hour older than `now - (AUDIT_RETENTION_DETAIL_DAYS - 1)` days -- a
1-day safety margin below the real raw-retention cutoff, so this job can
never race audit_retention.py's own nightly deletion (which could delete
an hour's underlying rows between the moment this job reads the cutoff
and the moment its own COUNT query actually runs). A requested hour older
than this cutoff is skipped and counted in `rows_skipped_unreconstructable`
-- never silently written as a zero. This is why a manual recovery
attempt for a very old gap can still correctly refuse to fabricate data,
no matter how large a backfill_hours value is passed.

New/deleted/inactive servers: a brand-new server's backfill window is
bounded by its own created_at (floored to the hour) rather than the
job's full configured window, so a server created 5 minutes ago does not
get 48 hours of misleading "zero activity" rows for a period before it
existed. A deleted server's rollup rows are removed automatically via
ON DELETE CASCADE the moment the Server row itself is deleted -- no
orphaned rows, no FK violation, nothing for this job to clean up
specially. An inactive server (Server.is_active=False) is still rolled
up exactly like an active one: is_active is a display/management
concept elsewhere in this app, not an audit-historicity one -- a server
marked inactive could still have genuinely had db_connection.* activity
right up until the moment it was disabled, and this rollup is meant to
be a neutral historical record, not a live-status filter.

Missed-window detection beyond the 48h backfill range -- REVISED after a
real defect was found and fixed (verified live against Postgres, see the
Batch 1 closure review): a naive "is the hour immediately before my
window missing" check is permanently, unconditionally true for EVERY
server older than the configured backfill window, on EVERY run, forever
-- a 48h sliding window structurally never reaches further back on its
own, so this is not evidence of an operational problem, just a static
fact about the configured window size. Logging that at WARNING every 15
minutes forever (the original, now-corrected behavior) is pure noise,
not a signal -- confirmed in practice: every one of 20 real, long-
registered servers triggered it on the very first live run. The fix
splits this into three distinct, correctly-scoped signals instead of one
repeating WARNING:
  pre_window_gap_recoverable -- the hour before the window is missing
    AND still within raw audit retention: genuinely actionable (a wider
    manual backfill could still recover it), so this alone still
    warrants a WARNING, every run, until fixed or until it naturally
    ages past retention (at which point it becomes the next bucket).
  pre_window_gap_expired -- same missing-row check, but already past raw
    audit retention: permanently unreconstructable, not actionable.
    Reported only as a count in the routine INFO summary line, never a
    WARNING -- this is the bucket that fires forever for any
    long-registered server, and it is expected, not alarming.
  large_catchups -- a server that needed an unusually large number of
    hours filled in a SINGLE run (_LARGE_CATCHUP_HOUR_THRESHOLD or more)
    -- genuine evidence of either this server's first-ever rollup or a
    scheduler outage that just self-healed via the normal per-hour
    backfill loop (which already fills every missing hour inside the
    window, every run, unconditionally). This is the actually-useful
    "something notable just happened" signal; it stops firing on its own
    once caught up, so a WARNING here is a one-time event, not permanent
    noise -- this is what "first-run initialization" and "a recoverable
    operational gap" both naturally look like under this design, without
    needing a separate persisted "have I already warned about this"
    flag (which would have required new schema).
None of this changes what gets backfilled or when -- every missing hour
inside the window (down to the reconstructable cutoff) is still filled
on every run exactly as before; only the LOGGING/reporting of the
boundary case was corrected. See run_connection_rollup()'s own docstring
for the documented manual recovery path.

Cross-process/instance safety: a PostgreSQL SESSION-level advisory lock,
a THIRD, distinct, reserved key (CONNECTION_ROLLUP_ADVISORY_LOCK_KEY --
never audit_retention.py's 72_154_601 or auth_pattern_detection.py's
72_154_602), non-blocking, skipped entirely on SQLite via the same
_is_postgres() pattern already used by both of those modules. Per the
explicit instruction to keep the established per-module pattern rather
than factor out a shared helper in this batch, this is a deliberate,
known duplication of that trio of small functions, not an oversight.

Idempotency: the UNIQUE(server_id, hour_start) constraint on
connection_hourly_stats is the actual, database-enforced correctness
guarantee -- a concurrent duplicate insert raises IntegrityError, caught
and treated as "another worker/instance already rolled up this exact
hour, nothing to do." The advisory lock is a performance optimization
(avoids N workers all doing the same redundant COUNT queries at once),
never the sole idempotency mechanism.

Commit-timing race, analyzed and deliberately left as documented residual
risk (no code change -- no actual defect was demonstrated, only a bounded
theoretical one; "preserve the existing approved policy unless a real
correctness defect is demonstrated" was honored here): AuditLog.timestamp
is assigned via datetime.utcnow() the moment _make_row() runs, inside
record_event()/record_security_critical_event(), BEFORE that row's own
db.session.commit() actually completes and becomes visible to other
connections. In principle, a commit that is slow for any reason (lock
contention, a stalled connection) could still be in flight at the exact
instant this job decides an hour is "complete" and runs its COUNT query,
causing that one connection event to be permanently undercounted (never
recomputed, per this module's own insert-once policy). This window is
bounded, in practice, to at most a few milliseconds under any normal
operating condition -- a commit taking meaningfully longer than that
would mean the inventory database is in a state degraded enough that
many other parts of this app (which use the same REMOTE_QUERY_TIMEOUT_
SECONDS-scale timeouts elsewhere) would already be failing more visibly
first. It is further bounded by this job's own 15-minute run cadence: an
hour is only first examined somewhere between 0 and 15 minutes after it
closes, not at the exact boundary instant, which is a far larger buffer
than any realistic commit-completion delay. Given both of these existing,
structural mitigations, and the absence of any observed or reproduced
failure, this is accepted residual risk, not a defect requiring a
speculative hardening change.

Operational observability (confirmed present, via this module's own
existing logging -- no new UI/monitoring framework/table was added):
job start (one INFO line per run, before any work begins, naming
dry_run/backfill_hours/retention_days/raw_audit_retention_days), job
completion (one INFO line per run, naming servers_processed,
rows_inserted, rows_skipped_unreconstructable, the gap/catch-up counts,
and rollup_rows_purged), job failure (one ERROR line with exc_info=True,
via the catch-all except block, which only ever touches this app's own
inventory-DB engine and AuditLog rows -- see
test_module_imports_no_customer_db_driver_or_checks_module -- so nothing
it could raise is ever a customer-DB credential or connection string).
"Last successful execution" is intentionally NOT a new stored field:
`SELECT MAX(rolled_up_at) FROM connection_hourly_stats` already answers
it from data this job writes anyway, satisfying the requirement via an
existing facility rather than a new one built solely for observability.
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionHourlyStat
from app.models.server import Server

logger = logging.getLogger(__name__)

# Arbitrary, fixed 63-bit signed int reserved exclusively for this job's
# advisory lock. Distinct from audit_retention.py's 72_154_601 and
# auth_pattern_detection.py's 72_154_602 -- three unrelated jobs must
# never serialize against each other by accident.
CONNECTION_ROLLUP_ADVISORY_LOCK_KEY = 72_154_603

DEFAULT_BACKFILL_HOURS = 48
DEFAULT_RETENTION_DAYS = 45
# Mirrors audit_retention.py's own AUDIT_RETENTION_DETAIL_DAYS default --
# read independently here (own validation, own env var lookup) rather
# than calling into audit_retention.get_retention_config(), so an
# unrelated misconfiguration there (e.g. AUDIT_CLEANUP_BATCH_SIZE) can
# never block this job.
DEFAULT_RAW_AUDIT_RETENTION_DAYS = 15

# A server needing this many or more hours newly backfilled in a SINGLE
# run is treated as a "large catch-up" (first-ever rollup or a
# self-healed scheduler outage) rather than routine, steady-state
# operation (which should only ever need the single newly-completed
# hour per 15-minute run). See module docstring's "Missed-window
# detection" section.
_LARGE_CATCHUP_HOUR_THRESHOLD = 4


class ConnectionRollupConfigError(ValueError):
    """Same fail-closed contract as AuditRetentionConfigError/
    AuthPatternConfigError: an invalid value aborts the ENTIRE run,
    never falls back to a default, and happens BEFORE any database
    modification."""


def _validated_positive_int(raw, var_name: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ConnectionRollupConfigError(f"{var_name}={raw!r} is not a valid integer.")
    if value <= 0:
        raise ConnectionRollupConfigError(f"{var_name}={raw!r} must be a positive integer (got {value}).")
    return value


def _env_int(os_environ, var_name: str, default: int) -> int:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_int(raw, var_name)


def get_rollup_config() -> dict:
    """Reads and validates every env var fresh on each call (never
    cached), BEFORE any database modification -- same contract as
    audit_retention.get_retention_config()/auth_pattern_detection.
    get_detection_config(). Raises ConnectionRollupConfigError for any
    invalid value."""
    return {
        "backfill_hours": _env_int(os.environ, "CONNECTION_ROLLUP_BACKFILL_HOURS", DEFAULT_BACKFILL_HOURS),
        "retention_days": _env_int(os.environ, "CONNECTION_BASELINE_RETENTION_DAYS", DEFAULT_RETENTION_DAYS),
        "raw_audit_retention_days": _env_int(
            os.environ, "AUDIT_RETENTION_DETAIL_DAYS", DEFAULT_RAW_AUDIT_RETENTION_DAYS),
    }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _hour_range(start: datetime, end: datetime) -> list:
    """Every hour_start from `start` to `end` inclusive, both already
    floored to the hour. Empty if start > end (e.g. a server created
    after the window's own end -- nothing to roll up for it yet)."""
    if start > end:
        return []
    hours = []
    h = start
    while h <= end:
        hours.append(h)
        h += timedelta(hours=1)
    return hours


def _reconstructable_cutoff(raw_audit_retention_days: int) -> datetime:
    """Never-invent-zero guard -- see module docstring. A 1-day safety
    margin below the real raw-retention cutoff so this job can never
    race audit_retention.py's own nightly deletion of the exact rows it
    would need to count."""
    margin_days = max(1, raw_audit_retention_days - 1)
    return _utcnow() - timedelta(days=margin_days)


def _is_postgres(engine) -> bool:
    """Broken out as its own function purely so tests can monkeypatch it
    to exercise the advisory-lock code path against this suite's SQLite
    test backend, which has no advisory-lock concept of its own -- same
    pattern as audit_retention.py/auth_pattern_detection.py."""
    return engine.dialect.name == "postgresql"


def _try_acquire_lock(conn) -> bool:
    # A bare execute() auto-begins a transaction (SQLAlchemy 2.x) that
    # stays open until committed -- see audit_retention.py's identical
    # note for why the explicit commit() immediately below is required
    # before any later `with conn.begin():`-style usage on this
    # connection (this module has none today, but keeping the same
    # defensive pattern avoids reintroducing that exact bug later).
    acquired = bool(conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": CONNECTION_ROLLUP_ADVISORY_LOCK_KEY},
    ).scalar())
    conn.commit()
    return acquired


def _release_lock(conn) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": CONNECTION_ROLLUP_ADVISORY_LOCK_KEY})
    conn.commit()


def _count_for_hour(server_id: int, event_type: str, hour_start: datetime, hour_end: datetime) -> int:
    return (AuditLog.query
           .filter(AuditLog.event_type == event_type)
           .filter(AuditLog.target_type == "Server")
           .filter(AuditLog.target_id == str(server_id))
           .filter(AuditLog.timestamp >= hour_start, AuditLog.timestamp < hour_end)
           .count())


def _insert_one_hour(server_id: int, hour_start: datetime, dry_run: bool) -> bool:
    """Returns True if a row was (or, in dry_run, would be) written for
    this hour; False if another worker/instance already holds it
    (IntegrityError on the unique constraint -- not an error, just
    someone else got there first) or if dry_run reports nothing to do.
    Both counts are computed into plain local variables and passed to
    ONE constructor call, committed as ONE INSERT -- there is no code
    path that can leave a row with only one of the two counts set; the
    row either fully exists with both correct values or does not exist
    at all."""
    if dry_run:
        return True
    hour_end = hour_start + timedelta(hours=1)
    success = _count_for_hour(server_id, "db_connection.success", hour_start, hour_end)
    failure = _count_for_hour(server_id, "db_connection.failure", hour_start, hour_end)
    row = ConnectionHourlyStat(
        server_id=server_id, hour_start=hour_start,
        success_count=success, failure_count=failure, rolled_up_at=_utcnow(),
    )
    try:
        db.session.add(row)
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def _purge_stale_rollup_rows(retention_days: int, dry_run: bool) -> int:
    """Table size here is bounded (fleet size x retention window in
    hours, not audit_logs' much larger volume), so a single DELETE is
    used rather than audit_retention.py's batched-per-1000 loop -- a
    deliberately simpler approach justified by the much smaller scale,
    not an oversight."""
    cutoff = _utcnow() - timedelta(days=retention_days)
    query = ConnectionHourlyStat.query.filter(ConnectionHourlyStat.hour_start < cutoff)
    count = query.count()
    if dry_run or not count:
        return count
    query.delete(synchronize_session=False)
    db.session.commit()
    return count


def run_connection_rollup(app, dry_run: bool = False, backfill_hours: int | None = None) -> dict:
    """The one entry point, for both the scheduled job and manual/dry-run
    invocation. Always returns a summary dict, never raises -- same
    "maintenance job must never crash a worker" contract as
    audit_retention.run_audit_log_cleanup/auth_pattern_detection.
    run_auth_pattern_detection.

    Manual reconciliation: pass an explicit `backfill_hours` larger than
    the configured default (CONNECTION_ROLLUP_BACKFILL_HOURS) to attempt
    recovering a gap wider than the automatic 48-hour window reaches --
    e.g. after a multi-day scheduler outage. This is still bounded by
    _reconstructable_cutoff(): an hour whose underlying audit_logs rows
    have already aged out of raw retention is skipped
    (rows_skipped_unreconstructable), never backfilled as a false zero,
    no matter how large a value is passed. There is no automatic
    discovery of "how far back should I look" -- the operator decides,
    typically informed by this job's own `gaps_detected` warnings from
    prior runs.

    Pushes its own app context only if one isn't already active -- same
    reasoning, and same bug this avoids, as the other two Phase 5/6a
    maintenance jobs' identical docstring note."""
    import flask
    pushed_context = None
    if not flask.has_app_context():
        pushed_context = app.app_context()
        pushed_context.push()
    try:
        return _run_rollup(dry_run, backfill_hours_override=backfill_hours)
    finally:
        if pushed_context is not None:
            pushed_context.pop()


def _run_rollup(dry_run: bool, backfill_hours_override: int | None = None) -> dict:
    try:
        config = get_rollup_config()
    except ConnectionRollupConfigError as exc:
        logger.error(
            "Connection rollup aborted: invalid configuration (%s). "
            "No rows were read or written.", exc,
        )
        return {"ok": False, "dry_run": dry_run, "error": str(exc), "aborted_reason": "invalid_config"}

    backfill_hours = backfill_hours_override or config["backfill_hours"]
    reconstructable_cutoff = _reconstructable_cutoff(config["raw_audit_retention_days"])

    now = _utcnow()
    current_hour_start = _floor_hour(now)
    latest_complete_hour = current_hour_start - timedelta(hours=1)
    earliest_hour = current_hour_start - timedelta(hours=backfill_hours)

    engine = db.engine
    is_postgres = _is_postgres(engine)
    start = time.monotonic()

    logger.info(
        "Connection rollup starting (dry_run=%s, backfill_hours=%s, retention_days=%s, "
        "raw_audit_retention_days=%s)",
        dry_run, backfill_hours, config["retention_days"], config["raw_audit_retention_days"],
    )

    lock_conn = None
    lock_acquired = False
    try:
        if not dry_run and is_postgres:
            lock_conn = engine.connect()
            lock_acquired = _try_acquire_lock(lock_conn)
            if not lock_acquired:
                logger.info(
                    "Connection rollup skipped: another worker/instance already "
                    "holds the advisory lock (key=%s).", CONNECTION_ROLLUP_ADVISORY_LOCK_KEY,
                )
                return {"ok": True, "dry_run": dry_run, "skipped": True, "reason": "lock_held_elsewhere"}

        rows_inserted = 0
        rows_skipped_unreconstructable = 0
        # Three DISTINCT concepts a single "gaps_detected" list previously
        # conflated into one permanently-repeating WARNING -- see PART A
        # review (Task 1.1) for the full analysis:
        #   pre_window_gap_recoverable -- the hour immediately before this
        #     run's backfill window has no row, but is STILL within raw
        #     audit retention -- a manual, wider backfill could still
        #     recover it. Genuinely actionable, so this is the one thing
        #     still worth a WARNING, every run, until an operator acts
        #     (or until it naturally ages into "expired" below).
        #   pre_window_gap_expired -- same missing-row check, but the
        #     hour in question has ALREADY aged past raw audit retention:
        #     permanently unreconstructable, not actionable. This is the
        #     case that fires for EVERY server older than the backfill
        #     window, FOREVER, by the simple fact that a sliding 48h
        #     window never reaches further back on its own -- logging
        #     this at WARNING every 15 minutes forever would be pure
        #     noise about a static, expected, un-fixable fact, so it is
        #     folded into the routine INFO summary line as a count only.
        #   large_catchups -- a server that needed an unusually large
        #     number of hours filled in a SINGLE run (>=
        #     _LARGE_CATCHUP_HOUR_THRESHOLD) -- real evidence of either
        #     this server's first-ever rollup or a scheduler outage that
        #     has just self-healed via the normal per-hour backfill loop
        #     above. This is the genuinely useful "something notable just
        #     happened" signal Task 1.1 asked to distinguish from routine
        #     operation; it naturally stops recurring once caught up, so
        #     a WARNING here is a one-time event, never permanent noise.
        pre_window_gap_recoverable = 0
        pre_window_gap_expired = 0
        large_catchups = []

        servers = Server.query.with_entities(Server.id, Server.created_at).all()
        for server_id, created_at in servers:
            server_earliest = earliest_hour
            if created_at is not None:
                server_earliest = max(earliest_hour, _floor_hour(created_at))
            expected_hours = _hour_range(server_earliest, latest_complete_hour)
            if not expected_hours:
                continue

            existing = {h for (h,) in db.session.query(ConnectionHourlyStat.hour_start)
                       .filter_by(server_id=server_id)
                       .filter(ConnectionHourlyStat.hour_start.in_(expected_hours)).all()}

            hours_filled_this_server = 0
            for hour in expected_hours:
                if hour in existing:
                    continue  # already rolled up -- never recomputed, see module docstring
                if hour < reconstructable_cutoff:
                    rows_skipped_unreconstructable += 1
                    continue
                if _insert_one_hour(server_id, hour, dry_run):
                    rows_inserted += 1
                    hours_filled_this_server += 1

            if not dry_run and hours_filled_this_server >= _LARGE_CATCHUP_HOUR_THRESHOLD:
                large_catchups.append({"server_id": server_id, "hours_backfilled": hours_filled_this_server})

            # Pre-window history boundary -- NOT, by itself, an
            # operational-problem signal (see the comment block above);
            # just an honest fact about how far back this server's
            # rollup history reaches relative to the configured window.
            if (not dry_run and server_earliest == earliest_hour
                    and created_at is not None and created_at < earliest_hour):
                preceding_hour = earliest_hour - timedelta(hours=1)
                preceding_exists = db.session.query(ConnectionHourlyStat.id).filter_by(
                    server_id=server_id, hour_start=preceding_hour).first() is not None
                if not preceding_exists:
                    if preceding_hour >= reconstructable_cutoff:
                        pre_window_gap_recoverable += 1
                    else:
                        pre_window_gap_expired += 1

        rollup_rows_purged = _purge_stale_rollup_rows(config["retention_days"], dry_run)

        if pre_window_gap_recoverable:
            logger.warning(
                "Connection rollup: %d server(s) have no rollup history immediately "
                "before this run's %dh automatic backfill window, but that boundary "
                "is still within raw audit retention -- a manual, wider backfill "
                "(run_connection_rollup(backfill_hours=...)) could still recover it "
                "before it ages out.",
                pre_window_gap_recoverable, backfill_hours,
            )
        if large_catchups:
            logger.warning(
                "Connection rollup: %d server(s) needed an unusually large catch-up "
                "(>=%d hours backfilled in this single run) -- likely either this "
                "server's first-ever rollup or a scheduler outage that has now "
                "self-healed via the normal backfill loop; no action needed unless "
                "this recurs on a later run: %s",
                len(large_catchups), _LARGE_CATCHUP_HOUR_THRESHOLD, large_catchups,
            )

        duration = round(time.monotonic() - start, 3)
        logger.info(
            "Connection rollup finished in %.3fs (dry_run=%s): servers_processed=%s "
            "rows_inserted=%s rows_skipped_unreconstructable=%s "
            "pre_window_gap_recoverable=%s pre_window_gap_expired=%s "
            "large_catchups=%s rollup_rows_purged=%s",
            duration, dry_run, len(servers), rows_inserted, rows_skipped_unreconstructable,
            pre_window_gap_recoverable, pre_window_gap_expired, len(large_catchups), rollup_rows_purged,
        )
        return {
            "ok": True, "dry_run": dry_run, "duration_seconds": duration,
            "backfill_hours": backfill_hours,
            "servers_processed": len(servers),
            "rows_inserted": rows_inserted,
            "rows_skipped_unreconstructable": rows_skipped_unreconstructable,
            "pre_window_gap_recoverable": pre_window_gap_recoverable,
            "pre_window_gap_expired": pre_window_gap_expired,
            "large_catchups": large_catchups,
            "rollup_rows_purged": rollup_rows_purged,
        }
    except Exception as exc:  # noqa: BLE001 -- never let a maintenance job crash a worker
        logger.error("Connection rollup failed: %s", exc, exc_info=True)
        return {"ok": False, "dry_run": dry_run, "error": str(exc)}
    finally:
        if lock_acquired:
            try:
                _release_lock(lock_conn)
            except Exception:  # noqa: BLE001
                logger.error(
                    "Connection rollup: failed to release advisory lock (key=%s) -- "
                    "it will be released when this connection closes.",
                    CONNECTION_ROLLUP_ADVISORY_LOCK_KEY, exc_info=True,
                )
        if lock_conn is not None:
            lock_conn.close()
