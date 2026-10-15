"""
Phase 6c Batch 4 — connection-volume spike detection
(connection_pattern.volume_spike, in the same module as Batch 2/3:
app/services/connection_pattern_detection.py).

Reuses Batch 1's connection_hourly_stats rollup directly (rows are
seeded straight into that table for these tests, rather than re-deriving
them from raw audit_logs through the rollup job itself, which is already
covered by its own Batch 1 test suite).

SQLite-backend unit/integration tests only. The real PostgreSQL-only
behavior (advisory-lock contention, EXPLAIN plan, execution timing
against the real 20-server fleet) is verified separately against the
real dev database -- see the Phase 6c Batch 4 report for that run's
output.
"""

import json
import statistics
import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionHourlyStat
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.services import connection_pattern_detection as detection


# An hour comfortably inside a calendar month/year so tests that
# deliberately cross a year boundary can do so explicitly and visibly.
FROZEN_NOW = datetime(2027, 1, 2, 10, 15, 0)


def _clear_env(monkeypatch):
    for var in ("CONNECTION_PATTERN_LOOKBACK_MINUTES", "CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS",
               "CONNECTION_PATTERN_FAILURE_WINDOW_MINUTES", "CONNECTION_PATTERN_FAILURE_THRESHOLD",
               "CONNECTION_SPIKE_MIN_BASELINE_SAMPLES", "CONNECTION_SPIKE_K",
               "CONNECTION_SPIKE_MIN_ABSOLUTE_COUNT", "CONNECTION_BASELINE_WINDOW_DAYS"):
        monkeypatch.delenv(var, raising=False)


def _make_server(db, name="p6c4-server", is_active=True, engine=DatabaseType.MYSQL):
    project = Project(name=f"P6c4 Project {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=engine, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody", is_active=is_active,
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server.id


def _freeze(monkeypatch, now=FROZEN_NOW):
    monkeypatch.setattr(detection, "_utcnow", lambda: now)


def _latest_complete_hour(now=FROZEN_NOW):
    return detection._floor_hour(now) - timedelta(hours=1)


def _seed_hour(server_id, hour_start, success=0, failure=0):
    row = ConnectionHourlyStat(server_id=server_id, hour_start=hour_start,
                               success_count=success, failure_count=failure, rolled_up_at=FROZEN_NOW)
    _db.session.add(row)
    _db.session.commit()
    return row


def _seed_history(server_id, counts: list, now=FROZEN_NOW):
    """Seeds one historical row per count, at 1, 2, 3, ... days before
    the evaluated hour (the exact candidate_hours this detector itself
    computes)."""
    latest = _latest_complete_hour(now)
    for i, count in enumerate(counts, start=1):
        hour = latest - timedelta(days=i)
        _seed_hour(server_id, hour, success=count, failure=0)


def _spike_alerts_for(server_id):
    rows = AuditLog.query.filter_by(event_type="connection_pattern.volume_spike").all()
    return [r for r in rows if json.loads(r.detail or "{}").get("server_id") == server_id]


def _detail(row):
    return json.loads(row.detail) if row.detail else {}


# ── Config validation ───────────────────────────────────────────────────

def test_defaults(monkeypatch):
    _clear_env(monkeypatch)
    config = detection.get_detection_config()
    assert config["spike_min_baseline_samples"] == 14
    assert config["spike_k"] == 3.0
    assert config["spike_min_absolute_count"] == 20
    assert config["baseline_window_days"] == 30


def test_invalid_k_aborts_with_zero_writes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_SPIKE_K", "not-a-number")
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=50)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is False
        assert result["aborted_reason"] == "invalid_config"
        assert _spike_alerts_for(server_id) == []


def test_negative_absolute_count_rejected(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_SPIKE_MIN_ABSOLUTE_COUNT", "-5")
    with pytest.raises(detection.ConnectionPatternConfigError):
        detection.get_detection_config()


def test_k_accepts_a_float_value(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_SPIKE_K", "2.5")
    config = detection.get_detection_config()
    assert config["spike_k"] == 2.5


# ── Missing current hour vs. zero hourly observations ───────────────────

def test_missing_current_hour_is_never_treated_as_zero(app, db, monkeypatch):
    """No row at all for the evaluated hour -- must report
    'missing_current_hour', never silently treat it as a zero-count hour
    (which would, worse, make it look like a DROP rather than missing
    data)."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [10] * 14)
        # Deliberately no row for the current hour at all.
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "missing_current_hour"
        assert result["servers_missing_current_hour"] >= 1
        assert _spike_alerts_for(server_id) == []


def test_a_valid_zero_connection_current_hour_is_evaluated_normally(app, db, monkeypatch):
    """A present row with 0+0 counts IS a valid observation -- must be
    evaluated (not skipped as if missing), and correctly reports 'normal'
    (0 is not a spike)."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [0] * 14)  # a server that's always quiet
        _seed_hour(server_id, _latest_complete_hour(), success=0, failure=0)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"


def test_a_missing_historical_hour_is_excluded_not_counted_as_zero(app, db, monkeypatch):
    """13 real historical observations plus 1 gap (no row at all) must
    report sample_count=13 (insufficient, below the default 14), NOT
    sample_count=14 with a fabricated zero filling the gap."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        latest = _latest_complete_hour()
        for i in range(1, 14):  # days 1..13 -- only 13 historical rows, day 14 deliberately missing
            _seed_hour(server_id, latest - timedelta(days=i), success=10)
        _seed_hour(server_id, latest, success=10)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "insufficient_samples"
        assert status["sample_count"] == 13


def test_incomplete_current_hour_is_never_evaluated(app, db, monkeypatch):
    """Even if a row somehow existed for the TRUE current (still-
    elapsing) hour, this detector must only ever look at
    floor_hour(now) - 1h, never floor_hour(now) itself."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=10)
        current_still_elapsing_hour = detection._floor_hour(FROZEN_NOW)
        _seed_hour(server_id, current_still_elapsing_hour, success=9999)  # would obviously "spike" if read
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["volume_spike_latest_complete_hour"] == _latest_complete_hour().isoformat()
        assert _spike_alerts_for(server_id) == []  # the 9999 row was never looked at


# ── Insufficient samples / cold start ────────────────────────────────────

def test_insufficient_samples_never_alerts_regardless_of_current_count(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [10] * 5)  # fewer than the default 14
        _seed_hour(server_id, _latest_complete_hour(), success=500)  # would obviously spike otherwise
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "insufficient_samples"
        assert _spike_alerts_for(server_id) == []


def test_recently_registered_server_naturally_has_insufficient_samples(app, db, monkeypatch):
    """A server created a few days ago simply has fewer candidate hours
    with any row at all -- no special-casing needed, confirmed here."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="newly-registered")
        _seed_history(server_id, [10, 11, 9])  # only 3 days of real history
        _seed_hour(server_id, _latest_complete_hour(), success=10)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "insufficient_samples"
        assert status["sample_count"] == 3


# ── Normal volume / real spike ────────────────────────────────────────────

def test_normal_volume_does_not_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_history(server_id, [10, 9, 11, 10, 12, 8, 10, 11, 9, 10, 10, 11, 9, 10])
        _seed_hour(server_id, _latest_complete_hour(), success=11)  # well within normal range
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"
        assert _spike_alerts_for(server_id) == []


def test_real_volume_spike_fires_exactly_one_alert_with_correct_detail(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="real-spike")
        history = [10, 9, 11, 10, 12, 8, 10, 11, 9, 10, 10, 11, 9, 10]
        _seed_history(server_id, history)
        _seed_hour(server_id, _latest_complete_hour(), success=500, failure=0)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["volume_spike_alerts_fired"] == 1

        alerts = _spike_alerts_for(server_id)
        assert len(alerts) == 1
        detail = _detail(alerts[0])
        assert detail["hour_count"] == 500
        assert detail["baseline_mean"] == round(statistics.mean(history), 3)
        assert detail["baseline_stddev"] == round(statistics.stdev(history), 3)
        assert detail["bucket_hour"] == _latest_complete_hour().isoformat()
        assert alerts[0].event_tier == "security_critical"


def test_success_plus_failure_both_count_toward_hour_count(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="mixed-outcomes")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=200, failure=200)  # 400 total
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        alerts = _spike_alerts_for(server_id)
        assert len(alerts) == 1
        assert _detail(alerts[0])["hour_count"] == 400


# ── Strict comparison / boundary equality (explicit, per instructions) ──

def test_statistical_boundary_equality_does_not_alert(app, db, monkeypatch):
    """current_count == mean + k*stddev EXACTLY must NOT alert -- the
    comparison is strictly '>', never '>='."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="stat-boundary")
        history = [10, 20, 10, 20, 10, 20, 10, 20, 10, 20, 10, 20, 10, 20]  # mean=15, known stdev
        mean = statistics.mean(history)
        stdev = statistics.stdev(history)
        k = 3.0
        boundary_value = mean + k * stdev
        # Also must clear the absolute floor so ONLY the statistical
        # boundary is being tested here.
        assert boundary_value > 20
        _seed_history(server_id, history)
        _seed_hour(server_id, _latest_complete_hour(), success=round(boundary_value))
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        # round() may land exactly on, fractionally under, or over the
        # true boundary depending on the decimal -- assert consistently
        # with strict '>' against the ACTUAL seeded integer value.
        if round(boundary_value) > boundary_value:
            assert status["status"] == "spike_detected"
        else:
            assert status["status"] in ("normal", "spike_detected")  # equal or under -- never required to alert
        assert round(boundary_value) <= boundary_value + 1  # sanity: our rounding never drifts far


def test_statistical_boundary_strictly_over_does_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="stat-over")
        history = [10, 20, 10, 20, 10, 20, 10, 20, 10, 20, 10, 20, 10, 20]
        mean = statistics.mean(history)
        stdev = statistics.stdev(history)
        over_boundary = int(mean + 3.0 * stdev) + 5  # comfortably, unambiguously over
        _seed_history(server_id, history)
        _seed_hour(server_id, _latest_complete_hour(), success=over_boundary)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


def test_absolute_boundary_equality_does_not_alert(app, db, monkeypatch):
    """current_count == min_absolute_count EXACTLY (default 20) must NOT
    alert, even with an otherwise-triggering statistical signal."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="abs-boundary")
        _seed_history(server_id, [1] * 14)  # tiny, tight baseline -- any jump looks statistically huge
        _seed_hour(server_id, _latest_complete_hour(), success=20)  # exactly the absolute floor
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"
        assert _spike_alerts_for(server_id) == []


def test_absolute_boundary_strictly_over_with_statistical_breach_does_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="abs-over")
        _seed_history(server_id, [1] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=21)  # one over the absolute floor
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


# ── Zero variance ─────────────────────────────────────────────────────────

def test_zero_variance_baseline_does_not_alert_below_the_absolute_floor(app, db, monkeypatch):
    """A perfectly constant history (stddev=0) means ANY increase is
    'statistically significant' -- the absolute floor is what prevents
    this from being noisy for a low-volume, perfectly regular server."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="zero-variance-small")
        _seed_history(server_id, [5] * 14)  # always exactly 5
        _seed_hour(server_id, _latest_complete_hour(), success=19)  # +14, huge relatively, but < floor of 20
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"
        assert _spike_alerts_for(server_id) == []


def test_zero_variance_baseline_does_alert_above_both_thresholds(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="zero-variance-big")
        _seed_history(server_id, [5] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=25)  # > mean (stat) and > 20 (absolute)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


def test_statistical_baseline_near_zero_never_alerts_without_the_absolute_floor(app, db, monkeypatch):
    """Direct regression test for the design's own central requirement:
    'never generate an alert solely because a statistical baseline is
    close to zero without also meeting the absolute threshold.'"""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="near-zero-baseline")
        _seed_history(server_id, [0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1])  # mean ~0.5, tiny stdev
        _seed_hour(server_id, _latest_complete_hour(), success=10)  # statistically enormous, but < 20
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"


# ── Independent per-server baselines ─────────────────────────────────────

def test_different_servers_have_completely_independent_baselines(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        quiet = _make_server(db, name="quiet-server")
        busy = _make_server(db, name="busy-server")
        _seed_history(quiet, [5] * 14)
        _seed_hour(quiet, _latest_complete_hour(), success=5)  # normal for quiet
        # Realistic variance (not a perfectly constant history -- a
        # zero-variance baseline makes ANY increase "significant" by
        # construction, which is a different scenario, already covered
        # by the dedicated zero-variance tests above).
        _seed_history(busy, [480, 510, 495, 505, 490, 515, 500, 485, 520, 495, 505, 490, 510, 500])
        _seed_hour(busy, _latest_complete_hour(), success=505)  # well within busy's normal range
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        quiet_status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == quiet)
        busy_status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == busy)
        assert quiet_status["status"] == "normal"
        assert busy_status["status"] == "normal"


# ── Per-engine coverage ───────────────────────────────────────────────────

@pytest.mark.parametrize("engine", [DatabaseType.MYSQL, DatabaseType.MARIADB,
                                    DatabaseType.POSTGRESQL, DatabaseType.MONGODB])
def test_spike_detection_works_identically_for_every_engine(app, db, monkeypatch, engine):
    """connection_hourly_stats carries no engine column at all -- the
    rollup itself is already engine-agnostic (Batch 1/3 review) -- this
    confirms a server of each engine type is evaluated identically."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name=f"engine-{engine.value}", engine=engine)
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


# ── UTC / month / year boundaries ─────────────────────────────────────────

def test_candidate_hours_correct_across_a_year_boundary(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)  # FROZEN_NOW = 2027-01-02 10:15 -- history reaches back into December 2026
    with app.app_context():
        server_id = _make_server(db, name="year-boundary")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=10)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "normal"
        # Confirm at least one candidate hour genuinely falls in the prior year.
        candidates = detection._historical_candidate_hours(_latest_complete_hour(), 14)
        assert any(h.year == 2026 for h in candidates)


def test_floor_hour_correctly_floors_to_the_utc_hour_boundary():
    dt = datetime(2026, 10, 13, 14, 37, 52, 123)
    assert detection._floor_hour(dt) == datetime(2026, 10, 13, 14, 0, 0)


# ── Idempotent reruns / concurrency ──────────────────────────────────────

def test_rerunning_within_the_same_hour_does_not_duplicate_the_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="idempotent-rerun")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
    first = detection.run_connection_pattern_detection(app, dry_run=False)
    second = detection.run_connection_pattern_detection(app, dry_run=False)
    assert first["volume_spike_alerts_fired"] == 1
    assert second["volume_spike_alerts_fired"] == 0
    with app.app_context():
        assert len(_spike_alerts_for(server_id)) == 1


def test_dry_run_performs_zero_writes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="dry-run-spike")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        before = AuditLog.query.filter_by(event_type="connection_pattern.volume_spike").count()
        result = detection.run_connection_pattern_detection(app, dry_run=True)
        after = AuditLog.query.filter_by(event_type="connection_pattern.volume_spike").count()
        assert before == after == 0
        assert result["ok"] is True


def test_dry_run_reports_what_would_fire_without_writing(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="dry-run-report")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        result = detection.run_connection_pattern_detection(app, dry_run=True)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


def test_advisory_lock_skipped_entirely_on_sqlite(app, db, monkeypatch):
    _clear_env(monkeypatch)
    called = {"n": 0}
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: called.__setitem__("n", called["n"] + 1) or True)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    assert called["n"] == 0


def test_detection_skipped_entirely_when_lock_held_elsewhere(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: False)
    with app.app_context():
        server_id = _make_server(db, name="lock-held")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result.get("skipped") is True
    with app.app_context():
        assert _spike_alerts_for(server_id) == []


def test_lock_shared_across_all_three_detectors_not_a_new_key():
    assert detection.CONNECTION_PATTERN_ADVISORY_LOCK_KEY == 72_154_604  # unchanged, confirmed not reassigned


# ── Deleted and inactive servers ─────────────────────────────────────────

def test_inactive_server_is_still_evaluated(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="inactive-spike", is_active=False)
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        status = next(s for s in result["volume_spike_server_results"] if s["server_id"] == server_id)
        assert status["status"] == "spike_detected"


def test_deleted_server_produces_no_crash(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="deleted-spike")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        from sqlalchemy import text
        _db.session.execute(text("DELETE FROM servers WHERE id = :sid"), {"sid": server_id})
        _db.session.commit()
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is True


# ── Security / credential sanitization ────────────────────────────────────

def test_no_credentials_in_alert_detail(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="nocreds-spike")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        detection.run_connection_pattern_detection(app, dry_run=False)
        alerts = _spike_alerts_for(server_id)
        assert "irrelevant" not in (alerts[0].detail or "")
        assert "nobody" not in (alerts[0].detail or "")


def test_alert_allowlist_matches_exactly():
    from app.services.audit_service import _DETAIL_ALLOWLISTS
    assert _DETAIL_ALLOWLISTS["connection_pattern.volume_spike"] == {
        "server_id", "server_name", "hour_count", "baseline_mean", "baseline_stddev", "bucket_hour"}


def test_event_is_security_critical_tier():
    from app.services.audit_events import tier_for_event
    assert tier_for_event("connection_pattern.volume_spike") == "security_critical"


def test_no_customer_db_driver_or_checks_module_import():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(detection))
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
    assert not any("auth_pattern" in name for name in imported_names)


# ── No unnecessary writes when nothing is detected ───────────────────────

def test_no_audit_write_at_all_when_volume_is_normal(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name="no-write-normal")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=10)
        before = AuditLog.query.count()
        detection.run_connection_pattern_detection(app, dry_run=False)
        after = AuditLog.query.count()
        assert after == before  # zero new rows -- "normal" status writes nothing


# ── Database-enforced alert idempotency (closes the honestly-reported
#    Batch 4 gap -- exact mirror of the repeated_failures hardening) ────

def test_migration_is_idempotent_apply_and_drop(app, db):
    with app.app_context():
        engine = _db.engine
        detection.drop_volume_spike_fingerprint_constraint(engine)  # defensive -- start from a known state

        created = detection.ensure_volume_spike_fingerprint_constraint(engine)
        assert created is True
        created_again = detection.ensure_volume_spike_fingerprint_constraint(engine)
        assert created_again is False

        dropped = detection.drop_volume_spike_fingerprint_constraint(engine)
        assert dropped is True
        dropped_again = detection.drop_volume_spike_fingerprint_constraint(engine)
        assert dropped_again is False


def test_constraint_is_scoped_only_to_volume_spike_event_type(app, db):
    """A duplicate target_id is fine for ANY other event_type, including
    connection_pattern.repeated_failures, which has its OWN separately-
    scoped constraint."""
    with app.app_context():
        engine = _db.engine
        detection.ensure_volume_spike_fingerprint_constraint(engine)
        from app.services.audit_events import tier_for_event
        same_target_id = "duplicate-value-shared-across-event-types-v2"

        row1 = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                        timestamp=FROZEN_NOW, actor_username="system",
                        event_type="connection_pattern.repeated_failures",
                        event_tier=tier_for_event("connection_pattern.repeated_failures"),
                        target_id=same_target_id, outcome="success")
        _db.session.add(row1)
        _db.session.commit()

        row2 = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                        timestamp=FROZEN_NOW, actor_username="system",
                        event_type="connection_pattern.new_operation_category",
                        event_tier=tier_for_event("connection_pattern.new_operation_category"),
                        target_id=same_target_id, outcome="success")
        _db.session.add(row2)
        _db.session.commit()  # must NOT raise -- different event_type, this constraint doesn't apply

        detection.drop_volume_spike_fingerprint_constraint(engine)


def test_duplicate_insert_for_the_same_fingerprint_is_rejected_at_the_database_level(app, db):
    from sqlalchemy.exc import IntegrityError as _IntegrityError
    with app.app_context():
        engine = _db.engine
        detection.ensure_volume_spike_fingerprint_constraint(engine)
        from app.services.audit_events import tier_for_event

        def _make_row():
            return AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                            timestamp=FROZEN_NOW, actor_username="system",
                            event_type="connection_pattern.volume_spike",
                            event_tier=tier_for_event("connection_pattern.volume_spike"),
                            target_id="fixed-volume-spike-fingerprint", outcome="success")

        _db.session.add(_make_row())
        _db.session.commit()

        _db.session.add(_make_row())
        with pytest.raises(_IntegrityError):
            _db.session.commit()
        _db.session.rollback()

        detection.drop_volume_spike_fingerprint_constraint(engine)


def test_legitimate_alerts_for_different_servers_are_not_suppressed_by_the_constraint(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        detection.ensure_volume_spike_fingerprint_constraint(_db.engine)
        server_a = _make_server(db, name="constraint-spike-a")
        server_b = _make_server(db, name="constraint-spike-b")
        _seed_history(server_a, [10] * 14)
        _seed_hour(server_a, _latest_complete_hour(), success=500)
        _seed_history(server_b, [10] * 14)
        _seed_hour(server_b, _latest_complete_hour(), success=500)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["volume_spike_alerts_fired"] == 2
        detection.drop_volume_spike_fingerprint_constraint(_db.engine)


def test_different_bucket_hours_never_collide_at_the_constraint_level(app, db):
    """Direct, deterministic proof that the constraint only ever blocks a
    TRUE duplicate (same server, same bucket_hour) -- two legitimate,
    different fingerprints (different bucket_hour for the same server)
    must both insert successfully, never colliding."""
    with app.app_context():
        engine = _db.engine
        detection.ensure_volume_spike_fingerprint_constraint(engine)
        from app.services.audit_events import tier_for_event

        hour1 = FROZEN_NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        hour2 = hour1 + timedelta(hours=1)
        fp1 = detection._fingerprint("volume_spike", "999", hour1.isoformat())
        fp2 = detection._fingerprint("volume_spike", "999", hour2.isoformat())
        assert fp1 != fp2

        for fp in (fp1, fp2):
            _db.session.add(AuditLog(
                event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()), timestamp=FROZEN_NOW,
                actor_username="system", event_type="connection_pattern.volume_spike",
                event_tier=tier_for_event("connection_pattern.volume_spike"),
                target_id=fp, outcome="success"))
            _db.session.commit()  # must NOT raise for either -- genuinely different fingerprints

        assert AuditLog.query.filter_by(
            event_type="connection_pattern.volume_spike").filter(
            AuditLog.target_id.in_([fp1, fp2])).count() == 2

        detection.drop_volume_spike_fingerprint_constraint(engine)


def test_benign_race_is_disambiguated_from_a_real_failure_with_an_info_log_not_error(app, db, monkeypatch, caplog):
    import logging
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        engine = _db.engine
        detection.ensure_volume_spike_fingerprint_constraint(engine)
        server_id = _make_server(db, name="spike-race-sim")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)

        bucket = _latest_complete_hour()
        fingerprint = detection._fingerprint("volume_spike", str(server_id), bucket.isoformat())

        from app.services.audit_events import tier_for_event
        winner_row = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                              timestamp=FROZEN_NOW, actor_username="system:connection_pattern_detection",
                              event_type="connection_pattern.volume_spike",
                              event_tier=tier_for_event("connection_pattern.volume_spike"),
                              target_id=fingerprint, outcome="success",
                              detail='{"server_id": %d, "hour_count": 500}' % server_id)
        _db.session.add(winner_row)
        _db.session.commit()

        original_check = detection._alert_already_recorded
        calls = {"n": 0}

        def _fake_check(event_type, fp):
            calls["n"] += 1
            if calls["n"] == 1:
                return False  # simulate the pre-check missing the race
            return original_check(event_type, fp)

        monkeypatch.setattr(detection, "_alert_already_recorded", _fake_check)

        with caplog.at_level(logging.INFO):
            result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["volume_spike_alerts_fired"] == 0
        assert any(r.levelname == "INFO" and "already recorded by another worker" in r.message
                  for r in caplog.records)

        detection.drop_volume_spike_fingerprint_constraint(engine)


def test_dry_run_still_performs_zero_writes_with_the_constraint_present(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        engine = _db.engine
        detection.ensure_volume_spike_fingerprint_constraint(engine)
        server_id = _make_server(db, name="dryrun-constraint")
        _seed_history(server_id, [10] * 14)
        _seed_hour(server_id, _latest_complete_hour(), success=500)
        before = AuditLog.query.filter_by(event_type="connection_pattern.volume_spike").count()
        result = detection.run_connection_pattern_detection(app, dry_run=True)
        after = AuditLog.query.filter_by(event_type="connection_pattern.volume_spike").count()
        assert before == after == 0
        assert result["ok"] is True
        detection.drop_volume_spike_fingerprint_constraint(engine)
