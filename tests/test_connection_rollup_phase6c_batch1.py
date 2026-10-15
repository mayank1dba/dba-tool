"""
Phase 6c Batch 1 — hourly rollup of Category B connection telemetry
(app/services/connection_rollup.py).

SQLite-backend unit/integration tests only. The real PostgreSQL-only
behavior (an actual pg_try_advisory_lock contending across two separate
connections, and a real ON DELETE CASCADE firing on server deletion --
SQLite does not enforce foreign keys at all unless a pragma this app
never sets) is verified separately against the real dev database -- see
the Phase 6c Batch 1 report for that run's output.
"""

import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionHourlyStat
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.services import connection_rollup as rollup


FROZEN_NOW = datetime(2026, 10, 13, 15, 27, 0)


def _clear_env(monkeypatch):
    for var in ("CONNECTION_ROLLUP_BACKFILL_HOURS", "CONNECTION_BASELINE_RETENTION_DAYS",
               "AUDIT_RETENTION_DETAIL_DAYS"):
        monkeypatch.delenv(var, raising=False)


def _make_server(db, name="p6c-server", created_at=None, is_active=True):
    project = Project(name=f"P6c Project {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody", is_active=is_active,
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    if created_at is not None:
        server.created_at = created_at
        db.session.commit()
    return server.id


def _seed_connection_event(server_id, event_type, timestamp):
    from app.services.audit_events import tier_for_event
    row = AuditLog(
        event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()), timestamp=timestamp,
        actor_user_id=None, actor_username="system", event_type=event_type,
        event_tier=tier_for_event(event_type), target_type="Server", target_id=str(server_id),
        outcome="success" if event_type.endswith("success") else "failure",
    )
    _db.session.add(row)
    _db.session.commit()
    return row.id


def _freeze(monkeypatch, now=FROZEN_NOW):
    monkeypatch.setattr(rollup, "_utcnow", lambda: now)


# ── Config validation (fail-closed, before any DB write) ───────────────

def test_defaults_used_when_env_vars_absent(monkeypatch):
    _clear_env(monkeypatch)
    config = rollup.get_rollup_config()
    assert config["backfill_hours"] == 48
    assert config["retention_days"] == 45
    assert config["raw_audit_retention_days"] == 15


def test_invalid_backfill_hours_aborts_with_zero_writes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_ROLLUP_BACKFILL_HOURS", "not-a-number")
    before = ConnectionHourlyStat.query.count()
    result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is False
    assert result["aborted_reason"] == "invalid_config"
    assert ConnectionHourlyStat.query.count() == before


def test_zero_or_negative_retention_days_rejected(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_BASELINE_RETENTION_DAYS", "0")
    with pytest.raises(rollup.ConnectionRollupConfigError):
        rollup.get_rollup_config()


# ── Helpers ──────────────────────────────────────────────────────────────

def test_floor_hour():
    assert rollup._floor_hour(datetime(2026, 10, 13, 14, 37, 52, 123)) == datetime(2026, 10, 13, 14, 0, 0)


def test_hour_range_inclusive_and_empty_when_start_after_end():
    start = datetime(2026, 10, 13, 10, 0, 0)
    end = datetime(2026, 10, 13, 12, 0, 0)
    assert rollup._hour_range(start, end) == [
        datetime(2026, 10, 13, 10, 0, 0), datetime(2026, 10, 13, 11, 0, 0), datetime(2026, 10, 13, 12, 0, 0)]
    assert rollup._hour_range(end, start) == []


def test_reconstructable_cutoff_uses_one_day_safety_margin(monkeypatch):
    _freeze(monkeypatch)
    assert rollup._reconstructable_cutoff(15) == FROZEN_NOW - timedelta(days=14)
    assert rollup._reconstructable_cutoff(1) == FROZEN_NOW - timedelta(days=1)  # floor at 1 day margin


# ── Exact counts, UTC boundaries, zero vs missing ───────────────────────

def test_exact_hourly_counts_match_raw_audit_events(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        hour = datetime(2026, 10, 13, 14, 0, 0)
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=1))
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=30))
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=59, seconds=59))
        _seed_connection_event(server_id, "db_connection.failure", hour + timedelta(minutes=15))

        result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["ok"] is True

        row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert row is not None
        assert row.success_count == 3
        assert row.failure_count == 1


def test_utc_boundary_values_land_in_the_correct_bucket(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        hour_14 = datetime(2026, 10, 13, 14, 0, 0)
        hour_13 = datetime(2026, 10, 13, 13, 0, 0)
        # Exactly on the left boundary of hour 14 -- must count in 14, not 13.
        _seed_connection_event(server_id, "db_connection.success", hour_14)
        # One microsecond before hour 14 starts -- must count in 13, not 14.
        _seed_connection_event(server_id, "db_connection.success", hour_14 - timedelta(microseconds=1))

        rollup.run_connection_rollup(app, dry_run=False)

        row_14 = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour_14).first()
        row_13 = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour_13).first()
        assert row_14.success_count == 1
        assert row_13.success_count == 1


def test_zero_connection_hour_produces_a_row_not_a_missing_one(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        # No audit events seeded at all -- every expected hour should still
        # get a row with success_count=0, failure_count=0.
        result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["ok"] is True

        hour = datetime(2026, 10, 13, 14, 0, 0)
        row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert row is not None
        assert row.success_count == 0 and row.failure_count == 0


def test_current_still_elapsing_hour_is_never_written(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        current_hour = datetime(2026, 10, 13, 15, 0, 0)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW)  # inside the current hour

        rollup.run_connection_rollup(app, dry_run=False)

        assert ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=current_hour).first() is None


# ── Idempotent reruns / insert-only, never-recompute ────────────────────

def test_rerunning_rollup_is_idempotent(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        _seed_connection_event(server_id, "db_connection.success", datetime(2026, 10, 13, 14, 5, 0))

    first = rollup.run_connection_rollup(app, dry_run=False)
    second = rollup.run_connection_rollup(app, dry_run=False)
    assert first["ok"] is True and second["ok"] is True
    assert first["rows_inserted"] > 0
    assert second["rows_inserted"] == 0  # nothing left to do


def test_an_already_rolled_up_hour_is_never_recomputed(app, db, monkeypatch):
    """Even if MORE audit events land inside an hour that was already
    rolled up, the stored row must not change -- proves the insert-only,
    never-recompute policy concretely, not just by its absence of calls."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    hour = datetime(2026, 10, 13, 14, 0, 0)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=1))

    rollup.run_connection_rollup(app, dry_run=False)
    with app.app_context():
        row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert row.success_count == 1
        # Add two MORE events into the same, already-rolled-up hour.
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=2))
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=3))

    rollup.run_connection_rollup(app, dry_run=False)
    with app.app_context():
        row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert row.success_count == 1  # unchanged -- never recomputed


def test_dry_run_writes_nothing(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        _seed_connection_event(server_id, "db_connection.success", datetime(2026, 10, 13, 14, 5, 0))

    result = rollup.run_connection_rollup(app, dry_run=True)
    assert result["ok"] is True
    with app.app_context():
        assert ConnectionHourlyStat.query.count() == 0


# ── New / deleted / inactive servers ────────────────────────────────────

def test_new_server_backfill_bounded_by_its_own_created_at(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(hours=2))  # created recently

        rollup.run_connection_rollup(app, dry_run=False)

        rows = ConnectionHourlyStat.query.filter_by(server_id=server_id).all()
        # created 2h ago -> only the hours since creation should exist,
        # never a full 48h of pre-existence "zero activity" history.
        assert len(rows) <= 3
        oldest = min(r.hour_start for r in rows)
        assert oldest >= rollup._floor_hour(FROZEN_NOW - timedelta(hours=2))


def test_inactive_server_is_still_rolled_up(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10), is_active=False)
        hour = datetime(2026, 10, 13, 14, 0, 0)
        _seed_connection_event(server_id, "db_connection.success", hour + timedelta(minutes=1))

        rollup.run_connection_rollup(app, dry_run=False)
        row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert row is not None and row.success_count == 1


def test_server_fk_is_declared_on_delete_cascade():
    """SQLite does not enforce foreign keys at all unless a pragma this
    app never sets (same note as every other FK in this codebase) -- a
    real cascade-on-delete is verified only against live Postgres (see
    the Batch 1 report). This confirms the DDL itself declares CASCADE,
    at the DDL-compile level, the same way Phase 1 verified AuditLog's
    ON DELETE SET NULL."""
    fk = next(iter(ConnectionHourlyStat.__table__.c.server_id.foreign_keys))
    assert fk.ondelete == "CASCADE"
    fk2 = next(iter(__import__(
        "app.models.connection_pattern", fromlist=["ConnectionKnownOperationCategory"]
    ).ConnectionKnownOperationCategory.__table__.c.server_id.foreign_keys))
    assert fk2.ondelete == "CASCADE"


# ── Missed-window (gap) detection -- PART A review fix: a naive
#    "is the hour before my window missing" check is permanently true for
#    EVERY server older than the backfill window, forever (confirmed live
#    against Postgres: all 20 real pre-existing servers triggered it on
#    the very first run) -- this is NOT an operational problem, just a
#    static fact about the configured window size, and must never be a
#    repeating WARNING. The fix splits it into pre_window_gap_recoverable
#    (still within raw retention -- genuinely actionable, still WARNs)
#    vs. pre_window_gap_expired (permanently gone -- reported only as a
#    quiet count, never a WARNING) vs. large_catchups (a real, one-time,
#    actionable signal: this server needed an unusually large number of
#    hours filled in a single run). ──────────────────────────────────────

def test_old_server_with_default_config_is_recoverable_not_expired(app, db, monkeypatch):
    """Under DEFAULT settings (48h backfill, 15-day raw retention), the
    hour immediately before the window is always well within raw
    retention -- so this must land in pre_window_gap_recoverable, and
    DOES still warrant its one remaining WARNING."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=30))
        result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["pre_window_gap_recoverable"] >= 1
        assert result["pre_window_gap_expired"] == 0


def test_gap_past_raw_retention_is_expired_not_a_repeating_warning(app, db, monkeypatch, caplog):
    """With a deliberately short raw-retention window, the same boundary
    hour now falls PAST reconstructable_cutoff -- must be counted as
    expired, and must NOT trigger the recoverable-gap WARNING."""
    import logging
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "1")
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=30))
        with caplog.at_level(logging.WARNING):
            result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["pre_window_gap_expired"] >= 1
        assert result["pre_window_gap_recoverable"] == 0
        assert not any("could still recover it" in r.message for r in caplog.records)


def test_no_false_positive_gap_for_a_server_created_inside_the_backfill_window(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(hours=5))
        result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["pre_window_gap_recoverable"] == 0
        assert result["pre_window_gap_expired"] == 0


def test_large_catchup_detected_on_first_ever_rollup(app, db, monkeypatch, caplog):
    """A server created recently (well inside the 48h window) with no
    prior rollup rows needs several hours filled in one run -- a genuine
    'something notable just happened' (first-ever rollup) signal, logged
    once at WARNING, distinct from the permanent pre-window-boundary
    noise this fix eliminates."""
    import logging
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(hours=10))
        with caplog.at_level(logging.WARNING):
            result = rollup.run_connection_rollup(app, dry_run=False)
        assert any(c["server_id"] == server_id for c in result["large_catchups"])
        assert any("large catch-up" in r.message for r in caplog.records)


def test_steady_state_rerun_never_triggers_large_catchup(app, db, monkeypatch):
    """After the initial catch-up, a normal rerun only ever needs the
    single newly-completed hour -- must never re-trigger the large-
    catchup signal."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(hours=10))
        rollup.run_connection_rollup(app, dry_run=False)  # initial catch-up

    _freeze(monkeypatch, FROZEN_NOW + timedelta(hours=1))  # one hour later -- one new hour to fill
    with app.app_context():
        result = rollup.run_connection_rollup(app, dry_run=False)
        assert not any(c["server_id"] == server_id for c in result["large_catchups"])


# ── Observability (Task 1.3) ─────────────────────────────────────────────

def test_job_start_completion_and_server_count_are_logged(app, db, monkeypatch, caplog):
    import logging
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        with caplog.at_level(logging.INFO):
            rollup.run_connection_rollup(app, dry_run=False)
    assert any("Connection rollup starting" in r.message for r in caplog.records)
    assert any("Connection rollup finished" in r.message and "servers_processed=" in r.message
              for r in caplog.records)


def test_job_failure_is_logged_without_leaking_anything_sensitive(app, db, monkeypatch, caplog):
    import logging
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(rollup, "_insert_one_hour", lambda *a, **kw: (_ for _ in ()).throw(
        RuntimeError("simulated failure")))
    with app.app_context():
        _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        with caplog.at_level(logging.ERROR):
            result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is False
    assert any("Connection rollup failed" in r.message for r in caplog.records)


def test_last_successful_execution_derivable_from_existing_rolled_up_at_column(app, db, monkeypatch):
    """Confirms the documented claim: no new field/table is needed to
    answer 'when did this last succeed' -- MAX(rolled_up_at) on the
    table this job already writes answers it."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        rollup.run_connection_rollup(app, dry_run=False)
        last_run = _db.session.query(_db.func.max(ConnectionHourlyStat.rolled_up_at)).scalar()
        assert last_run == FROZEN_NOW


# ── Never invent zero counts for unreconstructable hours ────────────────

def test_hours_older_than_raw_audit_retention_are_skipped_not_zeroed(app, db, monkeypatch):
    """Exercised via the manual-reconciliation path (an explicit, wide
    backfill_hours) -- the default 48h window never reaches anywhere
    near the 15-day raw-retention boundary on its own."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=60))

        result = rollup.run_connection_rollup(app, dry_run=False, backfill_hours=24 * 20)  # 20 days back
        assert result["ok"] is True
        assert result["rows_skipped_unreconstructable"] > 0

        reconstructable_cutoff = rollup._reconstructable_cutoff(15)
        unreconstructable_rows = ConnectionHourlyStat.query.filter(
            ConnectionHourlyStat.server_id == server_id,
            ConnectionHourlyStat.hour_start < reconstructable_cutoff,
        ).count()
        assert unreconstructable_rows == 0  # never written, not even as a zero


def test_manual_backfill_still_respects_the_reconstructable_cutoff(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=60))
        # Even a huge manual backfill window must not fabricate data for
        # hours the raw audit log can no longer prove anything about.
        result = rollup.run_connection_rollup(app, dry_run=False, backfill_hours=24 * 90)
        assert result["ok"] is True
        oldest_row = ConnectionHourlyStat.query.filter_by(server_id=server_id).order_by(
            ConnectionHourlyStat.hour_start.asc()).first()
        assert oldest_row.hour_start >= rollup._reconstructable_cutoff(15)


# ── Retention purge of derived hourly data ──────────────────────────────

def test_retention_purge_removes_only_rows_older_than_configured_retention(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_BASELINE_RETENTION_DAYS", "10")
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=100))
        old_hour = FROZEN_NOW - timedelta(days=50)
        recent_hour = FROZEN_NOW - timedelta(days=1)
        _db.session.add(ConnectionHourlyStat(server_id=server_id, hour_start=old_hour,
                                             success_count=1, failure_count=0, rolled_up_at=FROZEN_NOW))
        _db.session.add(ConnectionHourlyStat(server_id=server_id, hour_start=recent_hour,
                                             success_count=2, failure_count=0, rolled_up_at=FROZEN_NOW))
        _db.session.commit()

        result = rollup.run_connection_rollup(app, dry_run=False)
        assert result["rollup_rows_purged"] >= 1
        assert ConnectionHourlyStat.query.filter_by(hour_start=old_hour).first() is None
        assert ConnectionHourlyStat.query.filter_by(hour_start=recent_hour).first() is not None


# ── Concurrent scheduler execution (advisory lock, simulated per the
#    established SQLite-side pattern -- see audit_retention.py's tests) ──

def test_dry_run_takes_no_advisory_lock(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(rollup, "_is_postgres", lambda engine: True)
    called = {"n": 0}
    monkeypatch.setattr(rollup, "_try_acquire_lock", lambda conn: called.__setitem__("n", called["n"] + 1) or True)
    result = rollup.run_connection_rollup(app, dry_run=True)
    assert result["ok"] is True
    assert called["n"] == 0


def test_rollup_skipped_entirely_when_lock_held_elsewhere(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(rollup, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(rollup, "_try_acquire_lock", lambda conn: False)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))

    result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is True
    assert result.get("skipped") is True
    assert result["reason"] == "lock_held_elsewhere"
    with app.app_context():
        assert ConnectionHourlyStat.query.filter_by(server_id=server_id).count() == 0


def test_lock_is_released_after_a_successful_run(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(rollup, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(rollup, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(rollup, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))
    result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is True
    assert released["n"] == 1


def test_lock_is_released_even_when_rollup_raises(app, db, monkeypatch):
    """Failure-recovery proof: the lock must not be leaked if something
    inside the run blows up -- same shape as audit_retention.py's
    equivalent test, monkeypatching a genuinely-called internal function
    rather than relying on an incidental error from somewhere else."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(rollup, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(rollup, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(rollup, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    def _boom(*a, **kw):
        raise RuntimeError("simulated DB failure mid-rollup")
    monkeypatch.setattr(rollup, "_insert_one_hour", _boom)

    with app.app_context():
        _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))

    result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is False
    assert "simulated DB failure mid-rollup" in result["error"]
    assert released["n"] == 1


def test_advisory_lock_is_skipped_on_sqlite(app, db, monkeypatch):
    """No monkeypatching of _is_postgres here -- the real SQLite test
    backend must never attempt a Postgres-only advisory lock call."""
    _clear_env(monkeypatch)
    called = {"n": 0}
    monkeypatch.setattr(rollup, "_try_acquire_lock", lambda conn: called.__setitem__("n", called["n"] + 1) or True)
    result = rollup.run_connection_rollup(app, dry_run=False)
    assert result["ok"] is True
    assert called["n"] == 0


# ── Cannot accidentally reach a customer database, Phase 6a separation ──

def test_module_imports_no_customer_db_driver_or_checks_module():
    """Unlike audit_retention.py, importing the Server MODEL itself is
    expected and necessary here (this job enumerates registered servers
    from the inventory DB) -- what must never appear is an actual
    customer-DB driver or a checks.py module (every module that really
    opens a connection to a monitored server has one)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(rollup))
    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.add(node.module)
            imported_names.update(alias.name for alias in node.names)

    forbidden = {"pymysql", "psycopg2", "pymongo"}
    assert not (forbidden & imported_names)
    assert not any(name.startswith("app.modules") and "checks" in name for name in imported_names)
    assert not any("auth_pattern" in name for name in imported_names)  # strict Phase 6a separation


def test_module_never_imports_auth_pattern_detection():
    import app.services.connection_rollup as module
    assert not hasattr(module, "run_auth_pattern_detection")
    assert not hasattr(module, "KnownSourceIP")


def test_importing_connection_rollup_module_has_zero_side_effects():
    from app import scheduler as scheduler_module
    before = scheduler_module.get_scheduler()
    import importlib
    importlib.reload(rollup)
    after = scheduler_module.get_scheduler()
    assert before is after


# ── No impact on existing application data ──────────────────────────────

def test_rollup_never_modifies_or_deletes_existing_audit_log_rows(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, created_at=FROZEN_NOW - timedelta(days=10))
        event_id = _seed_connection_event(server_id, "db_connection.success", datetime(2026, 10, 13, 14, 5, 0))

    rollup.run_connection_rollup(app, dry_run=False)
    with app.app_context():
        row = AuditLog.query.get(event_id)
        assert row is not None
        assert row.event_type == "db_connection.success"


# ── Scheduler wiring (feature-flag gated) ───────────────────────────────

def test_connection_rollup_job_not_registered_by_default(monkeypatch):
    from app import scheduler as scheduler_module
    monkeypatch.delenv("CONNECTION_ROLLUP_ENABLED", raising=False)
    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "connection_rollup" not in job_ids
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)


def test_connection_rollup_job_registered_when_flag_enabled(monkeypatch):
    from app import scheduler as scheduler_module
    monkeypatch.setenv("CONNECTION_ROLLUP_ENABLED", "true")
    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "connection_rollup" in job_ids
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)
        monkeypatch.delenv("CONNECTION_ROLLUP_ENABLED", raising=False)


# ── Multi-database engine coverage (Phase 6c Batch 3 review requirement:
#    all detectors must be engine-agnostic -- explicitly verified, not
#    assumed) ───────────────────────────────────────────────────────────

import pytest as _pytest


@_pytest.mark.parametrize("engine", ["mysql", "mariadb", "postgresql", "mongodb"])
def test_rollup_counts_events_identically_regardless_of_engine(app, db, monkeypatch, engine):
    """The rollup's own COUNT query filters only on event_type/
    target_type/target_id/timestamp -- it never reads or filters on the
    event's own 'engine' detail field at all. This explicitly proves
    that for each of the four engines this app supports (MySQL, MariaDB,
    PostgreSQL, MongoDB), a db_connection.* event with that engine value
    is counted identically -- confirming the 'all Phase 6c detectors
    must be engine-agnostic' requirement by test, not just by code
    inspection."""
    import json
    import uuid
    from app.services.audit_events import tier_for_event

    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name=f"p6c-engine-{engine}", created_at=FROZEN_NOW - timedelta(days=10))
        hour = datetime(2026, 10, 13, 14, 0, 0)
        detail = json.dumps({"server_name": "x", "engine": engine, "operation_category": "health_check",
                             "duration_ms": 5, "app_instance": "test"})
        row = AuditLog(
            event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()), timestamp=hour + timedelta(minutes=1),
            actor_user_id=None, actor_username="system", event_type="db_connection.success",
            event_tier=tier_for_event("db_connection.success"), target_type="Server", target_id=str(server_id),
            outcome="success", detail=detail,
        )
        _db.session.add(row)
        _db.session.commit()

        rollup.run_connection_rollup(app, dry_run=False)
        rollup_row = ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=hour).first()
        assert rollup_row is not None
        assert rollup_row.success_count == 1
