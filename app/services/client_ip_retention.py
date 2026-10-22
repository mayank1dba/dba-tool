"""
Client IP Connection Analysis — Stage 1 retention cleanup.

Scope boundary, same as app/services/audit_retention.py's own: this
module only ever touches this app's own inventory-database tables
(client_ip_connection_samples, client_ip_sample_runs,
client_ip_hourly_stats) via db.engine — it imports no customer-DB
connection code and can never reach a monitored database.

Retention policy (env-configurable, same validate-or-abort-entirely
discipline as audit_retention.py — an invalid value aborts the whole
run rather than silently falling back to a default that could be more
aggressive than intended):
  CLIENT_IP_SAMPLE_RETENTION_DAYS — client_ip_connection_samples AND
                                    client_ip_sample_runs (default 7;
                                    both generated at the same per-check
                                    cadence and have no independent value
                                    to Stage 1's on-demand model beyond
                                    this window, so one setting covers
                                    both rather than inventing a second,
                                    easy-to-forget-to-set knob)
  CLIENT_IP_ROLLUP_RETENTION_DAYS — client_ip_hourly_stats (default 45,
                                    matching ConnectionHourlyStat's own
                                    Category B retention)
  CLIENT_IP_CLEANUP_BATCH_SIZE    — rows deleted per transaction (default
                                    1000)

client_ip_known is DELIBERATELY never touched by this job — see
app/models/client_ip_pattern.py's module docstring for why it is a
long-lived, never-time-pruned table.

Cross-process safety: identical pattern to audit_retention.py — a
non-blocking PostgreSQL session-level advisory lock on a reserved key
(distinct from every other job's key: 72_154_601 audit_retention,
72_154_602 auth_pattern_detection, 72_154_603 connection_rollup,
72_154_604 connection_pattern_detection; 72_154_605 is reserved for
Stage 2's future background client-IP sampler, which this change set
does NOT implement or activate — this job takes the next value,
72_154_606, to avoid colliding with that already-promised key), skipped
entirely on SQLite (this app's test backend).
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.extensions import db

logger = logging.getLogger(__name__)

CLIENT_IP_CLEANUP_ADVISORY_LOCK_KEY = 72_154_606

DEFAULT_SAMPLE_RETENTION_DAYS = 7
DEFAULT_ROLLUP_RETENTION_DAYS = 45
DEFAULT_BATCH_SIZE = 1000


class ClientIpRetentionConfigError(ValueError):
    """Raised for a missing/invalid retention or batch-size environment
    variable. Callers must treat this as "abort the run, delete
    nothing" -- never as "use some fallback value instead"."""


def _validated_positive_int(raw, var_name: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClientIpRetentionConfigError(f"{var_name}={raw!r} is not a valid integer.")
    if value <= 0:
        raise ClientIpRetentionConfigError(
            f"{var_name}={raw!r} must be a positive integer (got {value}).")
    return value


def _env_int(os_environ, var_name: str, default: int) -> int:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_int(raw, var_name)


def get_retention_config() -> dict:
    import os
    sample_days = _env_int(os.environ, "CLIENT_IP_SAMPLE_RETENTION_DAYS", DEFAULT_SAMPLE_RETENTION_DAYS)
    rollup_days = _env_int(os.environ, "CLIENT_IP_ROLLUP_RETENTION_DAYS", DEFAULT_ROLLUP_RETENTION_DAYS)
    batch_size = _env_int(os.environ, "CLIENT_IP_CLEANUP_BATCH_SIZE", DEFAULT_BATCH_SIZE)
    return {"sample_days": sample_days, "rollup_days": rollup_days, "batch_size": batch_size}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cutoff_for(days: int) -> datetime:
    return _utcnow() - timedelta(days=days)


def _is_postgres(engine) -> bool:
    return engine.dialect.name == "postgresql"


def _try_acquire_lock(conn) -> bool:
    acquired = bool(conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": CLIENT_IP_CLEANUP_ADVISORY_LOCK_KEY},
    ).scalar())
    conn.commit()
    return acquired


def _release_lock(conn) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": CLIENT_IP_CLEANUP_ADVISORY_LOCK_KEY})
    conn.commit()


def _delete_one_batch(conn, table: str, timestamp_column: str, cutoff: datetime, batch_size: int) -> int:
    with conn.begin():
        result = conn.execute(text(f"""
            DELETE FROM {table}
            WHERE id IN (
                SELECT id FROM {table}
                WHERE {timestamp_column} < :cutoff
                ORDER BY id
                LIMIT :batch_size
            )
        """), {"cutoff": cutoff, "batch_size": batch_size})
        return result.rowcount or 0


def _count_eligible(conn, table: str, timestamp_column: str, cutoff: datetime) -> int:
    count = conn.execute(text(
        f"SELECT COUNT(*) FROM {table} WHERE {timestamp_column} < :cutoff"
    ), {"cutoff": cutoff}).scalar()
    conn.commit()
    return count


# (table, timestamp_column, config_key) -- client_ip_connection_samples
# is deleted BEFORE client_ip_sample_runs even though both share the same
# retention window, so an interrupted run never leaves an orphaned sample
# whose run row was already deleted (the FK is ON DELETE CASCADE from
# run -> sample, so deleting a run first would silently cascade-delete
# samples outside this job's own batched/counted accounting).
_TABLES = (
    ("client_ip_connection_samples", "sampled_at", "sample_days"),
    ("client_ip_sample_runs", "sampled_at", "sample_days"),
    ("client_ip_hourly_stats", "hour_start", "rollup_days"),
)


def run_client_ip_retention_cleanup(app, dry_run: bool = False) -> dict:
    """The one entry point for both the scheduled job and manual/dry-run
    invocation. Always returns a summary dict, never raises."""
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
    except ClientIpRetentionConfigError as exc:
        logger.error(
            "Client IP retention cleanup aborted: invalid configuration (%s). "
            "No rows were deleted.", exc,
        )
        return {"ok": False, "dry_run": dry_run, "error": str(exc), "aborted_reason": "invalid_config"}

    batch_size = config["batch_size"]
    engine = db.engine
    is_pg = _is_postgres(engine)

    summary = {"ok": True, "dry_run": dry_run, "tables": {}}

    with engine.connect() as conn:
        lock_acquired = True
        if is_pg and not dry_run:
            lock_acquired = _try_acquire_lock(conn)
            if not lock_acquired:
                logger.info(
                    "Client IP retention cleanup skipped: another worker/instance "
                    "already holds the advisory lock (key=%s).",
                    CLIENT_IP_CLEANUP_ADVISORY_LOCK_KEY,
                )
                return {"ok": True, "dry_run": dry_run, "skipped": True,
                        "reason": "lock_held_elsewhere"}

        try:
            for table, timestamp_column, config_key in _TABLES:
                cutoff = _cutoff_for(config[config_key])
                if dry_run:
                    eligible = _count_eligible(conn, table, timestamp_column, cutoff)
                    summary["tables"][table] = {"eligible": eligible, "deleted": 0}
                    continue

                deleted_total = 0
                while True:
                    deleted = _delete_one_batch(conn, table, timestamp_column, cutoff, batch_size)
                    deleted_total += deleted
                    if deleted < batch_size:
                        break
                summary["tables"][table] = {"deleted": deleted_total}
        except Exception as exc:  # noqa: BLE001
            logger.error("Client IP retention cleanup failed mid-run: %s", exc, exc_info=True)
            summary["ok"] = False
            summary["error"] = str(exc)
        finally:
            if is_pg and not dry_run and lock_acquired:
                try:
                    _release_lock(conn)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "Client IP retention cleanup: failed to release advisory "
                        "lock key=%s -- it will auto-release when this session ends.",
                        CLIENT_IP_CLEANUP_ADVISORY_LOCK_KEY, exc_info=True,
                    )

    return summary
