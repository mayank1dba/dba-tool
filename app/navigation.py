"""
Centralized sidebar navigation descriptor — RBAC V2 Phase 4.

Single source of truth for every sidebar item: label, icon, endpoint, and
the exact RBAC V2 permission key required to see it. Every permission key
below is taken directly from the already-approved Phase 1 catalog (see
app/rbac_v2_seed.py) — none is invented here.

IMPORTANT — this module is PRESENTATION ONLY. Hiding or showing a sidebar
link never grants or denies anything: the real, only security boundary is
each route's own permission_required()/login_required decorator
(app/auth.py). A user who cannot see a link here can still be blocked by
its route if they type the URL directly, call the API, or submit a POST —
and conversely, nothing here is ever a substitute for that route-level
enforcement. See tests/test_navigation.py's
test_hidden_item_route_is_still_backend_protected for a direct proof.

Three kinds of item:
  - permission-gated ("permission": "<catalog key>") — visible only when
    current_user.has_permission(permission) is True.
  - self-service ("self_service": True, "permission": None) — visible to
    any authenticated user regardless of permissions. Settings is the one
    example: it holds personal theme/contrast preferences every user may
    change, in addition to the separately-gated (settings.manage)
    Outbound Email admin section rendered conditionally inside that same
    page — the page link itself must never be hidden behind a permission.
  - disabled placeholder ("disabled": True, "permission": None) — a
    feature that does not exist yet (Alerts, Backup, Logs). Always
    rendered, unconditionally, exactly as it was before this phase: there
    is no real route or permission behind it to gate on.

Active-link highlighting: base.html's sidebar defaults to matching on
`request.blueprint` (one highlighted link per blueprint) — correct as
long as a blueprint maps to exactly one nav item. The `admin` blueprint
now backs two distinct items (Tool Users, Roles & Permissions), so both
carry an explicit "active_prefix" (a request.path prefix) instead; the
template checks that first and only falls back to the blueprint check
when an item has no "active_prefix" of its own.
"""

NAV_SECTIONS = [
    {
        "title": "Overview",
        "items": [
            {"label": "Dashboard", "icon": "ti ti-layout-dashboard",
             "endpoint": "dashboard.index", "permission": "dashboard.view"},
            {"label": "Alerts", "icon": "ti ti-bell",
             "endpoint": None, "permission": None, "disabled": True},
        ],
    },
    {
        "title": "Inventory",
        "items": [
            {"label": "Projects", "icon": "ti ti-folder",
             "endpoint": "projects.list_projects", "permission": "projects.view"},
            {"label": "Servers", "icon": "ti ti-server",
             "endpoint": "servers.list_servers", "permission": "servers.view"},
        ],
    },
    {
        "title": "Monitoring",
        "items": [
            {"label": "Health", "icon": "ti ti-heartbeat",
             "endpoint": "health.index", "permission": "health.view"},
            {"label": "Replication", "icon": "ti ti-git-branch",
             "endpoint": "replication.index", "permission": "replication.view"},
            {"label": "Storage & Growth", "icon": "ti ti-database-export",
             "endpoint": "storage.index", "permission": "storage.view"},
            {"label": "Slow Queries", "icon": "ti ti-clock-exclamation",
             "endpoint": "slow_queries.index", "permission": "slow_queries.view"},
            {"label": "Runtime Queries", "icon": "ti ti-activity",
             "endpoint": "query_monitor.index", "permission": "query_monitor.view"},
        ],
    },
    {
        "title": "Management",
        "items": [
            {"label": "Log Analyzer", "icon": "ti ti-file-search",
             "endpoint": "slow_log.index", "permission": "slow_log.view"},
            {"label": "Slow Log Insights", "icon": "ti ti-microscope",
             "endpoint": "slow_log_insights.index", "permission": "slow_log_insights.view"},
            {"label": "Log Insight Manually", "icon": "ti ti-flask",
             "endpoint": "log_manual.index", "permission": "log_manual.view"},
            {"label": "Schema Diff", "icon": "ti ti-git-compare",
             "endpoint": "schema_diff.index", "permission": "schema_diff.view"},
            {"label": "Service Management", "icon": "ti ti-list-details",
             "endpoint": "service_management.list_services", "permission": "service_management.view"},
            {"label": "Index Impact Tester", "icon": "ti ti-test-pipe",
             "endpoint": "index_tester.index", "permission": "index_impact.view"},
            {"label": "Backup", "icon": "ti ti-device-floppy",
             "endpoint": None, "permission": None, "disabled": True},
            {"label": "Users & Privileges", "icon": "ti ti-users",
             "endpoint": "users.index", "permission": "users_privileges.view"},
            {"label": "Logs", "icon": "ti ti-file-text",
             "endpoint": None, "permission": None, "disabled": True},
        ],
    },
    {
        "title": "Administration",
        "items": [
            {"label": "Tool Users", "icon": "ti ti-users-group",
             "endpoint": "admin.list_users", "permission": "rbac.view",
             "active_prefix": "/admin/users"},
            {"label": "Roles & Permissions", "icon": "ti ti-shield-lock",
             "endpoint": "admin.roles", "permission": "rbac.view",
             "active_prefix": "/admin/roles"},
            {"label": "Audit History", "icon": "ti ti-history",
             "endpoint": "audit_viewer.index", "permission": "audit.view",
             "active_prefix": "/admin/audit-log"},
            {"label": "Connection Patterns", "icon": "ti ti-chart-dots",
             "endpoint": "connection_patterns.index", "permission": "audit.view",
             "active_prefix": "/admin/connection-patterns"},
            {"label": "Settings", "icon": "ti ti-settings",
             "endpoint": "settings.index", "permission": None, "self_service": True},
        ],
    },
]

# PMM is deliberately absent: it has no sidebar entry today (consumed as
# an API feeding Dashboard/Health/Servers-detail sparklines, not its own
# page), so there is nothing to add here — per the Phase 4 instruction,
# "PMM if/where exposed -> pmm.view" does not apply.


def visible_nav_sections(user) -> list[dict]:
    """
    Filters NAV_SECTIONS down to what `user` should actually see right
    now. Always re-evaluated per request from `user` (current_user) —
    nothing here is cached in the session, so a permission/role change
    takes effect on the user's very next request, same freshness
    guarantee as has_permission() itself.

    A section is included only if at least one of its items is visible
    (disabled placeholders count as visible, since they render
    unconditionally — see module docstring).
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return []

    sections = []
    for section in NAV_SECTIONS:
        visible_items = []
        for item in section["items"]:
            if item.get("disabled"):
                visible_items.append(item)
            elif item.get("self_service"):
                visible_items.append(item)
            elif item.get("permission") and user.has_permission(item["permission"]):
                visible_items.append(item)
        if visible_items:
            sections.append({"title": section["title"], "items": visible_items})
    return sections
