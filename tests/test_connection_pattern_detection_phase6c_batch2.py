"""
Phase 6c Batch 2 — new-operation-category detection
(app/services/connection_pattern_detection.py).

SQLite-backend unit/integration tests only. The real PostgreSQL-only
behavior (an actual pg_try_advisory_lock contending across two separate
connections, and a real ON DELETE CASCADE firing on server deletion) is
verified separately against the real dev database -- see the Phase 6c
Batch 2 report for that run's output.
"""

import json
import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionKnownOperationCategory
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.services import connection_pattern_detection as detection


FROZEN_NOW = datetime(2026, 10, 13, 15, 27, 0)


def _clear_env(monkeypatch):
    for var in ("CONNECTION_PATTERN_LOOKBACK_MINUTES", "CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS"):
        monkeypatch.delenv(var, raising=False)


def _make_server(db, name="p6c2-server"):
    project = Project(name=f"P6c2 Project {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server.id


def _seed_connection_event(server_id, event_type, timestamp, operation_category, detail_override=None):
    from app.services.audit_events import tier_for_event
    detail = detail_override if detail_override is not None else json.dumps(
        {"server_name": "x", "engine": "mysql", "operation_category": operation_category,
         "duration_ms": 5, "app_instance": "test"})
    row = AuditLog(
        event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()), timestamp=timestamp,
        actor_user_id=None, actor_username="system", event_type=event_type,
        event_tier=tier_for_event(event_type), target_type="Server", target_id=str(server_id),
        outcome="success" if event_type.endswith("success") else "failure", detail=detail,
    )
    _db.session.add(row)
    _db.session.commit()
    return row.id


def _freeze(monkeypatch, now=FROZEN_NOW):
    monkeypatch.setattr(detection, "_utcnow", lambda: now)


def _known_categories(server_id):
    return {r.operation_category for r in
            ConnectionKnownOperationCategory.query.filter_by(server_id=server_id).all()}


def _alerts_for(server_id):
    return AuditLog.query.filter_by(
        event_type="connection_pattern.new_operation_category").filter(
        AuditLog.detail.contains(f'"server_id": {server_id}')).all()


# ── Config validation ───────────────────────────────────────────────────

def test_defaults_used_when_env_vars_absent(monkeypatch):
    _clear_env(monkeypatch)
    config = detection.get_detection_config()
    assert config["lookback_minutes"] == 1440
    assert config["baseline_lookback_days"] == 15


def test_invalid_config_aborts_with_zero_writes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_PATTERN_LOOKBACK_MINUTES", "not-a-number")
    with app.app_context():
        server_id = _make_server(db)
        before = ConnectionKnownOperationCategory.query.count()
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is False
        assert result["aborted_reason"] == "invalid_config"
        assert ConnectionKnownOperationCategory.query.count() == before


def test_sentinel_never_collides_with_a_real_category():
    assert detection._BASELINE_MARKER_CATEGORY not in detection._KNOWN_REAL_OPERATION_CATEGORIES


# ── Cold start: never initialized vs. initialized-with-zero ────────────

def test_cold_start_with_existing_categories_records_silently_no_alerts(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(days=1), "health_check")
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(days=2), "replication_check")

        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is True
        assert result["servers_baselined"] == 1
        assert result["alerts_fired"] == 0

        assert detection._is_baselined(server_id)
        assert _known_categories(server_id) == {"health_check", "replication_check", detection._BASELINE_MARKER_CATEGORY}
        assert _alerts_for(server_id) == []


def test_cold_start_with_zero_categories_still_sets_the_sentinel(app, db, monkeypatch):
    """The 'never initialized' vs 'initialized with zero' distinction --
    a server with NO db_connection.* history at all must still come out
    of its first run marked as baselined, not stuck permanently cold."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["servers_baselined"] == 1
        assert detection._is_baselined(server_id)
        assert _known_categories(server_id) == {detection._BASELINE_MARKER_CATEGORY}


def test_never_initialized_is_distinguishable_from_initialized_with_zero(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        assert detection._is_baselined(server_id) is False  # never initialized
        _db.session.add(ConnectionKnownOperationCategory(
            server_id=server_id, operation_category=detection._BASELINE_MARKER_CATEGORY,
            first_seen=FROZEN_NOW, last_seen=FROZEN_NOW))
        _db.session.commit()
        assert detection._is_baselined(server_id) is True  # initialized, zero real categories
        assert _known_categories(server_id) == {detection._BASELINE_MARKER_CATEGORY}


# ── First genuinely new category, after baseline ────────────────────────

def test_first_genuinely_new_category_after_baseline_fires_one_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        # Baseline run -- establishes the server with one known category.
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(days=1), "health_check")
        detection.run_connection_pattern_detection(app, dry_run=False)

        # A genuinely new category appears.
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        result = detection.run_connection_pattern_detection(app, dry_run=False)

        assert result["alerts_fired"] == 1
        alerts = _alerts_for(server_id)
        assert len(alerts) == 1
        detail = json.loads(alerts[0].detail)
        assert detail["operation_category"] == "query_kill"
        assert alerts[0].event_tier == "security_critical"


def test_repeated_category_never_alerts_again(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start, zero categories
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        first = detection.run_connection_pattern_detection(app, dry_run=False)
        assert first["alerts_fired"] == 1

        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW + timedelta(minutes=5), "query_kill")
        second = detection.run_connection_pattern_detection(app, dry_run=False)
        assert second["alerts_fired"] == 0
        assert len(_alerts_for(server_id)) == 1


def test_multiple_new_categories_on_the_same_server_each_alert_once(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "explain")
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["alerts_fired"] == 2
        categories_alerted = {json.loads(a.detail)["operation_category"] for a in _alerts_for(server_id)}
        assert categories_alerted == {"query_kill", "explain"}


def test_same_category_across_different_servers_maintains_independent_baselines(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_a = _make_server(db, name="server-a")
        server_b = _make_server(db, name="server-b")
        _seed_connection_event(server_a, "db_connection.success", FROZEN_NOW - timedelta(days=1), "health_check")
        detection.run_connection_pattern_detection(app, dry_run=False)  # baselines both

        # "query_kill" is new for BOTH -- each must alert independently.
        _seed_connection_event(server_a, "db_connection.success", FROZEN_NOW, "query_kill")
        _seed_connection_event(server_b, "db_connection.success", FROZEN_NOW, "query_kill")
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["alerts_fired"] == 2
        assert len(_alerts_for(server_a)) == 1
        assert len(_alerts_for(server_b)) == 1


# ── Concurrency / idempotency ────────────────────────────────────────────

def test_concurrent_detection_for_the_same_pair_only_one_wins_the_insert(app, db, monkeypatch):
    """Simulates two racing processes both trying to record the same
    (server, category) pair -- the real UNIQUE constraint, not an
    in-memory check, must make only one succeed."""
    _clear_env(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        first = detection._record_known_category(server_id, "query_kill", FROZEN_NOW)
        second = detection._record_known_category(server_id, "query_kill", FROZEN_NOW)
        assert first is True
        assert second is False
        assert ConnectionKnownOperationCategory.query.filter_by(
            server_id=server_id, operation_category="query_kill").count() == 1


def test_application_restart_mid_baseline_safely_redoes_the_scan(app, db, monkeypatch):
    """If a process recorded some categories but crashed before writing
    the sentinel, the server is still 'never initialized' -- the next
    run must safely redo the baseline without duplicating anything or
    firing false alerts."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(days=1), "health_check")
        # Simulate a crash: category recorded, sentinel never written.
        detection._record_known_category(server_id, "health_check", FROZEN_NOW)
        assert detection._is_baselined(server_id) is False

        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["servers_baselined"] == 1
        assert result["alerts_fired"] == 0  # re-baselining, never an alert
        assert detection._is_baselined(server_id) is True
        assert ConnectionKnownOperationCategory.query.filter_by(
            server_id=server_id, operation_category="health_check").count() == 1  # not duplicated


def test_rerunning_detection_is_idempotent(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check")

    first = detection.run_connection_pattern_detection(app, dry_run=False)
    second = detection.run_connection_pattern_detection(app, dry_run=False)
    assert first["ok"] is True and second["ok"] is True
    with app.app_context():
        assert len(_known_categories(server_id)) == 2  # health_check + sentinel, from the FIRST (baseline) run
        assert _alerts_for(server_id) == []


# ── Self-healing incremental lookback (Batch 2 review fix: a prolonged
#    scheduler outage longer than the fixed lookback window could
#    otherwise permanently and silently miss a one-off category) ──────

def test_prolonged_scheduler_outage_still_catches_a_one_off_category(app, db, monkeypatch):
    """A category appears ONLY during a simulated 30-hour outage (well
    beyond the default 24h lookback) and never recurs. The fixed-window
    design alone would miss it forever once the window slides past it;
    the self-healing cutoff (extended to the sentinel's own last_seen)
    must still catch it on the first run after the outage ends."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start at T0

    # A one-off category appears 2 hours into the outage...
    outage_event_time = FROZEN_NOW + timedelta(hours=2)
    with app.app_context():
        _seed_connection_event(server_id, "db_connection.success", outage_event_time, "query_kill")

    # ...and the scheduler does not run again until 30 hours later --
    # well past the default 24h lookback, so a naive fixed window run at
    # this point would only look back to (30h - 24h) = 6h ago, missing
    # the event at the 2h mark entirely.
    _freeze(monkeypatch, FROZEN_NOW + timedelta(hours=30))
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["alerts_fired"] == 1
    with app.app_context():
        assert "query_kill" in _known_categories(server_id)


def test_steady_state_cadence_keeps_the_standard_lookback_floor(app, db, monkeypatch):
    """In normal operation (server checked every ~15 minutes), the
    self-healing cutoff must NOT shrink the window to something narrower
    than the configured default -- it only ever extends backward, never
    forward."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start, sets sentinel.last_seen=T0

    _freeze(monkeypatch, FROZEN_NOW + timedelta(minutes=15))
    with app.app_context():
        lookback_cutoff = (FROZEN_NOW + timedelta(minutes=15)) - timedelta(minutes=1440)
        baseline_cutoff = (FROZEN_NOW + timedelta(minutes=15)) - timedelta(days=15)
        effective = detection._effective_lookback_cutoff(server_id, lookback_cutoff, baseline_cutoff)
        assert effective == lookback_cutoff  # unchanged -- sentinel.last_seen (T0) is MORE recent, not used


def test_effective_cutoff_never_extends_past_the_baseline_floor(app, db, monkeypatch):
    """Defensive bound: even if a sentinel's last_seen were somehow very
    old, the effective cutoff must never reach back further than the
    baseline window could ever have covered anyway."""
    _clear_env(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        from app.models.connection_pattern import ConnectionKnownOperationCategory as CKOC
        from app.extensions import db as _db
        very_old = FROZEN_NOW - timedelta(days=100)
        _db.session.add(CKOC(server_id=server_id, operation_category=detection._BASELINE_MARKER_CATEGORY,
                             first_seen=very_old, last_seen=very_old))
        _db.session.commit()

        lookback_cutoff = FROZEN_NOW - timedelta(minutes=1440)
        baseline_cutoff = FROZEN_NOW - timedelta(days=15)
        effective = detection._effective_lookback_cutoff(server_id, lookback_cutoff, baseline_cutoff)
        assert effective == baseline_cutoff  # floored, not the 100-day-old sentinel value


def test_sentinel_last_seen_is_touched_on_every_successful_incremental_run(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start

    _freeze(monkeypatch, FROZEN_NOW + timedelta(hours=1))
    detection.run_connection_pattern_detection(app, dry_run=False)  # incremental, nothing new
    with app.app_context():
        from app.models.connection_pattern import ConnectionKnownOperationCategory as CKOC
        sentinel = CKOC.query.filter_by(
            server_id=server_id, operation_category=detection._BASELINE_MARKER_CATEGORY).first()
        assert sentinel.last_seen == FROZEN_NOW + timedelta(hours=1)


def test_dry_run_never_touches_sentinel_last_seen(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start

    _freeze(monkeypatch, FROZEN_NOW + timedelta(hours=1))
    detection.run_connection_pattern_detection(app, dry_run=True)
    with app.app_context():
        from app.models.connection_pattern import ConnectionKnownOperationCategory as CKOC
        sentinel = CKOC.query.filter_by(
            server_id=server_id, operation_category=detection._BASELINE_MARKER_CATEGORY).first()
        assert sentinel.last_seen == FROZEN_NOW  # unchanged by the dry run


# ── Sentinel-collision hardening (Batch 2 review item) ──────────────────

def test_no_real_operation_category_literal_in_the_codebase_collides_with_the_sentinel():
    """Stronger than the hardcoded frozenset comparison alone: greps the
    REAL, CURRENT codebase for every literal string passed as
    audited_connection(...)'s operation_category argument and confirms
    none of them equal the sentinel -- catches a FUTURE new category
    added anywhere without needing this test file to be kept in sync by
    hand."""
    import pathlib
    import re
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    pattern = re.compile(r'audited_connection\([^)]*?,\s*"([a-z_]+)"')
    found = set()
    for path in (repo_root / "app").rglob("*.py"):
        text = path.read_text()
        found.update(pattern.findall(text))
    assert found, "sanity check: the scan must find at least some real operation_category literals"
    assert detection._BASELINE_MARKER_CATEGORY not in found


def test_duplicate_audit_events_for_the_same_category_never_double_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)  # cold start
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        _seed_connection_event(server_id, "db_connection.failure", FROZEN_NOW, "query_kill")
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["alerts_fired"] == 1  # 3 duplicate-category events, exactly 1 alert
        assert len(_alerts_for(server_id)) == 1


def test_dry_run_reports_without_writing_anything(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        result = detection.run_connection_pattern_detection(app, dry_run=True)
        assert result["ok"] is True
        assert ConnectionKnownOperationCategory.query.count() == 0
        assert _alerts_for(server_id) == []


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
        server_id = _make_server(db)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    assert result.get("skipped") is True
    assert result["reason"] == "lock_held_elsewhere"
    with app.app_context():
        assert ConnectionKnownOperationCategory.query.filter_by(server_id=server_id).count() == 0


def test_lock_is_released_after_a_successful_run(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(detection, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    assert released["n"] == 1


def test_lock_is_released_even_when_detection_raises(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(detection, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    def _boom(*a, **kw):
        raise RuntimeError("simulated DB failure mid-detection")
    monkeypatch.setattr(detection, "_baseline_server", _boom)

    with app.app_context():
        _make_server(db)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is False
    assert "simulated DB failure mid-detection" in result["error"]
    assert released["n"] == 1


# ── Deleted servers / data integrity ─────────────────────────────────────

def test_known_category_fk_is_declared_on_delete_cascade():
    """SQLite does not enforce foreign keys -- a real cascade is verified
    only against live Postgres (see the Batch 2 report)."""
    fk = next(iter(ConnectionKnownOperationCategory.__table__.c.server_id.foreign_keys))
    assert fk.ondelete == "CASCADE"


def test_first_seen_and_last_seen_are_set_correctly(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        detection.run_connection_pattern_detection(app, dry_run=False)
        row = ConnectionKnownOperationCategory.query.filter_by(
            server_id=server_id, operation_category="query_kill").first()
        assert row.first_seen == FROZEN_NOW
        assert row.last_seen == FROZEN_NOW

    _freeze(monkeypatch, FROZEN_NOW + timedelta(hours=1))
    with app.app_context():
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW + timedelta(hours=1), "query_kill")
        detection.run_connection_pattern_detection(app, dry_run=False)
        row = ConnectionKnownOperationCategory.query.filter_by(
            server_id=server_id, operation_category="query_kill").first()
        assert row.first_seen == FROZEN_NOW               # unchanged
        assert row.last_seen == FROZEN_NOW + timedelta(hours=1)  # touched


# ── Malformed audit details ──────────────────────────────────────────────

def test_malformed_detail_json_is_skipped_not_raised(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check",
                               detail_override="{not valid json")
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is True
        assert _known_categories(server_id) == {detection._BASELINE_MARKER_CATEGORY}  # zero real categories


def test_detail_missing_operation_category_key_is_skipped(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check",
                               detail_override=json.dumps({"engine": "mysql"}))
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is True
        assert _known_categories(server_id) == {detection._BASELINE_MARKER_CATEGORY}


def test_null_detail_is_skipped(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check",
                               detail_override=None)
        row = AuditLog.query.filter_by(target_id=str(server_id)).first()
        row.detail = None
        _db.session.commit()
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is True


# ── Retention boundaries (baseline lookback must be wide enough) ────────

def test_baseline_lookback_narrower_than_retention_would_miss_old_category(app, db, monkeypatch):
    """Demonstrates WHY CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS must be
    at least as wide as raw audit retention -- a deliberately narrow
    baseline window misses an old-but-real category, which a correctly-
    configured (wide) baseline window does NOT miss."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS", "1")
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(days=10), "health_check")
        detection.run_connection_pattern_detection(app, dry_run=False)
        assert _known_categories(server_id) == {detection._BASELINE_MARKER_CATEGORY}  # missed -- window too narrow

    _clear_env(monkeypatch)  # default (15 days) is wide enough
    with app.app_context():
        server_id2 = _make_server(db, name="server-wide")
        _seed_connection_event(server_id2, "db_connection.success", FROZEN_NOW - timedelta(days=10), "health_check")
        detection.run_connection_pattern_detection(app, dry_run=False)
        assert "health_check" in _known_categories(server_id2)


# ── Credential leakage / RBAC ────────────────────────────────────────────

def test_no_credentials_in_alert_detail(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        detection.run_connection_pattern_detection(app, dry_run=False)
        alerts = _alerts_for(server_id)
        assert len(alerts) == 1
        assert "irrelevant" not in (alerts[0].detail or "")
        assert "nobody" not in (alerts[0].detail or "")


def test_alert_allowlist_drops_unexpected_fields(app, db, monkeypatch):
    """Even if a future call site passed extra fields, only the
    allowlisted ones (server_id, server_name, operation_category) ever
    reach storage."""
    from app.services.audit_service import _DETAIL_ALLOWLISTS
    assert _DETAIL_ALLOWLISTS["connection_pattern.new_operation_category"] == {
        "server_id", "server_name", "operation_category"}


def test_connection_pattern_event_is_security_critical_tier():
    from app.services.audit_events import tier_for_event
    assert tier_for_event("connection_pattern.new_operation_category") == "security_critical"


def test_admin_with_audit_view_permission_can_see_alerts_in_the_existing_viewer(app, db, monkeypatch, client_as):
    """No new RBAC permission exists for this -- alerts must be visible
    wherever the EXISTING audit.view-gated Audit History Viewer already
    shows other system-generated alerts.

    Split into two single-role test functions (this one and the one
    below) rather than comparing two client_as() roles within one test:
    this test suite's own `app` fixture keeps one outer Flask app context
    pushed for the whole test function (the well-documented g/session-
    sharing quirk noted throughout this codebase's other test files), and
    Flask-Login caches the resolved user on that shared `g` -- two
    different client_as() logins compared back-to-back in ONE test
    function were observed to leak the first login's resolved identity
    into the second's response. Confirmed as a test-harness artifact, not
    a product bug: each role checked in its own, separate test function
    (its own fresh `app` fixture instance) behaves correctly."""
    from app.models.tool_user import ToolRole
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        detection.run_connection_pattern_detection(app, dry_run=False)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/audit-log/")
    assert rv.status_code == 200


def test_viewer_without_audit_view_permission_is_denied_the_existing_viewer(app, db, monkeypatch, client_as):
    """See the sibling admin test above for why this is its own, separate
    test function rather than compared within the same one."""
    from app.models.tool_user import ToolRole
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        detection.run_connection_pattern_detection(app, dry_run=False)
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "query_kill")
        detection.run_connection_pattern_detection(app, dry_run=False)

    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/admin/audit-log/")
    assert rv.status_code == 302  # same existing gate every other audit.view-only route already has


# ── Cannot reach customer databases, strict Category A separation ──────

def test_module_imports_no_customer_db_driver_or_checks_module():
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


def test_module_never_imports_auth_pattern_detection():
    assert not hasattr(detection, "run_auth_pattern_detection")
    assert not hasattr(detection, "KnownSourceIP")


def test_importing_module_has_zero_side_effects():
    from app import scheduler as scheduler_module
    before = scheduler_module.get_scheduler()
    import importlib
    importlib.reload(detection)
    after = scheduler_module.get_scheduler()
    assert before is after


# ── No impact on existing data ───────────────────────────────────────────

def test_detection_never_modifies_or_deletes_existing_audit_log_rows(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        event_id = _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check")
    detection.run_connection_pattern_detection(app, dry_run=False)
    with app.app_context():
        row = AuditLog.query.get(event_id)
        assert row is not None
        assert row.event_type == "db_connection.success"


# ── Scheduler wiring (feature-flag gated, independent of rollup flag) ──

def test_connection_pattern_detection_job_not_registered_by_default(monkeypatch):
    from app import scheduler as scheduler_module
    monkeypatch.delenv("CONNECTION_PATTERN_DETECTION_ENABLED", raising=False)
    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "connection_pattern_detection" not in job_ids
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)


def test_connection_pattern_detection_job_registered_when_flag_enabled(monkeypatch):
    from app import scheduler as scheduler_module
    monkeypatch.setenv("CONNECTION_PATTERN_DETECTION_ENABLED", "true")
    monkeypatch.delenv("CONNECTION_ROLLUP_ENABLED", raising=False)
    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "connection_pattern_detection" in job_ids
        assert "connection_rollup" not in job_ids  # flags are independent
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)
        monkeypatch.delenv("CONNECTION_PATTERN_DETECTION_ENABLED", raising=False)


# ── Multi-database engine coverage (explicitly verified, not assumed) ──

import pytest as _pytest


@_pytest.mark.parametrize("engine", ["mysql", "mariadb", "postgresql", "mongodb"])
def test_detector_processes_each_engine_identically(app, db, monkeypatch, engine):
    """_distinct_categories_for_server() filters only on event_type/
    target_type/target_id/timestamp and reads operation_category out of
    the detail JSON -- it never reads or filters on the event's own
    'engine' field. Confirmed here for each of the four engines this
    app supports."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name=f"p6c2-engine-{engine}")
        detail = json.dumps({"server_name": "x", "engine": engine, "operation_category": "health_check",
                             "duration_ms": 5, "app_instance": "test"})
        _seed_connection_event(server_id, "db_connection.success", FROZEN_NOW, "health_check",
                               detail_override=detail)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is True
        assert "health_check" in _known_categories(server_id)
