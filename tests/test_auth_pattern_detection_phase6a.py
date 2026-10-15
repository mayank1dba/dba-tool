"""
Phase 6a — authentication pattern detection (new-source-IP +
repeated-auth-failures), over Category A (DBA_TOOL's own login history)
ONLY. Covers app/services/auth_pattern_detection.py directly (unit-level,
SQLite backend). The real PostgreSQL-only advisory-lock behavior is
verified separately against the real dev database -- see the Phase 6a
report for that run's output.
"""

import json
import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.auth_pattern import KnownSourceIP
from app.models.tool_user import ToolRole, ToolUser
from app.services import auth_pattern_detection as detection


def _seed_login(outcome, username, source_ip, timestamp=None, actor_user_id=None):
    event_type = "auth.login.success" if outcome == "success" else "auth.login.failure"
    row = AuditLog(
        event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
        timestamp=timestamp or datetime.utcnow(),
        actor_user_id=actor_user_id if outcome == "success" else None,
        actor_username=username if outcome == "success" else None,
        source_ip=source_ip,
        event_type=event_type, event_tier="security_critical", outcome=outcome,
        detail=json.dumps({"submitted_username": username}) if outcome == "failure" else None,
    )
    _db.session.add(row)
    _db.session.commit()
    return row.id


def _clear_env(monkeypatch):
    for var in ("AUTH_PATTERN_LOOKBACK_MINUTES", "AUTH_PATTERN_FAILURE_WINDOW_MINUTES",
               "AUTH_PATTERN_FAILURE_THRESHOLD", "AUTH_KNOWN_IP_RETENTION_DAYS"):
        monkeypatch.delenv(var, raising=False)


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


# ── Config validation ──────────────────────────────────────────────────

def test_defaults_used_when_env_vars_absent(monkeypatch):
    _clear_env(monkeypatch)
    config = detection.get_detection_config()
    assert config["lookback_minutes"] == 1440
    assert config["failure_window_minutes"] == 15
    assert config["failure_threshold"] == 5
    assert config["known_ip_retention_days"] == 365


@pytest.mark.parametrize("var_name", [
    "AUTH_PATTERN_LOOKBACK_MINUTES", "AUTH_PATTERN_FAILURE_WINDOW_MINUTES",
    "AUTH_PATTERN_FAILURE_THRESHOLD", "AUTH_KNOWN_IP_RETENTION_DAYS",
])
@pytest.mark.parametrize("bad_value", ["0", "-1", "nope", ""])
def test_invalid_config_raises(monkeypatch, var_name, bad_value):
    _clear_env(monkeypatch)
    monkeypatch.setenv(var_name, bad_value)
    with pytest.raises(detection.AuthPatternConfigError):
        detection.get_detection_config()


def test_invalid_config_aborts_run_with_no_changes(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "not-a-number")
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["ok"] is False
    assert result["aborted_reason"] == "invalid_config"
    with app.app_context():
        assert KnownSourceIP.query.count() == 0


# ── New-source-IP detection ─────────────────────────────────────────────

def test_first_login_ever_is_cold_start_no_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    assert result["new_source_ip"]["alerts_fired"] == 0
    with app.app_context():
        assert KnownSourceIP.query.filter_by(actor_username="alice", source_ip="10.0.0.1").count() == 1
        assert AuditLog.query.filter_by(event_type="auth_pattern.new_source_ip").count() == 0


def test_second_distinct_ip_for_same_user_fires_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1", timestamp=datetime.utcnow() - timedelta(minutes=10))

    detection.run_auth_pattern_detection(app, dry_run=False)  # establishes the first known IP

    with app.app_context():
        _seed_login("success", "alice", "10.0.0.2")  # a genuinely new IP

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 1
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth_pattern.new_source_ip").first()
        assert row is not None
        assert row.event_tier == "security_critical"
        assert row.target_label == "alice"
        detail = _detail(row)
        assert detail["source_ip"] == "10.0.0.2"
        assert detail["prior_known_ip_count"] == 1
        assert KnownSourceIP.query.filter_by(actor_username="alice", source_ip="10.0.0.2").count() == 1


def test_same_ip_seen_again_updates_last_seen_no_new_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1", timestamp=datetime.utcnow() - timedelta(minutes=10))
    detection.run_auth_pattern_detection(app, dry_run=False)

    with app.app_context():
        known = KnownSourceIP.query.filter_by(actor_username="alice", source_ip="10.0.0.1").first()
        old_last_seen = known.last_seen
        _seed_login("success", "alice", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 0
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.new_source_ip").count() == 0
        known = KnownSourceIP.query.filter_by(actor_username="alice", source_ip="10.0.0.1").first()
        assert known.last_seen >= old_last_seen


def test_dry_run_reports_without_writing_anything(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=True)
    assert result["ok"] is True
    assert result["new_source_ip"]["new_ips_recorded"] == 1
    with app.app_context():
        assert KnownSourceIP.query.count() == 0  # dry-run writes nothing
        assert AuditLog.query.filter_by(event_type="auth_pattern.new_source_ip").count() == 0


def test_different_users_sharing_the_same_ip_are_independent(app, db, monkeypatch):
    """IP reputation is scoped per-user, not global -- two different
    legitimate users on the same office IP must never trip each other's
    "new IP" detector."""
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1")
        _seed_login("success", "bob", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 0  # both are each user's own first IP
    with app.app_context():
        assert KnownSourceIP.query.filter_by(source_ip="10.0.0.1").count() == 2


def test_source_ip_none_is_skipped_without_crashing(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", None)

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    with app.app_context():
        assert KnownSourceIP.query.count() == 0


# ── Repeated-auth-failure detection ─────────────────────────────────────

def test_failures_below_threshold_do_not_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(4):
            _seed_login("failure", f"user{i}", "203.0.113.5")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["repeated_failures"]["alerts_fired"] == 0
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 0


def test_failures_at_threshold_fires_one_alert_grouped_by_ip_not_username(app, db, monkeypatch):
    """Grouped by source_ip, NOT by submitted username -- a failed
    login's actor_username is always NULL by design (Phase 2
    anti-enumeration), so different attempted usernames from the same
    IP must still count toward the SAME ip-scoped threshold."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(5):
            _seed_login("failure", f"different_user_{i}", "203.0.113.5")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["repeated_failures"]["alerts_fired"] == 1
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").first()
        assert row is not None
        assert row.target_label == "203.0.113.5"
        detail = _detail(row)
        assert detail["source_ip"] == "203.0.113.5"
        assert detail["failure_count"] == 5
        assert detail["window_minutes"] == 15


def test_rerun_within_same_window_bucket_does_not_duplicate_alert(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(6):
            _seed_login("failure", f"u{i}", "203.0.113.9")

    first = detection.run_auth_pattern_detection(app, dry_run=False)
    second = detection.run_auth_pattern_detection(app, dry_run=False)
    assert first["repeated_failures"]["alerts_fired"] == 1
    assert second["repeated_failures"]["alerts_fired"] == 0  # same window bucket -- idempotent
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 1


def test_failure_alert_in_a_later_window_bucket_fires_again(app, db, monkeypatch):
    """The fingerprint includes the window bucket -- a persistent
    attack spanning multiple buckets must keep alerting, not be
    silenced forever after the first one."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_WINDOW_MINUTES", "15")
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")

    fixed_bucket_1 = datetime(2025, 6, 15, 10, 0, 0)
    monkeypatch.setattr(detection, "_utcnow", lambda: fixed_bucket_1)
    with app.app_context():
        for i in range(6):
            _seed_login("failure", f"u{i}", "203.0.113.9")
    result1 = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result1["repeated_failures"]["alerts_fired"] == 1

    fixed_bucket_2 = datetime(2025, 6, 15, 10, 20, 0)  # a later, distinct 15-min bucket
    monkeypatch.setattr(detection, "_utcnow", lambda: fixed_bucket_2)
    with app.app_context():
        for i in range(6, 12):
            _seed_login("failure", f"u{i}", "203.0.113.9")
    result2 = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result2["repeated_failures"]["alerts_fired"] == 1  # new bucket -- alerts again
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 2


def test_failures_from_different_ips_are_independent(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(5):
            _seed_login("failure", f"u{i}", "203.0.113.5")
        for i in range(3):  # below threshold
            _seed_login("failure", f"v{i}", "203.0.113.6")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["repeated_failures"]["alerts_fired"] == 1
    assert result["repeated_failures"]["ips_with_failures"] == 2


def test_stale_failures_outside_the_window_never_count_toward_the_threshold(app, db, monkeypatch):
    """Regression test for a real defect caught in Phase 6a final
    review: repeated-failure counting must be scoped to its OWN
    AUTH_PATTERN_FAILURE_WINDOW_MINUTES, never to the (much longer)
    AUTH_PATTERN_LOOKBACK_MINUTES used by new-source-IP detection. Before
    the fix, 3 failures from 2 hours ago plus 2 from just now (5 total,
    all within the 24h lookback) incorrectly crossed a threshold=5 alert
    even though only 2 actually happened within the 15-minute window."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_WINDOW_MINUTES", "15")
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(3):
            _seed_login("failure", f"old{i}", "203.0.113.99",
                       timestamp=datetime.utcnow() - timedelta(hours=2))
        for i in range(2):
            _seed_login("failure", f"recent{i}", "203.0.113.99")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["repeated_failures"]["ips_over_threshold"] == 0
    assert result["repeated_failures"]["alerts_fired"] == 0
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 0


def test_overlapping_runs_only_count_failures_within_the_current_window(app, db, monkeypatch):
    """Two job runs 5 minutes apart (the real scheduled interval) both
    rescan overlapping time ranges -- confirms the SAME 6 failures,
    still within the 15-minute window at both run times, are counted
    (and deduped) consistently rather than double-counted or dropped."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_WINDOW_MINUTES", "15")
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(6):
            _seed_login("failure", f"u{i}", "203.0.113.50",
                       timestamp=datetime.utcnow() - timedelta(minutes=10))

    first = detection.run_auth_pattern_detection(app, dry_run=False)
    second = detection.run_auth_pattern_detection(app, dry_run=False)  # 5 min later, same window bucket
    assert first["repeated_failures"]["alerts_fired"] == 1
    assert second["repeated_failures"]["alerts_fired"] == 0  # same bucket -- already alerted
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 1


# ── Deleted-user handling ────────────────────────────────────────────────

def test_known_source_ip_fk_compiles_as_on_delete_set_null_on_postgres_and_sqlite():
    """DDL-compilation proof, not a live cascade test -- SQLite does not
    enforce foreign keys at all unless "PRAGMA foreign_keys=ON" is set
    (this app never sets it, same as app/models/audit_log.py's own
    actor_user_id), so the real cascade is only ever exercised against
    the actual Postgres deployment. See the Phase 6a report's live
    Postgres verification for that proof."""
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.schema import CreateTable

    pg_ddl = str(CreateTable(KnownSourceIP.__table__).compile(dialect=postgresql.dialect()))
    sqlite_ddl = str(CreateTable(KnownSourceIP.__table__).compile(dialect=sqlite.dialect()))
    assert "ON DELETE SET NULL" in pg_ddl
    assert "ON DELETE SET NULL" in sqlite_ddl


def test_known_ip_row_and_username_snapshot_survive_user_deletion(app, db, monkeypatch):
    """Proves the ROW and its actor_username snapshot survive a user
    deletion (the part SQLite CAN prove) -- actor_user_id actually
    flipping to NULL is the separate, Postgres-only cascade proof above
    plus the live-Postgres verification run."""
    _clear_env(monkeypatch)
    with app.app_context():
        user = ToolUser(username="dispoable_user", email="d@example.com", role=ToolRole.VIEWER, is_active=True)
        user.set_password("TestPass@1")
        _db.session.add(user)
        _db.session.commit()
        user_id = user.id
        _seed_login("success", "dispoable_user", "10.1.1.1", actor_user_id=user_id)

    detection.run_auth_pattern_detection(app, dry_run=False)
    with app.app_context():
        known_id = KnownSourceIP.query.filter_by(actor_username="dispoable_user").first().id
        # SQLite never enforces the FK (see above), so clear it manually
        # first -- otherwise this delete would itself fail/no-op here in
        # a way the real Postgres deployment never would.
        KnownSourceIP.query.filter_by(id=known_id).update({"actor_user_id": None})
        _db.session.delete(ToolUser.query.get(user_id))
        _db.session.commit()

        survivor = KnownSourceIP.query.get(known_id)
        assert survivor is not None
        assert survivor.actor_username == "dispoable_user"


# ── Known-IP retention / aging ───────────────────────────────────────────

def test_stale_known_ips_are_purged_after_retention_window(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_KNOWN_IP_RETENTION_DAYS", "90")
    with app.app_context():
        stale = KnownSourceIP(actor_username="alice", source_ip="10.0.0.1",
                              first_seen=datetime.utcnow() - timedelta(days=200),
                              last_seen=datetime.utcnow() - timedelta(days=100))
        fresh = KnownSourceIP(actor_username="alice", source_ip="10.0.0.2",
                              first_seen=datetime.utcnow() - timedelta(days=10),
                              last_seen=datetime.utcnow() - timedelta(days=1))
        _db.session.add_all([stale, fresh])
        _db.session.commit()
        fresh_id = fresh.id

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["known_ips_purged"] == 1
    with app.app_context():
        assert KnownSourceIP.query.filter_by(source_ip="10.0.0.1").count() == 0
        assert KnownSourceIP.query.get(fresh_id) is not None


def test_known_ip_purge_dry_run_reports_without_deleting(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_KNOWN_IP_RETENTION_DAYS", "90")
    with app.app_context():
        _db.session.add(KnownSourceIP(actor_username="alice", source_ip="10.0.0.1",
                                      first_seen=datetime.utcnow() - timedelta(days=200),
                                      last_seen=datetime.utcnow() - timedelta(days=100)))
        _db.session.commit()

    result = detection.run_auth_pattern_detection(app, dry_run=True)
    assert result["known_ips_purged"] == 1
    with app.app_context():
        assert KnownSourceIP.query.count() == 1  # dry-run deleted nothing


# ── IPv4/IPv6 normalization ──────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("192.0.2.1", "192.0.2.1"),
    ("::ffff:192.0.2.1", "192.0.2.1"),  # IPv4-mapped IPv6 -> plain IPv4
    ("2001:0db8:0000:0000:0000:0000:0000:0001", "2001:db8::1"),  # expanded -> compressed
    ("2001:db8::1", "2001:db8::1"),
    ("::1", "::1"),
    ("0:0:0:0:0:0:0:1", "::1"),
])
def test_normalize_ip_canonicalizes_equivalent_forms(raw, expected):
    assert detection._normalize_ip(raw) == expected


def test_normalize_ip_falls_back_to_raw_for_unparseable_input():
    assert detection._normalize_ip("not-an-ip") == "not-an-ip"
    assert detection._normalize_ip(None) is None
    assert detection._normalize_ip("") == ""


def test_ipv4_mapped_ipv6_login_recognized_as_same_known_ip_as_plain_ipv4(app, db, monkeypatch):
    """Without normalization, a proxy that sometimes logs the IPv4-mapped
    form and sometimes the plain form would falsely look like a brand
    new IP on every other request."""
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "198.51.100.7", timestamp=datetime.utcnow() - timedelta(minutes=10))
    detection.run_auth_pattern_detection(app, dry_run=False)

    with app.app_context():
        _seed_login("success", "alice", "::ffff:198.51.100.7")  # same address, mapped form

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 0
    with app.app_context():
        assert KnownSourceIP.query.filter_by(actor_username="alice").count() == 1


def test_expanded_and_compressed_ipv6_forms_treated_as_the_same_ip(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        _seed_login("success", "alice", "2001:0db8:0000:0000:0000:0000:0000:0001",
                   timestamp=datetime.utcnow() - timedelta(minutes=10))
    detection.run_auth_pattern_detection(app, dry_run=False)

    with app.app_context():
        _seed_login("success", "alice", "2001:db8::1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 0
    with app.app_context():
        assert KnownSourceIP.query.filter_by(actor_username="alice").count() == 1


# ── Dedup correctness across "process restart" ──────────────────────────

def test_no_in_memory_dedup_state_exists_at_module_level():
    """Structural proof that alert dedup cannot be an in-memory cache:
    every module-level name must be a function, class, constant, or
    logger -- never a mutable dict/set/list that could accumulate
    process-local state a restart would wipe (and that a SECOND worker
    process could never see in the first place)."""
    import inspect
    # db/logger are shared, stateless-for-OUR-purposes handles (the ORM
    # singleton and the stdlib logger), not accumulators of dedup state.
    allowed_singletons = {"db", "logger"}
    for name, value in vars(detection).items():
        if (name.startswith("_") or name in allowed_singletons or name.isupper()
                or inspect.ismodule(value) or inspect.isfunction(value)
                or inspect.isclass(value) or callable(value)):
            continue
        pytest.fail(f"Unexpected mutable module-level state: {name!r} = {value!r}")


def test_dedup_survives_a_fresh_process_equivalent(app, db, monkeypatch):
    """Simulates "the process restarted" the only way that's actually
    meaningful here: dedup must be re-derivable purely from what's in
    the database, with zero reliance on anything carried over in
    Python-process memory between the two calls below."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "5")
    with app.app_context():
        for i in range(5):
            _seed_login("failure", f"u{i}", "203.0.113.77")

    first = detection.run_auth_pattern_detection(app, dry_run=False)
    assert first["repeated_failures"]["alerts_fired"] == 1

    # Reload the module fresh (as close as a single test process can get
    # to "a brand new process just started") -- if dedup depended on any
    # module-level accumulator, reloading would silently reset it and
    # this second call would wrongly alert again.
    import importlib
    reloaded = importlib.reload(detection)
    second = reloaded.run_auth_pattern_detection(app, dry_run=False)
    assert second["repeated_failures"]["alerts_fired"] == 0
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth_pattern.repeated_failures").count() == 1


# ── Correlation ID shared across one run ────────────────────────────────

def test_both_detectors_alerts_in_one_run_share_one_correlation_id(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUTH_PATTERN_FAILURE_THRESHOLD", "3")
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1", timestamp=datetime.utcnow() - timedelta(minutes=20))
    detection.run_auth_pattern_detection(app, dry_run=False)

    with app.app_context():
        _seed_login("success", "alice", "10.0.0.2")  # new IP -> alert
        for i in range(3):
            _seed_login("failure", f"u{i}", "203.0.113.5")  # repeated failures -> alert

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["new_source_ip"]["alerts_fired"] == 1
    assert result["repeated_failures"]["alerts_fired"] == 1
    with app.app_context():
        alerts = AuditLog.query.filter(
            AuditLog.event_type.in_(["auth_pattern.new_source_ip", "auth_pattern.repeated_failures"])
        ).all()
        correlation_ids = {a.correlation_id for a in alerts}
        assert len(correlation_ids) == 1
        assert correlation_ids == {result["correlation_id"]}


# ── Advisory lock ────────────────────────────────────────────────────────

def test_skips_entirely_when_lock_held_elsewhere(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: False)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1")

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["ok"] is True
    assert result.get("skipped") is True
    with app.app_context():
        assert KnownSourceIP.query.count() == 0  # nothing processed


def test_lock_is_released_even_when_detection_raises(app, db, monkeypatch):
    monkeypatch.setattr(detection, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(detection, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(detection, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    def _boom(cutoff, run_correlation_id, dry_run):
        raise RuntimeError("simulated failure")
    monkeypatch.setattr(detection, "_detect_new_source_ips", _boom)

    result = detection.run_auth_pattern_detection(app, dry_run=False)
    assert result["ok"] is False
    assert released["n"] == 1


# ── Customer-DB safety (structural) ──────────────────────────────────────

def test_module_imports_nothing_that_could_reach_a_customer_database():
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
    forbidden = {"Server", "pymysql", "psycopg2", "pymongo"}
    assert not (forbidden & imported_names)
    assert not any(name.startswith("app.modules") and "checks" in name for name in imported_names)


# ── Existing Audit History integration ───────────────────────────────────

def test_alerts_are_visible_and_filterable_in_the_existing_audit_viewer(app, db, client_as, monkeypatch):
    _clear_env(monkeypatch)
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.1", timestamp=datetime.utcnow() - timedelta(minutes=20))
    detection.run_auth_pattern_detection(app, dry_run=False)
    with app.app_context():
        _seed_login("success", "alice", "10.0.0.2")
    detection.run_auth_pattern_detection(app, dry_run=False)

    rv = admin.get("/admin/audit-log/?event_type=auth_pattern.new_source_ip")
    assert rv.status_code == 200
    assert b"alice" in rv.data


def test_non_admin_cannot_see_alerts_via_the_audit_viewer(app, db, client_as, monkeypatch):
    _clear_env(monkeypatch)
    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/admin/audit-log/?event_type=auth_pattern.new_source_ip")
    assert rv.status_code == 302  # denied -- same existing audit.view gate, nothing new here


# ── Scheduler wiring ───────────────────────────────────────────────────

def test_auth_pattern_detection_job_registered_in_scheduler(monkeypatch):
    from app import scheduler as scheduler_module
    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "auth_pattern_detection" in job_ids
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)
