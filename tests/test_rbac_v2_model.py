"""
RBAC V2 Phase 2 — data model + seed/migration tests.

Scope reminder: Phase 2 is foundation-only. Nothing here proves or
exercises any route-level authorization change, because there isn't
one yet — every existing route still goes through
role_required()/min_role_required() (app/auth.py), completely
unmodified. These tests prove the new Role/Permission/RolePermission
model, ToolUser.has_permission(), and the idempotent seed/backfill
script (app/rbac_v2_seed.py) behave correctly in isolation.
"""

import pytest
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.rbac import Permission, Role, RolePermission, count_active_users_with_system_role
from app.models.tool_user import ToolRole, ToolUser
from app.rbac_v2_seed import PERMISSIONS, ROLE_PERMISSIONS, SYSTEM_ROLES, seed_rbac_v2


def _make_user(db_fixture, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db_fixture.session.add(user)
    db_fixture.session.commit()
    return user


# ── Seeding: idempotency ────────────────────────────────────────────────

def test_system_roles_seeded_exactly_once(app, db):
    seed_rbac_v2(app)
    seed_rbac_v2(app)
    with app.app_context():
        assert Role.query.count() == len(SYSTEM_ROLES)
        assert {r.key for r in Role.query.all()} == {k for k, _, _ in SYSTEM_ROLES}


def test_permissions_seeded_exactly_once(app, db):
    seed_rbac_v2(app)
    seed_rbac_v2(app)
    with app.app_context():
        assert Permission.query.count() == len(PERMISSIONS)


def test_role_permissions_do_not_duplicate(app, db):
    seed_rbac_v2(app)
    seed_rbac_v2(app)
    expected = sum(len(keys) for keys in ROLE_PERMISSIONS.values())
    with app.app_context():
        assert RolePermission.query.count() == expected


def test_repeated_initialization_is_idempotent(app, db):
    # RBAC V2 Phase 3A: the shared `app` fixture (tests/conftest.py) now
    # calls seed_rbac_v2() itself right after create_all(), so every
    # catalog row already exists by the time this test's own s1 call
    # runs — s1 is really the SECOND seed call overall, not the first.
    # Re-asserting "0 created / already existing" across s1/s2/s3 still
    # proves the real property under test (repeated calls stay
    # idempotent), just without a from-empty first call to observe here.
    s1 = seed_rbac_v2(app)
    s2 = seed_rbac_v2(app)
    s3 = seed_rbac_v2(app)
    assert s1["roles_created"] == 0 and s1["roles_existing"] == 4
    assert s2["roles_created"] == 0 and s2["roles_existing"] == 4
    assert s3["roles_created"] == 0 and s3["roles_existing"] == 4
    assert s1["permissions_created"] == 0
    assert s1["grants_created"] == 0
    assert s2["permissions_created"] == 0
    assert s2["grants_created"] == 0
    assert s2["users_backfilled"] == 0


def test_second_run_reports_everything_as_existing(app, db):
    seed_rbac_v2(app)
    summary = seed_rbac_v2(app)
    assert summary["roles_created"] == 0
    assert summary["permissions_created"] == 0
    assert summary["grants_created"] == 0
    assert summary["role_id_column_added"] is False


# ── Legacy role -> role_id backfill ──────────────────────────────────────

def test_legacy_role_correctly_maps_to_role_id(app, db):
    _make_user(db, "backfill_admin", ToolRole.ADMIN)
    _make_user(db, "backfill_dba", ToolRole.DBA)
    _make_user(db, "backfill_readonly", ToolRole.READONLY)
    _make_user(db, "backfill_viewer", ToolRole.VIEWER)

    seed_rbac_v2(app)

    with app.app_context():
        expected = {
            "backfill_admin": "admin", "backfill_dba": "dba",
            "backfill_readonly": "readonly", "backfill_viewer": "viewer",
        }
        for username, expected_key in expected.items():
            user = ToolUser.query.filter_by(username=username).first()
            assert user.rbac_role is not None
            assert user.rbac_role.key == expected_key


def test_existing_users_retain_legacy_role_value(app, db):
    user = _make_user(db, "retain_role_user", ToolRole.DBA)
    seed_rbac_v2(app)
    with app.app_context():
        refetched = ToolUser.query.filter_by(username="retain_role_user").first()
        assert refetched.role == ToolRole.DBA  # legacy enum untouched
        assert refetched.rbac_role.key == "dba"  # new FK also set


def test_backfill_only_touches_null_role_id_rows(app, db):
    """A user whose role_id was already set (e.g. by a prior partial run,
    or manually) must never be overwritten by a re-run."""
    seed_rbac_v2(app)
    user = _make_user(db, "manual_override_user", ToolRole.VIEWER)
    with app.app_context():
        dba_role = Role.query.filter_by(key="dba").first()
        u = ToolUser.query.filter_by(username="manual_override_user").first()
        u.role_id = dba_role.id  # deliberately mismatched vs legacy role, to prove non-overwrite
        db.session.commit()

    seed_rbac_v2(app)  # re-run must not touch this already-non-NULL row

    with app.app_context():
        u = ToolUser.query.filter_by(username="manual_override_user").first()
        assert u.rbac_role.key == "dba"  # untouched, still the manually-set value
        assert u.role == ToolRole.VIEWER  # legacy value also untouched


# ── has_permission() ──────────────────────────────────────────────────

def test_admin_has_permission_for_any_valid_permission(app, db):
    user = _make_user(db, "perm_admin", ToolRole.ADMIN)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_admin").first()
        for key, *_ in PERMISSIONS:
            assert u.has_permission(key) is True


def test_admin_has_permission_even_for_a_key_not_explicitly_granted(app, db):
    """Proves the is_system+key=='admin' shortcut, not the explicit
    (UI/reporting-only) admin grant rows."""
    user = _make_user(db, "perm_admin2", ToolRole.ADMIN)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_admin2").first()
        assert u.has_permission("totally.unseeded.permission") is True


def test_inactive_user_has_no_permission(app, db):
    user = _make_user(db, "perm_inactive", ToolRole.ADMIN, is_active=False)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_inactive").first()
        assert u.has_permission("dashboard.view") is False


def test_inactive_custom_role_grants_no_permission(app, db):
    user = _make_user(db, "perm_custom_role_user", ToolRole.READONLY)
    seed_rbac_v2(app)
    with app.app_context():
        custom = Role(key="intern", display_name="Intern", is_system=False, is_active=False)
        db.session.add(custom)
        db.session.flush()
        dash_perm = Permission.query.filter_by(key="dashboard.view").first()
        db.session.add(RolePermission(role_id=custom.id, permission_id=dash_perm.id))
        db.session.commit()

        u = ToolUser.query.filter_by(username="perm_custom_role_user").first()
        u.role_id = custom.id
        db.session.commit()

        u = ToolUser.query.filter_by(username="perm_custom_role_user").first()
        assert u.has_permission("dashboard.view") is False  # role itself is inactive


def test_normal_role_permission_lookup_works(app, db):
    user = _make_user(db, "perm_readonly", ToolRole.READONLY)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_readonly").first()
        assert u.has_permission("dashboard.view") is True
        assert u.has_permission("slow_log.view") is True  # readonly+ only


def test_ungranted_permission_returns_false(app, db):
    user = _make_user(db, "perm_viewer_ungranted", ToolRole.VIEWER)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_viewer_ungranted").first()
        assert u.has_permission("slow_log.view") is False  # readonly+ only, viewer excluded
        assert u.has_permission("rbac.manage") is False
        assert u.has_permission("query_monitor.kill") is False


def test_unknown_permission_key_is_safe(app, db):
    user = _make_user(db, "perm_unknown_key", ToolRole.ADMIN)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="perm_unknown_key").first()
        # ADMIN shortcut still applies even to a nonsense key — no exception.
        assert u.has_permission("") is True
        assert u.has_permission("not a real key at all") is True

    user2 = _make_user(db, "perm_unknown_key_nonadmin", ToolRole.VIEWER)
    with app.app_context():
        u2 = ToolUser.query.filter_by(username="perm_unknown_key_nonadmin").first()
        assert u2.has_permission("not.a.real.permission") is False  # no exception, just False


def test_has_permission_compatibility_fallback_when_role_id_null(app, db):
    """A user created before/without the backfill (role_id still NULL)
    must get exactly the same permissions their legacy role implies —
    never more, proving no escalation risk from the fallback path."""
    seed_rbac_v2(app)  # seeds roles/permissions; this user is created AFTER, so stays unbackfilled
    user = _make_user(db, "never_backfilled_viewer", ToolRole.VIEWER)
    with app.app_context():
        u = ToolUser.query.filter_by(username="never_backfilled_viewer").first()
        assert u.role_id is None  # confirms the fallback path is actually exercised
        assert u.has_permission("dashboard.view") is True   # viewer has this
        assert u.has_permission("rbac.manage") is False      # viewer does not


def test_has_permission_fallback_never_escalates_beyond_legacy_role(app, db):
    seed_rbac_v2(app)
    user = _make_user(db, "never_backfilled_dba", ToolRole.DBA)
    with app.app_context():
        u = ToolUser.query.filter_by(username="never_backfilled_dba").first()
        assert u.role_id is None
        assert u.has_permission("query_monitor.kill") is True   # dba has this
        assert u.has_permission("rbac.manage") is False          # admin-only, dba must not get it


def test_role_changes_visible_without_relogin_or_session_caching(app, db):
    """Simulates a mid-session role change: nothing about has_permission()
    may be cached — the very next call must reflect the new role."""
    user = _make_user(db, "live_change_user", ToolRole.VIEWER)
    seed_rbac_v2(app)
    with app.app_context():
        u = ToolUser.query.filter_by(username="live_change_user").first()
        assert u.has_permission("rbac.manage") is False

        admin_role = Role.query.filter_by(key="admin").first()
        u.role_id = admin_role.id
        db.session.commit()

        u_again = ToolUser.query.filter_by(username="live_change_user").first()
        assert u_again.has_permission("rbac.manage") is True  # takes effect immediately


def test_no_permissions_stored_in_flask_session(app, db):
    """Flask-Login's session must only ever carry its own bookkeeping
    keys — nothing RBAC-V2-specific, confirming has_permission() is
    never session-cached."""
    _make_user(db, "session_check_user", ToolRole.ADMIN)
    seed_rbac_v2(app)
    client = app.test_client()
    client.post("/login", data={"username": "session_check_user", "password": "TestPass@1"})
    with client.session_transaction() as sess:
        keys = set(sess.keys())
    assert not any("perm" in k.lower() or "role" in k.lower() for k in keys)


# ── FK / uniqueness protections ──────────────────────────────────────────

def test_duplicate_role_key_rejected(app, db):
    with app.app_context():
        db.create_all()
        db.session.add(Role(key="dup_role", display_name="Dup", is_system=False))
        db.session.commit()
        db.session.add(Role(key="dup_role", display_name="Dup Again", is_system=False))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_duplicate_permission_key_rejected(app, db):
    with app.app_context():
        db.create_all()
        db.session.add(Permission(key="dup.perm", module="dup", action="VIEW", risk_level="LOW"))
        db.session.commit()
        db.session.add(Permission(key="dup.perm", module="dup", action="VIEW", risk_level="LOW"))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_duplicate_role_permission_grant_rejected(app, db):
    seed_rbac_v2(app)
    with app.app_context():
        role = Role.query.filter_by(key="viewer").first()
        perm = Permission.query.filter_by(key="dashboard.view").first()
        # Already granted by the seed — inserting the identical composite
        # key again must violate the primary key.
        db.session.add(RolePermission(role_id=role.id, permission_id=perm.id))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_fk_schema_role_id_references_roles_table(app, db):
    """Schema-level (not runtime-enforcement) proof the FK is wired as
    designed — portable across engines, unlike testing actual DELETE
    enforcement under SQLite, which requires an extra PRAGMA SQLite
    doesn't enable by default and isn't representative of the real
    MySQL/PostgreSQL deployment target anyway."""
    with app.app_context():
        db.create_all()
        fks = db.inspect(db.engine).get_foreign_keys("tool_users")
        role_fks = [fk for fk in fks if fk["referred_table"] == "roles"]
        assert role_fks, "tool_users.role_id has no FK to roles"
        assert role_fks[0]["constrained_columns"] == ["role_id"]

        rp_fks = db.inspect(db.engine).get_foreign_keys("role_permissions")
        referred_tables = {fk["referred_table"] for fk in rp_fks}
        assert "roles" in referred_tables
        assert "permissions" in referred_tables


def test_role_permission_composite_primary_key(app, db):
    with app.app_context():
        db.create_all()
        pk_cols = set(db.inspect(db.engine).get_pk_constraint("role_permissions")["constrained_columns"])
        assert pk_cols == {"role_id", "permission_id"}


# ── Last-admin safety (schema-transition impact only — no route changes) ──

def test_legacy_last_admin_protection_query_still_works_unaffected(app, db):
    """Confirms the schema addition doesn't interfere with the existing
    (untouched) admin/routes.py last-admin count query, which counts on
    the legacy `role` enum column directly."""
    _make_user(db, "only_admin", ToolRole.ADMIN)
    seed_rbac_v2(app)
    with app.app_context():
        legacy_count = ToolUser.query.filter_by(role=ToolRole.ADMIN, is_active=True).count()
        assert legacy_count == 1


def test_count_active_users_with_system_role_helper(app, db):
    """The new Phase 3/5 enforcement-point helper, not wired into any
    route yet — proven correct in isolation."""
    _make_user(db, "helper_admin_1", ToolRole.ADMIN)
    _make_user(db, "helper_admin_2", ToolRole.ADMIN, is_active=False)
    _make_user(db, "helper_viewer", ToolRole.VIEWER)
    seed_rbac_v2(app)
    with app.app_context():
        assert count_active_users_with_system_role("admin") == 1  # only the active one
        assert count_active_users_with_system_role("viewer") == 1
        assert count_active_users_with_system_role("dba") == 0


# ── Security: no escalation from role tampering, ADMIN shortcut scoping ──

def test_custom_role_named_admin_does_not_get_implicit_all_permissions(app, db):
    """The ADMIN shortcut is keyed on is_system+key=='admin' — a custom
    role merely DISPLAYED as "Admin" must get zero special treatment."""
    seed_rbac_v2(app)
    user = _make_user(db, "fake_admin_display_user", ToolRole.VIEWER)
    with app.app_context():
        fake_admin_role = Role(key="fake-admin", display_name="Admin", is_system=False, is_active=True)
        db.session.add(fake_admin_role)
        db.session.commit()

        u = ToolUser.query.filter_by(username="fake_admin_display_user").first()
        u.role_id = fake_admin_role.id
        db.session.commit()

        u = ToolUser.query.filter_by(username="fake_admin_display_user").first()
        assert u.has_permission("rbac.manage") is False
        assert u.has_permission("dashboard.view") is False  # zero grants assigned to this role


def test_role_id_assignment_via_admin_routes_is_validated_not_blindly_trusted(app, db):
    """
    RBAC V2 Phase 6 supersedes this test's original Phase-2-era guarantee
    ("no route reads/writes role_id, so there's nothing to tamper with")
    — admin/routes.py's new_user/edit_user now intentionally read/write
    role_id, since assigning a user to any active system OR custom role
    is this phase's whole point. What stays true, and is what this test
    verifies instead: the submitted role_id is validated against the DB
    (must exist and be active) before being applied — never written
    blindly — and a bogus/nonexistent role_id is rejected outright rather
    than silently accepted or silently ignored.
    """
    seed_rbac_v2(app)
    admin = _make_user(db, "tamper_check_admin", ToolRole.ADMIN)
    client = app.test_client()
    client.post("/login", data={"username": "tamper_check_admin", "password": "TestPass@1"})

    target = _make_user(db, "tamper_target", ToolRole.VIEWER)
    with app.app_context():
        target_id = ToolUser.query.filter_by(username="tamper_target").first().id
        readonly_role_id = Role.query.filter_by(key="readonly", is_system=True).first().id

    # A valid, existing, active role_id IS applied — this is the
    # intended Phase 6 behavior, not tampering.
    client.post(f"/admin/users/{target_id}/edit", data={
        "username": "tamper_target", "email": "tamper_target@example.com",
        "role_id": str(readonly_role_id), "is_active": "on",
    })
    with app.app_context():
        u = ToolUser.query.filter_by(username="tamper_target").first()
        assert u.role_id == readonly_role_id

    # A nonexistent role_id is rejected (flash error, no change applied).
    resp = client.post(f"/admin/users/{target_id}/edit", data={
        "username": "tamper_target", "email": "tamper_target@example.com",
        "role_id": "999999", "is_active": "on",
    })
    assert resp.status_code == 200  # re-renders the form with an error, not a redirect
    with app.app_context():
        u = ToolUser.query.filter_by(username="tamper_target").first()
        assert u.role_id == readonly_role_id  # unchanged


# ── Regression: existing suite + RBAC route tests unaffected ────────────

def test_seed_does_not_affect_existing_tool_user_queries(app, db):
    """Sanity: seeding RBAC V2 tables must not disturb ordinary ToolUser
    CRUD used throughout the rest of the app's own tests."""
    _make_user(db, "regression_sanity_user", ToolRole.READONLY)
    seed_rbac_v2(app)
    with app.app_context():
        assert ToolUser.query.filter_by(username="regression_sanity_user").first() is not None
        assert ToolUser.query.count() == 1
