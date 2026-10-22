"""
RBAC V2 Phase 2 — idempotent schema + seed data for Role/Permission/
RolePermission, plus the tool_users.role_id backfill.

Entry point: run `python init_rbac_v2.py` once after deploying this
change set (same "one-time setup script" shape as init_db.py). Safe to
run again any number of times — every step here is a no-op if its target
state already exists, specifically so repeated runs (including an
operator re-running it by hand, or a re-deploy) can never create
duplicate roles, duplicate permissions, duplicate role_permissions
grants, or corrupt an already-backfilled role_id.

Deliberately NOT wired into create_app()'s automatic startup path.
Concurrently starting multiple gunicorn workers (this app runs
`gunicorn -w 4`, per CLAUDE.md) each independently racing to ALTER TABLE
/ seed rows the first moment the app boots on a fresh deploy is exactly
the class of bug a deliberate, single, operator-run step avoids — same
reasoning as init_db.py already being a separate manual script, not
app-boot-time magic.

Nothing in here changes how any existing route authorizes a request —
see app/models/rbac.py's module docstring.
"""

import logging

from sqlalchemy import inspect, text

from app.extensions import db
from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolUser

logger = logging.getLogger(__name__)


# ── 1. System roles ──────────────────────────────────────────────────────

SYSTEM_ROLES = [
    # key,        display_name, description
    ("admin", "Admin",
     "Full access, including RBAC and settings administration. Always "
     "implicitly has every permission - see Role.has_permission()."),
    ("dba", "DBA",
     "All monitoring plus kill/explain queries and destructive "
     "maintenance actions. No RBAC/settings administration."),
    ("readonly", "Read-only",
     "Full diagnostic/observability access, including non-mutating "
     "analysis actions (EXPLAIN, connection tests, schema diff, report "
     "exports). No Project/Server mutation, no credential changes, no "
     "kill queries, no DDL/DML, no RBAC/settings administration."),
    ("viewer", "Viewer",
     "Dashboard and baseline monitoring views only (Health, Replication, "
     "Storage, PMM, Query Monitor status) - no diagnostic actions, "
     "exports, or any module beyond passive status checks."),
]


# ── 2. Permission catalog (Phase 1 report, sections G/H — source of truth) ─

PERMISSIONS = [
    # key, module, action, risk_level, description
    ("dashboard.view", "dashboard", "VIEW", "LOW",
     "View the dashboard landing page."),

    ("projects.view", "projects", "VIEW", "LOW", "View the project list."),
    ("projects.create", "projects", "CREATE", "MEDIUM", "Create a new project."),
    ("projects.edit", "projects", "MODIFY", "MEDIUM", "Edit an existing project."),
    ("projects.delete", "projects", "DELETE", "HIGH", "Delete a project."),

    ("servers.view", "servers", "VIEW", "LOW", "View the server list/detail pages."),
    ("servers.create", "servers", "CREATE", "MEDIUM", "Register a new monitored server."),
    ("servers.edit", "servers", "MODIFY", "MEDIUM",
     "Edit a monitored server's connection details/credentials."),
    ("servers.delete", "servers", "DELETE", "HIGH", "Delete a monitored server."),
    ("servers.export_credentials", "servers", "EXECUTE", "HIGH",
     "Download a server's decrypted connection password (Schema Diff config export)."),

    ("health.view", "health", "VIEW", "LOW", "Run/view Health checks."),
    ("replication.view", "replication", "VIEW", "LOW", "Run/view Replication checks."),

    ("pmm.view", "pmm", "VIEW", "LOW",
     "View PMM-sourced metrics (dashboard KPIs, server-detail sparklines) "
     "and trigger the PMM cache-clear action - read-only against PMM "
     "itself; added in Phase 3C mirroring the module's existing "
     "login_required-only (any logged-in role) access exactly."),

    ("storage.view", "storage", "VIEW", "LOW", "View Storage & Growth data."),
    ("storage.export", "storage", "EXECUTE", "LOW", "Export Storage & Growth data as CSV."),

    ("slow_queries.view", "slow_queries", "VIEW", "LOW", "View Slow Queries analysis."),

    ("query_monitor.view", "query_monitor", "VIEW", "LOW",
     "View Runtime Queries / run bulk preview."),
    ("query_monitor.explain", "query_monitor", "EXECUTE", "MEDIUM",
     "Run EXPLAIN/EXPLAIN ANALYZE on a running query."),
    ("query_monitor.kill", "query_monitor", "EXECUTE", "CRITICAL",
     "Kill a query or connection (single or bulk)."),

    ("slow_log.view", "slow_log", "VIEW", "LOW",
     "Use the Log Analyzer SSH wizard's read-only steps "
     "(test/detect/estimate/status/results/export/cleanup)."),
    ("slow_log.process", "slow_log", "EXECUTE", "HIGH",
     "Run the Log Analyzer's remote filter+SFTP job (Step 4)."),

    ("slow_log_insights.view", "slow_log_insights", "VIEW", "LOW",
     "Use Slow Log Insights (push-based log browsing/parsing) - "
     "single-tier, per Phase 1's approved recommendation."),

    ("log_manual.view", "log_manual", "VIEW", "LOW",
     "Use Log Insight Manually (on-demand local log parsing) - "
     "single-tier, per Phase 1's approved recommendation."),

    ("schema_diff.view", "schema_diff", "VIEW", "LOW", "View Schema Diff."),
    ("schema_diff.run", "schema_diff", "EXECUTE", "MEDIUM", "Run a schema comparison."),
    ("schema_diff.export", "schema_diff", "EXECUTE", "LOW", "Export a schema comparison result."),

    ("service_management.view", "service_management", "VIEW", "LOW",
     "View the local service catalog (metadata only - no real DB service control)."),
    ("service_management.manage", "service_management", "ADMINISTER", "LOW",
     "Create/edit/delete/toggle local service catalog entries."),

    ("index_impact.view", "index_impact", "VIEW", "LOW",
     "View Index Impact Tester targets/runs."),
    ("index_impact.manage_targets", "index_impact", "ADMINISTER", "HIGH",
     "Register/delete Index Impact Tester load-test server targets."),
    ("index_impact.test_connection", "index_impact", "EXECUTE", "MEDIUM",
     "Test connectivity / read schema from a registered load-test target."),
    ("index_impact.run", "index_impact", "EXECUTE", "CRITICAL",
     "Start/abort an index-impact load test run (creates a real index, "
     "runs a real DML workload)."),
    ("index_impact.export", "index_impact", "EXECUTE", "MEDIUM",
     "Export or email a load-test run report."),

    ("users_privileges.view", "users_privileges", "VIEW", "LOW",
     "View monitored-database account/privilege reports (unrelated to ToolUser RBAC)."),

    ("rbac.view", "rbac", "VIEW", "MEDIUM", "View ToolUser accounts and role assignments."),
    ("rbac.manage", "rbac", "ADMINISTER", "HIGH",
     "Create/edit/delete ToolUser accounts and manage role assignments."),

    ("settings.manage", "settings", "ADMINISTER", "MEDIUM",
     "Configure the Outbound Email integration and other tool-wide settings."),

    ("audit.view", "audit", "VIEW", "MEDIUM",
     "View the Audit History log (authentication, RBAC, and administrative events)."),
    ("audit.export", "audit", "EXECUTE", "HIGH",
     "Export Audit History as CSV - bulk extraction of security event history leaving the system."),

    ("connection_ip.view", "connection_ip", "VIEW", "MEDIUM",
     "View Client IP Connection Analysis history/trends (Stage 1) - client IPs observed "
     "connecting to monitored database servers are customer-network-identifying data, "
     "gated separately from audit.view/health.view by design; deliberately NOT granted to "
     "any existing non-admin role by default (viewer/readonly/dba) - an explicit, separate "
     "grant decision for whichever role(s) should see it."),
]


# ── 3. Role contract (System Role Semantics & Least-Privilege Audit) ──────
#
# This used to mirror ACTUAL pre-RBAC route behavior verbatim (including a
# block of permissions a two-phase audit later confirmed was unintended
# backward-compatibility residue, not design — VIEWER/READONLY could
# create/edit/delete Projects and Servers, and reach Index Impact Tester's
# test-connection/export, purely because those routes had no gate beyond
# @login_required before permission_required() existed). That residue has
# been removed below following the audit's approved role contract — this
# IS now a deliberate policy decision, not a behavior mirror.
#
# Each role's list is written out individually, in full — no shared base
# list, no slashes/wildcards — so the canonical set for each role is
# unambiguous at a glance and a future edit to one role can never silently
# change another's grants via a shared constant.

ROLE_PERMISSIONS = {
    # Viewer — monitoring/observation only. Every permission here is a
    # baseline "click-to-check" status view (CLAUDE.md's documented
    # pattern); none is a discretionary diagnostic, export, credential, or
    # mutating action. Zero overlap with any CRUD/execute/admin permission.
    "viewer": [
        "dashboard.view",
        "projects.view",
        "servers.view",
        "health.view",
        "replication.view",
        "pmm.view",
        "storage.view",
        "slow_queries.view",
        "query_monitor.view",
    ],

    # Read-only — full diagnostic/observability access across every
    # module, including genuinely non-mutating analysis actions
    # (query_monitor.explain, index_impact.test_connection, schema_diff.run
    # — each verified by direct route inspection to never write to or
    # mutate a customer database/server) and exports of already-generated
    # report data that expose no credentials. Zero Project/Server
    # inventory mutation, zero credential modification/export, zero kill,
    # zero DDL/DML, zero RBAC/settings administration.
    "readonly": [
        "dashboard.view",
        "projects.view",
        "servers.view",
        "health.view",
        "replication.view",
        "pmm.view",
        "storage.view",
        "storage.export",
        "slow_queries.view",
        "query_monitor.view",
        "query_monitor.explain",
        "slow_log.view",
        "slow_log_insights.view",
        "log_manual.view",
        "schema_diff.view",
        "schema_diff.run",
        "schema_diff.export",
        "service_management.view",
        "index_impact.view",
        "index_impact.test_connection",
        "index_impact.export",
        "users_privileges.view",
    ],

    # DBA — full operational capability: everything Read-only has, plus
    # every action that genuinely mutates a customer database/server
    # (kill, slow-log processing, Index Impact DDL/DML), inventory
    # mutation (Projects/Servers/Services/Index-Impact-targets, including
    # credential set/export), and query EXPLAIN. No RBAC/settings
    # administration.
    "dba": [
        "dashboard.view",
        "projects.view", "projects.create", "projects.edit", "projects.delete",
        "servers.view", "servers.create", "servers.edit", "servers.delete",
        "servers.export_credentials",
        "health.view",
        "replication.view",
        "pmm.view",
        "storage.view", "storage.export",
        "slow_queries.view",
        "query_monitor.view", "query_monitor.explain", "query_monitor.kill",
        "slow_log.view", "slow_log.process",
        "slow_log_insights.view",
        "log_manual.view",
        "schema_diff.view", "schema_diff.run", "schema_diff.export",
        "service_management.view", "service_management.manage",
        "index_impact.view", "index_impact.manage_targets",
        "index_impact.test_connection", "index_impact.run", "index_impact.export",
        "users_privileges.view",
    ],

    # Admin — explicit full grant for UI/reporting display only (e.g. the
    # Roles & Permissions matrix view) — Role.has_permission() NEVER
    # actually consults these rows for the real "admin" system role; its
    # is_system+key=="admin" shortcut always returns True first. See
    # app/models/rbac.py. Left as the full catalog, unchanged — Admin is
    # not being converted to a row-driven role as part of this contract.
    "admin": [p[0] for p in PERMISSIONS],
}


# ── Idempotent get-or-create helpers ────────────────────────────────────

def _get_or_create_role(key, display_name, description):
    role = Role.query.filter_by(key=key).first()
    if role:
        return role, False
    role = Role(key=key, display_name=display_name, description=description,
               is_system=True, is_active=True)
    db.session.add(role)
    db.session.flush()
    return role, True


def _get_or_create_permission(key, module, action, risk_level, description):
    perm = Permission.query.filter_by(key=key).first()
    if perm:
        return perm, False
    perm = Permission(key=key, module=module, action=action,
                      risk_level=risk_level, description=description)
    db.session.add(perm)
    db.session.flush()
    return perm, True


def _get_or_create_grant(role, permission):
    existing = RolePermission.query.filter_by(role_id=role.id, permission_id=permission.id).first()
    if existing:
        return existing, False
    grant = RolePermission(role_id=role.id, permission_id=permission.id)
    db.session.add(grant)
    db.session.flush()
    return grant, True


def _add_role_id_column_if_missing(engine) -> bool:
    """
    db.create_all() only creates missing TABLES, never ALTERs an
    already-existing one — so on a real deployment's pre-existing
    tool_users table, this explicit ALTER is the only way role_id gets
    added. Idempotent via the column-existence check; safe to call
    repeatedly. No-ops entirely for a brand-new database, where
    create_all() already included role_id in tool_users' initial
    CREATE TABLE (it's part of the ToolUser model now).
    """
    inspector = inspect(engine)
    existing_cols = {c["name"] for c in inspector.get_columns("tool_users")}
    if "role_id" in existing_cols:
        return False
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE tool_users ADD COLUMN role_id INTEGER"))
        try:
            conn.execute(text(
                "ALTER TABLE tool_users ADD CONSTRAINT fk_tool_users_role_id "
                "FOREIGN KEY (role_id) REFERENCES roles (id)"
            ))
        except Exception as exc:  # noqa: BLE001 — engine/version-specific DDL syntax differences
            logger.warning(
                "tool_users.role_id column added, but its FK constraint could "
                "not be added automatically (%s). The column itself is fully "
                "usable; add the constraint by hand if your engine needs "
                "different syntax.", exc,
            )
    return True


def seed_rbac_v2(app) -> dict:
    """
    Idempotent. Safe to call any number of times, including against a
    database that already has some or all of this data from a prior run.
    Returns a summary dict (counts of what was actually created vs.
    already present) for reporting.
    """
    summary = {
        "role_id_column_added": False,
        "roles_created": 0, "roles_existing": 0,
        "permissions_created": 0, "permissions_existing": 0,
        "grants_created": 0, "grants_existing": 0,
        "users_backfilled": 0, "users_already_backfilled": 0,
        "users_unmapped": [],
    }

    with app.app_context():
        db.create_all()  # new tables only — never touches an existing one

        summary["role_id_column_added"] = _add_role_id_column_if_missing(db.engine)

        roles_by_key = {}
        for key, display_name, description in SYSTEM_ROLES:
            role, created = _get_or_create_role(key, display_name, description)
            roles_by_key[key] = role
            summary["roles_created" if created else "roles_existing"] += 1
        db.session.commit()

        permissions_by_key = {}
        for key, module, action, risk_level, description in PERMISSIONS:
            perm, created = _get_or_create_permission(key, module, action, risk_level, description)
            permissions_by_key[key] = perm
            summary["permissions_created" if created else "permissions_existing"] += 1
        db.session.commit()

        for role_key, permission_keys in ROLE_PERMISSIONS.items():
            role = roles_by_key[role_key]
            for pkey in permission_keys:
                _, created = _get_or_create_grant(role, permissions_by_key[pkey])
                summary["grants_created" if created else "grants_existing"] += 1
        db.session.commit()

        # Backfill: only ever touches rows where role_id IS NULL, so a
        # re-run never overwrites a value this script (or anything else)
        # already set.
        for user in ToolUser.query.filter_by(role_id=None).all():
            role_key = user.role.value if hasattr(user.role, "value") else user.role
            role = roles_by_key.get(role_key)
            if role is None:
                summary["users_unmapped"].append(user.username)
                continue
            user.role_id = role.id
            summary["users_backfilled"] += 1
        db.session.commit()

        summary["users_already_backfilled"] = (
            ToolUser.query.filter(ToolUser.role_id.isnot(None)).count()
            - summary["users_backfilled"]
        )

    return summary
