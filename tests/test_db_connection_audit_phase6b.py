"""
Phase 6b — shared connection-instrumentation mechanism
(app/services/db_connection_audit.py), tested in isolation before being
wired into any real checks.py/killer.py/etc. call site.
"""
import json
import socket

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.services import db_connection_audit as dca


def _make_server(db, name="p6b-server", db_type=DatabaseType.MYSQL):
    project = Project(name=f"P6b Project {name}")
    _db.session.add(project)
    _db.session.commit()
    server = Server(project_id=project.id, name=name, environment=Environment.PRODUCTION,
                    db_type=db_type, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
                    username="nobody")
    server.password = "irrelevant"
    _db.session.add(server)
    _db.session.commit()
    return server


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


# ── Success path ──────────────────────────────────────────────────────

def test_success_records_exactly_one_success_event_with_duration(app, db):
    with app.app_context():
        server = _make_server(db)
        with dca.audited_connection(server, "mysql", "health_check"):
            pass  # stands in for the real connect() call succeeding

        rows = AuditLog.query.filter_by(event_type="db_connection.success").all()
        assert len(rows) == 1
        detail = _detail(rows[0])
        assert detail["engine"] == "mysql"
        assert detail["operation_category"] == "health_check"
        assert detail["duration_ms"] >= 0
        assert detail["app_instance"]
        assert rows[0].target_type == "Server"
        assert rows[0].target_id == str(server.id)
        assert AuditLog.query.filter_by(event_type="db_connection.failure").count() == 0


def test_variables_assigned_inside_the_with_block_remain_usable_after_it(app, db):
    """The context manager wraps the connect call but must never
    interfere with the caller's own local variables -- proven exactly
    like every real call site uses it: `with ...: conn = connect(...)`,
    then using `conn` after the block exits."""
    with app.app_context():
        server = _make_server(db)
        fake_conn = object()
        with dca.audited_connection(server, "mysql", "health_check"):
            conn = fake_conn
        assert conn is fake_conn


# ── Failure path ──────────────────────────────────────────────────────

def test_failure_reraises_the_original_exception_unchanged(app, db):
    with app.app_context():
        server = _make_server(db)

        class _FakeOperationalError(Exception):
            pass

        with pytest.raises(_FakeOperationalError, match="boom"):
            with dca.audited_connection(server, "mysql", "health_check"):
                raise _FakeOperationalError("boom")


def test_failure_records_exactly_one_failure_event_never_a_success(app, db):
    with app.app_context():
        server = _make_server(db)
        try:
            with dca.audited_connection(server, "postgresql", "replication_check"):
                raise RuntimeError("connection refused")
        except RuntimeError:
            pass

        assert AuditLog.query.filter_by(event_type="db_connection.success").count() == 0
        rows = AuditLog.query.filter_by(event_type="db_connection.failure").all()
        assert len(rows) == 1
        detail = _detail(rows[0])
        assert detail["engine"] == "postgresql"
        assert detail["operation_category"] == "replication_check"
        assert "error_category" in detail


def test_failure_never_leaks_the_raw_exception_message(app, db):
    """error_category is a coarse, safe label only -- the raw driver
    exception text (which could contain hostnames/usernames/fragments of
    a connection string) must never reach the detail blob."""
    with app.app_context():
        server = _make_server(db)
        secret_looking_message = "Access denied for user 'root'@'10.0.0.5' (using password: YES)"
        try:
            with dca.audited_connection(server, "mysql", "health_check"):
                exc = Exception(secret_looking_message)
                exc.args = (1045, secret_looking_message)
                raise exc
        except Exception:
            pass

        row = AuditLog.query.filter_by(event_type="db_connection.failure").first()
        assert row is not None
        assert "root" not in (row.detail or "")
        assert "10.0.0.5" not in (row.detail or "")
        assert _detail(row)["error_category"] == "auth_failed"


# ── Error classification (safe categories only) ──────────────────────

@pytest.mark.parametrize("engine,exc,expected", [
    ("mysql", Exception(), "connection_error"),
    ("postgresql", Exception("password authentication failed for user x"), "auth_failed"),
    ("postgresql", Exception("could not connect to server: Connection refused"), "connection_refused"),
    ("postgresql", Exception("timeout expired"), "timeout"),
])
def test_classify_error_known_cases(engine, exc, expected):
    assert dca._classify_error(engine, exc) == expected


def test_classify_mysql_error_codes():
    def _mysql_exc(code):
        e = Exception(f"({code}, 'msg')")
        e.args = (code, "msg")
        return e
    assert dca._classify_error("mysql", _mysql_exc(2003)) == "connection_refused"
    assert dca._classify_error("mysql", _mysql_exc(1045)) == "auth_failed"
    assert dca._classify_error("mysql", _mysql_exc(2013)) == "connection_lost"
    assert dca._classify_error("mysql", _mysql_exc(9999)) == "connection_error"


def test_classify_mongo_errors_by_type_name():
    class ServerSelectionTimeoutError(Exception):
        pass
    class OperationFailure(Exception):
        code = 18
    assert dca._classify_error("mongodb", ServerSelectionTimeoutError()) == "connection_refused"
    auth_exc = OperationFailure()
    assert dca._classify_error("mongodb", auth_exc) == "auth_failed"


# ── Audit-write failure never blocks or masks the real outcome ───────

def test_audit_write_failure_never_blocks_a_successful_connection(app, db, monkeypatch):
    """record_event() already swallows its own failures (administrative
    tier, best-effort, logged at ERROR) -- confirms that guarantee holds
    through this wrapper too: a dead audit table must never turn a real
    successful connection into a reported failure."""
    with app.app_context():
        server = _make_server(db)
        monkeypatch.setattr(_db.session, "commit",
                            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("audit DB down")))
        # Must not raise -- the real connect succeeded, that's what matters.
        with dca.audited_connection(server, "mysql", "health_check"):
            pass


def test_audit_write_failure_never_masks_a_real_connection_failure(app, db, monkeypatch):
    with app.app_context():
        server = _make_server(db)
        monkeypatch.setattr(_db.session, "commit",
                            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("audit DB down")))
        with pytest.raises(ConnectionError, match="real failure"):
            with dca.audited_connection(server, "mysql", "health_check"):
                raise ConnectionError("real failure")


# ── app_instance identity ─────────────────────────────────────────────

def test_app_instance_id_defaults_to_hostname(monkeypatch):
    monkeypatch.delenv("APP_INSTANCE_ID", raising=False)
    assert dca.get_app_instance_id() == socket.gethostname()


def test_app_instance_id_configurable_via_env_var(monkeypatch):
    monkeypatch.setenv("APP_INSTANCE_ID", "worker-east-1")
    assert dca.get_app_instance_id() == "worker-east-1"


def test_app_instance_id_is_never_a_worker_pid():
    import os
    assert dca.get_app_instance_id() != str(os.getpid())


# ── Correlation ID / actor threading (background-thread safety) ──────

def test_explicit_correlation_id_is_used_verbatim_not_auto_resolved(app, db):
    with app.app_context():
        server = _make_server(db)
        with dca.audited_connection(server, "mysql", "health_check", correlation_id="fixed-corr-id"):
            pass
        row = AuditLog.query.filter_by(event_type="db_connection.success").first()
        assert row.correlation_id == "fixed-corr-id"


def test_explicit_actor_is_used_verbatim_for_background_thread_style_calls(app, db):
    with app.app_context():
        server = _make_server(db)
        with dca.audited_connection(server, "mongodb", "index_impact_test",
                                    actor_user_id=42, actor_username="alice"):
            pass
        row = AuditLog.query.filter_by(event_type="db_connection.success").first()
        assert row.actor_user_id == 42
        assert row.actor_username == "alice"


# ── Source-IP / app-instance separation ───────────────────────────────

def test_source_ip_column_is_never_repurposed_for_app_instance_identity(app, db):
    """The AuditLog.source_ip column (the DBA's own browser IP, or None
    outside a request) must stay exactly what every other audited action
    already uses it for -- app_instance is a completely separate detail
    field, never written into source_ip."""
    with app.app_context():
        server = _make_server(db)
        with dca.audited_connection(server, "mysql", "health_check"):
            pass
        row = AuditLog.query.filter_by(event_type="db_connection.success").first()
        assert row.source_ip is None  # no request context in this test -> correctly None


# ── Minimal-object callers (Phase 6b follow-up regression) ─────────────
#
# A real defect was caught via live-Postgres verification: Index Impact
# Tester's worker threads call audited_connection() with a plain,
# non-ORM snapshot object (load_runner.py's _ServerSnapshot) rather than
# a full Server/LoadTestServer row. Before this fix, both branches below
# did a direct `server.id` attribute access -- on an object with no `id`
# attribute at all, that raised AttributeError from INSIDE this
# function's own context-manager exit, which (a) on a real failure,
# masked the true error category (the AttributeError, not the real
# connect error, became what the caller saw and classified), and (b) on
# a real success, prevented the caller's `with` block from ever exiting
# cleanly, which is strictly worse than "audit write failed" -- it meant
# this module's own documented "never raises ITS OWN exception on top of
# the real one" contract was being violated for exactly the kind of
# caller it is used by. These two tests use a bare object with no `id`/
# `name` attributes at all to prove the contract now actually holds.

class _MinimalServerLikeObject:
    """Deliberately has neither `id` nor `name` -- the worst case this
    function's own documented contract must still survive."""


def test_success_with_an_object_that_has_no_id_or_name_does_not_raise(app, db):
    with app.app_context():
        target = _MinimalServerLikeObject()
        with dca.audited_connection(target, "mysql", "index_impact_test_workers"):
            pass  # the wrapped call succeeding must not depend on target_id/name existing

        row = AuditLog.query.filter_by(event_type="db_connection.success").first()
        assert row is not None
        assert row.target_id is None
        assert row.target_label is None


def test_failure_with_an_object_that_has_no_id_or_name_reraises_the_real_exception(app, db):
    """The caller's real exception (not an AttributeError from this
    function's own target_id lookup) must be exactly what propagates."""
    with app.app_context():
        target = _MinimalServerLikeObject()
        with pytest.raises(ValueError, match="the real connect error"):
            with dca.audited_connection(target, "mysql", "index_impact_test_workers"):
                raise ValueError("the real connect error")

        row = AuditLog.query.filter_by(event_type="db_connection.failure").first()
        assert row is not None
        assert row.target_id is None
        assert _detail(row)["error_category"] == "connection_error"  # ValueError's own category, not a crash
        assert _detail(row)["app_instance"] != row.source_ip
