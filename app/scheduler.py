"""
Background scheduler for periodic maintenance tasks.

Uses APScheduler with a BackgroundScheduler (daemon threads).
Registered jobs run inside a Flask app context so they can access
config, DB, and logging exactly like a normal request handler.

Current jobs:
  slow_log_cleanup  — delete Log Analyzer working files older than
                      SLOW_LOG_RETENTION_DAYS (default 7, set in .env).
                      Runs at 03:00 every night.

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
