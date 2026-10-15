"""
Audit event taxonomy — the full catalog of recognized event_type strings,
grouped by reliability tier.

Reliability tiers (see app/services/audit_service.py for exactly how
each is written and how a write failure is handled):

  security_critical — authentication events and RBAC/permission
    mutations. Split further, at the service-function level (not here),
    into "has a coupled business mutation to fail closed with"
    (RBAC changes, login success — use record_security_critical_event())
    vs. "standalone, must never block the user-facing flow"
    (login failure, logout — use record_standalone_security_event()).

  administrative — mutating DBA operations (Project/Server/Service CRUD,
    query kill, slow-log processing, Index Impact Tester runs, outbound
    connection-attempt telemetry). Best-effort: the business action must
    never fail because its audit row failed to write, but a failure here
    is always logged at ERROR, never silently discarded.

  operational — low-stakes, diagnostic-value-only events (viewing or
    exporting the audit log itself). Best-effort, failures logged at
    WARNING.

Adding a new event type means adding it to exactly one of the three sets
below — tier_for_event() raises ValueError for anything not listed here,
so a typo'd or forgotten event_type is a loud programming error at the
call site, never a silent fallback to some default tier.
"""

SECURITY_CRITICAL_EVENTS = frozenset({
    "auth.login.success",
    "auth.login.failure",
    "auth.logout",
    "auth.password_reset.requested",
    "auth.password_reset.completed",
    "auth.password_changed",
    "rbac.user.created",
    "rbac.user.edited",
    "rbac.user.deleted",
    "rbac.user.role_changed",
    "rbac.role.created",
    "rbac.role.edited",
    "rbac.role.deleted",
    "rbac.role.permissions_changed",
    "server.credentials_exported",
    "settings.email_changed",
    # A logged-in user hitting permission_required() for one of a small
    # set of security-sensitive permission keys (RBAC management,
    # settings) and being denied -- see app/auth.py::permission_required().
    # Deliberately NOT raised for every denied permission in the app (that
    # would be noise-level, not security-signal-level); scoped to the keys
    # an attacker/insider would specifically probe to escalate privilege.
    "rbac.unauthorized_attempt",
    # Phase 6a -- system-generated detection alerts over Category A
    # (DBA_TOOL's own login history) ONLY. Deliberately named
    # auth_pattern.* (never connection_pattern.*) so these can never be
    # confused with a future Category B (DBA_TOOL -> customer-database
    # connection) detector -- see app/services/auth_pattern_detection.py.
    "auth_pattern.new_source_ip",
    "auth_pattern.repeated_failures",
    # Phase 6c Batch 2 -- system-generated detection alerts over
    # Category B (DBA_TOOL -> customer-database connection telemetry)
    # ONLY. Deliberately named connection_pattern.* (never auth_pattern.*)
    # -- see app/services/connection_pattern_detection.py. Same tier as
    # auth_pattern.* above: a system-generated anomaly alert, not a
    # routine administrative fact, warrants the longer 180-day retention.
    "connection_pattern.new_operation_category",
    # Phase 6c Batch 3 -- same module/tier reasoning as above.
    "connection_pattern.repeated_failures",
    # Phase 6c Batch 4 -- same module/tier reasoning as above.
    "connection_pattern.volume_spike",
})

ADMINISTRATIVE_EVENTS = frozenset({
    "project.created", "project.edited", "project.deleted",
    "server.created", "server.edited", "server.deleted",
    "service_management.created", "service_management.edited", "service_management.deleted",
    "query_monitor.kill", "query_monitor.bulk_kill",
    "slow_log.processed",
    "index_impact.manage_target_created", "index_impact.manage_target_deleted",
    "index_impact.run_started", "index_impact.run_aborted",
    # Phase 6b follow-up -- ONE aggregate row per load-test phase summarizing
    # up to MAX_WORKER_THREADS=200 per-worker-thread connections (never one
    # row per worker connection -- see load_runner.py's run_phase()). Kept
    # in this tier, alongside the other index_impact.* events, not folded
    # into db_connection.* -- it is a phase-level aggregate fact, not a
    # single connection's outcome.
    "index_impact.worker_connections_summary",
    # DBA_TOOL -> customer-database connection telemetry (Phase 6) — kept
    # in this tier (not security_critical) since a connection
    # attempt/failure is an operational fact about this tool's own
    # behavior, not a security decision about who can do what.
    "db_connection.attempt", "db_connection.success", "db_connection.failure",
})

OPERATIONAL_EVENTS = frozenset({
    "audit.viewer_accessed",
    "audit.export",
})

ALL_EVENT_TYPES = SECURITY_CRITICAL_EVENTS | ADMINISTRATIVE_EVENTS | OPERATIONAL_EVENTS

# Sanity check at import time: the three tiers must never overlap — a
# single event_type accidentally listed in two tiers would make
# tier_for_event()'s result depend on dict/set iteration order rather
# than being well-defined.
assert not (SECURITY_CRITICAL_EVENTS & ADMINISTRATIVE_EVENTS), "event_type listed in two tiers"
assert not (SECURITY_CRITICAL_EVENTS & OPERATIONAL_EVENTS), "event_type listed in two tiers"
assert not (ADMINISTRATIVE_EVENTS & OPERATIONAL_EVENTS), "event_type listed in two tiers"


def tier_for_event(event_type: str) -> str:
    """Returns "security_critical" | "administrative" | "operational".
    Raises ValueError for any event_type not in one of the three sets
    above — see this module's docstring for why that's deliberate."""
    if event_type in SECURITY_CRITICAL_EVENTS:
        return "security_critical"
    if event_type in ADMINISTRATIVE_EVENTS:
        return "administrative"
    if event_type in OPERATIONAL_EVENTS:
        return "operational"
    raise ValueError(
        f"Unknown audit event_type {event_type!r} — add it to exactly one tier "
        f"set in app/services/audit_events.py before using it."
    )
