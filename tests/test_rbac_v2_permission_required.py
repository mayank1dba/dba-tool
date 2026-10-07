"""
RBAC V2 Phase 3A — permission_required() foundation tests, independent of
any specific pilot module (those get their own dedicated proof via
tests/test_query_monitor_rbac.py and tests/test_email_integration_settings.py).

Uses app/auth.py's real permission_required() decorator applied to a small,
fixed set of throwaway test-only Flask routes registered once, up front, in
the probe_app fixture — never mid-test after a request has already been
dispatched (Flask refuses further `add_url_rule` calls once the app has
handled its first request).

Route map (all pre-registered by probe_app, none added inside a test body):
  GET  /rbac-v2-probe/page              -> dashboard.view   (HTML-shaped)
  GET  /rbac-v2-probe/admin-only        -> rbac.manage      (HTML-shaped)
  POST /rbac-v2-probe/api/action        -> dashboard.view   (JSON-shaped)
  POST /rbac-v2-probe/api/admin-only    -> rbac.manage      (JSON-shaped)
  POST /rbac-v2-probe/api/bogus         -> unseeded/unknown key (JSON-shaped)
"""

import pytest

from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolRole, ToolUser


def _make_user(db_fixture, username, role, is_active=True):
    user = ToolUser(username=username, email=f"{username}@example.com",
                    role=role, is_active=is_active)
    user.set_password("TestPass@1")
    db_fixture.session.add(user)
    db_fixture.session.commit()
    return user


def _login(app, db_fixture, username, role, is_active=True):
    _make_user(db_fixture, username, role, is_active=is_active)
    client = app.test_client()
    client.post("/login", data={"username": username, "password": "TestPass@1"})
    return client


@pytest.fixture()
def probe_app(app):
    """Registers a fixed set of routes gated by permission_required()
    directly on the shared test app, so these tests exercise app/auth.py's
    real decorator without depending on any pilot module's own business
    logic or URL layout. All routes are added here, before any test issues
    a request — Flask locks the URL map after the first dispatched
    request, so no test may call add_url_rule after that point."""
    from flask import jsonify

    from app.auth import permission_required

    @app.route("/rbac-v2-probe/page")
    @permission_required("dashboard.view")
    def _probe_page():
        return "ok", 200

    @app.route("/rbac-v2-probe/admin-only")
    @permission_required("rbac.manage")
    def _probe_admin_only():
        return "ok", 200

    @app.route("/rbac-v2-probe/api/action", methods=["POST"])
    @permission_required("dashboard.view")
    def _probe_api_action():
        return jsonify({"ok": True})

    @app.route("/rbac-v2-probe/api/admin-only", methods=["POST"])
    @permission_required("rbac.manage")
    def _probe_api_admin_only():
        return jsonify({"ok": True})

    @app.route("/rbac-v2-probe/api/bogus", methods=["POST"])
    @permission_required("totally.unseeded.permission")
    def _probe_api_bogus():
        return jsonify({"ok": True})

    return app


# ── A. permission_required() foundation ────────────────────────────────

def test_unauthenticated_request_denied_using_existing_login_behavior(probe_app, db):
    client = probe_app.test_client()
    resp = client.get("/rbac-v2-probe/page", follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_unauthenticated_api_request_also_follows_existing_login_behavior(probe_app, db):
    """Per the Phase 3A spec: only the AUTHENTICATED-but-unauthorized
    case changes shape for JSON; unauthenticated behavior is untouched
    either way — still the existing redirect-to-login."""
    client = probe_app.test_client()
    resp = client.post("/rbac-v2-probe/api/action", follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_authenticated_user_with_permission_succeeds(probe_app, db):
    client = _login(probe_app, db, "probe_has_perm", ToolRole.VIEWER)
    resp = client.get("/rbac-v2-probe/page")
    assert resp.status_code == 200


def test_authenticated_user_without_permission_is_denied_html(probe_app, db):
    """VIEWER lacks rbac.manage. The route has no '/api/' in its path, so
    a denial takes the HTML shape (flash + redirect), same as the legacy
    decorators — only JSON/API routes get the new 403 JSON shape."""
    client = _login(probe_app, db, "probe_no_perm", ToolRole.VIEWER)
    resp = client.get("/rbac-v2-probe/admin-only", follow_redirects=False)
    assert resp.status_code == 302


def test_inactive_user_denied(probe_app, db):
    client = _login(probe_app, db, "probe_inactive", ToolRole.ADMIN, is_active=False)
    resp = client.get("/rbac-v2-probe/page")
    # An inactive ToolUser fails Flask-Login's own authentication checks
    # before permission_required() ever runs, so this is denied at the
    # authentication layer — redirect-to-login, same HTML shape either way.
    assert resp.status_code == 302


def test_inactive_role_denied(probe_app, db):
    user = _make_user(db, "probe_inactive_role", ToolRole.VIEWER)
    with probe_app.app_context():
        custom = Role(key="probe-disabled-role", display_name="Disabled", is_system=False, is_active=False)
        db.session.add(custom)
        db.session.flush()
        dash_perm = Permission.query.filter_by(key="dashboard.view").first()
        db.session.add(RolePermission(role_id=custom.id, permission_id=dash_perm.id))
        db.session.commit()
        u = ToolUser.query.filter_by(username="probe_inactive_role").first()
        u.role_id = custom.id
        db.session.commit()

    client = probe_app.test_client()
    client.post("/login", data={"username": "probe_inactive_role", "password": "TestPass@1"})
    # dashboard.view IS granted to the role, but the role itself is
    # inactive — has_permission() must still deny. HTML-shaped route, so
    # the denial is the ordinary redirect, not JSON 403.
    resp = client.get("/rbac-v2-probe/page", follow_redirects=False)
    assert resp.status_code == 302


def test_permission_changes_effective_without_relogin(probe_app, db):
    client = _login(probe_app, db, "probe_live_change", ToolRole.VIEWER)
    assert client.get("/rbac-v2-probe/page").status_code == 200

    # tests/conftest.py's `app` fixture keeps one app context pushed for
    # the whole test, so Flask's test client reuses that same context —
    # and its same scoped session — for every dispatched request, rather
    # than starting a genuinely fresh one per request the way a real WSGI
    # server would. Mutate through that SAME ambient session (no nested
    # `with app.app_context():`, which would create a second, distinct
    # scoped session with its own identity map and leave this one's
    # cached ToolUser object stale) — this is purely a test-harness
    # consideration, not a production behavior: production gets a
    # brand-new session per request for free.
    u = ToolUser.query.filter_by(username="probe_live_change").first()
    u.is_active = False
    db.session.commit()

    # Same client/session, no re-login — next request must reflect the change.
    resp = client.get("/rbac-v2-probe/page", follow_redirects=False)
    assert resp.status_code == 302


def test_direct_url_cannot_bypass_authorization(probe_app, db):
    client = _login(probe_app, db, "probe_direct_url", ToolRole.VIEWER)
    resp = client.post("/rbac-v2-probe/api/admin-only")
    assert resp.status_code == 403


def test_post_cannot_bypass_authorization(probe_app, db):
    client = _login(probe_app, db, "probe_post_bypass", ToolRole.VIEWER)
    resp = client.post("/rbac-v2-probe/api/action")
    assert resp.status_code == 200  # VIEWER has dashboard.view — sanity check it's reachable

    resp2 = client.post("/rbac-v2-probe/api/admin-only")
    assert resp2.status_code == 403


def test_json_api_unauthorized_returns_403_json(probe_app, db):
    client = _login(probe_app, db, "probe_json_denied", ToolRole.VIEWER)
    resp = client.post("/rbac-v2-probe/api/admin-only")
    assert resp.status_code == 403
    assert resp.content_type.startswith("application/json")
    assert resp.get_json()["ok"] is False


def test_html_unauthorized_follows_chosen_html_behavior(probe_app, db):
    client = _login(probe_app, db, "probe_html_denied", ToolRole.VIEWER)
    resp = client.get("/rbac-v2-probe/admin-only", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/" or "dashboard" in resp.headers["Location"]


def test_unknown_permission_key_fails_safely_for_everyone_including_admin(probe_app, db):
    client = _login(probe_app, db, "probe_bogus_admin", ToolRole.ADMIN)
    resp = client.post("/rbac-v2-probe/api/bogus")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_custom_role_named_admin_gets_no_shortcut(probe_app, db):
    user = _make_user(db, "probe_fake_admin", ToolRole.VIEWER)
    with probe_app.app_context():
        fake_admin = Role(key="fake-admin-probe", display_name="Admin", is_system=False, is_active=True)
        db.session.add(fake_admin)
        db.session.commit()
        u = ToolUser.query.filter_by(username="probe_fake_admin").first()
        u.role_id = fake_admin.id
        db.session.commit()

    client = probe_app.test_client()
    client.post("/login", data={"username": "probe_fake_admin", "password": "TestPass@1"})
    # Zero grants on this custom role, and display_name "Admin" must not
    # trigger the system-ADMIN implicit-all shortcut (that shortcut is
    # keyed on Role.is_system + Role.key == "admin", not on display_name).
    resp = client.post("/rbac-v2-probe/api/action")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_real_system_admin_receives_valid_catalog_permissions_implicitly(probe_app, db):
    client = _login(probe_app, db, "probe_real_admin", ToolRole.ADMIN)
    assert client.get("/rbac-v2-probe/page").status_code == 200
    resp = client.post("/rbac-v2-probe/api/action")
    assert resp.status_code == 200
