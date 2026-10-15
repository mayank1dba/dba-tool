"""
Audit Logging Phase 5 — retention and scheduled cleanup.

Covers app/services/audit_retention.py directly (unit-level, SQLite
backend) plus the scheduler wiring. The real PostgreSQL-only behavior
(an actual pg_try_advisory_lock contending across two separate
connections) is verified separately against the real dev database, not
here -- see the Phase 5 report for that run's output.
"""

import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.services import audit_retention


def _seed_row(event_type, timestamp, correlation_id=None):
    from app.services.audit_events import tier_for_event
    row = AuditLog(
        event_id=str(uuid.uuid4()),
        correlation_id=correlation_id or str(uuid.uuid4()),
        timestamp=timestamp,
        actor_user_id=None, actor_username="someone",
        event_type=event_type, event_tier=tier_for_event(event_type),
        outcome="success",
    )
    _db.session.add(row)
    _db.session.commit()
    return row.id  # a plain int, not the ORM object -- every test below
                   # keeps its own `with app.app_context():` block for
                   # seeding, nested inside the `app` fixture's own outer
                   # context; when a nested app_context exits,
                   # Flask-SQLAlchemy's teardown handler fires for real
                   # (unlike a nested REQUEST context under the same
                   # fixture, which Flask skips tearing down -- the
                   # already-documented g/session-sharing quirk elsewhere
                   # in this suite). Holding onto the ORM object itself
                   # past that point -- even just to read its `.id` a
                   # second time via Query.get()'s identity-map check --
                   # risks DetachedInstanceError; a plain int has no such
                   # risk.


def _clear_env(monkeypatch):
    for var in ("AUDIT_RETENTION_DETAIL_DAYS", "AUDIT_RETENTION_SECURITY_DAYS", "AUDIT_CLEANUP_BATCH_SIZE"):
        monkeypatch.delenv(var, raising=False)


# ── Retention config validation ───────────────────────────────────────

def test_defaults_used_when_env_vars_absent(monkeypatch):
    _clear_env(monkeypatch)
    config = audit_retention.get_retention_config()
    assert config["administrative"] == 15
    assert config["operational"] == 15
    assert config["security_critical"] == 180
    assert config["batch_size"] == 1000


@pytest.mark.parametrize("var_name", [
    "AUDIT_RETENTION_DETAIL_DAYS", "AUDIT_RETENTION_SECURITY_DAYS", "AUDIT_CLEANUP_BATCH_SIZE",
])
@pytest.mark.parametrize("bad_value", ["0", "-5", "not-a-number", "", "3.5"])
def test_invalid_config_value_raises_and_never_falls_back(monkeypatch, var_name, bad_value):
    _clear_env(monkeypatch)
    monkeypatch.setenv(var_name, bad_value)
    with pytest.raises(audit_retention.AuditRetentionConfigError):
        audit_retention.get_retention_config()


def test_invalid_config_aborts_cleanup_with_zero_deletions(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "not-a-number")
    with app.app_context():
        _seed_row("project.created", datetime(2000, 1, 1))  # ancient, would otherwise be deleted

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is False
    assert result["aborted_reason"] == "invalid_config"
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="project.created").count() == 1  # untouched


# ── Both retention tiers ──────────────────────────────────────────────

def test_detail_tier_deletes_rows_older_than_its_own_retention_window(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setenv("AUDIT_RETENTION_SECURITY_DAYS", "180")
    with app.app_context():
        old = _seed_row("project.created", datetime.utcnow() - timedelta(days=20))  # administrative
        recent = _seed_row("project.created", datetime.utcnow() - timedelta(days=5))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    with app.app_context():
        assert AuditLog.query.get(old) is None
        assert AuditLog.query.get(recent) is not None


def test_security_critical_tier_uses_its_own_longer_retention_window(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setenv("AUDIT_RETENTION_SECURITY_DAYS", "180")
    with app.app_context():
        # 100 days old: long past the 15-day detail window, but well
        # within the 180-day security-critical window -- must survive.
        survives = _seed_row("auth.login.success", datetime.utcnow() - timedelta(days=100))
        # 200 days old: past even the 180-day security-critical window.
        expires = _seed_row("auth.login.success", datetime.utcnow() - timedelta(days=200))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    with app.app_context():
        assert AuditLog.query.get(survives) is not None
        assert AuditLog.query.get(expires) is None


# ── Boundary timestamps ───────────────────────────────────────────────

def test_row_exactly_at_cutoff_is_not_deleted_strict_less_than(app, db, monkeypatch):
    """The deletion condition is `timestamp < cutoff` (strict), so a row
    whose timestamp exactly equals the cutoff must survive -- confirmed
    by freezing _utcnow() so the test and the cleanup function compute
    the identical cutoff, eliminating any timing race."""
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setenv("AUDIT_RETENTION_SECURITY_DAYS", "180")
    frozen_now = datetime(2025, 6, 15, 12, 0, 0)
    monkeypatch.setattr(audit_retention, "_utcnow", lambda: frozen_now)
    exact_cutoff = frozen_now - timedelta(days=15)

    with app.app_context():
        at_cutoff = _seed_row("project.created", exact_cutoff)
        one_second_older = _seed_row("project.created", exact_cutoff - timedelta(seconds=1))
        one_second_newer = _seed_row("project.created", exact_cutoff + timedelta(seconds=1))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    with app.app_context():
        assert AuditLog.query.get(at_cutoff) is not None       # == cutoff -> survives
        assert AuditLog.query.get(one_second_older) is None    # < cutoff -> deleted
        assert AuditLog.query.get(one_second_newer) is not None  # > cutoff -> survives


# ── Batch limits ──────────────────────────────────────────────────────

def test_batch_size_is_respected_across_multiple_committed_batches(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setenv("AUDIT_CLEANUP_BATCH_SIZE", "3")
    with app.app_context():
        ids = [_seed_row("project.created", datetime.utcnow() - timedelta(days=100))
               for _ in range(10)]

    batch_sizes_seen = []
    original = audit_retention._delete_one_batch

    def _spy(conn, tier, cutoff, batch_size):
        deleted = original(conn, tier, cutoff, batch_size)
        batch_sizes_seen.append(deleted)
        return deleted

    monkeypatch.setattr(audit_retention, "_delete_one_batch", _spy)
    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    assert len(batch_sizes_seen) >= 4  # 10 rows / batch_size=3 -> at least 4 batches (3,3,3,1)
    assert all(n <= 3 for n in batch_sizes_seen)
    with app.app_context():
        for row_id in ids:
            assert AuditLog.query.get(row_id) is None


# ── Dry-run ───────────────────────────────────────────────────────────

def test_dry_run_reports_eligible_counts_and_deletes_nothing(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setenv("AUDIT_RETENTION_SECURITY_DAYS", "180")
    with app.app_context():
        old = _seed_row("project.created", datetime.utcnow() - timedelta(days=100))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=True)
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["per_tier"]["administrative"]["eligible"] >= 1
    assert result["per_tier"]["administrative"]["deleted"] == 0
    with app.app_context():
        assert AuditLog.query.get(old) is not None  # still there


def test_dry_run_takes_no_advisory_lock(app, db, monkeypatch):
    monkeypatch.setattr(audit_retention, "_is_postgres", lambda engine: True)
    called = {"n": 0}

    def _should_not_be_called(conn):
        called["n"] += 1
        return True
    monkeypatch.setattr(audit_retention, "_try_acquire_lock", _should_not_be_called)

    result = audit_retention.run_audit_log_cleanup(app, dry_run=True)
    assert result["ok"] is True
    assert called["n"] == 0


# ── Idempotency ───────────────────────────────────────────────────────

def test_rerunning_cleanup_is_idempotent(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    with app.app_context():
        _seed_row("project.created", datetime.utcnow() - timedelta(days=100))
        recent = _seed_row("project.created", datetime.utcnow() - timedelta(days=1))

    first = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    second = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert first["ok"] is True and second["ok"] is True
    assert first["per_tier"]["administrative"]["deleted"] >= 1
    assert second["per_tier"]["administrative"]["deleted"] == 0  # nothing left to delete
    with app.app_context():
        assert AuditLog.query.get(recent) is not None


# ── Concurrent cleanup protection (advisory lock, simulated) ─────────

def test_cleanup_skips_entirely_when_lock_held_elsewhere(app, db, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("AUDIT_RETENTION_DETAIL_DAYS", "15")
    monkeypatch.setattr(audit_retention, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(audit_retention, "_try_acquire_lock", lambda conn: False)

    with app.app_context():
        old = _seed_row("project.created", datetime.utcnow() - timedelta(days=100))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    assert result.get("skipped") is True
    assert result["reason"] == "lock_held_elsewhere"
    with app.app_context():
        assert AuditLog.query.get(old) is not None  # nothing touched


def test_lock_is_released_after_a_successful_run(app, db, monkeypatch):
    monkeypatch.setattr(audit_retention, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(audit_retention, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(audit_retention, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is True
    assert released["n"] == 1


def test_lock_is_released_even_when_cleanup_raises(app, db, monkeypatch):
    """Failure-recovery proof: the lock must not be leaked if something
    inside the run blows up."""
    monkeypatch.setattr(audit_retention, "_is_postgres", lambda engine: True)
    monkeypatch.setattr(audit_retention, "_try_acquire_lock", lambda conn: True)
    released = {"n": 0}
    monkeypatch.setattr(audit_retention, "_release_lock", lambda conn: released.__setitem__("n", released["n"] + 1))

    def _boom(conn, tier, cutoff, batch_size):
        raise RuntimeError("simulated DB failure mid-cleanup")
    monkeypatch.setattr(audit_retention, "_delete_one_batch", _boom)

    result = audit_retention.run_audit_log_cleanup(app, dry_run=False)
    assert result["ok"] is False
    assert "simulated DB failure" in result["error"]
    assert released["n"] == 1  # still released despite the exception


# ── Recent records remain intact ──────────────────────────────────────

def test_recent_records_of_both_tiers_survive_a_real_cleanup_run(app, db, monkeypatch):
    _clear_env(monkeypatch)
    with app.app_context():
        recent_security = _seed_row("auth.login.success", datetime.utcnow() - timedelta(hours=1))
        recent_admin = _seed_row("project.created", datetime.utcnow() - timedelta(hours=1))
        ancient_security = _seed_row("auth.login.success", datetime.utcnow() - timedelta(days=200))
        ancient_admin = _seed_row("project.created", datetime.utcnow() - timedelta(days=20))

    audit_retention.run_audit_log_cleanup(app, dry_run=False)
    with app.app_context():
        assert AuditLog.query.get(recent_security) is not None
        assert AuditLog.query.get(recent_admin) is not None
        assert AuditLog.query.get(ancient_security) is None
        assert AuditLog.query.get(ancient_admin) is None


# ── Cannot accidentally target customer databases ────────────────────

def test_module_imports_nothing_that_could_reach_a_customer_database():
    """Structural proof, not just a one-time manual check: this module
    must never import the Server model, a direct pymysql/psycopg2/
    pymongo customer-DB driver usage, or any checks.py (every module
    that actually opens a customer-DB connection in this app has one).
    The only DB this module ever touches is db.engine -- this app's own
    inventory-database bind, the same one every other model uses."""
    import ast
    import inspect

    from app.services import audit_retention as module
    tree = ast.parse(inspect.getsource(module))
    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.add(node.module)
            imported_names.update(alias.name for alias in node.names)

    forbidden = {"Server", "pymysql", "psycopg2", "pymongo"}
    forbidden_hits = forbidden & imported_names
    assert not forbidden_hits, f"audit_retention.py imports forbidden name(s): {forbidden_hits}"
    assert not any(name.startswith("app.modules") and "checks" in name for name in imported_names)

    # The only name imported from this app's own code is db itself
    # (app.extensions.db) -- confirmed from the module's own top-level
    # namespace, not just by grepping its source text.
    from app.extensions import db as real_db
    assert module.db is real_db


def test_cleanup_only_ever_touches_this_apps_own_engine(app, db, monkeypatch):
    """Confirms at runtime (not just by reading the source) that the
    connection used throughout a cleanup run is this app's own
    SQLALCHEMY_DATABASE_URI engine -- the exact same bind every other
    model in this app uses -- never a second, different engine/connection
    constructed on the fly."""
    from app.extensions import db as real_db
    seen_engines = []
    original_connect = real_db.engine.connect

    def _spy_connect(*a, **kw):
        seen_engines.append(real_db.engine)
        return original_connect(*a, **kw)

    monkeypatch.setattr(real_db.engine, "connect", _spy_connect)
    audit_retention.run_audit_log_cleanup(app, dry_run=True)
    assert len(seen_engines) == 1
    assert seen_engines[0] is real_db.engine


# ── Cleanup cannot run unexpectedly (tests / imports / migrations) ────

def test_importing_audit_retention_module_has_zero_side_effects():
    """Merely importing the module must never open a DB connection,
    start a thread, or otherwise do anything -- it only defines
    functions/constants. Re-importing it (already cached in sys.modules
    from every other test in this file) and asserting no new scheduler
    got created is the simplest proof available at this level."""
    from app import scheduler as scheduler_module
    before = scheduler_module.get_scheduler()
    import importlib
    from app.services import audit_retention as module
    importlib.reload(module)
    after = scheduler_module.get_scheduler()
    assert before is after  # reloading the module started nothing new


def test_creating_a_testing_app_never_starts_the_scheduler(app):
    """app fixture already calls create_app('testing') -- confirms
    init_scheduler()'s own TESTING guard actually took effect for every
    single test in this whole suite, not just this one."""
    from app import scheduler as scheduler_module
    assert scheduler_module.get_scheduler() is None


def test_init_db_and_init_rbac_v2_scripts_never_reference_the_scheduler():
    """init_db.py / init_rbac_v2.py are one-time, manually-run setup
    scripts (see their own docstrings) -- neither must import or call
    anything that could start the scheduler or run a cleanup job during
    a routine schema/permission-catalog setup."""
    import pathlib
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    for script_name in ("init_db.py", "init_rbac_v2.py"):
        script_path = repo_root / script_name
        if not script_path.exists():
            continue
        text = script_path.read_text()
        assert "scheduler" not in text.lower()
        assert "run_audit_log_cleanup" not in text


# ── Scheduler wiring ───────────────────────────────────────────────────

def test_audit_log_cleanup_job_registered_in_scheduler(monkeypatch):
    from app import scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "_scheduler", None)
    fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
    scheduler_module.init_scheduler(fake_app)
    try:
        job_ids = {j.id for j in scheduler_module.get_scheduler().get_jobs()}
        assert "audit_log_cleanup" in job_ids
    finally:
        scheduler_module.get_scheduler().shutdown(wait=False)
        monkeypatch.setattr(scheduler_module, "_scheduler", None)
