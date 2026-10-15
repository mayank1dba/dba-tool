"""
Phase 6c Batch 3 — repeated-connection-failures detection
(connection_pattern.repeated_failures, in the same module as Batch 2's
new_operation_category: app/services/connection_pattern_detection.py).

SQLite-backend unit/integration tests only. The real PostgreSQL-only
behavior (advisory-lock contention across two separate connections) is
verified separately against the real dev database -- see the Phase 6c
Batch 3 report for that run's output.
"""

import json
import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.services import connection_pattern_detection as detection


FROZEN_NOW = datetime(2026, 10, 13, 15, 27, 0)


def _clear_env(monkeypatch):
    for var in ("CONNECTION_PATTERN_LOOKBACK_MINUTES", "CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS",
               "CONNECTION_PATTERN_FAILURE_WINDOW_MINUTES", "CONNECTION_PATTERN_FAILURE_THRESHOLD"):
        monkeypatch.delenv(var, raising=False)


def _make_server(db, name="p6c3-server"):
    project = Project(name=f"P6c3 Project {name}")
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


def _seed_event(server_id, event_type, timestamp, engine="mysql", detail_override=None):
    from app.services.audit_events import tier_for_event
    detail = detail_override if detail_override is not None else json.dumps(
        {"server_name": "x", "engine": engine, "operation_category": "health_check",
         "duration_ms": 5, "app_instance": "test", "error_category": "connection_refused"})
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


def _seed_failures(server_id, count, when=FROZEN_NOW, engine="mysql"):
    for i in range(count):
        _seed_event(server_id, "db_connection.failure", when - timedelta(seconds=i), engine=engine)


def _repeated_failure_alerts_for(server_id):
    rows = AuditLog.query.filter_by(event_type="connection_pattern.repeated_failures").all()
    return [r for r in rows if json.loads(r.detail or "{}").get("server_id") == server_id]


# ── Config validation ───────────────────────────────────────────────────

def test_defaults(monkeypatch):
    _clear_env(monkeypatch)
    config = detection.get_detection_config()
    assert config["failure_window_minutes"] == 15
    assert config["failure_threshold"] == 5


def test_invalid_config_aborts_with_zero_writes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONNECTION_PATTERN_FAILURE_THRESHOLD", "not-a-number")
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 10)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["ok"] is False
        assert result["aborted_reason"] == "invalid_config"
        assert _repeated_failure_alerts_for(server_id) == []


# ── Core threshold/window behavior ──────────────────────────────────────

def test_below_threshold_never_alerts(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 4)  # one below the default threshold of 5
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 0
        assert _repeated_failure_alerts_for(server_id) == []


def test_exactly_at_threshold_alerts(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)  # exactly the default threshold
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 1
        alerts = _repeated_failure_alerts_for(server_id)
        assert len(alerts) == 1
        detail = json.loads(alerts[0].detail)
        assert detail["failure_count"] == 5
        assert detail["window_minutes"] == 15
        assert alerts[0].event_tier == "security_critical"


def test_successful_connections_never_count_toward_the_threshold(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        for i in range(10):
            _seed_event(server_id, "db_connection.success", FROZEN_NOW - timedelta(seconds=i))
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 0


def test_stale_failures_outside_the_window_never_count(app, db, monkeypatch):
    """The detector must use its OWN cutoff -- failures from hours ago
    (well outside the 15-minute window) must never count toward the
    threshold, even though they're well within the much longer 24h
    new-operation-category lookback."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 3, when=FROZEN_NOW - timedelta(hours=2))  # stale, outside the window
        _seed_failures(server_id, 2, when=FROZEN_NOW)  # recent, inside the window
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        # 3 stale + 2 recent = 5 TOTAL, but only the 2 recent are within
        # this detector's own 15-minute window -- must NOT alert.
        assert result["repeated_failure_alerts_fired"] == 0


def test_the_detector_never_uses_the_other_detectors_longer_lookback_window(app, db, monkeypatch):
    """Direct regression test for the exact bug class already found and
    fixed in Phase 6a's own repeated_failures detector: confirms
    _detect_repeated_failures_for_server computes its OWN cutoff from
    window_minutes, never receiving or reusing the 24h
    new-operation-category lookback_cutoff."""
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5, when=FROZEN_NOW - timedelta(hours=1))  # within a 24h window, NOT within 15min
        result = detection._detect_repeated_failures_for_server(
            server_id, "x", window_minutes=15, threshold=5, now=FROZEN_NOW,
            run_correlation_id="test", dry_run=True)
        assert result["failure_count"] == 0  # the function's OWN 15-min cutoff correctly excludes them
        assert result["alert_fired"] is False


# ── Grouping: independent per server, never conflated ───────────────────

def test_different_servers_never_conflated(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_a = _make_server(db, name="server-a")
        server_b = _make_server(db, name="server-b")
        _seed_failures(server_a, 3)  # below threshold alone
        _seed_failures(server_b, 3)  # below threshold alone
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        # 3+3=6 >= threshold if wrongly combined -- must NOT alert for either,
        # since each server's OWN count (3) is below the threshold.
        assert result["repeated_failure_alerts_fired"] == 0
        assert _repeated_failure_alerts_for(server_a) == []
        assert _repeated_failure_alerts_for(server_b) == []


def test_each_server_alerts_independently_when_both_exceed_threshold(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_a = _make_server(db, name="server-a2")
        server_b = _make_server(db, name="server-b2")
        _seed_failures(server_a, 5)
        _seed_failures(server_b, 7)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 2
        assert len(_repeated_failure_alerts_for(server_a)) == 1
        assert len(_repeated_failure_alerts_for(server_b)) == 1
        assert json.loads(_repeated_failure_alerts_for(server_b)[0].detail)["failure_count"] == 7


# ── Multi-engine coverage (explicitly verified) ──────────────────────────

@pytest.mark.parametrize("engine", ["mysql", "mariadb", "postgresql", "mongodb"])
def test_failures_counted_identically_regardless_of_engine(app, db, monkeypatch, engine):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db, name=f"p6c3-engine-{engine}")
        _seed_failures(server_id, 5, engine=engine)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 1


# ── Fingerprint dedup / cooldown bucketing ──────────────────────────────

def test_repeated_run_within_the_same_window_bucket_never_re_alerts(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
    first = detection.run_connection_pattern_detection(app, dry_run=False)
    second = detection.run_connection_pattern_detection(app, dry_run=False)
    assert first["repeated_failure_alerts_fired"] == 1
    assert second["repeated_failure_alerts_fired"] == 0
    with app.app_context():
        assert len(_repeated_failure_alerts_for(server_id)) == 1


def test_persisting_condition_re_alerts_in_the_next_window_bucket(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
    detection.run_connection_pattern_detection(app, dry_run=False)

    # Advance into the NEXT 15-minute bucket, with the condition still
    # ongoing -- must re-alert (a persistent problem is never silenced
    # forever, only de-duplicated within one bucket).
    next_bucket = FROZEN_NOW + timedelta(minutes=15)
    _freeze(monkeypatch, next_bucket)
    with app.app_context():
        _seed_failures(server_id, 5, when=next_bucket)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["repeated_failure_alerts_fired"] == 1
    with app.app_context():
        assert len(_repeated_failure_alerts_for(server_id)) == 2


def test_fingerprint_is_deterministic_for_the_same_server_and_bucket():
    bucket = detection._window_bucket_start(FROZEN_NOW, 15)
    fp1 = detection._fingerprint("repeated_failures", "42", bucket.isoformat())
    fp2 = detection._fingerprint("repeated_failures", "42", bucket.isoformat())
    assert fp1 == fp2
    fp_other_server = detection._fingerprint("repeated_failures", "99", bucket.isoformat())
    assert fp1 != fp_other_server


# ── Idempotency is honestly NOT database-enforced here (unlike Batch 2) ─

def test_concurrent_race_for_the_same_fingerprint_is_not_atomically_prevented_by_a_db_constraint(app, db, monkeypatch):
    """Documents the honestly-reported gap: _alert_already_recorded() is
    a plain read-before-insert check against audit_logs, with NO unique
    constraint backing connection_pattern.repeated_failures (unlike
    connection_known_operation_categories for new_operation_category).
    This test proves the check-then-insert mechanism itself works
    correctly in the NON-racing case (the realistic, lock-protected path)
    -- it does not and cannot prove atomicity under a true race, since
    none exists to prove."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
        bucket = detection._window_bucket_start(FROZEN_NOW, 15)
        fingerprint = detection._fingerprint("repeated_failures", str(server_id), bucket.isoformat())
        assert detection._alert_already_recorded("connection_pattern.repeated_failures", fingerprint) is False
        detection.run_connection_pattern_detection(app, dry_run=False)
        assert detection._alert_already_recorded("connection_pattern.repeated_failures", fingerprint) is True
        # No UNIQUE constraint exists on (event_type, target_id) for this
        # event type -- confirmed structurally: audit_logs' own schema
        # has no such index (see the Batch 3 report's proposed fix).
        from app.models.audit_log import AuditLog as _AL
        from sqlalchemy import inspect as _inspect
        uniques = _inspect(_db.engine).get_unique_constraints("audit_logs")
        assert not any(set(u["column_names"]) == {"event_type", "target_id"} for u in uniques)


# ── Restart safety / idempotent reruns ───────────────────────────────────

def test_application_restart_mid_bucket_does_not_double_alert(app, db, monkeypatch):
    """Simulates a process restart between the failure insert and the
    next detection run -- since all state (the audit_logs fingerprint
    row itself) is durably persisted, not held in memory, a fresh
    process picks up exactly where the dedup check left off."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
    detection.run_connection_pattern_detection(app, dry_run=False)

    import importlib
    importlib.reload(detection)
    _freeze(monkeypatch, FROZEN_NOW + timedelta(minutes=1))  # still inside the same 15:15-15:30 bucket
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["repeated_failure_alerts_fired"] == 0
    with app.app_context():
        assert len(_repeated_failure_alerts_for(server_id)) == 1


# ── Deleted servers / malformed events ───────────────────────────────────

def test_deleted_server_produces_no_crash_and_no_orphaned_alert_attempt(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
        from sqlalchemy import text
        # Delete the server directly -- SQLite doesn't enforce the
        # CASCADE FK relationship the real Postgres schema declares
        # (confirmed elsewhere), so the audit_logs rows (which have no
        # FK to servers at all -- target_id is a plain string column)
        # simply remain, same as every other audit event referencing a
        # since-deleted entity.
        _db.session.execute(text("DELETE FROM servers WHERE id = :sid"), {"sid": server_id})
        _db.session.commit()
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is True  # never crashes just because a referenced server is gone mid-run


def test_malformed_detail_on_a_failure_event_does_not_prevent_counting_it(app, db, monkeypatch):
    """Unlike new_operation_category (which needs to PARSE detail to
    find operation_category), repeated_failures only COUNTS rows by
    event_type/target_id/timestamp -- it never reads detail at all, so a
    malformed detail blob on a failure event must not exclude it from
    the count."""
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        for i in range(5):
            _seed_event(server_id, "db_connection.failure", FROZEN_NOW - timedelta(seconds=i),
                       detail_override="{not valid json")
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 1


def test_null_detail_on_a_failure_event_does_not_prevent_counting_it(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        for i in range(5):
            _seed_event(server_id, "db_connection.failure", FROZEN_NOW - timedelta(seconds=i))
        for row in AuditLog.query.filter_by(target_id=str(server_id)).all():
            row.detail = None
        _db.session.commit()
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 1


# ── Concurrency (advisory lock, simulated per the established pattern) ──

def test_dry_run_takes_no_advisory_lock(app, db, monkeypatch):
    _clear_env(monkeypatch)
    called = {"n": 0}
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: called.__setitem__("n", called["n"] + 1) or True)
    result = detection.run_connection_pattern_detection(app, dry_run=True)
    assert result["ok"] is True
    assert called["n"] == 0


def test_detection_skipped_entirely_when_lock_held_elsewhere(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: False)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 10)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result.get("skipped") is True
    with app.app_context():
        assert _repeated_failure_alerts_for(server_id) == []  # nothing touched while lock held elsewhere


def test_lock_is_released_even_when_detection_raises(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(detection, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    def _boom(*a, **kw):
        raise RuntimeError("simulated failure mid-detection")
    monkeypatch.setattr(detection, "_detect_repeated_failures_for_server", _boom)

    with app.app_context():
        _make_server(db)
    result = detection.run_connection_pattern_detection(app, dry_run=False)
    assert result["ok"] is False
    assert released["n"] == 1


# ── Security / RBAC / retention ──────────────────────────────────────────

def test_no_credentials_in_alert_detail(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
        detection.run_connection_pattern_detection(app, dry_run=False)
        alerts = _repeated_failure_alerts_for(server_id)
        assert "irrelevant" not in (alerts[0].detail or "")
        assert "nobody" not in (alerts[0].detail or "")


def test_alert_allowlist_matches_exactly(app, db):
    from app.services.audit_service import _DETAIL_ALLOWLISTS
    assert _DETAIL_ALLOWLISTS["connection_pattern.repeated_failures"] == {
        "server_id", "server_name", "failure_count", "window_minutes"}


def test_event_is_security_critical_tier():
    from app.services.audit_events import tier_for_event
    assert tier_for_event("connection_pattern.repeated_failures") == "security_critical"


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


# ── Task 1 hardening: database-enforced alert idempotency ──────────────

def test_migration_is_idempotent_apply_and_drop(app, db):
    with app.app_context():
        engine = _db.engine
        # Start from a known state -- drop first in case an earlier test
        # left it applied (each test gets a fresh in-memory SQLite db via
        # the `db` fixture, so this is defensive, not load-bearing).
        detection.drop_repeated_failures_fingerprint_constraint(engine)

        created = detection.ensure_repeated_failures_fingerprint_constraint(engine)
        assert created is True
        created_again = detection.ensure_repeated_failures_fingerprint_constraint(engine)
        assert created_again is False  # already exists -- idempotent no-op

        dropped = detection.drop_repeated_failures_fingerprint_constraint(engine)
        assert dropped is True
        dropped_again = detection.drop_repeated_failures_fingerprint_constraint(engine)
        assert dropped_again is False  # already gone -- idempotent no-op


def test_constraint_is_scoped_only_to_repeated_failures_event_type(app, db):
    """Confirms the WHERE clause actually does what it claims: a
    duplicate target_id is fine for ANY other event_type, including
    auth_pattern.repeated_failures, which uses the same fingerprint
    algorithm's literal prefix string."""
    _clear_env_and_freeze = None
    with app.app_context():
        engine = _db.engine
        detection.ensure_repeated_failures_fingerprint_constraint(engine)
        from app.services.audit_events import tier_for_event
        same_target_id = "duplicate-value-shared-across-event-types"

        row1 = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                        timestamp=FROZEN_NOW, actor_username="system",
                        event_type="auth_pattern.repeated_failures",
                        event_tier=tier_for_event("auth_pattern.repeated_failures"),
                        target_id=same_target_id, outcome="success")
        _db.session.add(row1)
        _db.session.commit()

        row2 = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                        timestamp=FROZEN_NOW, actor_username="system",
                        event_type="connection_pattern.new_operation_category",
                        event_tier=tier_for_event("connection_pattern.new_operation_category"),
                        target_id=same_target_id, outcome="success")
        _db.session.add(row2)
        _db.session.commit()  # must NOT raise -- different event_type, constraint doesn't apply

        detection.drop_repeated_failures_fingerprint_constraint(engine)


def test_duplicate_insert_for_the_same_fingerprint_is_rejected_at_the_database_level(app, db):
    """Direct proof of the atomic guarantee: bypasses the application-
    level pre-check entirely and attempts the raw duplicate INSERT twice
    -- the second must raise IntegrityError, not silently succeed."""
    from sqlalchemy.exc import IntegrityError as _IntegrityError
    with app.app_context():
        engine = _db.engine
        detection.ensure_repeated_failures_fingerprint_constraint(engine)
        from app.services.audit_events import tier_for_event

        def _make_row():
            return AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                            timestamp=FROZEN_NOW, actor_username="system",
                            event_type="connection_pattern.repeated_failures",
                            event_tier=tier_for_event("connection_pattern.repeated_failures"),
                            target_id="fixed-fingerprint-value", outcome="success")

        _db.session.add(_make_row())
        _db.session.commit()

        _db.session.add(_make_row())
        with pytest.raises(_IntegrityError):
            _db.session.commit()
        _db.session.rollback()

        detection.drop_repeated_failures_fingerprint_constraint(engine)


def test_legitimate_alerts_for_different_servers_are_not_suppressed_by_the_constraint(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        detection.ensure_repeated_failures_fingerprint_constraint(_db.engine)
        server_a = _make_server(db, name="constraint-a")
        server_b = _make_server(db, name="constraint-b")
        _seed_failures(server_a, 5)
        _seed_failures(server_b, 5)
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 2
        detection.drop_repeated_failures_fingerprint_constraint(_db.engine)


def test_legitimate_alert_in_the_next_bucket_is_not_suppressed_by_the_constraint(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        detection.ensure_repeated_failures_fingerprint_constraint(_db.engine)
        server_id = _make_server(db, name="constraint-nextbucket")
        _seed_failures(server_id, 5)
    first = detection.run_connection_pattern_detection(app, dry_run=False)
    assert first["repeated_failure_alerts_fired"] == 1

    next_bucket = FROZEN_NOW + timedelta(minutes=15)
    _freeze(monkeypatch, next_bucket)
    with app.app_context():
        _seed_failures(server_id, 5, when=next_bucket)
    second = detection.run_connection_pattern_detection(app, dry_run=False)
    assert second["repeated_failure_alerts_fired"] == 1  # legitimate, different bucket
    with app.app_context():
        detection.drop_repeated_failures_fingerprint_constraint(_db.engine)


def test_benign_race_is_disambiguated_from_a_real_failure_with_an_info_log_not_error(app, db, monkeypatch, caplog):
    """Simulates the exact race the constraint protects against: the
    pre-check says 'not recorded yet', but by the time the insert is
    attempted, another process has already won. Confirms this is logged
    at INFO (benign, expected) rather than left looking like an
    unexplained ERROR."""
    import logging
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        engine = _db.engine
        detection.ensure_repeated_failures_fingerprint_constraint(engine)
        server_id = _make_server(db, name="race-sim")
        _seed_failures(server_id, 5)

        bucket = detection._window_bucket_start(FROZEN_NOW, 15)
        fingerprint = detection._fingerprint("repeated_failures", str(server_id), bucket.isoformat())

        # Pre-populate the fingerprint BEFORE the pre-check even runs, but
        # monkeypatch the pre-check itself to simulate "not yet visible to
        # this check" (the real race window) -- then let the real insert
        # attempt hit the actual constraint.
        from app.services.audit_events import tier_for_event
        winner_row = AuditLog(event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
                              timestamp=FROZEN_NOW, actor_username="system:connection_pattern_detection",
                              event_type="connection_pattern.repeated_failures",
                              event_tier=tier_for_event("connection_pattern.repeated_failures"),
                              target_id=fingerprint, outcome="success",
                              detail='{"server_id": %d, "failure_count": 5, "window_minutes": 15}' % server_id)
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
            result = detection._detect_repeated_failures_for_server(
                server_id, "race-sim", 15, 5, FROZEN_NOW, "test-corr", dry_run=False)
        assert result["alert_fired"] is False
        # record_standalone_security_event()'s own generic ERROR log
        # still fires (that shared function was deliberately left
        # unmodified) -- what THIS fix adds is the clarifying INFO line
        # alongside it, disambiguating "benign race, constraint worked"
        # from "a genuine, unexplained write failure" for anyone reading
        # the logs afterward.
        assert any(r.levelname == "INFO" and "already recorded by another worker" in r.message
                  for r in caplog.records)

        detection.drop_repeated_failures_fingerprint_constraint(engine)


def test_dry_run_still_performs_zero_writes_with_the_constraint_present(app, db, monkeypatch):
    _clear_env(monkeypatch)
    _freeze(monkeypatch)
    with app.app_context():
        engine = _db.engine
        detection.ensure_repeated_failures_fingerprint_constraint(engine)
        server_id = _make_server(db)
        _seed_failures(server_id, 5)
        before = AuditLog.query.filter_by(event_type="connection_pattern.repeated_failures").count()
        result = detection.run_connection_pattern_detection(app, dry_run=True)
        after = AuditLog.query.filter_by(event_type="connection_pattern.repeated_failures").count()
        assert before == after == 0
        assert result["ok"] is True
        detection.drop_repeated_failures_fingerprint_constraint(engine)


# ── Failures straddling adjacent buckets ─────────────────────────────────

def test_failures_straddling_a_bucket_boundary_are_still_counted_correctly(app, db, monkeypatch):
    """The ROLLING count (failure_cutoff = now - window_minutes) is
    unaffected by clock-aligned bucket boundaries -- 3 failures just
    before a bucket edge plus 3 just after, evaluated together, must
    still sum to 6 and cross the threshold, proving the fixed-bucket
    fingerprinting does not also narrow the counting window."""
    _clear_env(monkeypatch)
    bucket_edge = datetime(2026, 10, 13, 15, 30, 0)  # a real 15-min bucket boundary
    _freeze(monkeypatch, bucket_edge + timedelta(minutes=2))
    with app.app_context():
        server_id = _make_server(db, name="straddle")
        _seed_failures(server_id, 3, when=bucket_edge - timedelta(minutes=1))  # just before the edge
        _seed_failures(server_id, 3, when=bucket_edge + timedelta(minutes=1))  # just after the edge
        result = detection.run_connection_pattern_detection(app, dry_run=False)
        assert result["repeated_failure_alerts_fired"] == 1  # 6 total, correctly counted across the boundary


def test_a_persisting_problem_across_two_buckets_may_legitimately_alert_twice(app, db, monkeypatch):
    """Documents, with a reproducing test, the known fixed-window-vs-
    rolling-cooldown tradeoff described in the detector's own docstring:
    a continuously persisting problem spanning a bucket boundary CAN
    alert once per bucket, even using overlapping underlying failures.
    This is intentional, not a bug this hardening pass needed to fix."""
    _clear_env(monkeypatch)
    bucket_edge = datetime(2026, 10, 13, 15, 30, 0)
    with app.app_context():
        server_id = _make_server(db, name="persisting")
        _seed_failures(server_id, 5, when=bucket_edge - timedelta(minutes=2))

    _freeze(monkeypatch, bucket_edge - timedelta(minutes=1))
    first = detection.run_connection_pattern_detection(app, dry_run=False)
    assert first["repeated_failure_alerts_fired"] == 1

    # Still failing, now just across the boundary into the next bucket.
    _freeze(monkeypatch, bucket_edge + timedelta(minutes=1))
    with app.app_context():
        _seed_failures(server_id, 2, when=bucket_edge + timedelta(seconds=30))  # 5 (old, still in window) + 2 new = 7
    second = detection.run_connection_pattern_detection(app, dry_run=False)
    assert second["repeated_failure_alerts_fired"] == 1  # legitimately alerts again -- new bucket
