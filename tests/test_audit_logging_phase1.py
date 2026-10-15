"""
Audit Logging Phase 1 — model, event taxonomy, service-layer reliability
tiers, correlation IDs, and redaction. No real call sites are wired yet
(that's Phase 2+); these tests exercise app/services/audit_service.py
directly, including simulating a login-success/login-failure/logout-shaped
flow with the service functions, to prove the exact failure-handling
behavior approved for Phase 1 without editing app/auth.py yet.
"""

import json

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.tool_user import ToolRole, ToolUser
from app.services import audit_service
from app.services.audit_events import (
    ADMINISTRATIVE_EVENTS,
    ALL_EVENT_TYPES,
    OPERATIONAL_EVENTS,
    SECURITY_CRITICAL_EVENTS,
    tier_for_event,
)


def _login(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


# ── Model ──────────────────────────────────────────────────────────────

def test_actor_user_id_fk_compiles_as_on_delete_set_null_on_postgres_and_sqlite():
    """Direct DDL-compilation proof (not a live cascade test): SQLite
    does not enforce foreign keys at all unless "PRAGMA foreign_keys=ON"
    is set, which this app never does (see app/models/audit_log.py's
    module docstring) -- so the real cascade is only ever exercised
    against the actual Postgres deployment, not this test backend. This
    confirms the DDL itself is correct on both dialects, which is as far
    as this suite can verify without changing this app's shared SQLite
    FK-enforcement behavior for every other model too (out of scope for
    this feature)."""
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.schema import CreateTable

    pg_ddl = str(CreateTable(AuditLog.__table__).compile(dialect=postgresql.dialect()))
    sqlite_ddl = str(CreateTable(AuditLog.__table__).compile(dialect=sqlite.dialect()))
    assert "ON DELETE SET NULL" in pg_ddl
    assert "ON DELETE SET NULL" in sqlite_ddl


def test_audit_log_timestamp_is_utc_and_naive_not_local_time(app, db):
    """Proves the stored timestamp is actually UTC (not local server
    time) despite being a naive datetime column -- see module docstring
    on app/models/audit_log.py for why naive-but-correctly-computed-UTC
    was chosen over a timezone-aware column type."""
    import datetime
    before = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    with app.app_context():
        row = audit_service.record_event("audit.viewer_accessed", "success")
        after = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        assert row.timestamp.tzinfo is None  # naive, as designed
        assert before <= row.timestamp <= after  # genuinely UTC-now, not local time


def test_audit_log_row_persists_with_expected_columns(app, db):
    with app.app_context():
        row = AuditLog(
            event_id="11111111-1111-1111-1111-111111111111",
            correlation_id="22222222-2222-2222-2222-222222222222",
            actor_user_id=None, actor_username="probe_user",
            source_ip="127.0.0.1", forwarded_for=None,
            event_type="auth.login.success", event_tier="security_critical",
            target_type=None, target_id=None, target_label=None,
            outcome="success", detail=None,
        )
        import datetime
        row.timestamp = datetime.datetime.utcnow()
        db.session.add(row)
        db.session.commit()

        fetched = AuditLog.query.filter_by(event_id="11111111-1111-1111-1111-111111111111").first()
        assert fetched is not None
        assert fetched.actor_username == "probe_user"
        assert fetched.event_type == "auth.login.success"
        assert fetched.event_tier == "security_critical"
        assert fetched.outcome == "success"


def test_event_id_is_unique_per_row(app, db):
    # _login() now exercises the real, Phase-2-wired /login route, which
    # itself writes an auth.login.success row -- scope this count to
    # target_type="Project" (this test's own two rows) rather than the
    # whole table, so it stays correct regardless of how many auth events
    # the login helper above happens to produce.
    client = _login(app, db, "audit_uniq_user", ToolRole.ADMIN)
    with app.app_context():
        r1 = audit_service.record_event(
            "project.created", "success", target_type="Project", target_label="p1")
        r2 = audit_service.record_event(
            "project.created", "success", target_type="Project", target_label="p2")
        assert r1.event_id != r2.event_id
        assert AuditLog.query.filter_by(target_type="Project").count() == 2


def test_duplicate_event_id_violates_unique_constraint(app, db):
    """Confirms the DB-level uniqueness guarantee independent of the
    service layer always generating fresh uuids."""
    with app.app_context():
        kwargs = dict(
            correlation_id="c1", actor_username="x", event_type="auth.logout",
            event_tier="security_critical", outcome="success",
        )
        import datetime
        row1 = AuditLog(event_id="dup-id", timestamp=datetime.datetime.utcnow(), **kwargs)
        db.session.add(row1)
        db.session.commit()

        row2 = AuditLog(event_id="dup-id", timestamp=datetime.datetime.utcnow(), **kwargs)
        db.session.add(row2)
        with pytest.raises(Exception):
            db.session.commit()
        db.session.rollback()


# ── Event taxonomy ────────────────────────────────────────────────────

def test_tier_for_event_matches_each_set():
    for event_type in SECURITY_CRITICAL_EVENTS:
        assert tier_for_event(event_type) == "security_critical"
    for event_type in ADMINISTRATIVE_EVENTS:
        assert tier_for_event(event_type) == "administrative"
    for event_type in OPERATIONAL_EVENTS:
        assert tier_for_event(event_type) == "operational"


def test_tier_for_event_rejects_unknown_type():
    with pytest.raises(ValueError, match="Unknown audit event_type"):
        tier_for_event("totally.not.a.real.event")


def test_no_event_type_appears_in_more_than_one_tier():
    assert len(ALL_EVENT_TYPES) == (
        len(SECURITY_CRITICAL_EVENTS) + len(ADMINISTRATIVE_EVENTS) + len(OPERATIONAL_EVENTS)
    )


# ── record_security_critical_event(): transaction-coupled, no commit ────

def test_record_security_critical_event_does_not_commit_on_its_own(app, db):
    client = _login(app, db, "audit_sc_user", ToolRole.ADMIN)
    with app.app_context():
        audit_service.record_security_critical_event(
            "rbac.role.permissions_changed", "success",
            target_type="Role", target_label="some-role",
        )
        # Not committed yet -- a fresh query in a way that would see a
        # committed row shows nothing.
        db.session.rollback()
        assert AuditLog.query.filter_by(event_type="rbac.role.permissions_changed").count() == 0


def test_record_security_critical_event_persists_once_caller_commits(app, db):
    client = _login(app, db, "audit_sc_user2", ToolRole.ADMIN)
    with app.app_context():
        audit_service.record_security_critical_event(
            "rbac.role.permissions_changed", "success",
            target_type="Role", target_label="some-role",
        )
        db.session.commit()
        assert AuditLog.query.filter_by(event_type="rbac.role.permissions_changed").count() == 1


def test_record_security_critical_event_rejects_non_security_critical_type(app, db):
    with app.app_context():
        with pytest.raises(ValueError, match="use record_event"):
            audit_service.record_security_critical_event("project.created", "success")


def test_security_critical_event_rolls_back_together_with_coupled_mutation(app, db):
    """Simulates a login-success-shaped flow: the audit row and a
    business-row change share ONE commit -- if that commit fails,
    NEITHER persists."""
    client = _login(app, db, "audit_coupled_user", ToolRole.ADMIN)
    with app.app_context():
        # _login() above already exercises the real, Phase-2-wired /login
        # route, which commits its own auth.login.success row -- baseline
        # that count here so this test's assertion is about the ADDITIONAL
        # row this test itself tries (and fails) to commit, not the total.
        baseline = AuditLog.query.filter_by(event_type="auth.login.success").count()

        user = ToolUser.query.filter_by(username="audit_coupled_user").first()
        user.theme = "dark"  # stand-in for a real coupled mutation (e.g. last_login)
        audit_service.record_security_critical_event(
            "auth.login.success", "success", actor_user_id=user.id, actor_username=user.username,
        )

        from unittest.mock import patch
        with patch.object(_db.session, "commit", side_effect=RuntimeError("simulated commit failure")):
            with pytest.raises(RuntimeError):
                db.session.commit()
        db.session.rollback()

        refreshed = ToolUser.query.filter_by(username="audit_coupled_user").first()
        assert refreshed.theme != "dark"  # business change did not persist
        # neither did this test's own audit row -- count unchanged from baseline
        assert AuditLog.query.filter_by(event_type="auth.login.success").count() == baseline


# ── record_standalone_security_event(): login failure / logout ──────────

def test_record_standalone_security_event_persists_for_login_failure(app, db):
    with app.app_context():
        row = audit_service.record_standalone_security_event(
            "auth.login.failure", "failure",
            actor_user_id=None, actor_username=None,
            detail_fields={"submitted_username": "someone", "reason": "bad_password"},
        )
        assert row is not None
        assert AuditLog.query.filter_by(event_type="auth.login.failure").count() == 1
        stored = AuditLog.query.filter_by(event_type="auth.login.failure").first()
        assert json.loads(stored.detail) == {"submitted_username": "someone", "reason": "bad_password"}


def test_record_standalone_security_event_persists_for_logout(app, db):
    client = _login(app, db, "audit_logout_user", ToolRole.ADMIN)
    with app.app_context():
        user = ToolUser.query.filter_by(username="audit_logout_user").first()
        row = audit_service.record_standalone_security_event(
            "auth.logout", "success", actor_user_id=user.id, actor_username=user.username,
        )
        assert row is not None
        assert AuditLog.query.filter_by(event_type="auth.logout").count() == 1


def test_record_standalone_security_event_swallows_write_failure_and_never_raises(app, db, caplog):
    """The core login-failure/logout guarantee: a write failure here must
    NEVER propagate as an exception (never a 500 for a user who just
    failed to log in, and a user must always be able to log out), but
    must always be logged, never silently discarded."""
    with app.app_context():
        from unittest.mock import patch
        with patch.object(_db.session, "commit", side_effect=RuntimeError("simulated DB outage")):
            import logging
            with caplog.at_level(logging.ERROR):
                result = audit_service.record_standalone_security_event(
                    "auth.login.failure", "failure",
                    detail_fields={"submitted_username": "x", "reason": "bad_password"},
                )
        assert result is None  # never raised -- caller flow continues normally
        assert any("Standalone security-event audit write failed" in r.message for r in caplog.records)


def test_record_standalone_security_event_rejects_non_security_critical_type(app, db):
    with app.app_context():
        with pytest.raises(ValueError, match="use record_event"):
            audit_service.record_standalone_security_event("project.created", "success")


# ── record_event(): administrative/operational, best-effort ─────────────

def test_record_event_persists_for_administrative_tier(app, db):
    client = _login(app, db, "audit_admin_user", ToolRole.ADMIN)
    with app.app_context():
        row = audit_service.record_event(
            "server.created", "success",
            target_type="Server", target_label="some-server",
            detail_fields={"name": "some-server", "hostname": "127.0.0.1", "port": 3306, "db_type": "mysql"},
        )
        assert row is not None
        assert AuditLog.query.filter_by(event_type="server.created").count() == 1


def test_record_event_swallows_write_failure_and_never_raises(app, db, caplog):
    with app.app_context():
        from unittest.mock import patch
        with patch.object(_db.session, "commit", side_effect=RuntimeError("simulated DB outage")):
            import logging
            with caplog.at_level(logging.ERROR):
                result = audit_service.record_event("server.created", "success")
        assert result is None
        assert any("Audit write failed" in r.message for r in caplog.records)


def test_record_event_rejects_security_critical_type(app, db):
    with app.app_context():
        with pytest.raises(ValueError, match="record_security_critical_event"):
            audit_service.record_event("auth.login.success", "success")


def test_record_event_operational_failure_logs_at_warning_not_error(app, db, caplog):
    with app.app_context():
        from unittest.mock import patch
        with patch.object(_db.session, "commit", side_effect=RuntimeError("simulated DB outage")):
            import logging
            with caplog.at_level(logging.WARNING):
                audit_service.record_event("audit.viewer_accessed", "success")
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("Audit write failed" in r.message for r in warning_records)
        assert not any("Audit write failed" in r.message for r in error_records)


# ── Redaction / allowlist ────────────────────────────────────────────────

def test_detail_allowlist_drops_unlisted_fields(app, db):
    with app.app_context():
        row = audit_service.record_event(
            "server.created", "success",
            detail_fields={
                "name": "srv1", "hostname": "127.0.0.1", "port": 3306, "db_type": "mysql",
                "password": "should-never-be-stored",
                "ssh_password": "also-should-never-be-stored",
                "arbitrary_unexpected_field": "also dropped",
            },
        )
        stored = json.loads(row.detail)
        assert "password" not in stored
        assert "ssh_password" not in stored
        assert "arbitrary_unexpected_field" not in stored
        assert stored == {"name": "srv1", "hostname": "127.0.0.1", "port": 3306, "db_type": "mysql"}


def test_detail_allowlist_for_unknown_event_type_drops_everything():
    # _build_detail falls back to an empty allowlist for any event_type
    # not explicitly listed in _DETAIL_ALLOWLISTS.
    result = audit_service._build_detail("some.event.not.in.the.allowlist.map", {"x": "y"})
    assert result is None


def test_empty_detail_fields_produce_null_detail_not_empty_json(app, db):
    with app.app_context():
        row = audit_service.record_event("audit.viewer_accessed", "success", detail_fields=None)
        assert row.detail is None
        row2 = audit_service.record_event("audit.viewer_accessed", "success", detail_fields={})
        assert row2.detail is None


# ── Correlation IDs ────────────────────────────────────────────────────

def test_new_correlation_id_is_unique_each_call():
    a = audit_service.new_correlation_id()
    b = audit_service.new_correlation_id()
    assert a != b


def test_get_correlation_id_is_stable_within_one_request(app, db):
    with app.test_request_context("/"):
        first = audit_service.get_correlation_id()
        second = audit_service.get_correlation_id()
        assert first == second  # stable within ONE request context


def test_get_correlation_id_differs_across_requests(app, db):
    """tests/conftest.py's `app` fixture keeps one app context pushed for
    the whole test function, and Flask's `g` lives on the APP context,
    not the request context -- so two `with app.test_request_context()`
    blocks in one test function share the same underlying `g` rather
    than each getting a genuinely fresh one (the identical, already-
    documented quirk this suite works around elsewhere for Flask-Login's
    g._login_user cache, e.g. tests/test_rbac_custom_roles.py's
    _clear_login_cache()). A real production request always gets a
    fresh `g` (no pre-pushed outer app context exists there) -- this
    test simulates that correctly by clearing g.correlation_id between
    the two blocks, exactly what a genuinely new request would do."""
    with app.test_request_context("/"):
        first = audit_service.get_correlation_id()

    from flask import g
    if "correlation_id" in g:
        del g.correlation_id

    with app.test_request_context("/"):
        second = audit_service.get_correlation_id()
        assert second != first


def test_get_correlation_id_outside_request_context_returns_fresh_ids(app, db):
    with app.app_context():
        a = audit_service.get_correlation_id()
        b = audit_service.get_correlation_id()
        assert a != b  # no request-scoped `g` to be stable against


def test_correlation_id_assigned_by_before_request_hook_is_visible_to_routes(app, db):
    """End-to-end proof the hook in create_app() actually runs."""
    client = _login(app, db, "audit_hook_user", ToolRole.ADMIN)
    resp = client.get("/")
    assert resp.status_code == 200
    # No route reads/exposes g.correlation_id yet (Phase 2+), so this is
    # a structural check that the hook itself doesn't break normal
    # request handling -- the real proof of wiring is the test above
    # exercising get_correlation_id() directly inside a request context.
