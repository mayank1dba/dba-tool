"""
Phase 6d Batch B — Connection Patterns Dashboard UI, navigation, and
Chart.js integration (app/modules/connection_patterns/routes.py's new
index() route, app/templates/connection_patterns/index.html,
app/static/js/connection_patterns.js, and the new navigation.py entry).

Batch A's own JSON API behavior/tests are untouched — see
tests/test_connection_patterns_dashboard_batch_a.py. This file covers
only what Batch B added: the HTML shell route, its RBAC/navigation
visibility, and that it renders without reintroducing an XSS hole or
regressing the Audit Viewer.

Real-data visual/behavioral verification (actual rendered HTML +
real JSON from the dev PostgreSQL fleet, fed into a real jsdom DOM
running the unmodified connection_patterns.js) was done separately —
see the Batch B report for that evidence; no headless browser exists in
this environment, so this file sticks to what pytest can assert, and
the jsdom run covered the "does it actually render/behave" question a
browser normally would.
"""
import uuid

import pytest

from app.extensions import db as _db
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole
from app.navigation import visible_nav_sections


def _make_server(name="cp-ui-server", engine=DatabaseType.MYSQL):
    project = Project(name=f"CP UI Project {uuid.uuid4().hex[:8]}")
    _db.session.add(project)
    _db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=engine, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody", is_active=True,
    )
    server.password = "irrelevant"
    _db.session.add(server)
    _db.session.commit()
    return server.id


# ── HTML route access control ────────────────────────────────────────

def test_anonymous_redirected_to_login(app, db, client):
    rv = client.get("/admin/connection-patterns/")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_roles_denied_html_route(app, db, client_as, role):
    """The HTML index route is NOT under "/api/" so an authenticated-but-
    unpermitted user gets the same HTML redirect-to-dashboard behavior as
    every other permission_required() page route in this app (e.g. the
    Audit Viewer) -- not the JSON 403 the /api/ routes return."""
    c = client_as(role)
    rv = c.get("/admin/connection-patterns/")
    assert rv.status_code == 302
    assert "/login" not in rv.headers["Location"]


def test_admin_can_access_html_route(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    assert rv.status_code == 200
    assert b"Connection Patterns" in rv.data
    assert b'id="cp-trend-chart"' in rv.data


def test_json_apis_still_return_403_json_for_non_admin(app, db, client_as):
    """Confirms Batch B did not loosen or change Batch A's own JSON API
    RBAC enforcement."""
    c = client_as(ToolRole.VIEWER)
    rv = c.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 403
    assert rv.get_json()["ok"] is False


# ── Navigation visibility ─────────────────────────────────────────────

class _FakeUser:
    def __init__(self, authenticated, permissions):
        self.is_authenticated = authenticated
        self._permissions = permissions

    def has_permission(self, key):
        return key in self._permissions


def test_nav_entry_visible_with_audit_view_permission(app, db):
    user = _FakeUser(True, {"audit.view"})
    sections = visible_nav_sections(user)
    labels = {item["label"] for section in sections for item in section["items"]}
    assert "Connection Patterns" in labels


def test_nav_entry_hidden_without_audit_view_permission(app, db):
    user = _FakeUser(True, {"servers.view"})
    sections = visible_nav_sections(user)
    labels = {item["label"] for section in sections for item in section["items"]}
    assert "Connection Patterns" not in labels


def test_nav_entry_hidden_for_anonymous(app, db):
    assert visible_nav_sections(None) == []


def test_nav_entry_reuses_audit_view_no_new_permission(app, db):
    from app.navigation import NAV_SECTIONS
    entry = next(
        item for section in NAV_SECTIONS for item in section["items"]
        if item["label"] == "Connection Patterns"
    )
    assert entry["permission"] == "audit.view"


def test_sidebar_html_hides_link_for_viewer(app, db, client_as):
    """Split into its own test function (not combined with the admin
    case below) -- comparing two different client_as() role logins
    within one test function leaks the first login's resolved
    current_user into the second's response due to a pre-existing
    g/session-sharing artifact in this test harness (see the Phase 6c
    engagement notes for the same issue found and worked around the same
    way in the RBAC test suite)."""
    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/")
    assert b"Connection Patterns" not in rv.data


def test_sidebar_html_shows_link_for_admin(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/")
    assert b"Connection Patterns" in rv.data


def test_hidden_nav_entry_route_is_still_backend_protected(app, db, client_as):
    """Same proof pattern as tests/test_navigation.py's own equivalent
    test -- a hidden sidebar link is presentation only; the route itself
    is the real boundary."""
    viewer = client_as(ToolRole.VIEWER)
    rv = viewer.get("/")
    assert b"Connection Patterns" not in rv.data
    rv = viewer.get("/admin/connection-patterns/")
    assert rv.status_code == 302
    assert "/login" not in rv.headers["Location"]


# ── XSS / safe rendering ──────────────────────────────────────────────

def test_malicious_server_name_is_escaped_in_rendered_dropdown(app, db, client_as):
    malicious_name = "<img src=x onerror=alert(1)>-server"
    with app.app_context():
        _make_server(name=malicious_name)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    html = rv.get_data(as_text=True)
    assert "<img src=x onerror=alert(1)>" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


# ── Filter dropdown population / project-server isolation ────────────

def test_project_and_server_dropdowns_are_populated(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="dropdown-test-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    html = rv.get_data(as_text=True)
    assert "dropdown-test-server" in html
    assert f'value="{server_id}"' in html


def test_filters_preselected_from_query_string(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="preselect-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/?server_id={server_id}&engine=mysql&hours=168")
    html = rv.get_data(as_text=True)
    assert f'data-server-id="{server_id}"' in html
    assert 'data-engine="mysql"' in html
    assert 'data-hours="168"' in html


# ── Regression ────────────────────────────────────────────────────────

def test_audit_viewer_unaffected_by_batch_b(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/audit-log/")
    assert rv.status_code == 200
