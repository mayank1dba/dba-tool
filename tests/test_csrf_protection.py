"""
App-wide CSRF protection regression tests.

Covers: missing/garbage/cross-session token rejection, valid-token
success (both the X-CSRF-Token header path and the classic
`csrf_token` form-field path), independence from RBAC V2 (CSRF and
permission_required() are two separate gates -- passing one never
satisfies the other), the log-push endpoint's explicit exemption, and
spot checks across auth, Query Monitor, and Index Impact Tester routes.

tests/conftest.py's FlaskClient.open wrapper auto-injects a valid, real,
session-bound token on every mutating test-client call by default (so
the rest of the suite doesn't need to care about CSRF at all). These
tests are the ones that deliberately opt out of that default -- via
`_omit_csrf=True`, or by supplying an explicit bad/foreign header, which
the wrapper never overwrites -- to prove the underlying enforcement
(app/auth.py's `_csrf_before_request`) actually works, independent of
the test convenience that papers over it everywhere else.
"""

from app.models.project import Project
from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolRole, ToolUser
from tests.conftest import seed_csrf_token
from tests.test_log_analyzer_push import TOKEN as PUSH_TOKEN, _post_push, push_env  # noqa: F401


def _login(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


def _make_custom_role(db, key, display_name, permission_keys, is_active=True):
    role = Role(key=key, display_name=display_name, is_system=False, is_active=is_active)
    db.session.add(role)
    db.session.flush()
    for pkey in permission_keys:
        perm = Permission.query.filter_by(key=pkey).first()
        assert perm is not None, f"catalog is missing permission key {pkey!r}"
        db.session.add(RolePermission(role_id=role.id, permission_id=perm.id))
    db.session.commit()
    return role


def _login_with_custom_role(app, db, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=ToolRole.VIEWER, role_id=role.id, is_active=is_active)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


# ── Missing / garbage / cross-session token rejected ──────────────────────

def test_missing_token_rejected_on_header_based_json_route(app, db):
    client = _login(app, db, "csrf_missing_header_user", ToolRole.ADMIN)
    resp = client.post("/admin/api/roles", json={"display_name": "should-not-be-created"},
                       _omit_csrf=True)
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    assert Role.query.filter_by(display_name="should-not-be-created").first() is None


def test_missing_token_rejected_on_form_field_route(app, db):
    """/projects/new is a classic HTML page (no "/api/" in its path), so
    a rejected CSRF check takes the non-JSON branch (flash + 302
    redirect, same shape as a denied-by-RBAC request) rather than a 403
    JSON body -- what matters here is that the mutation never happens."""
    client = _login(app, db, "csrf_missing_form_user", ToolRole.ADMIN)
    resp = client.post("/projects/new", data={"name": "should-not-be-created"}, _omit_csrf=True)
    assert resp.status_code == 302
    assert Project.query.filter_by(name="should-not-be-created").first() is None


def test_garbage_token_rejected(app, db):
    client = _login(app, db, "csrf_garbage_user", ToolRole.ADMIN)
    resp = client.post("/projects/new", data={"name": "garbage-token-project"},
                       headers={"X-CSRF-Token": "not-a-real-token"})
    assert resp.status_code == 302
    assert Project.query.filter_by(name="garbage-token-project").first() is None


def test_cross_session_token_rejected(app, db):
    """A token that is genuinely valid -- but for a DIFFERENT session --
    must still be rejected; proves the check is session-bound, not just
    "any non-empty string"."""
    attacker_client = _login(app, db, "csrf_attacker_user", ToolRole.ADMIN)
    attacker_token = seed_csrf_token(attacker_client)

    victim_client = _login(app, db, "csrf_victim_user", ToolRole.ADMIN)
    resp = victim_client.post("/projects/new", data={"name": "cross-session-project"},
                              headers={"X-CSRF-Token": attacker_token})
    assert resp.status_code == 302
    assert Project.query.filter_by(name="cross-session-project").first() is None


# ── Valid same-session token reaches normal route behavior ────────────────

def test_valid_token_header_based_route_succeeds(app, db):
    client = _login(app, db, "csrf_valid_header_user", ToolRole.ADMIN)
    resp = client.post("/admin/api/roles", json={"display_name": "Valid CSRF Role"})
    assert resp.status_code == 201
    assert Role.query.filter_by(display_name="Valid CSRF Role").first() is not None


def test_valid_token_form_field_route_succeeds(app, db):
    client = _login(app, db, "csrf_valid_form_user", ToolRole.ADMIN)
    resp = client.post("/projects/new", data={"name": "Valid CSRF Project"}, follow_redirects=True)
    assert resp.status_code == 200
    assert Project.query.filter_by(name="Valid CSRF Project").first() is not None


# ── CSRF and RBAC V2 are independent gates ─────────────────────────────────

def test_valid_csrf_but_missing_permission_still_denied_by_rbac(app, db):
    """The test client always supplies a genuinely valid CSRF token by
    default -- this proves that alone is not enough; RBAC still blocks a
    user without the permission."""
    role = _make_custom_role(db, "csrf-indep-no-perm", "CSRF Indep No Perm", ["dashboard.view"])
    client = _login_with_custom_role(app, db, "csrf_indep_no_perm_user", role)
    resp = client.post("/projects/new", data={"name": "no-permission-project"})
    assert resp.status_code == 302  # permission_required's redirect, not a CSRF 403
    assert Project.query.filter_by(name="no-permission-project").first() is None


def test_correct_permission_but_missing_csrf_denied(app, db):
    """The same user, with the right permission this time, is still
    denied once CSRF is the only thing missing -- proves neither layer
    can substitute for the other."""
    client = _login(app, db, "csrf_indep_has_perm_user", ToolRole.ADMIN)
    resp = client.post("/projects/new", data={"name": "missing-csrf-project"}, _omit_csrf=True)
    assert resp.status_code == 302
    assert Project.query.filter_by(name="missing-csrf-project").first() is None


# ── log_analyzer's /api/push stays exempt (machine-to-machine, no session) ─

def test_push_endpoint_works_with_correct_push_token_and_no_csrf_involvement(app, db, push_env):
    """The push endpoint is explicitly exempt from the app-wide CSRF
    hook (it has no session/cookie auth at all) -- it must keep working
    for a real cron push exactly as before CSRF was added app-wide,
    regardless of whatever (irrelevant) X-CSRF-Token value the test
    client's auto-injecting wrapper happens to attach."""
    client = app.test_client()
    resp = _post_push(client, token=PUSH_TOKEN)
    assert resp.status_code == 200
    assert resp.get_json()["saved"] is True


def test_push_endpoint_still_rejected_with_wrong_push_token(app, db, push_env):
    client = app.test_client()
    resp = _post_push(client, token="wrong-push-token")
    assert resp.status_code == 401


def test_push_endpoint_still_rejected_with_missing_push_token(app, db, push_env):
    client = app.test_client()
    resp = _post_push(client, token=None)
    assert resp.status_code == 401


# ── Auth flows remain correct after app-wide CSRF ──────────────────────────

def test_login_with_valid_token_succeeds(app, db):
    with app.app_context():
        user = ToolUser(username="csrf_login_user", email="csrf_login_user@example.com",
                        role=ToolRole.READONLY, is_active=True)
        user.set_password("TestPass@1")
        db.session.add(user)
        db.session.commit()
    client = app.test_client()
    resp = client.post("/login", data={"username": "csrf_login_user", "password": "TestPass@1"})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/")


def test_login_missing_csrf_token_rejected(app, db):
    with app.app_context():
        user = ToolUser(username="csrf_login_user2", email="csrf_login_user2@example.com",
                        role=ToolRole.READONLY, is_active=True)
        user.set_password("TestPass@1")
        db.session.add(user)
        db.session.commit()
    client = app.test_client()
    resp = client.post("/login", data={"username": "csrf_login_user2", "password": "TestPass@1"},
                       _omit_csrf=True)
    assert resp.status_code == 302  # CSRF rejection's non-JSON redirect, never reaches login_user()
    # The login attempt must not have succeeded: a fresh client re-hitting
    # a login-required page is still anonymous (redirected to /login).
    resp2 = client.get("/change-password")
    assert resp2.status_code == 302
    assert "/login" in resp2.headers["Location"]


def test_forgot_password_with_valid_token_succeeds(app, db):
    with app.app_context():
        user = ToolUser(username="csrf_fp_user", email="csrf_fp_user@example.com",
                        role=ToolRole.READONLY, is_active=True)
        user.set_password("TestPass@1")
        db.session.add(user)
        db.session.commit()
    client = app.test_client()
    resp = client.post("/forgot-password", data={"email": "csrf_fp_user@example.com"},
                       follow_redirects=True)
    assert resp.status_code == 200


def test_change_password_requires_valid_csrf_token(app, db):
    client = _login(app, db, "csrf_cp_user", ToolRole.READONLY)
    with app.app_context():
        db.session.commit()
    resp = client.post("/change-password", data={
        "current_password": "TestPass@1", "new_password": "NewPassw0rd1",
        "confirm_password": "NewPassw0rd1",
    }, _omit_csrf=True)
    assert resp.status_code == 302
    with app.app_context():
        user = ToolUser.query.filter_by(username="csrf_cp_user").first()
        assert user.check_password("TestPass@1") is True  # unchanged


def test_change_password_with_valid_csrf_token_succeeds(app, db):
    client = _login(app, db, "csrf_cp_user2", ToolRole.READONLY)
    resp = client.post("/change-password", data={
        "current_password": "TestPass@1", "new_password": "NewPassw0rd1",
        "confirm_password": "NewPassw0rd1",
    }, follow_redirects=True)
    assert resp.status_code == 200
    with app.app_context():
        user = ToolUser.query.filter_by(username="csrf_cp_user2").first()
        assert user.check_password("NewPassw0rd1") is True


# ── Query Monitor kill/bulk-kill/explain mutations are CSRF-protected ──────

def test_query_monitor_kill_requires_csrf_token(app, db):
    client = _login(app, db, "csrf_qm_kill_user", ToolRole.ADMIN)
    resp = client.post("/query-monitor/api/kill",
                       json={"server_id": 999999, "thread_id": 1}, _omit_csrf=True)
    assert resp.status_code == 403


def test_query_monitor_bulk_kill_requires_csrf_token(app, db):
    client = _login(app, db, "csrf_qm_bulkkill_user", ToolRole.ADMIN)
    resp = client.post("/query-monitor/api/bulk-kill",
                       json={"server_id": 999999, "thread_ids": [1, 2]}, _omit_csrf=True)
    assert resp.status_code == 403


def test_query_monitor_explain_requires_csrf_token(app, db):
    client = _login(app, db, "csrf_qm_explain_user", ToolRole.ADMIN)
    resp = client.post("/query-monitor/api/explain",
                       json={"server_id": 999999, "query": "select 1"}, _omit_csrf=True)
    assert resp.status_code == 403


def test_query_monitor_kill_with_valid_csrf_reaches_route_logic(app, db):
    """With CSRF satisfied, the request reaches the view (a fake
    server_id then fails its own validation, not CSRF) -- proves CSRF
    isn't what's blocking a well-formed request."""
    client = _login(app, db, "csrf_qm_kill_ok_user", ToolRole.ADMIN)
    resp = client.post("/query-monitor/api/kill", json={"server_id": 999999, "thread_id": 1})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is False
    assert resp.get_json()["message"] == "Server not found."


# ── Index Impact Tester mutations remain correctly permission-gated ───────

def test_index_impact_manage_targets_requires_csrf_even_with_permission(app, db):
    role = _make_custom_role(db, "csrf-idx-manage", "CSRF Idx Manage",
                             ["index_impact.view", "index_impact.manage_targets"])
    client = _login_with_custom_role(app, db, "csrf_idx_manage_user", role)
    resp = client.post("/index-tester/api/servers", json={
        "name": "csrf-probe-server", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    }, _omit_csrf=True)
    assert resp.status_code == 403


def test_index_impact_manage_targets_denied_without_permission_even_with_valid_csrf(app, db):
    role = _make_custom_role(db, "csrf-idx-view-only", "CSRF Idx View Only", ["index_impact.view"])
    client = _login_with_custom_role(app, db, "csrf_idx_view_only_user", role)
    resp = client.post("/index-tester/api/servers", json={
        "name": "csrf-probe-server-2", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 403  # permission_required's own 403 for an /api/ path
    body = resp.get_json()
    assert body["ok"] is False


def test_index_impact_manage_targets_succeeds_with_permission_and_valid_csrf(app, db):
    role = _make_custom_role(db, "csrf-idx-manage-ok", "CSRF Idx Manage OK",
                             ["index_impact.view", "index_impact.manage_targets"])
    client = _login_with_custom_role(app, db, "csrf_idx_manage_ok_user", role)
    resp = client.post("/index-tester/api/servers", json={
        "name": "csrf-probe-server-3", "engine": "mysql", "hostname": "127.0.0.1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 201


# ── Safe methods are never affected ────────────────────────────────────────

def test_get_requests_never_require_csrf(app, db):
    client = _login(app, db, "csrf_get_user", ToolRole.ADMIN)
    resp = client.get("/projects/")
    assert resp.status_code == 200
