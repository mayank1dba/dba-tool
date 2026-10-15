"""
RBAC V2 Phase 5 — presentation-only metadata for the Roles & Permissions
management page (app/modules/admin/routes.py::roles(),
app/templates/admin/roles.html).

Every permission key referenced below already exists in
app/rbac_v2_seed.py's catalog — nothing here invents a new permission or
changes what any key grants. This module only supplies human-friendly
module labels/icons/ordering (matching the sidebar's own grouping in
app/navigation.py where a module has a nav entry) and a short action
label derived from each permission key's own suffix, purely so the matrix
reads as "Servers — Delete" instead of a bare "servers.delete".
"""

# (module field on Permission, display label, icon) — in the same order
# the user asked the matrix to present modules.
MODULE_ORDER = [
    ("dashboard", "Dashboard", "ti ti-layout-dashboard"),
    ("projects", "Projects", "ti ti-folder"),
    ("servers", "Servers", "ti ti-server"),
    ("health", "Health", "ti ti-heartbeat"),
    ("replication", "Replication", "ti ti-git-branch"),
    ("storage", "Storage & Growth", "ti ti-database-export"),
    ("slow_queries", "Slow Queries", "ti ti-clock-exclamation"),
    ("query_monitor", "Runtime Queries", "ti ti-activity"),
    ("pmm", "PMM", "ti ti-chart-infographic"),
    ("slow_log", "Log Analyzer", "ti ti-file-search"),
    ("slow_log_insights", "Slow Log Insights", "ti ti-microscope"),
    ("log_manual", "Log Insight Manually", "ti ti-flask"),
    ("schema_diff", "Schema Diff", "ti ti-git-compare"),
    ("service_management", "Service Management", "ti ti-list-details"),
    ("index_impact", "Index Impact Tester", "ti ti-test-pipe"),
    ("users_privileges", "Users & Privileges", "ti ti-users"),
    ("rbac", "RBAC", "ti ti-shield-lock"),
    ("settings", "Settings", "ti ti-settings"),
    ("audit", "Audit History", "ti ti-history"),
]

# Permission-key suffix -> short action label. Covers every suffix
# actually present in app/rbac_v2_seed.py's PERMISSIONS list — nothing
# invented. A suffix not in this map falls back to a title-cased version
# of itself (see action_label()), so a future catalog addition degrades
# gracefully instead of raising.
ACTION_LABELS = {
    "view": "View",
    "create": "Create",
    "edit": "Edit",
    "delete": "Delete",
    "export": "Export",
    "export_credentials": "Export Credentials",
    "run": "Run",
    "process": "Process",
    "explain": "Explain",
    "kill": "Kill",
    "manage": "Manage",
    "manage_targets": "Manage Targets",
    "test_connection": "Test Connection",
}

# Risk level -> badge CSS class, matching this app's existing
# dba-badge-{r,a,b,g} convention (red/amber/blue/green — see
# app/static/css/custom.css, already used throughout the app for
# severity/status indicators).
RISK_BADGE_CLASS = {
    "CRITICAL": "dba-badge-r",
    "HIGH": "dba-badge-a",
    "MEDIUM": "dba-badge-b",
    "LOW": "",
}


def action_label(permission_key: str) -> str:
    """'servers.export_credentials' -> 'Export Credentials'."""
    suffix = permission_key.split(".", 1)[1] if "." in permission_key else permission_key
    return ACTION_LABELS.get(suffix, suffix.replace("_", " ").title())
