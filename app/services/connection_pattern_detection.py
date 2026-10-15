"""
Phase 6c Batch 2 -- new-operation-category detection over Category B data
(db_connection.success/db_connection.failure audit events' own
operation_category detail field, captured since Phase 6b) ONLY. Never
touches Category A (DBA_TOOL's own login history -- see
app/services/auth_pattern_detection.py, a completely separate, untouched
module) or Category C (customer-database-native telemetry, never claimed
or captured anywhere in this app).

Reuses Phase 6c Batch 1's connection_known_operation_categories table
(schema created, left unused, in app/services/connection_rollup.py's own
batch) for BOTH:
  (a) the per-(server_id, operation_category) "have we ever seen this
      before" baseline/dedup state -- a direct structural port of Phase
      6a's KnownSourceIP pattern, applied to Category B, and
  (b) -- new in this batch -- ALSO the per-server "has this server ever
      completed baseline initialization at all" marker, via one reserved
      sentinel row per server (operation_category =
      _BASELINE_MARKER_CATEGORY, a constant guaranteed, by assertion at
      import time, to never collide with any real operation_category
      string used anywhere in this app).

Why the sentinel row, and no new table: a PER-CATEGORY table cannot, on
its own, distinguish "this server has never been checked" from "this
server WAS checked and genuinely has zero categories so far" -- both
look identical (zero rows) unless a separate signal exists. Rather than
adding a new table purely to hold that one boolean per server, this
batch reuses the EXISTING table (as the task explicitly directed) and
its EXISTING UNIQUE(server_id, operation_category) constraint: the
sentinel is just one more row in the same table, atomically inserted and
raced over exactly like a real category. No new schema was needed or
added.

Cold-start / baseline semantics (the three states this batch must
distinguish, per the explicit requirement):
  NEVER INITIALIZED     -- no sentinel row exists for this server.
  INITIALIZED, ZERO      -- sentinel row exists; zero real category rows.
  INITIALIZED, N KNOWN   -- sentinel row exists; N real category rows.
On a server's FIRST-ever detection run (sentinel absent): every DISTINCT
operation_category already present in that server's db_connection.*
history, scanned back CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS (default
= AUDIT_RETENTION_DETAIL_DAYS, i.e. "everything that could possibly
still exist" -- a window narrower than raw retention could miss an old-
but-real category and wrongly flag it as new on the very next run), is
recorded SILENTLY -- no alerts -- then the sentinel row is inserted
LAST. If a process crashes between recording categories and the
sentinel, the server is simply still "never initialized" on the next
run, which safely re-runs the (idempotent, insert-wins) baseline scan --
no partial/corrupt state is possible, since re-recording an
already-known category is a harmless no-op. Every run AFTER the sentinel
exists only scans a short, recent incremental window
(CONNECTION_PATTERN_LOOKBACK_MINUTES, default 1440) and alerts on any
genuinely new category found there -- EXCEPT this window self-extends
backward to this server's own last-successfully-processed timestamp
whenever that is older than the fixed window (see
_effective_lookback_cutoff()'s own docstring). This closes a real,
confirmed gap found during the Batch 2 review: a FIXED window alone can
permanently and silently miss a one-off category that appeared only
during a scheduler outage longer than that window and never recurred.

Retention-cleanup robustness (explicit requirement: "verify that
retention cleanup cannot make a previously initialized server appear new
again"): THIS BATCH ADDS NO retention/purge job for
connection_known_operation_categories at all -- not an oversight.
Because nothing ever ages rows out of this table, a server's sentinel
row (and its real category rows) can never be purged, so "never
initialized vs. initialized" can never regress. For context, NOT touched
or fixed here (per the explicit instruction not to modify Phase 6a):
auth_pattern_detection.py's own _purge_stale_known_ips CAN cause an
analogous regression today -- after AUTH_KNOWN_IP_RETENTION_DAYS of
dormancy, ALL of a user's known IPs age out, and their next login is
silently treated as a fresh cold start. This batch's sentinel-row design
is immune to that same class of bug specifically because it has no purge
mechanism at all to trigger it. If a FUTURE batch ever adds retention
for this table, it MUST exclude the sentinel row from that purge.

Idempotency -- a real database constraint, not just check-then-insert:
the alert-worthy state transition for a (server_id, operation_category)
pair is "insert its ConnectionKnownOperationCategory row for the first
time." That insert is protected by the SAME UNIQUE(server_id,
operation_category) constraint Batch 1 already created -- a concurrent
process racing to record the same pair gets a real IntegrityError, never
a check-then-insert race window. The audit alert is only ever written
AFTER successfully winning that insert, so two processes can never both
alert for the same pair -- this is the literal database constraint Task
2 asked for, independent of (and a stronger guarantee than) the advisory
lock below. A defense-in-depth fingerprint check against audit_logs
mirrors auth_pattern.py's own "pure defense-in-depth" note for the same
reason: the table constraint already makes a duplicate alert
structurally unreachable.

Naturally idempotent under re-scanning -- a structural strength, not
luck: unlike connection_rollup.py's count-based rollup (where
re-counting an already-processed hour would silently corrupt a number,
which is exactly why that job is insert-once/never-recompute), this
detector's "is this category known yet" check is safe to re-evaluate any
number of times -- from overlapping lookback windows, after a restart,
or by multiple racing workers -- because re-observing an already-known
category is always a safe no-op, never a double-alert, by construction
of the insert-wins pattern above. This also means "late-arriving events"
and "duplicate audit events" need no special handling here: whichever
run first observes a category wins the insert and the alert; every
later observation of the SAME category, from any source, is already a
no-op.

Batch 3 idempotency -- CLOSED in the Batch 3 hardening pass (originally
reported as a gap, now fixed): connection_pattern.repeated_failures is
now backed by a real database constraint,
REPEATED_FAILURES_FINGERPRINT_INDEX_NAME -- a partial unique index on
audit_logs(target_id), scoped ONLY to event_type =
'connection_pattern.repeated_failures' via its own WHERE clause, so it
cannot affect, reject, or even see a row of any other event_type
(auth_pattern.repeated_failures included, even though that detector
computes its OWN fingerprints using the literal string "repeated_
failures" too -- the two can never collide in a way this constraint
would reject, since the WHERE clause partitions them by event_type
first). See ensure_repeated_failures_fingerprint_constraint() /
drop_repeated_failures_fingerprint_constraint() for the idempotent,
reversible "migration" (this repo has no Alembic anywhere -- confirmed,
not assumed -- so this follows the SAME hand-written, idempotent-DDL-
function pattern already established by app/rbac_v2_seed.py's own
_add_role_id_column_if_missing, rather than introducing new migration
tooling for one index).

The write path still does its existing cheap pre-check (_alert_already_
recorded) as a fast, common-case optimization -- but the actual
correctness guarantee now comes from the real unique constraint: if two
processes somehow both pass the pre-check (the advisory lock makes this
exercised-in-practice probability effectively zero under normal
scheduled operation, but the constraint does not depend on that), only
one insert can ever succeed; the loser's attempt raises IntegrityError
inside record_standalone_security_event()'s own try/except, which
already rolls back and (by that shared, deliberately-unmodified
function's own existing contract) logs an ERROR regardless of cause.
One cheap follow-up re-check right after ADDS a clarifying INFO line
specifically for this one benign, EXPECTED outcome ("another worker
already recorded this, constraint worked correctly") -- it does not and
cannot suppress audit_service.py's own generic ERROR log (not modified
here, to keep this fix scoped to this module only), so an operator
reading logs after a real race sees BOTH lines: the shared module's
existing ERROR (unavoidable, same as any other audit-write exception)
immediately followed by this module's own INFO note explaining what
actually happened.

This is now exactly as database-enforced as new_operation_category's own
idempotency -- the only remaining, SEPARATE, already-documented
limitation is the fixed-window-vs-rolling-cooldown tradeoff described in
_detect_repeated_failures_for_server()'s own docstring, which this
hardening pass deliberately did not attempt to also close (different
problem, explicitly out of scope for this specific fix).

Batch 4 idempotency -- CLOSED in the post-Batch-4 hardening pass
(originally reported as a gap in the Batch 4 report, approved and fixed
immediately after): connection_pattern.volume_spike is now backed by
VOLUME_SPIKE_FINGERPRINT_INDEX_NAME, a partial unique index on
audit_logs(target_id) scoped ONLY to event_type =
'connection_pattern.volume_spike' via its own WHERE clause -- it cannot
affect, reject, or even see a row of any other event_type, including
connection_pattern.repeated_failures (protected by its own, separately-
scoped REPEATED_FAILURES_FINGERPRINT_INDEX_NAME) or connection_pattern.
new_operation_category (protected by connection_known_operation_
categories' own UNIQUE constraint, a different mechanism entirely). See
ensure_volume_spike_fingerprint_constraint() / drop_volume_spike_
fingerprint_constraint() for the idempotent, reversible migration --
same hand-written DDL-function convention as every other schema change
in this engagement (this repo has no Alembic -- confirmed, not assumed).

All three connection_pattern.* detectors are now equally database-
enforced for idempotency. The only remaining, SEPARATE, already-
documented limitation across any of them is repeated_failures' own
fixed-window-vs-rolling-cooldown tradeoff (see that function's own
docstring) -- unrelated to database-level duplicate prevention, and
explicitly out of scope for any of this idempotency hardening work.

Security-critical write choice: the known-category row is committed on
its own (as the atomic race-gate, above), separately from the audit
alert that follows it. This means the alert uses
record_standalone_security_event (no coupled business mutation to fail
closed with -- the mutation already committed moments earlier), NOT
record_security_critical_event. This accepts the SAME best-effort,
non-blocking audit-write-failure risk every other standalone security
event in this app already accepts (see audit_service.py's own module
docstring) -- not a new or special risk introduced by this detector.

Cross-process/instance safety: a PostgreSQL SESSION-level advisory lock,
a FOURTH distinct reserved key (CONNECTION_PATTERN_ADVISORY_LOCK_KEY --
never audit_retention.py's 72_154_601, auth_pattern_detection.py's
72_154_602, or connection_rollup.py's 72_154_603), non-blocking, skipped
entirely on SQLite via the same _is_postgres() pattern used by all three
of those modules. Purely a performance optimization (avoids every worker
doing the same redundant scan at once) -- correctness already comes from
the database constraint above, with or without this lock.

Scope boundary, same as every other Phase 5/6a/6c module: this module
touches ONLY this app's own inventory-database connection (db.engine)
and the audit_logs/connection_known_operation_categories tables it
already owns. It imports no customer-DB driver, no checks.py module, and
no Category A code (auth_pattern.py / auth_pattern_detection.py) at all
-- see test_module_imports_no_customer_db_driver_or_checks_module and
test_module_never_imports_auth_pattern_detection.
"""

import hashlib
import json
import logging
import os
import statistics
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionHourlyStat, ConnectionKnownOperationCategory

logger = logging.getLogger(__name__)

# Arbitrary, fixed 63-bit signed int reserved exclusively for this job's
# advisory lock. Distinct from audit_retention.py's 72_154_601,
# auth_pattern_detection.py's 72_154_602, and connection_rollup.py's
# 72_154_603 -- four unrelated jobs must never serialize against each
# other by accident.
CONNECTION_PATTERN_ADVISORY_LOCK_KEY = 72_154_604

DEFAULT_LOOKBACK_MINUTES = 1440            # 24h -- bounds query cost, tolerates a missed run
DEFAULT_BASELINE_LOOKBACK_DAYS = 15        # matches AUDIT_RETENTION_DETAIL_DAYS default -- see module docstring
DEFAULT_FAILURE_WINDOW_MINUTES = 15        # Batch 3 -- see module docstring's repeated_failures section
DEFAULT_FAILURE_THRESHOLD = 5              # absolute floor, same reasoning as auth_pattern_detection.py's own

# Batch 4 -- volume_spike. See _detect_volume_spikes()'s own docstring
# for the full algorithm and the statistical/absolute hybrid reasoning.
DEFAULT_SPIKE_MIN_BASELINE_SAMPLES = 14
DEFAULT_SPIKE_K = 3.0
DEFAULT_SPIKE_MIN_ABSOLUTE_COUNT = 20
DEFAULT_BASELINE_WINDOW_DAYS = 30

# Reserved sentinel marking "this server has completed baseline
# initialization" -- stored as an ordinary row in the SAME table real
# operation categories live in (server_id, this constant as
# operation_category), never a real category string. Deliberately
# dunder-shaped so it cannot collide with any real, short, lowercase/
# underscore operation_category label defined as a literal in a
# checks.py/killer.py/explainer.py/load_runner.py call site.
_BASELINE_MARKER_CATEGORY = "__baseline_initialized__"

# Every real operation_category value used anywhere audited_connection()
# is called in this app today (health/connections/servers/replication/
# storage/slow_queries/query_monitor/explainer/index_tester/users
# checks.py files) -- kept here purely as a living safety check (see the
# assertion below), not as an allowlist the detector enforces at
# runtime: a genuinely new, real operation_category string added by a
# future module is exactly the kind of thing this detector exists to
# notice and alert on, so it must never be hardcoded as a filter.
_KNOWN_REAL_OPERATION_CATEGORIES = frozenset({
    "health_check", "connection_detail_view", "server_detail_drilldown",
    "replication_check", "storage_check", "storage_drilldown", "slow_query_check",
    "query_monitor_list", "bulk_kill_preview", "query_kill", "explain",
    "index_test_connection_check", "index_impact_test", "index_test_schema_read",
    "user_privilege_audit",
    # Phase 6b/6c Batch 3 hardening -- the two confirmed Phase 6b
    # instrumentation gaps found via the engine-coverage matrix, now closed.
    "slow_log_path_detection", "health_incident_check",
})
assert _BASELINE_MARKER_CATEGORY not in _KNOWN_REAL_OPERATION_CATEGORIES, (
    "baseline sentinel must never collide with a real operation_category value"
)


class ConnectionPatternConfigError(ValueError):
    """Same fail-closed contract as every other Phase 5/6a/6c config
    error: an invalid value aborts the ENTIRE run, never falls back to a
    default, and happens BEFORE any database modification."""


def _validated_positive_int(raw, var_name: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ConnectionPatternConfigError(f"{var_name}={raw!r} is not a valid integer.")
    if value <= 0:
        raise ConnectionPatternConfigError(f"{var_name}={raw!r} must be a positive integer (got {value}).")
    return value


def _env_int(os_environ, var_name: str, default: int) -> int:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_int(raw, var_name)


def _validated_positive_float(raw, var_name: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ConnectionPatternConfigError(f"{var_name}={raw!r} is not a valid number.")
    if value <= 0:
        raise ConnectionPatternConfigError(f"{var_name}={raw!r} must be a positive number (got {value}).")
    return value


def _env_float(os_environ, var_name: str, default: float) -> float:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_float(raw, var_name)


def get_detection_config() -> dict:
    """Reads and validates every env var fresh on each call (never
    cached), BEFORE any database modification."""
    return {
        "lookback_minutes": _env_int(os.environ, "CONNECTION_PATTERN_LOOKBACK_MINUTES", DEFAULT_LOOKBACK_MINUTES),
        "baseline_lookback_days": _env_int(
            os.environ, "CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS", DEFAULT_BASELINE_LOOKBACK_DAYS),
        "failure_window_minutes": _env_int(
            os.environ, "CONNECTION_PATTERN_FAILURE_WINDOW_MINUTES", DEFAULT_FAILURE_WINDOW_MINUTES),
        "failure_threshold": _env_int(
            os.environ, "CONNECTION_PATTERN_FAILURE_THRESHOLD", DEFAULT_FAILURE_THRESHOLD),
        "spike_min_baseline_samples": _env_int(
            os.environ, "CONNECTION_SPIKE_MIN_BASELINE_SAMPLES", DEFAULT_SPIKE_MIN_BASELINE_SAMPLES),
        "spike_k": _env_float(os.environ, "CONNECTION_SPIKE_K", DEFAULT_SPIKE_K),
        "spike_min_absolute_count": _env_int(
            os.environ, "CONNECTION_SPIKE_MIN_ABSOLUTE_COUNT", DEFAULT_SPIKE_MIN_ABSOLUTE_COUNT),
        "baseline_window_days": _env_int(
            os.environ, "CONNECTION_BASELINE_WINDOW_DAYS", DEFAULT_BASELINE_WINDOW_DAYS),
    }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _floor_hour(dt: datetime) -> datetime:
    """Identical one-line algorithm to connection_rollup.py's own
    _floor_hour -- duplicated rather than imported across these two
    sibling detector/rollup modules, which deliberately never import
    each other, for something this trivial."""
    return dt.replace(minute=0, second=0, microsecond=0)


def _is_postgres(engine) -> bool:
    """Broken out as its own function purely so tests can monkeypatch it
    to exercise the advisory-lock code path against this suite's SQLite
    test backend -- same pattern as every other Phase 5/6a/6c job."""
    return engine.dialect.name == "postgresql"


def _try_acquire_lock(conn) -> bool:
    acquired = bool(conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": CONNECTION_PATTERN_ADVISORY_LOCK_KEY},
    ).scalar())
    conn.commit()  # close out the autobegun transaction -- see connection_rollup.py's identical note
    return acquired


def _release_lock(conn) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": CONNECTION_PATTERN_ADVISORY_LOCK_KEY})
    conn.commit()


# ── Database-enforced idempotency for repeated_failures (Batch 3
#    hardening -- was previously check-then-insert only, same as
#    Phase 6a's own repeated_failures detector; see the module docstring's
#    "Batch 3 idempotency" section for the full reasoning). This repo has
#    no Alembic anywhere (not in requirements.txt, no migrations/
#    directory -- confirmed, not assumed); every prior schema change in
#    this engagement used db.create_all() plus a hand-written, idempotent
#    DDL function for anything create_all() itself can't do to an
#    EXISTING table (see app/rbac_v2_seed.py's own
#    _add_role_id_column_if_missing for the established precedent this
#    follows exactly). Bootstrapping Alembic for one index would be a
#    materially bigger, unrequested change than the index itself, so this
#    uses that same established pattern instead -- confirmed with the
#    user before implementing.
#
# Schema validated before writing this (not assumed): audit_logs.target_id
# is String(100); every fingerprint here is a 64-hex-char sha256 digest,
# comfortably within that length. A real-Postgres scan for existing
# connection_pattern.repeated_failures rows with a duplicate target_id
# found zero -- safe to add a UNIQUE index with no pre-existing
# violation to clean up first.
REPEATED_FAILURES_FINGERPRINT_INDEX_NAME = "ux_audit_logs_connpattern_repfail_fingerprint"


def _repeated_failures_fingerprint_index_sql() -> str:
    """Partial unique index, scoped ONLY to connection_pattern.
    repeated_failures -- every other event_type (including
    auth_pattern.repeated_failures, auth_pattern.new_source_ip,
    connection_pattern.new_operation_category, and every ordinary
    administrative/operational event) is completely unaffected: this
    constraint structurally cannot reject or interact with a row of any
    other event_type, since the WHERE clause excludes them from the
    index entirely. Portable to both Postgres and SQLite (partial
    indexes are supported by both, confirmed -- SQLite since 3.8.0),
    which is why this suite's own tests can exercise the real
    IntegrityError path without needing a live Postgres connection."""
    return (
        f"CREATE UNIQUE INDEX {REPEATED_FAILURES_FINGERPRINT_INDEX_NAME} "
        "ON audit_logs (target_id) "
        "WHERE event_type = 'connection_pattern.repeated_failures'"
    )


def ensure_repeated_failures_fingerprint_constraint(engine) -> bool:
    """Idempotent 'migration' -- safe to call any number of times,
    including against a database that already has this index. Returns
    True if the index was newly created, False if it already existed.
    Must be run once, explicitly, by an operator (or this phase's own
    verification script) against a real deployment -- NOT wired into
    create_app() or any request path, same reasoning as init_rbac_v2.py's
    own docstring on why DDL must never race across concurrently-starting
    gunicorn workers."""
    from sqlalchemy import inspect as _inspect
    existing = {idx["name"] for idx in _inspect(engine).get_indexes("audit_logs")}
    if REPEATED_FAILURES_FINGERPRINT_INDEX_NAME in existing:
        return False
    with engine.begin() as conn:
        conn.execute(text(_repeated_failures_fingerprint_index_sql()))
    return True


def drop_repeated_failures_fingerprint_constraint(engine) -> bool:
    """Rollback procedure -- the ENTIRE rollback for this hardening is
    dropping this one index; nothing else in the schema, nothing else in
    this module's behavior, depends on it existing (the fingerprint
    check-then-insert path above still works exactly as it did before
    this index existed -- the index only makes that check's guarantee
    atomic, it is not load-bearing for any other logic). Returns True if
    the index existed and was dropped, False if it was already absent."""
    from sqlalchemy import inspect as _inspect
    existing = {idx["name"] for idx in _inspect(engine).get_indexes("audit_logs")}
    if REPEATED_FAILURES_FINGERPRINT_INDEX_NAME not in existing:
        return False
    with engine.begin() as conn:
        conn.execute(text(f"DROP INDEX {REPEATED_FAILURES_FINGERPRINT_INDEX_NAME}"))
    return True


# ── Database-enforced idempotency for volume_spike (closes the gap
#    reported in the Batch 4 report) -- exact mirror of the
#    repeated_failures hardening above, scoped to the other event type.
#    Schema validated before writing this, not assumed: a real-Postgres
#    scan for existing connection_pattern.volume_spike rows with a
#    duplicate target_id found zero (one legitimate row existed in
#    total) -- safe to add with no pre-existing violation to clean up.
VOLUME_SPIKE_FINGERPRINT_INDEX_NAME = "ux_audit_logs_connpattern_volspike_fingerprint"


def _volume_spike_fingerprint_index_sql() -> str:
    """Partial unique index, scoped ONLY to connection_pattern.
    volume_spike -- every other event_type, including connection_pattern.
    repeated_failures and connection_pattern.new_operation_category, is
    completely unaffected (its own WHERE clause excludes them from this
    index entirely, exactly like REPEATED_FAILURES_FINGERPRINT_INDEX_NAME
    excludes everything but its own event_type)."""
    return (
        f"CREATE UNIQUE INDEX {VOLUME_SPIKE_FINGERPRINT_INDEX_NAME} "
        "ON audit_logs (target_id) "
        "WHERE event_type = 'connection_pattern.volume_spike'"
    )


def ensure_volume_spike_fingerprint_constraint(engine) -> bool:
    """Idempotent 'migration', same project convention as
    ensure_repeated_failures_fingerprint_constraint() (this repo has no
    Alembic -- confirmed, not assumed, same finding as the repeated_
    failures hardening). Returns True if newly created, False if already
    present."""
    from sqlalchemy import inspect as _inspect
    existing = {idx["name"] for idx in _inspect(engine).get_indexes("audit_logs")}
    if VOLUME_SPIKE_FINGERPRINT_INDEX_NAME in existing:
        return False
    with engine.begin() as conn:
        conn.execute(text(_volume_spike_fingerprint_index_sql()))
    return True


def drop_volume_spike_fingerprint_constraint(engine) -> bool:
    """Rollback procedure -- dropping this one index is the entire
    rollback; nothing else depends on it existing (the fingerprint
    check-then-insert path works exactly as before, just without the
    atomic guarantee). Returns True if dropped, False if already absent."""
    from sqlalchemy import inspect as _inspect
    existing = {idx["name"] for idx in _inspect(engine).get_indexes("audit_logs")}
    if VOLUME_SPIKE_FINGERPRINT_INDEX_NAME not in existing:
        return False
    with engine.begin() as conn:
        conn.execute(text(f"DROP INDEX {VOLUME_SPIKE_FINGERPRINT_INDEX_NAME}"))
    return True


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:64]


def _extract_operation_category(detail_json) -> str | None:
    """Never raises -- malformed/missing detail is simply skipped. A
    single odd row (e.g. truncated/legacy detail) is not an operational
    problem worth alarming about, so this logs at DEBUG only."""
    if not detail_json:
        return None
    try:
        parsed = json.loads(detail_json)
    except (ValueError, TypeError):
        logger.debug("connection pattern detection: skipping row with malformed detail JSON")
        return None
    if not isinstance(parsed, dict):
        return None
    category = parsed.get("operation_category")
    if not category or not isinstance(category, str):
        return None
    return category


def _distinct_categories_for_server(server_id: int, cutoff: datetime) -> set:
    rows = (AuditLog.query
           .filter(AuditLog.event_type.in_(["db_connection.success", "db_connection.failure"]))
           .filter(AuditLog.target_type == "Server")
           .filter(AuditLog.target_id == str(server_id))
           .filter(AuditLog.timestamp >= cutoff)
           .with_entities(AuditLog.detail)
           .all())
    categories = set()
    for (detail,) in rows:
        category = _extract_operation_category(detail)
        if category:
            categories.add(category)
    return categories


def _is_baselined(server_id: int) -> bool:
    return ConnectionKnownOperationCategory.query.filter_by(
        server_id=server_id, operation_category=_BASELINE_MARKER_CATEGORY).first() is not None


def _record_known_category(server_id: int, category: str, now: datetime) -> bool:
    """Returns True if THIS call won the insert (category/sentinel is
    newly, durably recorded); False if it already existed -- an
    IntegrityError on the real UNIQUE constraint, meaning another
    process already has it. This is the atomic race-gate the whole
    module's idempotency rests on, not a cosmetic check."""
    row = ConnectionKnownOperationCategory(
        server_id=server_id, operation_category=category, first_seen=now, last_seen=now)
    try:
        db.session.add(row)
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def _touch_last_seen(server_id: int, category: str, now: datetime) -> None:
    row = ConnectionKnownOperationCategory.query.filter_by(
        server_id=server_id, operation_category=category).first()
    if row is not None:
        row.last_seen = now
        db.session.commit()


def _effective_lookback_cutoff(server_id: int, fixed_lookback_cutoff: datetime, floor_cutoff: datetime) -> datetime:
    """Self-healing cutoff -- fixes a real, confirmed gap found during
    the Batch 2 review: a fixed CONNECTION_PATTERN_LOOKBACK_MINUTES
    window (default 24h) alone can PERMANENTLY and SILENTLY miss a
    one-off category that appeared only during a scheduler outage longer
    than that window and never recurred afterward -- by the time the job
    resumes, the window has already slid past it and it is never
    examined again.

    Fix: extend the cutoff back to this server's own baseline sentinel
    row's last_seen (touched on every successful incremental run for
    this server -- see _touch_sentinel_last_seen) whenever that is
    OLDER than the fixed window, so the very next run after any length
    of outage scans the FULL gap in one pass, not just the usual 24h.
    In normal, steady-state operation (last_seen only ~15 minutes old),
    this has no effect -- the fixed window still applies as a floor on
    how FAR BACK to look (never narrower than configured). No new schema
    was needed: this reuses the sentinel row's existing last_seen column,
    which is otherwise unused after baseline per Batch 1/2's original
    design.

    `floor_cutoff` bounds the extension so it can never scan further back
    than the baseline window anyway could have reached (nothing older
    could ever have been discovered in the first place, and this keeps a
    buggy/never-touched sentinel from silently growing an ever-wider,
    ever-more-expensive scan range forever)."""
    sentinel = ConnectionKnownOperationCategory.query.filter_by(
        server_id=server_id, operation_category=_BASELINE_MARKER_CATEGORY).first()
    if sentinel is None or sentinel.last_seen is None:
        return fixed_lookback_cutoff
    return max(min(fixed_lookback_cutoff, sentinel.last_seen), floor_cutoff)


def _touch_sentinel_last_seen(server_id: int, now: datetime) -> None:
    """Called after every successful incremental scan for an already-
    baselined server (whether or not anything new was found) -- this is
    what makes the sentinel's last_seen a reliable 'last time this
    server was actually checked' marker for _effective_lookback_cutoff
    above, not just a timestamp from whenever baseline happened once."""
    sentinel = ConnectionKnownOperationCategory.query.filter_by(
        server_id=server_id, operation_category=_BASELINE_MARKER_CATEGORY).first()
    if sentinel is not None:
        sentinel.last_seen = now
        db.session.commit()


def _alert_already_recorded(event_type: str, fingerprint: str) -> bool:
    """Read-before-insert fingerprint check -- see module docstring's
    'Batch 3 idempotency -- an honestly-reported gap' section for exactly
    which detector this is (and is not) a real, database-enforced
    guarantee for."""
    return AuditLog.query.filter_by(event_type=event_type, target_id=fingerprint).first() is not None


def _baseline_server(server_id: int, baseline_cutoff: datetime, now: datetime) -> dict:
    """First-ever run for this server: record every already-seen
    category silently (no alerts), then the sentinel, last."""
    categories = _distinct_categories_for_server(server_id, baseline_cutoff)
    recorded = 0
    for category in categories:
        if _record_known_category(server_id, category, now):
            recorded += 1
    sentinel_won = _record_known_category(server_id, _BASELINE_MARKER_CATEGORY, now)
    return {"baselined": sentinel_won, "categories_recorded": recorded}


def _detect_new_categories_for_server(server_id: int, server_name: str | None, lookback_cutoff: datetime,
                                      run_correlation_id: str, dry_run: bool) -> dict:
    now = _utcnow()
    recent_categories = _distinct_categories_for_server(server_id, lookback_cutoff)
    alerts_fired = 0
    for category in recent_categories:
        already_known = ConnectionKnownOperationCategory.query.filter_by(
            server_id=server_id, operation_category=category).first() is not None

        if dry_run:
            if not already_known:
                alerts_fired += 1
            continue

        if already_known:
            _touch_last_seen(server_id, category, now)
            continue

        if not _record_known_category(server_id, category, now):
            continue  # another process already recorded it first -- no alert, no error

        fingerprint = _fingerprint("new_operation_category", str(server_id), category)
        if _alert_already_recorded("connection_pattern.new_operation_category", fingerprint):
            continue  # structurally unreachable given the constraint above -- defense in depth only
        from app.services.audit_service import record_standalone_security_event
        record_standalone_security_event(
            "connection_pattern.new_operation_category", "success",
            actor_user_id=None, actor_username="system:connection_pattern_detection",
            target_type="Server", target_id=fingerprint, target_label=server_name,
            correlation_id=run_correlation_id,
            detail_fields={"server_id": server_id, "server_name": server_name, "operation_category": category},
        )
        alerts_fired += 1
    return {"categories_checked": len(recent_categories), "alerts_fired": alerts_fired}


# ── Batch 3: connection_pattern.repeated_failures ───────────────────────
#
# Direct structural port of auth_pattern_detection.py's own
# _detect_repeated_failures, applied to Category B (db_connection.failure)
# instead of Category A (auth.login.failure). Stateless: unlike
# new-operation-category detection above, this has no baseline/cold-start
# concept and no persisted per-server state of its own -- it is a pure,
# independent COUNT-over-a-window-and-compare-to-a-threshold check, run
# for every server on every single pass regardless of that server's
# new-category baseline status.

def _window_bucket_start(now: datetime, window_minutes: int) -> datetime:
    """Floors `now` down to the start of its window_minutes-sized bucket
    since midnight -- identical algorithm to auth_pattern_detection.py's
    own _window_bucket_start, and for the same reason: this bucketing IS
    the cooldown. Every run within the same bucket computes the identical
    fingerprint for an ongoing spike and therefore never re-alerts for
    it; the NEXT bucket gets a fresh chance to alert if failures
    continue, so a persistent problem is never silenced forever either."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes_since_midnight = (now - midnight).total_seconds() / 60
    bucket_index = int(minutes_since_midnight // window_minutes)
    return midnight + timedelta(minutes=bucket_index * window_minutes)


def _detect_repeated_failures_for_server(server_id: int, server_name: str | None, window_minutes: int,
                                         threshold: int, now: datetime, run_correlation_id: str,
                                         dry_run: bool) -> dict:
    """Counts db_connection.failure events within its OWN window_minutes-
    sized lookback -- deliberately NEVER the caller's (much longer, 24h
    default) new-operation-category lookback window, which serves a
    completely different purpose (tolerating a missed scheduler run for
    THAT detector, not bounding what counts as 'repeated' for THIS one).
    Confusing the two was a real, already-fixed defect in Phase 6a's own
    auth_pattern.repeated_failures detector (see that module's own
    docstring) -- this detector is written from scratch to never repeat
    it: `failure_cutoff` is computed here, from `window_minutes`, never
    received from any caller.

    Known, documented limitation -- fixed-window dedup vs. a TRUE rolling
    cooldown: `failure_count` above IS a genuine rolling count (always
    "the last window_minutes from right now"), but the FINGERPRINT used
    to dedup an alert is keyed to a fixed, clock-aligned bucket
    (_window_bucket_start -- identical algorithm to auth_pattern.py's
    own). This means a single, continuously-persisting problem that
    straddles a bucket boundary CAN legitimately produce two alerts
    (once per bucket) even though a human would call it "one ongoing
    incident" -- e.g. 5 failures evaluated at 15:12 (bucket 15:00-15:15)
    alerts once; the SAME underlying failures plus a few more, evaluated
    again at 15:17 (bucket 15:15-15:30), can alert a second time, with
    some of the counted failures literally overlapping between the two
    alerts. This is a deliberate, inherited design choice (not a defect
    introduced here): it trades "may alert more than once for one
    ongoing incident" against "never silently stops alerting for a
    persisting problem," which is the safer failure direction for a
    security-relevant detector. A true rolling-window cooldown (e.g.
    "don't alert again for this server until window_minutes have passed
    since its last alert, regardless of bucket boundaries") would close
    this but requires persisting a per-server 'last alerted at' value --
    out of scope for this hardening pass, which targets the
    database-enforced-uniqueness gap specifically, not this separate,
    already-documented, already-accepted tradeoff."""
    failure_cutoff = now - timedelta(minutes=window_minutes)
    failure_count = (AuditLog.query
                    .filter(AuditLog.event_type == "db_connection.failure")
                    .filter(AuditLog.target_type == "Server")
                    .filter(AuditLog.target_id == str(server_id))
                    .filter(AuditLog.timestamp >= failure_cutoff)
                    .count())
    if failure_count < threshold:
        return {"failure_count": failure_count, "alert_fired": False}

    bucket_start = _window_bucket_start(now, window_minutes)
    fingerprint = _fingerprint("repeated_failures", str(server_id), bucket_start.isoformat())

    if dry_run:
        # Read-only by construction: dry_run never reaches the write
        # path below, so it cannot race into creating an actual alert --
        # the worst a concurrent real run can do is make this report
        # "would alert" when the real run already alerted microseconds
        # earlier, which is an accurate reflection of a genuinely
        # concurrent world, not a bug.
        already = _alert_already_recorded("connection_pattern.repeated_failures", fingerprint)
        return {"failure_count": failure_count, "alert_fired": not already}

    if _alert_already_recorded("connection_pattern.repeated_failures", fingerprint):
        return {"failure_count": failure_count, "alert_fired": False}

    from app.services.audit_service import record_standalone_security_event
    row = record_standalone_security_event(
        "connection_pattern.repeated_failures", "success",
        actor_user_id=None, actor_username="system:connection_pattern_detection",
        target_type="Server", target_id=fingerprint, target_label=server_name,
        correlation_id=run_correlation_id,
        detail_fields={"server_id": server_id, "server_name": server_name,
                      "failure_count": failure_count, "window_minutes": window_minutes},
    )
    if row is not None:
        return {"failure_count": failure_count, "alert_fired": True}

    # record_standalone_security_event() already logged an ERROR and
    # rolled back on ANY failure -- including the one case the new
    # REPEATED_FAILURES_FINGERPRINT_INDEX_NAME constraint exists to turn
    # into a guaranteed outcome: another worker/instance won the race
    # and inserted this exact fingerprint between our pre-check above
    # and this insert attempt. Disambiguate that specific, benign,
    # EXPECTED case from a genuine write failure with one cheap re-check,
    # so an operator reading logs sees an accurate INFO note instead of
    # being left with an unexplained ERROR for what is actually the
    # idempotency guarantee working correctly.
    if _alert_already_recorded("connection_pattern.repeated_failures", fingerprint):
        logger.info(
            "connection_pattern.repeated_failures for server_id=%s bucket=%s was already recorded "
            "by another worker/instance between this run's check and its own insert attempt -- "
            "the fingerprint uniqueness constraint correctly prevented a duplicate; this is not "
            "a failure.", server_id, bucket_start.isoformat(),
        )
        return {"failure_count": failure_count, "alert_fired": False}
    return {"failure_count": failure_count, "alert_fired": False}


# ── Batch 4: connection_pattern.volume_spike ─────────────────────────────
#
# Reuses Batch 1's connection_hourly_stats rollup exactly as approved --
# no EWMA, no Welford, no new baseline storage, no customer-DB query of
# any kind. A hybrid statistical + absolute-floor threshold, matching the
# design reasoning already applied to repeated_failures (a pure
# statistical threshold over-fires on naturally near-zero baselines,
# which most servers have given this app's click-to-check usage model;
# a pure absolute threshold can't adapt per server) -- see the original
# Phase 6c design round's "fixed vs. statistical vs. hybrid" comparison.
#
# Statistical choice, reviewed and documented (not merely asserted):
# SAMPLE standard deviation (statistics.stdev, Bessel's n-1 correction),
# not population stddev (statistics.pstdev, n). This is an inferential
# decision -- the 14-30 historical hourly observations are a SAMPLE used
# to estimate the true, unobservable variability of "normal" volume for
# this server at this hour-of-day, in order to judge whether a NEW,
# out-of-sample observation is anomalous. Sample stddev is the standard,
# correct choice for exactly this inferential use (and is slightly more
# conservative -- it's never smaller than population stddev for the same
# data -- which, combined with the absolute floor, biases this detector
# away from false positives on thin historical data, the safer direction
# for an alerting feature).
#
# Known, documented limitation (reviewed, not engineered around, per the
# explicit "do not introduce a new baseline mechanism" instruction): raw
# mean/stddev is not robust to historical outliers -- a single genuinely
# extreme historical hour (e.g. a real past incident) inflates the mean
# and stddev for every future comparison at that same hour-of-day,
# reducing sensitivity to a REPEAT of that same condition. This is a
# known, standard tradeoff of simple parametric baselines (vs. a
# median/MAD-based robust statistic, which this batch was explicitly
# told not to introduce) and is accepted as-is, not fixed here.

def _historical_candidate_hours(latest_complete_hour: datetime, window_days: int) -> list:
    """Every hour_start EXACTLY window_days*24h, ..., 48h, 24h before the
    evaluated hour -- i.e. the SAME UTC hour-of-day on each of the
    preceding `window_days` calendar days. Plain timedelta arithmetic on
    naive-UTC datetimes is correct across month/year boundaries and DST
    is a non-issue (this app's AuditLog/rollup timestamps are always UTC,
    never local time) -- no special-casing needed, confirmed by test.
    Starts at 1 day back, NEVER 0 -- this is what "exclude the current
    observation from its own baseline" means in practice: the evaluated
    hour is structurally never a member of its own candidate list."""
    return [latest_complete_hour - timedelta(days=n) for n in range(1, window_days + 1)]


def _detect_volume_spikes(servers: list, config: dict, now: datetime,
                          run_correlation_id: str, dry_run: bool) -> dict:
    """One batched query across ALL servers (not one query per server --
    candidate_hours is the SAME list for every server at a given `now`,
    so there is no need to repeat it N times; this is the "avoid N+1
    queries" optimization) -- see the module's own performance note in
    the Batch 4 report for the measured real-Postgres cost and EXPLAIN
    output.

    Returns per-server status, one of:
      missing_current_hour   -- the latest complete hour has not been
                                 rolled up yet for this server (NEVER
                                 treated as a zero -- simply not
                                 evaluated this run).
      insufficient_samples    -- fewer than spike_min_baseline_samples
                                 historical observations exist (a new
                                 server, a long-dormant one, or sparse/
                                 missing history) -- record-only, no
                                 alert, same cold-start philosophy as
                                 every other Phase 6a/6c detector.
      normal                  -- evaluated; neither threshold breached.
      spike_detected           -- both the statistical AND the absolute
                                 threshold were breached -- alerted."""
    latest_complete_hour = _floor_hour(now) - timedelta(hours=1)
    candidate_hours = _historical_candidate_hours(latest_complete_hour, config["baseline_window_days"])
    all_hours = candidate_hours + [latest_complete_hour]

    rows = (ConnectionHourlyStat.query
           .filter(ConnectionHourlyStat.hour_start.in_(all_hours))
           .with_entities(ConnectionHourlyStat.server_id, ConnectionHourlyStat.hour_start,
                          ConnectionHourlyStat.success_count, ConnectionHourlyStat.failure_count)
           .all())
    by_server: dict = defaultdict(dict)
    for server_id, hour_start, success_count, failure_count in rows:
        by_server[server_id][hour_start] = success_count + failure_count

    server_results = []
    alerts_fired = 0
    for server_id, server_name in servers:
        server_hours = by_server.get(server_id, {})

        if latest_complete_hour not in server_hours:
            server_results.append({"server_id": server_id, "status": "missing_current_hour"})
            continue
        current_count = server_hours[latest_complete_hour]

        historical = [server_hours[h] for h in candidate_hours if h in server_hours]
        sample_count = len(historical)
        if sample_count < config["spike_min_baseline_samples"]:
            server_results.append({
                "server_id": server_id, "status": "insufficient_samples", "sample_count": sample_count,
            })
            continue

        mean = statistics.mean(historical)
        stddev = statistics.stdev(historical) if sample_count >= 2 else 0.0
        statistical_breach = current_count > (mean + config["spike_k"] * stddev)
        absolute_breach = current_count > config["spike_min_absolute_count"]

        if not (statistical_breach and absolute_breach):
            server_results.append({
                "server_id": server_id, "status": "normal", "hour_count": current_count,
                "baseline_mean": round(mean, 3), "baseline_stddev": round(stddev, 3),
            })
            continue

        fingerprint = _fingerprint("volume_spike", str(server_id), latest_complete_hour.isoformat())
        if dry_run:
            if not _alert_already_recorded("connection_pattern.volume_spike", fingerprint):
                alerts_fired += 1
            server_results.append({"server_id": server_id, "status": "spike_detected", "hour_count": current_count})
            continue

        if _alert_already_recorded("connection_pattern.volume_spike", fingerprint):
            server_results.append({"server_id": server_id, "status": "spike_detected_already_recorded"})
            continue

        from app.services.audit_service import record_standalone_security_event
        row = record_standalone_security_event(
            "connection_pattern.volume_spike", "success",
            actor_user_id=None, actor_username="system:connection_pattern_detection",
            target_type="Server", target_id=fingerprint, target_label=server_name,
            correlation_id=run_correlation_id,
            detail_fields={
                "server_id": server_id, "server_name": server_name, "hour_count": current_count,
                "baseline_mean": round(mean, 3), "baseline_stddev": round(stddev, 3),
                "bucket_hour": latest_complete_hour.isoformat(),
            },
        )
        if row is not None:
            alerts_fired += 1
            server_results.append({"server_id": server_id, "status": "spike_detected", "hour_count": current_count})
        elif _alert_already_recorded("connection_pattern.volume_spike", fingerprint):
            # Same benign-race disambiguation as repeated_failures above --
            # see that function's own docstring for the full reasoning.
            # Now (post-hardening) backed by the same kind of real database
            # constraint as repeated_failures -- VOLUME_SPIKE_FINGERPRINT_
            # INDEX_NAME -- so this log line records a race that was
            # structurally PREVENTED from producing a duplicate row, not
            # merely observed and tolerated.
            logger.info(
                "connection_pattern.volume_spike for server_id=%s bucket=%s was already recorded "
                "by another worker/instance between this run's check and its own insert attempt -- "
                "the fingerprint uniqueness constraint correctly prevented a duplicate; this is not "
                "a failure.", server_id, latest_complete_hour.isoformat(),
            )
            server_results.append({"server_id": server_id, "status": "spike_detected_already_recorded"})
        else:
            server_results.append({"server_id": server_id, "status": "spike_write_failed"})

    return {
        "latest_complete_hour": latest_complete_hour.isoformat(),
        "alerts_fired": alerts_fired,
        "servers": server_results,
    }


def get_server_rollup_status(servers: list, now: datetime | None = None) -> dict:
    """Public, read-only entry point for the Connection Patterns Dashboard
    API (Phase 6d Batch A) -- reuses _detect_volume_spikes with
    dry_run=True so the dashboard's "is this server's latest hour rolled
    up yet, and does it have enough history to trust a baseline"
    classification is backed by the EXACT same, already-tested logic as
    the real scheduled detector (missing_current_hour / insufficient_
    samples / normal / spike_detected, with baseline_mean/baseline_stddev
    attached to the latter two). dry_run=True here never writes an audit
    event and never advances any dedup/fingerprint state -- it only reads
    connection_hourly_stats (via one batched query, regardless of how
    many servers are passed in) and, for a would-be spike, checks whether
    that alert was already recorded (also a pure read). No customer
    database is ever touched.

    `servers` is a list of (server_id, server_name) tuples, matching
    _detect_volume_spikes' own existing parameter shape.

    Raises ConnectionPatternConfigError if CONNECTION_SPIKE_*/
    CONNECTION_BASELINE_WINDOW_DAYS configuration is invalid -- the
    caller (an API route) should catch this and return a clear error
    rather than let it surface as a raw 500."""
    config = get_detection_config()
    now = now if now is not None else _utcnow()
    return _detect_volume_spikes(servers, config, now, run_correlation_id="dashboard-status-query", dry_run=True)


def run_connection_pattern_detection(app, dry_run: bool = False) -> dict:
    """The one entry point, for both the scheduled job and manual/dry-run
    invocation. Always returns a summary dict, never raises. Pushes its
    own app context only if one isn't already active -- same reasoning
    as every other Phase 5/6a/6c maintenance job's identical docstring
    note."""
    import flask
    pushed_context = None
    if not flask.has_app_context():
        pushed_context = app.app_context()
        pushed_context.push()
    try:
        return _run_detection(dry_run)
    finally:
        if pushed_context is not None:
            pushed_context.pop()


def _run_detection(dry_run: bool) -> dict:
    try:
        config = get_detection_config()
    except ConnectionPatternConfigError as exc:
        logger.error(
            "Connection pattern detection aborted: invalid configuration (%s). "
            "No detection was run.", exc,
        )
        return {"ok": False, "dry_run": dry_run, "error": str(exc), "aborted_reason": "invalid_config"}

    from app.models.server import Server

    engine = db.engine
    is_postgres = _is_postgres(engine)
    start = time.monotonic()

    logger.info(
        "Connection pattern detection starting (dry_run=%s, lookback_minutes=%s, "
        "baseline_lookback_days=%s, failure_window_minutes=%s, failure_threshold=%s, "
        "spike_min_baseline_samples=%s, spike_k=%s, spike_min_absolute_count=%s, "
        "baseline_window_days=%s)",
        dry_run, config["lookback_minutes"], config["baseline_lookback_days"],
        config["failure_window_minutes"], config["failure_threshold"],
        config["spike_min_baseline_samples"], config["spike_k"], config["spike_min_absolute_count"],
        config["baseline_window_days"],
    )

    lock_conn = None
    lock_acquired = False
    try:
        if not dry_run and is_postgres:
            lock_conn = engine.connect()
            lock_acquired = _try_acquire_lock(lock_conn)
            if not lock_acquired:
                logger.info(
                    "Connection pattern detection skipped: another worker/instance "
                    "already holds the advisory lock (key=%s).",
                    CONNECTION_PATTERN_ADVISORY_LOCK_KEY,
                )
                return {"ok": True, "dry_run": dry_run, "skipped": True, "reason": "lock_held_elsewhere"}

        from app.services.audit_service import new_correlation_id
        run_correlation_id = new_correlation_id()

        now = _utcnow()
        lookback_cutoff = now - timedelta(minutes=config["lookback_minutes"])
        baseline_cutoff = now - timedelta(days=config["baseline_lookback_days"])

        servers = Server.query.with_entities(Server.id, Server.name).all()
        servers_processed = 0
        servers_baselined = 0
        categories_recorded_total = 0
        categories_checked_total = 0
        new_category_alerts_total = 0
        repeated_failure_alerts_total = 0
        servers_with_repeated_failures = 0

        for server_id, server_name in servers:
            servers_processed += 1

            if dry_run:
                if not _is_baselined(server_id):
                    categories_recorded_total += len(_distinct_categories_for_server(server_id, baseline_cutoff))
                    servers_baselined += 1
                else:
                    effective_cutoff = _effective_lookback_cutoff(server_id, lookback_cutoff, baseline_cutoff)
                    detect_result = _detect_new_categories_for_server(
                        server_id, server_name, effective_cutoff, run_correlation_id, dry_run=True)
                    new_category_alerts_total += detect_result["alerts_fired"]
                    categories_checked_total += detect_result["categories_checked"]

                rf_result = _detect_repeated_failures_for_server(
                    server_id, server_name, config["failure_window_minutes"], config["failure_threshold"],
                    now, run_correlation_id, dry_run=True)
                if rf_result["alert_fired"]:
                    repeated_failure_alerts_total += 1
                    servers_with_repeated_failures += 1
                continue

            if not _is_baselined(server_id):
                baseline_result = _baseline_server(server_id, baseline_cutoff, now)
                servers_baselined += 1
                categories_recorded_total += baseline_result["categories_recorded"]
            else:
                effective_cutoff = _effective_lookback_cutoff(server_id, lookback_cutoff, baseline_cutoff)
                detect_result = _detect_new_categories_for_server(
                    server_id, server_name, effective_cutoff, run_correlation_id, dry_run=False)
                _touch_sentinel_last_seen(server_id, now)
                new_category_alerts_total += detect_result["alerts_fired"]
                categories_checked_total += detect_result["categories_checked"]

            # Batch 3 -- independent, stateless, runs for EVERY server on
            # EVERY pass regardless of the new-category baseline status
            # above (no cold-start concept of its own, see
            # _detect_repeated_failures_for_server's own docstring).
            rf_result = _detect_repeated_failures_for_server(
                server_id, server_name, config["failure_window_minutes"], config["failure_threshold"],
                now, run_correlation_id, dry_run=False)
            if rf_result["alert_fired"]:
                repeated_failure_alerts_total += 1
                servers_with_repeated_failures += 1

        # Batch 4 -- ONE batched pass across all servers (not interleaved
        # into the per-server loop above, which is appropriate for the
        # other two detectors but not this one: candidate_hours is the
        # SAME list for every server at this `now`, so computing it once
        # and querying once for every server is the correct "avoid N+1
        # queries" shape, not a per-server repeat of the same work).
        spike_result = _detect_volume_spikes(servers, config, now, run_correlation_id, dry_run)
        volume_spike_alerts_total = spike_result["alerts_fired"]
        servers_missing_current_hour = sum(
            1 for s in spike_result["servers"] if s["status"] == "missing_current_hour")
        servers_insufficient_samples = sum(
            1 for s in spike_result["servers"] if s["status"] == "insufficient_samples")

        duration = round(time.monotonic() - start, 3)
        logger.info(
            "Connection pattern detection finished in %.3fs (dry_run=%s): "
            "servers_processed=%s servers_baselined=%s categories_recorded=%s "
            "categories_checked=%s new_category_alerts=%s "
            "servers_with_repeated_failures=%s repeated_failure_alerts=%s "
            "volume_spike_alerts=%s servers_missing_current_hour=%s servers_insufficient_samples=%s",
            duration, dry_run, servers_processed, servers_baselined,
            categories_recorded_total, categories_checked_total, new_category_alerts_total,
            servers_with_repeated_failures, repeated_failure_alerts_total,
            volume_spike_alerts_total, servers_missing_current_hour, servers_insufficient_samples,
        )
        return {
            "ok": True, "dry_run": dry_run, "duration_seconds": duration,
            "correlation_id": run_correlation_id,
            "servers_processed": servers_processed,
            "servers_baselined": servers_baselined,
            "categories_recorded": categories_recorded_total,
            "categories_checked": categories_checked_total,
            "alerts_fired": new_category_alerts_total,
            "new_category_alerts_fired": new_category_alerts_total,
            "repeated_failure_alerts_fired": repeated_failure_alerts_total,
            "servers_with_repeated_failures": servers_with_repeated_failures,
            "volume_spike_alerts_fired": volume_spike_alerts_total,
            "volume_spike_latest_complete_hour": spike_result["latest_complete_hour"],
            "servers_missing_current_hour": servers_missing_current_hour,
            "servers_insufficient_samples": servers_insufficient_samples,
            "volume_spike_server_results": spike_result["servers"],
        }
    except Exception as exc:  # noqa: BLE001 -- never let a maintenance job crash a worker
        logger.error("Connection pattern detection failed: %s", exc, exc_info=True)
        return {"ok": False, "dry_run": dry_run, "error": str(exc)}
    finally:
        if lock_acquired:
            try:
                _release_lock(lock_conn)
            except Exception:  # noqa: BLE001
                logger.error(
                    "Connection pattern detection: failed to release advisory lock "
                    "(key=%s) -- it will be released when this connection closes.",
                    CONNECTION_PATTERN_ADVISORY_LOCK_KEY, exc_info=True,
                )
        if lock_conn is not None:
            lock_conn.close()
