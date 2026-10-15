"""
Audit Logging Phase 5 — retention and scheduled cleanup for the
audit_logs table (app/models/audit_log.py).

Scope boundary: this module ONLY ever touches audit_logs via this app's
own inventory-database connection (db.engine, the same bind every other
model in this app uses) — it imports no customer-DB connection code
(nothing from app/modules/*/checks.py, no pymysql/psycopg2 usage of its
own, no Server model at all), so there is no code path here that could
ever reach a monitored customer database. It is a pure, self-contained
maintenance job against this tool's own metadata store.

Retention policy (both configurable via environment variables, each
independently validated as a positive integer — an invalid/missing/
zero/negative value aborts the ENTIRE cleanup run with no deletions at
all, never silently falling back to a default that could be more
aggressive than intended):
  AUDIT_RETENTION_SECURITY_DAYS — security_critical tier (default 180)
  AUDIT_RETENTION_DETAIL_DAYS   — administrative + operational tiers,
                                  i.e. every non-security-critical event
                                  (default 15)
  AUDIT_CLEANUP_BATCH_SIZE      — rows deleted per transaction (default
                                  1000)

Cross-process safety: this app runs as `gunicorn -w 4` (4 independent OS
processes, each with its own APScheduler instance — see app/scheduler.py's
own docstring and CLAUDE.md's documented note that the two EXISTING
scheduled jobs already run redundantly 4x nightly as a result). This job
does NOT rely on that process-local scheduler singleton for correctness:
when all 4 workers fire this job at the same scheduled time, exactly one
of them proceeds, because every run first takes a PostgreSQL SESSION-level
advisory lock (pg_try_advisory_lock, non-blocking) on one fixed, reserved
key -- the other three workers' try-lock calls return false immediately,
log that another worker already holds it, and return without touching
the table. The lock is released in a `finally` block covering the entire
run, so it is released correctly whether the run succeeds, raises, or is
interrupted. On SQLite (this app's test backend, which has no advisory
lock concept) the lock step is skipped entirely -- single-process test
runs have no concurrent-worker scenario to protect against.

Batching: each batch is deleted and committed as its OWN short
transaction (never one giant transaction for the whole run), using
`DELETE ... WHERE id IN (SELECT id ... ORDER BY id LIMIT :batch_size)` --
a pattern that runs identically on PostgreSQL and SQLite, and that only
ever locks the rows actually being deleted in that one batch, not the
whole table. The loop continues, tier by tier, until a batch returns
fewer rows than the batch size (nothing left to delete for that tier),
so a single invocation is idempotent and safe to retry: if interrupted
mid-run (process killed, crash), the next run simply picks up wherever
the data actually is -- there is no separate progress/checkpoint state
to get out of sync.

Dry-run: pass dry_run=True to get an eligible-row-count report per tier
with zero DELETEs issued and no advisory lock taken at all (a pure read
has nothing to coordinate against).
"""

import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.extensions import db

logger = logging.getLogger(__name__)

# Arbitrary, fixed 63-bit signed int reserved exclusively for this job's
# PostgreSQL session-level advisory lock. Never reused for anything else
# in this app -- a second, unrelated feature taking the SAME key would
# silently (and incorrectly) serialize against this job.
AUDIT_CLEANUP_ADVISORY_LOCK_KEY = 72_154_601

DEFAULT_SECURITY_RETENTION_DAYS = 180
DEFAULT_DETAIL_RETENTION_DAYS = 15
DEFAULT_BATCH_SIZE = 1000


class AuditRetentionConfigError(ValueError):
    """Raised for a missing/invalid retention or batch-size environment
    variable. Callers must treat this as "abort the run, delete
    nothing" -- never as "use some fallback value instead"."""


def _validated_positive_int(raw, var_name: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise AuditRetentionConfigError(
            f"{var_name}={raw!r} is not a valid integer.")
    if value <= 0:
        raise AuditRetentionConfigError(
            f"{var_name}={raw!r} must be a positive integer (got {value}).")
    return value


def _env_int(os_environ, var_name: str, default: int) -> int:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_int(raw, var_name)


def get_retention_config() -> dict:
    """Reads and validates every retention/batch-size environment
    variable fresh (never cached — same reasoning as
    app/config.py::resolve_secret_key, a long-lived process must see a
    changed env var without a code change). Raises
    AuditRetentionConfigError for any invalid value; never returns a
    partially-valid config."""
    import os
    detail_days = _env_int(os.environ, "AUDIT_RETENTION_DETAIL_DAYS", DEFAULT_DETAIL_RETENTION_DAYS)
    security_days = _env_int(os.environ, "AUDIT_RETENTION_SECURITY_DAYS", DEFAULT_SECURITY_RETENTION_DAYS)
    batch_size = _env_int(os.environ, "AUDIT_CLEANUP_BATCH_SIZE", DEFAULT_BATCH_SIZE)
    return {
        "administrative": detail_days,
        "operational": detail_days,
        "security_critical": security_days,
        "batch_size": batch_size,
    }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cutoff_for(retention_days: int) -> datetime:
    return _utcnow() - timedelta(days=retention_days)


def _is_postgres(engine) -> bool:
    """Broken out as its own function (rather than an inline comparison)
    purely so tests can monkeypatch it to exercise the advisory-lock
    code path against this suite's SQLite test backend, which has no
    advisory-lock concept of its own."""
    return engine.dialect.name == "postgresql"


def _try_acquire_lock(conn) -> bool:
    # A bare execute() auto-begins a transaction on this connection
    # (SQLAlchemy 2.x default behavior) that stays open until something
    # explicitly commits or rolls back -- left alone, the LATER explicit
    # `with conn.begin():` in _delete_one_batch() would conflict with it
    # ("already initialized a Transaction object via begin() or
    # autobegin"), confirmed for real against Postgres (SQLite's
    # dialect/pool doesn't autobegin the same way, and this path is
    # skipped entirely on SQLite regardless -- see _is_postgres()). A
    # session-level pg_advisory_lock's effect is tied to the SESSION, not
    # any transaction, so committing immediately after taking it has zero
    # effect on whether the lock is actually held.
    acquired = bool(conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": AUDIT_CLEANUP_ADVISORY_LOCK_KEY},
    ).scalar())
    conn.commit()
    return acquired


def _release_lock(conn) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": AUDIT_CLEANUP_ADVISORY_LOCK_KEY})
    conn.commit()


def _delete_one_batch(conn, tier: str, cutoff: datetime, batch_size: int) -> int:
    """Deletes at most `batch_size` rows of the given tier older than
    cutoff, as one short transaction. Returns the number actually
    deleted (0 means nothing left to delete for this tier)."""
    with conn.begin():
        result = conn.execute(text("""
            DELETE FROM audit_logs
            WHERE id IN (
                SELECT id FROM audit_logs
                WHERE event_tier = :tier AND timestamp < :cutoff
                ORDER BY id
                LIMIT :batch_size
            )
        """), {"tier": tier, "cutoff": cutoff, "batch_size": batch_size})
        return result.rowcount or 0


def _count_eligible(conn, tier: str, cutoff: datetime) -> int:
    count = conn.execute(text(
        "SELECT COUNT(*) FROM audit_logs WHERE event_tier = :tier AND timestamp < :cutoff"
    ), {"tier": tier, "cutoff": cutoff}).scalar()
    conn.commit()  # close out the autobegun transaction from the bare execute() above
    return count


def run_audit_log_cleanup(app, dry_run: bool = False) -> dict:
    """
    The one entry point for both the scheduled job and manual/dry-run
    invocation. Always returns a summary dict, never raises -- any
    failure (bad config, DB error) is caught, logged, and reported in
    the returned dict's "ok"/"error" fields, exactly like every
    checks.py in this app (CLAUDE.md's "checks must never raise"
    convention extended to this job).

    Pushes its own app context ONLY if one isn't already active --
    unconditionally pushing (`with app.app_context():`) would be wrong
    here: the real caller (the scheduler's background thread) has no
    ambient context at all, but a caller that already has one active
    (a test calling this directly, or any future request-handler/manual
    invocation) would have that OUTER context's app-teardown callbacks
    (Flask-SQLAlchemy's session.remove() among them) fire the moment
    THIS function's own nested context exits -- prematurely tearing
    down and detaching the caller's own still-in-use ORM session.
    """
    import flask
    pushed_context = None
    if not flask.has_app_context():
        pushed_context = app.app_context()
        pushed_context.push()
    try:
        return _run_cleanup(dry_run)
    finally:
        if pushed_context is not None:
            pushed_context.pop()


def _run_cleanup(dry_run: bool) -> dict:
    try:
        config = get_retention_config()
    except AuditRetentionConfigError as exc:
        logger.error(
            "Audit retention cleanup aborted: invalid configuration (%s). "
            "No rows were deleted.", exc,
        )
        return {"ok": False, "dry_run": dry_run, "error": str(exc), "aborted_reason": "invalid_config"}

    batch_size = config["batch_size"]
    cutoffs = {
        tier: _cutoff_for(config[tier])
        for tier in ("security_critical", "administrative", "operational")
    }

    engine = db.engine
    is_postgres = _is_postgres(engine)

    start = time.monotonic()
    logger.info(
        "Audit retention cleanup starting (dry_run=%s, batch_size=%s, "
        "cutoffs=%s)", dry_run, batch_size,
        {t: c.isoformat() for t, c in cutoffs.items()},
    )

    conn = engine.connect()
    lock_acquired = False
    try:
        if not dry_run and is_postgres:
            lock_acquired = _try_acquire_lock(conn)
            if not lock_acquired:
                logger.info(
                    "Audit retention cleanup skipped: another worker/instance "
                    "already holds the advisory lock (key=%s).",
                    AUDIT_CLEANUP_ADVISORY_LOCK_KEY,
                )
                return {"ok": True, "dry_run": dry_run, "skipped": True,
                        "reason": "lock_held_elsewhere"}

        per_tier = {}
        for tier, cutoff in cutoffs.items():
            if dry_run:
                eligible = _count_eligible(conn, tier, cutoff)
                per_tier[tier] = {"eligible": eligible, "deleted": 0,
                                  "cutoff": cutoff.isoformat(),
                                  "retention_days": config[tier]}
                continue

            deleted_total = 0
            while True:
                deleted_this_batch = _delete_one_batch(conn, tier, cutoff, batch_size)
                deleted_total += deleted_this_batch
                if deleted_this_batch < batch_size:
                    break
            per_tier[tier] = {"deleted": deleted_total, "cutoff": cutoff.isoformat(),
                              "retention_days": config[tier]}

        duration = round(time.monotonic() - start, 3)
        # Counts and durations only -- never a row's own actor/target/
        # detail content (this is a maintenance log line, not itself
        # an audit record of WHO did WHAT).
        logger.info(
            "Audit retention cleanup finished in %.3fs (dry_run=%s): %s",
            duration, dry_run,
            {t: v.get("eligible", v.get("deleted")) for t, v in per_tier.items()},
        )
        return {"ok": True, "dry_run": dry_run, "batch_size": batch_size,
                "duration_seconds": duration, "per_tier": per_tier}
    except Exception as exc:  # noqa: BLE001 — never let a maintenance job crash a worker
        logger.error("Audit retention cleanup failed: %s", exc, exc_info=True)
        return {"ok": False, "dry_run": dry_run, "error": str(exc)}
    finally:
        if lock_acquired:
            try:
                _release_lock(conn)
            except Exception:  # noqa: BLE001
                logger.error("Audit retention cleanup: failed to release advisory lock "
                            "(key=%s) -- it will be released when this connection closes.",
                            AUDIT_CLEANUP_ADVISORY_LOCK_KEY, exc_info=True)
        conn.close()
