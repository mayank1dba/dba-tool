"""
RBAC V2 Phase 4 — dynamic sidebar navigation tests.

These test PRESENTATION only (which links render) — the separate,
authoritative security boundary (route-level permission_required()) is
already proven by the Phase 3A/3B/3C test suites and is re-confirmed here
only once, directly, to prove hiding a link is never a substitute for it
(test_hidden_item_route_is_still_backend_protected).
"""

import html
import re

import pytest

from app.extensions import db as _db
from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolRole, ToolUser
from app.navigation import NAV_SECTIONS, visible_nav_sections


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


def _rendered_labels(page_html: str) -> list[str]:
    """Extracts every sidebar link/placeholder label (real or disabled) from
    a rendered page's sidebar, in document order."""
    return [html.unescape(m.strip()) for m in re.findall(
        r'dba-side-link[^>]*>\s*<i[^>]*></i>\s*([^<]+?)\s*(?:<)', page_html)]


def _section_titles(page_html: str) -> list[str]:
    return [html.unescape(t) for t in re.findall(r'dba-side-group">([^<]+)</div>', page_html)]


ALL_PERMISSION_GATED_LABELS = [
    item["label"]
    for section in NAV_SECTIONS
    for item in section["items"]
    if item.get("permission")
]


# ── 1. ADMIN sees every implemented menu item ───────────────────────────

def test_admin_sees_all_implemented_menu_items(app, db):
    client = _login(app, db, "admin_nav", ToolRole.ADMIN)
    html = client.get("/").get_data(as_text=True)
    labels = _rendered_labels(html)
    for label in ALL_PERMISSION_GATED_LABELS:
        assert label in labels, f"ADMIN should see {label!r} but it's missing"
    # Self-service and disabled placeholders too.
    assert "Settings" in labels
    assert "Alerts" in labels
    assert "Backup" in labels
    assert "Logs" in labels


# ── 2. Custom "Intern" role sees exactly its granted links ──────────────

INTERN_GRANTS = [
    "dashboard.view", "health.view", "replication.view",
    "storage.view", "slow_queries.view", "servers.view",
]
INTERN_EXPECTED_VISIBLE = ["Dashboard", "Health", "Replication", "Storage & Growth",
                           "Slow Queries", "Servers"]
INTERN_EXPECTED_HIDDEN = ["Projects", "Runtime Queries", "Schema Diff",
                          "Service Management", "Index Impact Tester",
                          "Users & Privileges", "Tool Users", "Roles & Permissions",
                          "Log Analyzer", "Slow Log Insights", "Log Insight Manually"]


@pytest.fixture()
def intern_role(app, db):
    return _make_custom_role(db, "intern-nav-role", "Intern", INTERN_GRANTS)


def test_intern_role_sees_exactly_its_granted_links(app, db, intern_role):
    client = _login_with_custom_role(app, db, "intern_nav_user", intern_role)
    html = client.get("/").get_data(as_text=True)
    labels = _rendered_labels(html)

    for label in INTERN_EXPECTED_VISIBLE:
        assert label in labels, f"Intern should see {label!r}"
    for label in INTERN_EXPECTED_HIDDEN:
        assert label not in labels, f"Intern should NOT see {label!r}"
    # Legitimate self-service navigation remains.
    assert "Settings" in labels


# ── 3/4. Granting/revoking a permission changes the menu without relogin ─

def test_granting_permission_shows_nav_item_without_relogin(app, db):
    role = _make_custom_role(db, "grant-probe-role", "Grant Probe", ["dashboard.view"])
    client = _login_with_custom_role(app, db, "grant_probe_user", role)

    # Dashboard itself is reachable (dashboard.view granted); confirm
    # Health is NOT yet in the sidebar.
    html = client.get("/").get_data(as_text=True)
    assert "Health" not in _rendered_labels(html)

    health_perm = Permission.query.filter_by(key="health.view").first()
    _db.session.add(RolePermission(role_id=role.id, permission_id=health_perm.id))
    _db.session.commit()

    html_after = client.get("/").get_data(as_text=True)
    assert "Health" in _rendered_labels(html_after)


def test_revoking_permission_hides_nav_item_without_relogin(app, db):
    role = _make_custom_role(db, "revoke-probe-role-nav", "Revoke Probe",
                              ["dashboard.view", "health.view"])
    client = _login_with_custom_role(app, db, "revoke_probe_nav_user", role)

    html = client.get("/").get_data(as_text=True)
    assert "Health" in _rendered_labels(html)

    rp = RolePermission.query.filter_by(role_id=role.id, permission_id=(
        Permission.query.filter_by(key="health.view").first().id
    )).first()
    _db.session.delete(rp)
    _db.session.commit()

    html_after = client.get("/").get_data(as_text=True)
    assert "Health" not in _rendered_labels(html_after)


# ── 5. Empty section headings disappear ─────────────────────────────────

def test_empty_section_heading_disappears(app, db):
    # A role with literally zero module permissions can't open any
    # permission-gated page (including Dashboard itself), so the sidebar
    # is observed via /settings/ — self-service, login_required only,
    # reachable by anyone authenticated regardless of granted permissions.
    # Inventory (Projects/Servers only, no self-service/disabled items)
    # must vanish entirely since neither permission is granted.
    role = _make_custom_role(db, "empty-sections-role", "Empty Sections", [])
    client = _login_with_custom_role(app, db, "empty_sections_user", role)
    page_html = client.get("/settings/").get_data(as_text=True)
    titles = _section_titles(page_html)
    assert "Inventory" not in titles


def test_section_with_only_disabled_or_self_service_items_still_shows(app, db):
    role = _make_custom_role(db, "overview-only-role", "Overview Only", [])
    client = _login_with_custom_role(app, db, "overview_only_user", role)
    page_html = client.get("/settings/").get_data(as_text=True)
    titles = _section_titles(page_html)
    # Overview has the unconditional Alerts placeholder; Administration
    # has the self-service Settings link — both must still render.
    assert "Overview" in titles
    assert "Administration" in titles


# ── 6. Manually requesting a hidden module URL is still denied ──────────

def test_hidden_item_route_is_still_backend_protected(app, db):
    role = _make_custom_role(db, "hidden-route-probe", "Hidden Route Probe", ["dashboard.view"])
    client = _login_with_custom_role(app, db, "hidden_route_user", role)

    html = client.get("/").get_data(as_text=True)
    assert "Health" not in _rendered_labels(html)  # hidden from the sidebar

    # ...but the route itself still enforces permission_required("health.view")
    # regardless of what the sidebar shows.
    resp = client.get("/health/", follow_redirects=False)
    assert resp.status_code == 302


# ── 7. Sidebar visibility never grants backend access (converse of #6) ──

def test_admin_sidebar_shows_rbac_link(app, db):
    admin_client = _login(app, db, "admin_sidebar_probe", ToolRole.ADMIN)
    labels = _rendered_labels(admin_client.get("/").get_data(as_text=True))
    assert "Tool Users" in labels
    assert "Roles & Permissions" in labels


def test_viewer_sidebar_hides_rbac_link_and_route_stays_protected(app, db):
    # Deliberately its own test function, not combined with the ADMIN case
    # above: Flask-Login caches the loaded user on the ambient app context
    # tests/conftest.py's `app` fixture keeps pushed for the whole test,
    # so two different logged-in clients in ONE test function can observe
    # each other's cached identity — a test-harness artifact (see the
    # identical note in tests/test_rbac_v2_phase3b_migration.py).
    viewer_client = _login(app, db, "viewer_sidebar_probe", ToolRole.VIEWER)
    labels = _rendered_labels(viewer_client.get("/").get_data(as_text=True))
    assert "Tool Users" not in labels
    assert "Roles & Permissions" not in labels
    resp = viewer_client.get("/admin/users", follow_redirects=False)
    assert resp.status_code == 302


# ── Active-menu highlighting still works ─────────────────────────────────

def test_active_highlighting_still_works(app, db):
    client = _login(app, db, "active_highlight_user", ToolRole.ADMIN)
    html = client.get("/health/").get_data(as_text=True)
    assert re.search(r'dba-side-link active"[^>]*>\s*<i class="ti ti-heartbeat"', html) \
        or 'class="dba-side-link active"' in html


def _active_label(html):
    """Returns the label of whichever sidebar link currently carries the
    'active' class, or None if none does."""
    m = re.search(
        r'<a [^>]*class="dba-side-link active"[^>]*>\s*<i[^>]*></i>\s*([^<\n]+)',
        html,
    )
    return m.group(1).strip() if m else None


def test_tool_users_and_roles_permissions_highlight_independently(app, db):
    """The admin blueprint now backs two distinct nav items -- each must
    highlight only on its own page, not both at once (the pre-split
    blueprint-wide match would have lit up both simultaneously)."""
    client = _login(app, db, "admin_highlight_split_user", ToolRole.ADMIN)

    users_html = client.get("/admin/users").get_data(as_text=True)
    assert _active_label(users_html) == "Tool Users"

    roles_html = client.get("/admin/roles").get_data(as_text=True)
    assert _active_label(roles_html) == "Roles &amp; Permissions"


def test_tool_users_stays_active_on_sub_pages(app, db):
    """/admin/users/new shares the admin blueprint with /admin/roles --
    the active_prefix match (not a bare blueprint match) must still
    resolve to 'Tool Users' here, not 'Roles & Permissions'."""
    client = _login(app, db, "admin_highlight_subpage_user", ToolRole.ADMIN)
    html = client.get("/admin/users/new").get_data(as_text=True)
    assert _active_label(html) == "Tool Users"
