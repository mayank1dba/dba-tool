"""
Audit Logging Phase 2 — authentication and RBAC audit event capture.

Exercises the real call sites wired into app/auth.py and
app/modules/admin/routes.py (+ app/services/rbac_service.py), not the
service layer in isolation (that's tests/test_audit_logging_phase1.py).
Every test here goes through the real HTTP routes via the app's test
client, so a passing test here proves the actual wiring, not just that
the underlying service functions behave correctly in the abstract.
"""

import json

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.tool_user import ToolRole, ToolUser


def _create_user(app, username, role, is_active=True, password="TestPass@1"):
    with app.app_context():
        user = ToolUser(username=username, email=f"{username}@example.com",
                        role=role, is_active=is_active)
        user.set_password(password)
        _db.session.add(user)
        _db.session.commit()
        return user.id


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


# ── auth.login.success / auth.login.failure ─────────────────────────────

def test_login_success_is_audited_with_last_login_coupled(app, db):
    uid = _create_user(app, "p2_login_ok", ToolRole.ADMIN)
    client = app.test_client()
    rv = client.post("/login", data={"username": "p2_login_ok", "password": "TestPass@1"})
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth.login.success", actor_user_id=uid).first()
        assert row is not None
        assert row.outcome == "success"
        assert row.actor_username == "p2_login_ok"
        user = ToolUser.query.get(uid)
        assert user.last_login is not None


def test_login_failure_wrong_password_is_audited_without_credential_leakage(app, db):
    _create_user(app, "p2_login_bad", ToolRole.ADMIN)
    client = app.test_client()
    rv = client.post("/login", data={"username": "p2_login_bad", "password": "WrongPass@1"})
    assert rv.status_code == 200
    assert b"Invalid username or password" in rv.data
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth.login.failure").first()
        assert row is not None
        assert row.outcome == "failure"
        assert row.actor_user_id is None  # never attributed to the targeted account
        detail = _detail(row)
        assert detail["reason"] == "invalid_password"
        assert detail["submitted_username"] == "p2_login_bad"
        # No password, hash, or token ever reaches the stored detail blob.
        assert "WrongPass@1" not in (row.detail or "")
        assert "password" not in detail


def test_login_failure_unknown_user_is_audited_same_shape_as_wrong_password(app, db):
    """Anti-enumeration proof: the HTTP response text/status for an
    unknown username is identical to a wrong password for a real
    account -- the login form's pre-existing (unrelated to this change)
    username-echo field legitimately differs since the two requests
    submit different usernames, so the comparison is scoped to the
    flashed error text, not the whole byte stream. The audit record
    (reviewed only by an admin, never reflected back into the response)
    is the only place the two are actually distinguishable."""
    _create_user(app, "p2_login_real", ToolRole.ADMIN)
    client = app.test_client()
    rv_unknown = client.post("/login", data={"username": "p2_login_nobody", "password": "x"})
    rv_wrong = client.post("/login", data={"username": "p2_login_real", "password": "WrongPass@1"})
    assert rv_unknown.status_code == rv_wrong.status_code == 200
    assert b"Invalid username or password" in rv_unknown.data
    assert b"Invalid username or password" in rv_wrong.data
    assert b"inactive" not in rv_unknown.data.lower()
    assert b"inactive" not in rv_wrong.data.lower()

    with app.app_context():
        unknown_row = AuditLog.query.filter_by(
            event_type="auth.login.failure", actor_username=None,
        ).filter(AuditLog.detail.contains("p2_login_nobody")).first()
        assert unknown_row is not None
        assert _detail(unknown_row)["reason"] == "unknown_user"


def test_login_failure_inactive_account_is_audited_with_distinct_reason(app, db):
    _create_user(app, "p2_login_inactive", ToolRole.ADMIN, is_active=False)
    client = app.test_client()
    rv = client.post("/login", data={"username": "p2_login_inactive", "password": "TestPass@1"})
    assert rv.status_code == 200
    assert b"inactive" in rv.data.lower()
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth.login.failure").filter(
            AuditLog.detail.contains("p2_login_inactive")).first()
        assert row is not None
        assert _detail(row)["reason"] == "inactive_account"


def test_login_success_never_reported_when_coupled_audit_commit_fails(app, db, monkeypatch):
    """Atomic-rollback proof: if the coupled commit fails, login_user()
    must never run and last_login must not persist -- a successful login
    is never reported as successful if its audit transaction failed."""
    uid = _create_user(app, "p2_login_atomic", ToolRole.ADMIN)
    client = app.test_client()

    from app.extensions import db as real_db
    original_commit = real_db.session.commit
    calls = {"n": 0}

    def _failing_commit():
        calls["n"] += 1
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(real_db.session, "commit", _failing_commit)
    with pytest.raises(RuntimeError):
        client.post("/login", data={"username": "p2_login_atomic", "password": "TestPass@1"})
    monkeypatch.setattr(real_db.session, "commit", original_commit)

    with app.app_context():
        user = ToolUser.query.get(uid)
        assert user.last_login is None  # business mutation did not persist
        assert AuditLog.query.filter_by(
            event_type="auth.login.success", actor_user_id=uid).count() == 0  # neither did the audit row


# ── auth.logout ───────────────────────────────────────────────────────

def test_logout_is_audited_with_actor_captured_before_session_clears(app, db):
    uid = _create_user(app, "p2_logout_user", ToolRole.ADMIN)
    client = app.test_client()
    client.post("/login", data={"username": "p2_logout_user", "password": "TestPass@1"})
    rv = client.get("/logout")
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="auth.logout", actor_user_id=uid).first()
        assert row is not None
        assert row.outcome == "success"
        assert row.actor_username == "p2_logout_user"


# ── auth.password_reset.requested / .completed, auth.password_changed ──

def test_password_reset_requested_is_audited(app, db, monkeypatch):
    from app.services import email_service
    monkeypatch.setattr(email_service, "mail_enabled", lambda: True)
    monkeypatch.setattr(email_service, "send_password_reset_email",
                        lambda **kw: type("R", (), {"sent": True, "skipped_reason": None, "error": None})())

    uid = _create_user(app, "p2_reset_req", ToolRole.ADMIN)
    client = app.test_client()
    rv = client.post("/forgot-password", data={"email": "p2_reset_req@example.com"})
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="auth.password_reset.requested", actor_user_id=uid, outcome="success").first()
        assert row is not None


def test_password_reset_requested_unknown_email_is_not_audited(app, db):
    """No ToolUser row and no coupled mutation exists for this branch --
    nothing to attribute an event to, and emitting one here would itself
    be a side channel distinguishing "exists" from "doesn't," which is
    exactly what the unified flash response is designed to prevent."""
    client = app.test_client()
    rv = client.post("/forgot-password", data={"email": "nobody-at-all@example.com"})
    assert rv.status_code == 302
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="auth.password_reset.requested").count() == 0


def test_password_reset_rate_limited_is_audited_as_denied(app, db, monkeypatch):
    from app.services import email_service
    monkeypatch.setattr(email_service, "mail_enabled", lambda: True)
    monkeypatch.setattr(email_service, "send_password_reset_email",
                        lambda **kw: type("R", (), {"sent": True, "skipped_reason": None, "error": None})())

    uid = _create_user(app, "p2_reset_rl", ToolRole.ADMIN)
    client = app.test_client()
    for _ in range(3):
        client.post("/forgot-password", data={"email": "p2_reset_rl@example.com"})
    client.post("/forgot-password", data={"email": "p2_reset_rl@example.com"})  # 4th: rate-limited

    with app.app_context():
        denied = AuditLog.query.filter_by(
            event_type="auth.password_reset.requested", actor_user_id=uid, outcome="denied").first()
        assert denied is not None
        assert _detail(denied)["reason"] == "rate_limited"


def test_password_reset_completed_is_audited(app, db):
    uid = _create_user(app, "p2_reset_done", ToolRole.ADMIN)
    with app.app_context():
        user = ToolUser.query.get(uid)
        user.reset_token = "p2-reset-token"
        from datetime import datetime, timedelta
        user.reset_token_expiry = datetime.utcnow() + timedelta(hours=1)
        _db.session.commit()

    client = app.test_client()
    rv = client.post(f"/reset-password/p2-reset-token",
                     data={"password": "NewPass@123", "confirm_password": "NewPass@123"})
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="auth.password_reset.completed", actor_user_id=uid, outcome="success").first()
        assert row is not None
        assert "NewPass@123" not in (row.detail or "")


def test_password_changed_is_audited(app, db):
    _create_user(app, "p2_pwchange", ToolRole.ADMIN)
    client = app.test_client()
    client.post("/login", data={"username": "p2_pwchange", "password": "TestPass@1"})
    rv = client.post("/change-password", data={
        "current_password": "TestPass@1",
        "new_password": "NewPass@456",
        "confirm_password": "NewPass@456",
    })
    assert rv.status_code == 302
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="auth.password_changed", outcome="success").filter(
            AuditLog.actor_username == "p2_pwchange").first()
        assert row is not None
        assert "NewPass@456" not in (row.detail or "")
        assert "TestPass@1" not in (row.detail or "")


# ── rbac.unauthorized_attempt ────────────────────────────────────────────

def test_unauthorized_rbac_attempt_is_audited_for_scoped_permission(app, db, client_as):
    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/admin/users")
    assert rv.status_code in (302, 403)
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="rbac.unauthorized_attempt", outcome="denied").first()
        assert row is not None
        assert _detail(row)["permission_key"] == "rbac.view"


def test_unauthorized_attempt_not_audited_for_unscoped_permission(app, db, client_as):
    """Only the small, explicitly-scoped allowlist of security-sensitive
    permission keys gets this treatment -- a denial on an ordinary
    (non-RBAC, non-settings) permission must not add noise here."""
    viewer = client_as(ToolRole.VIEWER)
    viewer.post("/query-monitor/kill", json={"server_id": 1, "thread_id": 1, "mode": "soft"})
    with app.app_context():
        assert AuditLog.query.filter_by(event_type="rbac.unauthorized_attempt").count() == 0


# ── rbac.user.* / rbac.role.* (admin module) ─────────────────────────────

def test_user_created_is_audited_with_actor_and_target(app, db, client_as):
    from app.models.rbac import Role
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        role = Role.query.filter_by(key="readonly", is_system=True).first()
        role_id = role.id

    rv = admin.post("/admin/users/new", data={
        "username": "p2_new_user", "email": "p2_new_user@example.com",
        "password": "NewPass@123", "is_active": "on", "role_id": str(role_id),
    })
    assert rv.status_code == 302
    with app.app_context():
        target = ToolUser.query.filter_by(username="p2_new_user").first()
        assert target is not None
        row = AuditLog.query.filter_by(
            event_type="rbac.user.created", target_type="ToolUser", target_id=str(target.id)).first()
        assert row is not None
        assert row.outcome == "success"
        assert row.actor_username.startswith("rbac_admin_")  # client_as()'s generated admin username
        assert _detail(row)["username"] == "p2_new_user"
        assert _detail(row)["role_key"] == "readonly"


def test_user_creation_rolled_back_when_audit_commit_fails(app, db, client_as, monkeypatch):
    from app.models.rbac import Role
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        role_id = Role.query.filter_by(key="readonly", is_system=True).first().id

    from app.extensions import db as real_db
    original_commit = real_db.session.commit
    monkeypatch.setattr(real_db.session, "commit",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated failure")))
    with pytest.raises(RuntimeError):
        admin.post("/admin/users/new", data={
            "username": "p2_atomic_user", "email": "p2_atomic_user@example.com",
            "password": "NewPass@123", "is_active": "on", "role_id": str(role_id),
        })
    monkeypatch.setattr(real_db.session, "commit", original_commit)
    # In production, a real per-request app context is popped at the end
    # of every request, and Flask-SQLAlchemy's teardown handler rolls
    # back any still-open transaction on that pop. This test's `app`
    # fixture instead keeps ONE app context pushed for the whole test
    # function (see tests/conftest.py and the equivalent note in
    # test_audit_logging_phase1.py), so that teardown-triggered rollback
    # never fires here -- do it explicitly to reproduce what the real
    # per-request lifecycle already guarantees in production.
    real_db.session.rollback()

    with app.app_context():
        assert ToolUser.query.filter_by(username="p2_atomic_user").first() is None
        assert AuditLog.query.filter_by(event_type="rbac.user.created").filter(
            AuditLog.detail.contains("p2_atomic_user")).count() == 0


def test_user_role_changed_and_edited_are_distinct_events_sharing_one_correlation_id(app, db, client_as):
    from app.models.rbac import Role
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        readonly_role = Role.query.filter_by(key="readonly", is_system=True).first()
        dba_role = Role.query.filter_by(key="dba", is_system=True).first()
        target = ToolUser(username="p2_edit_target", email="p2_edit_target@example.com",
                          role=ToolRole.READONLY, role_id=readonly_role.id, is_active=True)
        target.set_password("TestPass@1")
        _db.session.add(target)
        _db.session.commit()
        target_id = target.id
        dba_role_id = dba_role.id

    rv = admin.post(f"/admin/users/{target_id}/edit", data={
        "username": "p2_edit_target", "email": "p2_edit_target_new@example.com",
        "password": "", "is_active": "on", "role_id": str(dba_role_id),
    })
    assert rv.status_code == 302

    with app.app_context():
        role_changed = AuditLog.query.filter_by(
            event_type="rbac.user.role_changed", target_id=str(target_id)).first()
        edited = AuditLog.query.filter_by(
            event_type="rbac.user.edited", target_id=str(target_id)).first()
        assert role_changed is not None and edited is not None
        assert role_changed.correlation_id == edited.correlation_id  # one request, grouped together
        assert _detail(role_changed)["old_role_key"] == "readonly"
        assert _detail(role_changed)["new_role_key"] == "dba"
        assert "email" in _detail(edited)["changed_fields"]


def test_user_edit_with_no_changes_emits_no_event(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        from app.models.rbac import Role
        role = Role.query.filter_by(key="readonly", is_system=True).first()
        target = ToolUser(username="p2_noop_edit", email="p2_noop_edit@example.com",
                          role=ToolRole.READONLY, role_id=role.id, is_active=True)
        target.set_password("TestPass@1")
        _db.session.add(target)
        _db.session.commit()
        target_id, role_id = target.id, role.id

    admin.post(f"/admin/users/{target_id}/edit", data={
        "username": "p2_noop_edit", "email": "p2_noop_edit@example.com",
        "password": "", "is_active": "on", "role_id": str(role_id),
    })
    with app.app_context():
        assert AuditLog.query.filter_by(target_id=str(target_id)).filter(
            AuditLog.event_type.in_(["rbac.user.edited", "rbac.user.role_changed"])).count() == 0


def test_user_deleted_is_audited_and_survives_the_deletion_via_set_null(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        from app.models.rbac import Role
        role = Role.query.filter_by(key="readonly", is_system=True).first()
        target = ToolUser(username="p2_delete_target", email="p2_delete_target@example.com",
                          role=ToolRole.READONLY, role_id=role.id, is_active=True)
        target.set_password("TestPass@1")
        _db.session.add(target)
        _db.session.commit()
        target_id = target.id

    rv = admin.post(f"/admin/users/{target_id}/delete")
    assert rv.status_code == 302
    with app.app_context():
        assert ToolUser.query.get(target_id) is None
        row = AuditLog.query.filter_by(
            event_type="rbac.user.deleted", target_id=str(target_id)).first()
        assert row is not None
        assert row.target_label == "p2_delete_target"  # readable even though the user is gone
        assert row.outcome == "success"


def test_custom_role_created_edited_toggled_deleted_are_all_audited(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)

    rv = admin.post("/admin/api/roles", json={"display_name": "P2 Custom Role"})
    assert rv.status_code == 201
    role_id = rv.get_json()["role"]["id"]

    rv = admin.post(f"/admin/api/roles/{role_id}/metadata",
                    json={"display_name": "P2 Custom Role Renamed", "description": "x", "is_active": True})
    assert rv.status_code == 200

    rv = admin.post(f"/admin/api/roles/{role_id}/toggle")
    assert rv.status_code == 200

    # Re-activate so it has no dangling assignment issues, then give it a
    # permission before deleting -- exercises permissions_changed too.
    admin.post(f"/admin/api/roles/{role_id}/toggle")
    from app.models.rbac import Permission
    with app.app_context():
        some_perm = Permission.query.first().key
    admin.post(f"/admin/api/roles/{role_id}/permissions", json={"permission_keys": [some_perm]})

    rv = admin.post(f"/admin/api/roles/{role_id}/delete")
    assert rv.status_code == 200

    with app.app_context():
        types_present = {row.event_type for row in
                        AuditLog.query.filter_by(target_type="Role", target_id=str(role_id)).all()}
        assert "rbac.role.created" in types_present
        assert "rbac.role.edited" in types_present  # covers both metadata edit and the two toggles
        assert "rbac.role.permissions_changed" in types_present
        assert "rbac.role.deleted" in types_present


# ── Existing RBAC authorization behavior unchanged ───────────────────────

def test_permission_required_still_denies_viewer_from_admin_users(app, db, client_as):
    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/admin/users")
    assert rv.status_code == 302  # unchanged: HTML redirect, not a behavior change from auditing it


def test_permission_required_still_allows_admin(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/users")
    assert rv.status_code == 200
