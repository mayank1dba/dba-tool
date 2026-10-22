"""
Background scheduler for periodic maintenance tasks.

Uses APScheduler with a BackgroundScheduler (daemon threads).
Registered jobs run inside a Flask app context so they can access
config, DB, and logging exactly like a normal request handler.

Current jobs:
  slow_log_cleanup    — delete Log Analyzer working files older than
                        SLOW_LOG_RETENTION_DAYS (default 7, set in .env).
                        Runs at 03:00 every night.
  log_manual_cleanup  — delete Log Insight Manually diagnostic reports
                        (logs/.meta/*) older than LOG_MANUAL_RETENTION_DAYS
                        (default 30, set in .env). Runs at 03:15 every night.
  audit_log_cleanup   — delete expired audit_logs rows per
                        app/services/audit_retention.py's tiered
                        retention policy. Runs at 03:30 every night.
                        Unlike the two jobs above, this job is safe to
                        fire from all 4 gunicorn workers simultaneously:
                        it takes a PostgreSQL advisory lock before doing
                        anything, so only one worker's attempt actually
                        proceeds per scheduled firing. See "Multi-worker
                        correctness" below for why the other two jobs
                        don't have this guarantee and this one needed it.
  auth_pattern_detection — Phase 6a: detects a new source IP for a
                        DBA_TOOL user and repeated login failures from
                        one IP, over Category A (this tool's own login
                        history) ONLY -- see
                        app/services/auth_pattern_detection.py's own
                        docstring. Runs every 5 minutes (an IntervalTrigger,
                        not a nightly CronTrigger like the three jobs
                        above): a repeated-failure/brute-force detector
                        that only ever runs once a night would be close
                        to useless for its actual purpose. Same
                        advisory-lock cross-process safety as
                        audit_log_cleanup, using its OWN distinct
                        reserved key.
  connection_rollup   — Phase 6c Batch 1: rolls up Category B data
                        (DBA_TOOL -> customer-DB connection telemetry,
                        already captured since Phase 6b) into hourly
                        per-server counts for a later batch's baseline/
                        anomaly detectors -- see app/services/
                        connection_rollup.py's own docstring. Registered
                        ONLY when CONNECTION_ROLLUP_ENABLED=true (default
                        false -- ships dormant until explicitly enabled).
                        Runs every 15 minutes. No detectors read this
                        data yet in Batch 1; this job only maintains
                        connection_hourly_stats. Same advisory-lock
                        cross-process safety as the two jobs above, using
                        its OWN third distinct reserved key.
  connection_pattern_detection — Phase 6c Batch 2+3+4: detects (a) a
                        genuinely new operation_category for a registered
                        server, (b) repeated connection failures within a
                        configurable window, and (c) an hourly connection-
                        volume spike against each server's own historical
                        baseline (from Batch 1's connection_hourly_stats
                        rollup), all over Category B (DBA_TOOL ->
                        customer-DB connection telemetry) ONLY -- see
                        app/services/connection_pattern_detection.py's
                        own docstring. Registered ONLY when
                        CONNECTION_PATTERN_DETECTION_ENABLED=true (default
                        false -- ships dormant, independent of the
                        connection_rollup flag above; neither flag
                        implies the other). Runs every 15 minutes. Same
                        advisory-lock cross-process safety as the three
                        jobs above, using its OWN fourth distinct
                        reserved key (shared by all three detectors -- one
                        job, one lock, one run covers all three).

Multi-worker correctness: this app runs `gunicorn -w 4` (per CLAUDE.md),
so each worker is an independent OS process with its own
BackgroundScheduler instance and its own _scheduler module-level global
below — that singleton guards against duplicate jobs WITHIN one process
only. slow_log_cleanup and log_manual_cleanup have no cross-process
coordination at all, so they already run redundantly 4x every night
today (confirmed via `ps -ef | grep gunicorn`, a real pre-existing
behavior, not yet fixed — both jobs are naturally idempotent re-deletes
of already-gone files, so the redundancy is wasted work, not a
correctness bug). audit_log_cleanup does NOT get to rely on that same
assumption (it deletes database rows, where redundant concurrent
DELETEs are a real contention/correctness risk, not just wasted work),
so it is the first job here to add real cross-process coordination —
see app/services/audit_retention.py's own docstring for exactly how.

Adding a new job:
  1. Write a function that accepts no arguments.
  2. Register it with _scheduler.add_job(...) in init_scheduler().
  3. Optionally expose it in the admin panel (app/modules/admin/).
"""

import logging
import os
import time as _time

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


# ── Job implementations ──────────────────────────────────────────────

def _do_slow_log_cleanup(app) -> None:
    """Delete Log Analyzer working files older than SLOW_LOG_RETENTION_DAYS."""
    with app.app_context():
        retention_days = app.config.get("SLOW_LOG_RETENTION_DAYS", 7)
        cutoff = _time.time() - retention_days * 86400
        slow_log_dir = os.path.join(app.root_path, "..", "logs", "slow_logs")
        removed = 0
        errors = 0
        try:
            if os.path.isdir(slow_log_dir):
                for name in os.listdir(slow_log_dir):
                    fp = os.path.join(slow_log_dir, name)
                    try:
                        if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                            os.remove(fp)
                            removed += 1
                    except OSError as exc:
                        logger.warning("cleanup: could not remove %s: %s", fp, exc)
                        errors += 1
        except OSError as exc:
            logger.warning("cleanup: could not read slow_logs dir: %s", exc)
            return

        logger.info(
            "Scheduled slow-log cleanup: %d file(s) removed (>%d days old), %d error(s)",
            removed, retention_days, errors,
        )


def _do_log_manual_cleanup(app) -> None:
    """
    Delete Log Insight Manually diagnostic reports older than
    LOG_MANUAL_RETENTION_DAYS. Result files (logs/.meta/*_results.json) are
    the anchor — when one expires, its paired individual-queries gz and
    job-status file are removed with it so nothing orphaned is left behind.
    """
    with app.app_context():
        retention_days = app.config.get("LOG_MANUAL_RETENTION_DAYS", 30)
        cutoff = _time.time() - retention_days * 86400
        logs_dir = os.path.join(app.root_path, "..", "logs")
        meta_dir = os.path.join(logs_dir, ".meta")
        jobs_dir = os.path.join(logs_dir, ".jobs")
        removed = 0
        errors = 0
        try:
            if os.path.isdir(meta_dir):
                for name in os.listdir(meta_dir):
                    if not name.endswith("_results.json"):
                        continue
                    fp = os.path.join(meta_dir, name)
                    try:
                        if not (os.path.isfile(fp) and os.path.getmtime(fp) < cutoff):
                            continue
                        job_id = name[:-len("_results.json")].rsplit("_", 1)[-1]
                        os.remove(fp)
                        removed += 1
                        individual_fp = os.path.join(meta_dir, name[:-len("_results.json")] + "_individual.json.gz")
                        if os.path.isfile(individual_fp):
                            os.remove(individual_fp)
                            removed += 1
                        job_fp = os.path.join(jobs_dir, f"{job_id}.json")
                        if os.path.isfile(job_fp):
                            os.remove(job_fp)
                            removed += 1
                    except OSError as exc:
                        logger.warning("cleanup: could not remove report for %s: %s", fp, exc)
                        errors += 1
        except OSError as exc:
            logger.warning("cleanup: could not read .meta dir: %s", exc)
            return

        logger.info(
            "Scheduled log-manual cleanup: %d file(s) removed (>%d days old), %d error(s)",
            removed, retention_days, errors,
        )


def _do_audit_log_cleanup(app) -> None:
    """Delete expired audit_logs rows per the tiered retention policy.
    See app/services/audit_retention.py for the full implementation --
    this is just the scheduler's entry point into it."""
    from app.services.audit_retention import run_audit_log_cleanup
    run_audit_log_cleanup(app, dry_run=False)


def _do_auth_pattern_detection(app) -> None:
    """New-source-IP + repeated-auth-failure detection over Category A
    (DBA_TOOL's own login history) only. See
    app/services/auth_pattern_detection.py for the full implementation."""
    from app.services.auth_pattern_detection import run_auth_pattern_detection
    run_auth_pattern_detection(app, dry_run=False)


def _do_connection_rollup(app) -> None:
    """Hourly rollup of Category B connection telemetry (DBA_TOOL ->
    customer-DB connections) into connection_hourly_stats. See
    app/services/connection_rollup.py for the full implementation."""
    from app.services.connection_rollup import run_connection_rollup
    run_connection_rollup(app, dry_run=False)


def _do_connection_pattern_detection(app) -> None:
    """New-operation-category, repeated-connection-failure, and
    connection-volume-spike detection, all over Category B (DBA_TOOL ->
    customer-DB connection telemetry) only. See app/services/
    connection_pattern_detection.py for the full implementation."""
    from app.services.connection_pattern_detection import run_connection_pattern_detection
    run_connection_pattern_detection(app, dry_run=False)


def _do_client_ip_retention_cleanup(app) -> None:
    """Delete expired client_ip_connection_samples/client_ip_sample_runs
    (default 7 days) and client_ip_hourly_stats (default 45 days) rows --
    client_ip_known is never touched by this job. See app/services/
    client_ip_retention.py for the full implementation. Unconditional,
    same as the other three nightly cleanup jobs above -- NOT gated by
    any Client IP Connection Analysis feature flag, since Stage 1 (on-
    demand snapshots) has no such flag and runs whenever a DBA uses the
    existing Health -> Connections page."""
    from app.services.client_ip_retention import run_client_ip_retention_cleanup
    run_client_ip_retention_cleanup(app, dry_run=False)


# ── Scheduler lifecycle ──────────────────────────────────────────────

def init_scheduler(app) -> None:
    """
    Start the background scheduler.  Call once from create_app().
    Safe to call multiple times — subsequent calls are no-ops.
    Skipped entirely in testing mode to avoid side-effects.
    """
    global _scheduler

    if app.config.get("TESTING"):
        return
    if _scheduler is not None:
        return

    _scheduler = BackgroundScheduler(daemon=True)

    # Slow-log cleanup: nightly at 03:00 server time.
    _scheduler.add_job(
        func=lambda: _do_slow_log_cleanup(app),
        trigger=CronTrigger(hour=3, minute=0),
        id="slow_log_cleanup",
        name="Slow-log file cleanup",
        replace_existing=True,
        misfire_grace_time=3600,   # if server was off at 03:00, run within 1h
    )

    # Log-manual diagnostic report cleanup: nightly at 03:15 server time
    # (offset from slow_log_cleanup so they don't both hit disk at once).
    _scheduler.add_job(
        func=lambda: _do_log_manual_cleanup(app),
        trigger=CronTrigger(hour=3, minute=15),
        id="log_manual_cleanup",
        name="Log Insight Manually report cleanup",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Audit-log retention cleanup: nightly at 03:30 server time (offset
    # from the two jobs above so they don't all hit the DB/disk at once).
    _scheduler.add_job(
        func=lambda: _do_audit_log_cleanup(app),
        trigger=CronTrigger(hour=3, minute=30),
        id="audit_log_cleanup",
        name="Audit log retention cleanup",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Client IP Connection Analysis Stage 1 retention cleanup: nightly at
    # 03:45 server time (offset from the three jobs above). Unconditional
    # -- same reasoning as audit_log_cleanup -- not gated by any feature
    # flag, since Stage 1 persistence itself isn't flag-gated either (it
    # runs whenever a DBA opens Health -> Connections).
    _scheduler.add_job(
        func=lambda: _do_client_ip_retention_cleanup(app),
        trigger=CronTrigger(hour=3, minute=45),
        id="client_ip_retention_cleanup",
        name="Client IP Connection Analysis retention cleanup",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Auth pattern detection: every 5 minutes -- a brute-force/repeated-
    # failure detector that only ran once a night would be close to
    # useless for its actual purpose. Cheap: reads a short recent window
    # of already-captured auth.* rows, writes nothing unless a
    # genuine new-IP/repeated-failure condition is found.
    _scheduler.add_job(
        func=lambda: _do_auth_pattern_detection(app),
        trigger=IntervalTrigger(minutes=5),
        id="auth_pattern_detection",
        name="Auth pattern detection (new IP / repeated failures)",
        replace_existing=True,
        misfire_grace_time=60,
    )

    # Connection rollup (Phase 6c Batch 1): disabled by default. Three
    # detectors (new_operation_category, repeated_failures, volume_spike
    # -- see connection_pattern_detection below) now read
    # connection_hourly_stats; this job still ships dormant until
    # explicitly turned on per environment, independent of whether
    # detection is also enabled (see CONNECTION_PATTERN_DETECTION_ENABLED
    # below -- neither flag implies the other).
    if os.environ.get("CONNECTION_ROLLUP_ENABLED", "false").lower() == "true":
        _scheduler.add_job(
            func=lambda: _do_connection_rollup(app),
            trigger=IntervalTrigger(minutes=15),
            id="connection_rollup",
            name="Connection hourly rollup (Phase 6c Batch 1)",
            replace_existing=True,
            misfire_grace_time=300,
        )

    # Connection pattern detection (Phase 6c Batch 2): disabled by
    # default, independent of CONNECTION_ROLLUP_ENABLED above -- neither
    # flag implies the other.
    if os.environ.get("CONNECTION_PATTERN_DETECTION_ENABLED", "false").lower() == "true":
        _scheduler.add_job(
            func=lambda: _do_connection_pattern_detection(app),
            trigger=IntervalTrigger(minutes=15),
            id="connection_pattern_detection",
            name="Connection pattern detection (new operation category / repeated failures / volume spike)",
            replace_existing=True,
            misfire_grace_time=300,
        )

    _scheduler.start()
    logger.info(
        "Background scheduler started. Jobs: %s",
        [j.id for j in _scheduler.get_jobs()],
    )


def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler


def get_job_status() -> list[dict]:
    """Return a list of job status dicts for the admin panel."""
    if _scheduler is None:
        return []
    jobs = []
    for j in _scheduler.get_jobs():
        jobs.append({
            "id": j.id,
            "name": j.name,
            "next_run": j.next_run_time.isoformat() if j.next_run_time else None,
            "trigger": str(j.trigger),
        })
    return jobs
