"""
Audit logging service — the only code that should ever construct an
AuditLog row. See app/models/audit_log.py for the schema and
app/services/audit_events.py for the recognized event_type catalog and
tier definitions.

Three write functions, one per situation, deliberately non-interchangeable
(each raises ValueError if called with the wrong tier of event_type, so a
call site can't accidentally pick the wrong reliability guarantee):

  record_security_critical_event(...) — for a security-critical event
    that has a REAL, COUPLED business mutation to protect (RBAC grant
    changes, a successful login's last_login update). Adds the row to
    the caller's own db.session WITHOUT committing — the caller MUST
    include this add() in the same db.session.commit() as its own
    change. If that commit fails, the business change and the audit row
    roll back together, and the action must be treated as not having
    happened. This is the one path where an audit-write failure is
    allowed to abort the triggering action.

  record_standalone_security_event(...) — for a security-critical event
    with NO coupled business mutation (a failed login attempt; a
    logout). There is nothing to fail closed WITH — a failed login has
    already failed from the user's perspective, and a user must always
    be able to log out. Adds and commits in its own try/except; a write
    failure is logged at ERROR and swallowed, never surfaced as a 500 to
    the end user, and never silently discarded either (it's always
    logged).

  record_event(...) — for administrative/operational events. Adds and
    commits in its own try/except; the business action this follows must
    already have committed on its own (call this AFTER that commit, not
    before or interleaved with it, so this function's own commit() never
    accidentally flushes unrelated pending changes early). A write
    failure is logged (ERROR for administrative, WARNING for
    operational) and swallowed, never raised.

Correlation IDs: get_correlation_id() returns the current HTTP request's
id (assigned once per request by create_app()'s before_request hook,
stored in Flask's request-scoped `g`). Flask's request context — and
therefore `g` — does NOT exist inside a background thread (confirmed
against this app's own only existing background-thread pattern,
app/modules/index_tester/routes.py's _execute_run, which already proves
`request` is unavailable there). A caller that spawns a background
thread and wants its events correlated with the originating request MUST
call get_correlation_id() while still inside the request handler and
pass the result explicitly into the thread — exactly like
_execute_run(app, run_id) already passes `app` explicitly today. Calling
get_correlation_id()/new_correlation_id() with no request context (inside
a thread, or from a scheduled job) always returns a fresh id.
"""

import json
import logging
import uuid
from datetime import datetime

from flask import g, has_request_context

from app.extensions import db
from app.models.audit_log import AuditLog
from app.services.audit_events import tier_for_event

logger = logging.getLogger(__name__)

# Per-event_type allowlist of detail field names. A field passed to
# record_*(..., detail_fields={...}) that isn't listed here for that
# event_type is silently dropped (never raised) — see module docstring on
# _build_detail(). This is the structural guarantee that a future call
# site accidentally passing e.g. a whole request.form dict can never leak
# an unexpected field (a password, a token, a raw query) into storage:
# only fields named here for that exact event_type ever reach `detail`.
_DETAIL_ALLOWLISTS: dict[str, set[str]] = {
    "auth.login.success": {"remember"},
    "auth.login.failure": {"submitted_username", "reason"},
    "auth.logout": set(),
    "auth.password_reset.requested": {"email_domain", "reason"},
    "auth.password_reset.completed": set(),
    "auth.password_changed": set(),
    "rbac.user.created": {"username", "role_key"},
    "rbac.user.edited": {"username", "changed_fields"},
    "rbac.user.deleted": {"username"},
    "rbac.user.role_changed": {"username", "old_role_key", "new_role_key"},
    "rbac.role.created": {"role_key", "display_name"},
    "rbac.role.edited": {"role_key", "changed_fields"},
    "rbac.role.deleted": {"role_key"},
    "rbac.role.permissions_changed": {"role_key", "added", "removed"},
    "rbac.unauthorized_attempt": {"permission_key", "endpoint"},
    "server.credentials_exported": {"server_name"},
    "settings.email_changed": {"changed_fields"},
    "project.created": {"name"},
    "project.edited": {"name", "changed_fields"},
    "project.deleted": {"name"},
    "server.created": {"name", "hostname", "port", "db_type"},
    "server.edited": {"name", "changed_fields"},
    "server.deleted": {"name"},
    "service_management.created": {"name"},
    "service_management.edited": {"name", "changed_fields"},
    "service_management.deleted": {"name"},
    "query_monitor.kill": {"server_name", "thread_id", "kill_mode"},
    "query_monitor.bulk_kill": {"server_name", "count"},
    "slow_log.processed": {"server_name", "job_id"},
    "index_impact.manage_target_created": {"name", "engine"},
    "index_impact.manage_target_deleted": {"name"},
    "index_impact.run_started": {"server_name", "run_id"},
    "index_impact.run_aborted": {"run_id"},
    "index_impact.worker_connections_summary": {
        "server_name", "engine", "operation_category", "phase", "run_id",
        "workers_attempted", "workers_succeeded", "workers_failed",
        "workers_unresolved", "workers_still_running", "aborted", "failure_categories",
    },
    "db_connection.attempt": {"server_name", "engine", "operation_category"},
    "db_connection.success": {"server_name", "engine", "operation_category", "duration_ms", "app_instance"},
    "db_connection.failure": {"server_name", "engine", "operation_category", "error_category",
                             "duration_ms", "app_instance"},
    "audit.viewer_accessed": {"filters"},
    "audit.export": {"filters", "row_count"},
    "auth_pattern.new_source_ip": {"source_ip", "prior_known_ip_count"},
    "auth_pattern.repeated_failures": {"source_ip", "failure_count", "window_minutes"},
    "connection_pattern.new_operation_category": {"server_id", "server_name", "operation_category"},
    "connection_pattern.repeated_failures": {"server_id", "server_name", "failure_count", "window_minutes"},
    "connection_pattern.volume_spike": {
        "server_id", "server_name", "hour_count", "baseline_mean", "baseline_stddev", "bucket_hour"},
}


def _build_detail(event_type: str, fields: dict | None) -> str | None:
    if not fields:
        return None
    allowed = _DETAIL_ALLOWLISTS.get(event_type, set())
    safe = {k: v for k, v in fields.items() if k in allowed}
    if not safe:
        return None
    return json.dumps(safe, default=str)


def new_correlation_id() -> str:
    return str(uuid.uuid4())


def get_correlation_id() -> str:
    """See module docstring's "Correlation IDs" section."""
    if has_request_context():
        if "correlation_id" not in g:
            g.correlation_id = new_correlation_id()
        return g.correlation_id
    return new_correlation_id()


def _resolve_actor():
    try:
        from flask_login import current_user
    except ImportError:  # pragma: no cover - flask_login is a hard dependency of this app
        return None, None
    if has_request_context() and current_user and getattr(current_user, "is_authenticated", False):
        return current_user.id, current_user.username
    return None, None


def _resolve_source_ip():
    if not has_request_context():
        return None, None
    from flask import request
    return request.remote_addr, request.headers.get("X-Forwarded-For")


def _make_row(event_type: str, outcome: str, *, target_type=None, target_id=None,
             target_label=None, detail_fields=None, correlation_id=None,
             actor_user_id=None, actor_username=None) -> AuditLog:
    tier = tier_for_event(event_type)
    if actor_user_id is None and actor_username is None:
        actor_user_id, actor_username = _resolve_actor()
    source_ip, forwarded_for = _resolve_source_ip()
    return AuditLog(
        event_id=str(uuid.uuid4()),
        correlation_id=correlation_id or get_correlation_id(),
        timestamp=datetime.utcnow(),
        actor_user_id=actor_user_id,
        actor_username=actor_username,
        source_ip=source_ip,
        forwarded_for=forwarded_for,
        event_type=event_type,
        event_tier=tier,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        target_label=target_label,
        outcome=outcome,
        detail=_build_detail(event_type, detail_fields),
    )


def record_security_critical_event(event_type: str, outcome: str, **kwargs) -> AuditLog:
    """Adds to db.session WITHOUT committing — see module docstring.
    Raises ValueError (before touching the session) if event_type isn't
    tier="security_critical"."""
    row = _make_row(event_type, outcome, **kwargs)
    if row.event_tier != "security_critical":
        raise ValueError(
            f"record_security_critical_event() called with non-security-critical "
            f"event_type {event_type!r} (tier={row.event_tier!r}) — use record_event() instead."
        )
    db.session.add(row)
    return row


def record_standalone_security_event(event_type: str, outcome: str, **kwargs) -> AuditLog | None:
    """For a security-critical event with no coupled business mutation
    (login failure, logout) — see module docstring. Adds and commits in
    its own try/except; a write failure is logged at ERROR and returns
    None, never raised, so the user-facing flow (deny the login; end the
    session) is never blocked by an audit-write problem. Raises
    ValueError (before touching the session) if event_type isn't
    tier="security_critical"."""
    row = _make_row(event_type, outcome, **kwargs)
    if row.event_tier != "security_critical":
        raise ValueError(
            f"record_standalone_security_event() called with non-security-critical "
            f"event_type {event_type!r} (tier={row.event_tier!r}) — use record_event() instead."
        )
    try:
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:
        db.session.rollback()
        logger.error(
            "Standalone security-event audit write failed (non-blocking): event_type=%s actor=%s",
            event_type, row.actor_username, exc_info=True,
        )
        return None


def record_event(event_type: str, outcome: str, **kwargs) -> AuditLog | None:
    """For administrative/operational events — see module docstring.
    Adds and commits in its own try/except; never raises. Raises
    ValueError (before touching the session) if event_type IS
    tier="security_critical" — that tier must go through one of the two
    record_*_security_event() functions instead, so its failure handling
    is a deliberate choice, not an accident of calling the wrong
    function."""
    row = _make_row(event_type, outcome, **kwargs)
    if row.event_tier == "security_critical":
        raise ValueError(
            f"record_event() called with security_critical event_type {event_type!r} "
            f"— use record_security_critical_event() or "
            f"record_standalone_security_event() instead."
        )
    try:
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:
        db.session.rollback()
        level = logging.ERROR if row.event_tier == "administrative" else logging.WARNING
        logger.log(
            level, "Audit write failed (non-blocking): event_type=%s actor=%s",
            event_type, row.actor_username, exc_info=True,
        )
        return None
