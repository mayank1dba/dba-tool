"""
Connection Patterns Dashboard API (Phase 6d Batch A) — read-only JSON
endpoints backing the not-yet-built dashboard UI (Batch B+). No HTML
pages, no client-side JS, and no customer database connections live
here: every query reads this app's OWN inventory tables (Server,
Project) and the Phase 6c tables already populated by the background
rollup/detection jobs (ConnectionHourlyStat, ConnectionKnownOperation
Category) plus audit_logs for the connection_pattern.* alert events
themselves. This module never opens a connection to a monitored
database — it only reads what those jobs already recorded.

Reuses app/services/connection_pattern_detection.py's own, already-
tested get_server_rollup_status() (a thin dry_run wrapper around the
real detector's volume-spike classification) so "is this server's
rollup missing" / "does it have enough history for a trustworthy
baseline" is computed by the EXACT same logic the real detector uses —
never a second, divergent implementation of that judgment.

Security model: gated by the existing audit.view permission (no new
permission introduced in Batch A, per the approved scope). This app has
no project-level access-control layer anywhere (no ProjectAccess/
ProjectMember table, no project-scoping field on ToolUser — confirmed
by inspection before writing this module) — access is purely role/
permission-based, so any user holding audit.view already sees every
project's data through the existing Audit History Viewer today. The
project/engine/server filters below are query-narrowing conveniences
for the dashboard UI, consistent with that existing convention, NOT a
new, narrower access-control boundary layered on top of it.

A second, real architectural wrinkle worth stating plainly rather than
quietly working around: unlike db_connection.success/failure events
(whose target_id is the plain Server primary key), the three
connection_pattern.* alert events use target_id = a sha256 idempotency
fingerprint (see connection_pattern_detection.py's _fingerprint()) — the
real server_id lives only inside each row's allowlisted detail JSON
blob, which is a Text column, not a structured/indexed field. There is
no portable (SQLite+PostgreSQL), index-friendly way to filter alert rows
by server_id directly in SQL. The approach taken here is the same one
the detector module itself already uses for operation_category lookups
(_extract_operation_category): one indexed SQL query narrows by
event_type + a bounded time range first (ix_audit_logs_event_type_
timestamp), then the (already small, since these are anomaly alerts,
not routine high-volume events) result set is filtered in Python by
parsing each row's detail JSON. This is safe and cheap at today's alert
volumes; it would need revisiting only if alert volume itself became
very large within one queried window, which would itself be a sign of a
real operational problem worth separate attention.
"""

import json
import logging
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, render_template, request
from sqlalchemy import func

from app.auth import permission_required
from app.extensions import db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Server
from app.models.connection_pattern import ConnectionHourlyStat
from app.services.connection_pattern_detection import (
    ConnectionPatternConfigError,
    get_detection_config,
    get_server_rollup_status,
)

logger = logging.getLogger(__name__)

connection_patterns_bp = Blueprint(
    "connection_patterns", __name__, url_prefix="/admin/connection-patterns"
)

ALERT_EVENT_TYPES = (
    "connection_pattern.new_operation_category",
    "connection_pattern.repeated_failures",
    "connection_pattern.volume_spike",
)

# Bounded date ranges (explicit requirement) — mirrors the audit_viewer
# module's own MAX_PER_PAGE/MAX_EXPORT_ROWS bounding style, applied here
# to a time window instead of a row count.
DEFAULT_SUMMARY_WINDOW_HOURS = 24
MAX_SUMMARY_WINDOW_HOURS = 24 * 30  # 30 days

DEFAULT_TREND_HOURS = 24 * 7  # 7 days
MAX_TREND_HOURS = 24 * 30  # 30 days

# Bounded response size (explicit requirement) — the dashboard needs a
# short "worth looking at" list, not a dump of every server in a large
# fleet.
MAX_SERVERS_NEEDING_ATTENTION = 200

STATUSES_NEEDING_ATTENTION = ("missing_current_hour", "insufficient_samples")

# Phase 6d Batch C — per-server alert history. All three connection_
# pattern.* events are security_critical tier (AUDIT_RETENTION_SECURITY_
# DAYS, 180 days by default) — nothing older than that can exist in
# audit_logs regardless of what's requested here, so 180 days is a
# genuine ceiling, not an arbitrary one.
DEFAULT_ALERT_HISTORY_HOURS = 24 * 30  # 30 days
MAX_ALERT_HISTORY_HOURS = 24 * 180  # 180 days

DEFAULT_ALERT_HISTORY_PER_PAGE = 25
MAX_ALERT_HISTORY_PER_PAGE = 100

# Hard ceiling on how many raw audit_logs rows a single alert-history
# request will ever pull into Python for per-server detail-JSON
# filtering (see the module docstring's "architectural wrinkle" section)
# — defense in depth on top of the event_type + time-range bound already
# applied in SQL, so a pathological future alert volume can never turn
# one request into an unbounded table scan.
ALERT_HISTORY_SCAN_ROW_LIMIT = 20000

# Per-event_type allowlist of which already-allowlisted (see
# audit_service.py's own _DETAIL_ALLOWLISTS) detail fields are surfaced
# in the per-server alert history API — an explicit second allowlist
# here, rather than passing a parsed detail dict straight through, so
# this endpoint can never accidentally expose a future field added to
# that allowlist for a different purpose without a deliberate decision
# to include it here too.
_ALERT_DETAIL_FIELDS = {
    "connection_pattern.new_operation_category": ("operation_category",),
    "connection_pattern.repeated_failures": ("failure_count", "window_minutes"),
    "connection_pattern.volume_spike": ("hour_count", "baseline_mean", "baseline_stddev", "bucket_hour"),
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _bounded_hours(raw, default: int, maximum: int) -> int:
    """Malformed input falls back to the default (matches audit_viewer's
    own page/per_page handling); an out-of-range but well-formed value is
    clamped rather than rejected, since it's only ever a display-tuning
    parameter here, never an access-control one."""
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, maximum)


def _config_flag_enabled(var_name: str) -> bool:
    return os.environ.get(var_name, "false").strip().lower() == "true"


def _parse_detail_server_id(detail_json) -> int | None:
    """Never raises — a single malformed/legacy detail row is skipped,
    not fatal to the whole request, matching the detector module's own
    _extract_operation_category() philosophy."""
    if not detail_json:
        return None
    try:
        parsed = json.loads(detail_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    server_id = parsed.get("server_id")
    return server_id if isinstance(server_id, int) else None


def _parse_detail_bucket_hour(detail_json) -> str | None:
    if not detail_json:
        return None
    try:
        parsed = json.loads(detail_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    bucket_hour = parsed.get("bucket_hour")
    return bucket_hour if isinstance(bucket_hour, str) else None


def _bounded_page(raw) -> int:
    try:
        page = int(raw)
    except (TypeError, ValueError):
        page = 1
    return max(1, page)


def _bounded_per_page(raw) -> int:
    try:
        per_page = int(raw)
    except (TypeError, ValueError):
        per_page = DEFAULT_ALERT_HISTORY_PER_PAGE
    return max(1, min(per_page, MAX_ALERT_HISTORY_PER_PAGE))


def _extract_alert_detail_fields(event_type: str, detail_json) -> dict:
    """Never raises, never passes a parsed detail dict straight through
    -- only the specific fields _ALERT_DETAIL_FIELDS names for this exact
    event_type are copied out, each defaulting to None if absent/the
    wrong type isn't checked further here since every field in this list
    is already a plain int/float/str written by this app's own detector
    (see audit_service.py's _DETAIL_ALLOWLISTS) -- never user input."""
    allowed = _ALERT_DETAIL_FIELDS.get(event_type)
    if not allowed or not detail_json:
        return {}
    try:
        parsed = json.loads(detail_json)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {field: parsed.get(field) for field in allowed}


def _filtered_servers(args):
    """Deliberately does NOT filter on Server.is_active: the rollup and
    detection jobs this dashboard reports on never filter on it either
    (see connection_rollup.py / connection_pattern_detection.py — both
    query every Server row, active or not), so filtering here would make
    the dashboard's counts silently diverge from what those jobs actually
    cover. An explicit, invalid engine value matches zero servers rather
    than being silently ignored (which would otherwise return the whole,
    unfiltered fleet for what looks like a narrowing filter — misleading
    for a caller who made a typo)."""
    query = Server.query.with_entities(Server.id, Server.name, Server.db_type, Server.project_id)

    project_id = args.get("project_id", type=int)
    if project_id:
        query = query.filter(Server.project_id == project_id)

    engine_raw = (args.get("engine") or "").strip().lower()
    if engine_raw:
        try:
            engine_enum = DatabaseType(engine_raw)
        except ValueError:
            return []
        query = query.filter(Server.db_type == engine_enum)

    server_id = args.get("server_id", type=int)
    if server_id:
        query = query.filter(Server.id == server_id)

    return query.order_by(Server.project_id, Server.name).all()


def _alert_counts_for_window(event_types, cutoff: datetime, server_ids: set | None):
    """One indexed query (ix_audit_logs_event_type_timestamp) regardless
    of how many servers are being filtered to — see the module docstring
    for why server-level filtering has to happen in Python afterward."""
    rows = (
        AuditLog.query
        .filter(AuditLog.event_type.in_(event_types))
        .filter(AuditLog.timestamp >= cutoff)
        .with_entities(AuditLog.event_type, AuditLog.detail)
        .all()
    )
    counts = Counter()
    for event_type, detail in rows:
        if server_ids is not None:
            detail_server_id = _parse_detail_server_id(detail)
            if detail_server_id not in server_ids:
                continue
        counts[event_type] += 1
    return counts


@connection_patterns_bp.route("/")
@permission_required("audit.view")
def index():
    """Server-rendered dashboard shell (Phase 6d Batch B) — filters
    (project/engine/server/time-range) are plain query-string parameters,
    same convention as Health/Audit Viewer, so a filter change is a normal
    page reload with the selection preserved in the URL. All LIVE data
    (summary KPIs, alert counts, the trend chart) is then fetched by
    app/static/js/connection_patterns.js from the Batch A JSON APIs below
    — this route itself only supplies the page shell plus the project/
    server lists needed to populate the filter dropdowns, both read from
    the same tables Batch A already reads (no new query pattern, no
    customer database connection)."""
    projects = Project.query.order_by(Project.name.asc()).all()
    servers = (
        Server.query
        .with_entities(Server.id, Server.name, Server.db_type, Server.project_id)
        .order_by(Server.project_id, Server.name)
        .all()
    )
    selected_project_id = request.args.get("project_id", type=int)
    selected_engine = (request.args.get("engine") or "").strip().lower()
    selected_server_id = request.args.get("server_id", type=int)
    selected_hours = _bounded_hours(
        request.args.get("hours"), DEFAULT_SUMMARY_WINDOW_HOURS, MAX_SUMMARY_WINDOW_HOURS
    )
    return render_template(
        "connection_patterns/index.html",
        projects=projects,
        servers=servers,
        engines=[e.value for e in DatabaseType],
        selected_project_id=selected_project_id,
        selected_engine=selected_engine,
        selected_server_id=selected_server_id,
        selected_hours=selected_hours,
    )


@connection_patterns_bp.route("/api/summary")
@permission_required("audit.view")
def api_summary():
    """Fleet-wide (or filtered) status for the dashboard's summary/KPI
    row. Returns ok: false with a 200 (not a 500) if CONNECTION_SPIKE_*
    configuration is invalid — the same "always return a well-shaped
    result, never raise past the route" contract every click-to-check
    module in this app already follows."""
    window_hours = _bounded_hours(
        request.args.get("hours"), DEFAULT_SUMMARY_WINDOW_HOURS, MAX_SUMMARY_WINDOW_HOURS
    )
    now = _utcnow()
    cutoff = now - timedelta(hours=window_hours)

    matched = _filtered_servers(request.args)
    server_ids = [row.id for row in matched]
    server_id_set = set(server_ids)
    applied_filter = bool(
        request.args.get("project_id") or request.args.get("engine") or request.args.get("server_id")
    )

    by_engine = Counter(row.db_type.value for row in matched)

    if server_ids:
        success_count, failure_count = (
            db.session.query(
                func.coalesce(func.sum(ConnectionHourlyStat.success_count), 0),
                func.coalesce(func.sum(ConnectionHourlyStat.failure_count), 0),
            )
            .filter(ConnectionHourlyStat.server_id.in_(server_ids))
            .filter(ConnectionHourlyStat.hour_start >= cutoff)
            .one()
        )
        last_rolled_up_at = (
            db.session.query(func.max(ConnectionHourlyStat.rolled_up_at))
            .filter(ConnectionHourlyStat.server_id.in_(server_ids))
            .scalar()
        )
    else:
        success_count, failure_count, last_rolled_up_at = 0, 0, None

    alert_counts = _alert_counts_for_window(
        ALERT_EVENT_TYPES, cutoff, server_id_set if applied_filter else None
    )

    response = {
        "ok": True,
        "generated_at": now.isoformat(),
        "window_hours": window_hours,
        "servers": {
            "total": len(matched),
            "by_engine": dict(by_engine),
        },
        "connection_volume": {
            "window_hours": window_hours,
            "success_count": int(success_count),
            "failure_count": int(failure_count),
        },
        "alerts": {
            "new_operation_category": alert_counts.get("connection_pattern.new_operation_category", 0),
            "repeated_failures": alert_counts.get("connection_pattern.repeated_failures", 0),
            "volume_spike": alert_counts.get("connection_pattern.volume_spike", 0),
        },
        "rollup": {
            "enabled": _config_flag_enabled("CONNECTION_ROLLUP_ENABLED"),
            # Explicitly null (never 0) when nothing has ever been rolled
            # up for the filtered servers — this is the same missing-vs-
            # zero distinction the rollup/detection design is built
            # around; collapsing it to 0 here would misreport "no
            # connections" for servers that simply haven't been rolled up
            # yet.
            "last_rolled_up_at": last_rolled_up_at.isoformat() if last_rolled_up_at else None,
        },
        "detection": {
            "enabled": _config_flag_enabled("CONNECTION_PATTERN_DETECTION_ENABLED"),
        },
    }

    try:
        status_result = get_server_rollup_status(
            [(row.id, row.name) for row in matched], now=now
        )
    except ConnectionPatternConfigError as exc:
        response["ok"] = False
        response["error"] = str(exc)
        response["server_status_counts"] = {}
        response["servers_needing_attention"] = []
        response["servers_needing_attention_truncated"] = False
        return jsonify(response)

    status_by_server = {row.id: row for row in matched}
    status_counts = Counter(entry["status"] for entry in status_result["servers"])
    needing_attention = [
        {
            "server_id": entry["server_id"],
            "server_name": status_by_server[entry["server_id"]].name,
            "status": entry["status"],
        }
        for entry in status_result["servers"]
        if entry["status"] in STATUSES_NEEDING_ATTENTION
    ]

    response["server_status_counts"] = dict(status_counts)
    response["servers_needing_attention"] = needing_attention[:MAX_SERVERS_NEEDING_ATTENTION]
    response["servers_needing_attention_truncated"] = len(needing_attention) > MAX_SERVERS_NEEDING_ATTENTION
    return jsonify(response)


@connection_patterns_bp.route("/api/servers/<int:server_id>/trend")
@permission_required("audit.view")
def api_server_trend(server_id):
    """Per-server historical trend for the dashboard's drill-down chart.
    Reads only ConnectionHourlyStat (hourly series) and audit_logs
    (volume_spike alert markers within the same window) for this one
    server — never a customer database connection."""
    server = Server.query.get_or_404(server_id)

    hours = _bounded_hours(request.args.get("hours"), DEFAULT_TREND_HOURS, MAX_TREND_HOURS)
    now = _utcnow()
    cutoff = now - timedelta(hours=hours)

    rows = (
        ConnectionHourlyStat.query
        .filter(ConnectionHourlyStat.server_id == server_id)
        .filter(ConnectionHourlyStat.hour_start >= cutoff)
        .order_by(ConnectionHourlyStat.hour_start.asc())
        .with_entities(
            ConnectionHourlyStat.hour_start,
            ConnectionHourlyStat.success_count,
            ConnectionHourlyStat.failure_count,
        )
        .all()
    )

    spike_rows = (
        AuditLog.query
        .filter(AuditLog.event_type == "connection_pattern.volume_spike")
        .filter(AuditLog.timestamp >= cutoff)
        .with_entities(AuditLog.detail)
        .all()
    )
    spike_hours = set()
    # Also keyed by bucket_hour so the "currently spiking" branch below can
    # show the baseline mean/stddev that the already-recorded alert itself
    # was computed against, since the live (dry_run) status lookup further
    # down does not carry those fields for a "spike_detected" result — see
    # _detect_volume_spikes' own dict shapes (only its "normal" result
    # includes baseline_mean/baseline_stddev; "spike_detected" doesn't,
    # because in the real write path those values are already captured in
    # the alert's own recorded detail instead).
    spike_baseline_by_hour: dict = {}
    for (detail,) in spike_rows:
        if _parse_detail_server_id(detail) != server_id:
            continue
        bucket_hour = _parse_detail_bucket_hour(detail)
        if not bucket_hour:
            continue
        spike_hours.add(bucket_hour)
        try:
            parsed = json.loads(detail)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            spike_baseline_by_hour[bucket_hour] = {
                "mean": parsed.get("baseline_mean"),
                "stddev": parsed.get("baseline_stddev"),
            }

    hourly_series = [
        {
            "hour_start": hour_start.isoformat(),
            "success_count": success_count,
            "failure_count": failure_count,
            "total_count": success_count + failure_count,
            "is_alert": hour_start.isoformat() in spike_hours,
        }
        for hour_start, success_count, failure_count in rows
    ]

    response = {
        "ok": True,
        "generated_at": now.isoformat(),
        "server": {
            "id": server.id,
            "name": server.name,
            "engine": server.db_type.value,
        },
        "time_range": {
            "hours": hours,
            "start": cutoff.isoformat(),
            "end": now.isoformat(),
        },
        "hourly_series": hourly_series,
    }

    try:
        status_result = get_server_rollup_status([(server.id, server.name)], now=now)
    except ConnectionPatternConfigError as exc:
        response["ok"] = False
        response["error"] = str(exc)
        response["baseline"] = None
        return jsonify(response)

    entry = status_result["servers"][0]
    status = entry["status"]
    baseline = None
    if status == "normal":
        mean, stddev = entry.get("baseline_mean"), entry.get("baseline_stddev")
    elif status in ("spike_detected", "spike_detected_already_recorded"):
        # dry_run's "spike_detected" result doesn't itself carry
        # baseline_mean/stddev (see the comment above) -- recover it from
        # the already-recorded alert's own detail for this exact hour,
        # when one exists.
        recorded = spike_baseline_by_hour.get(status_result["latest_complete_hour"])
        mean, stddev = (recorded["mean"], recorded["stddev"]) if recorded else (None, None)
    else:
        mean, stddev = None, None

    if mean is not None and stddev is not None:
        config = get_detection_config()
        baseline = {
            "mean": mean,
            "stddev": stddev,
            "spike_threshold": round(mean + config["spike_k"] * stddev, 3),
        }

    response["status"] = status
    response["baseline"] = baseline
    response["insufficient_data"] = status in STATUSES_NEEDING_ATTENTION
    if status == "insufficient_samples":
        response["sample_count"] = entry.get("sample_count")

    return jsonify(response)


@connection_patterns_bp.route("/servers/<int:server_id>")
@permission_required("audit.view")
def server_detail(server_id):
    """Per-server Connection Patterns detail page (Phase 6d Batch C).

    permission_required() runs the audit.view check BEFORE this function
    body ever executes (see app/auth.py), so an unauthorized user is
    denied before get_or_404() below ever runs — a nonexistent server_id
    and a real one an unauthorized caller isn't allowed to see are
    indistinguishable to them (both simply never reach this point),
    which is the IDOR-prevention property this route relies on: there is
    no separate, weaker check here that a crafted server_id could bypass.

    audit.view is a GLOBAL permission with no project-level scoping (see
    the module docstring above and the Phase 6d Batch A/B reports) — any
    user holding it can already view every server's detail through this
    exact same route today; the project/engine query-string params below
    are carried through ONLY so the "Back to Dashboard" link can restore
    the dashboard's previous filter state, never as a second,
    server-side access check layered on top of the real one above.

    All data on this page comes from this app's own inventory tables
    (Server, Project) and already-collected rollup/audit data — reusing
    the exact same Batch A trend API (api_server_trend) and the new
    alert-history API below via client-side fetch, never a second,
    divergent server-side query path. No customer database connection is
    made here or anywhere else in this module."""
    server = Server.query.get_or_404(server_id)

    back_params = {}
    for key in ("project_id", "engine", "hours"):
        value = request.args.get(key)
        if value:
            back_params[key] = value
    back_query_string = ("?" + "&".join(f"{k}={v}" for k, v in back_params.items())) if back_params else ""

    selected_hours = _bounded_hours(request.args.get("hours"), DEFAULT_TREND_HOURS, MAX_TREND_HOURS)

    return render_template(
        "connection_patterns/server_detail.html",
        server=server,
        project=server.project,
        selected_hours=selected_hours,
        back_query_string=back_query_string,
        back_params=back_params,
    )


@connection_patterns_bp.route("/api/servers/<int:server_id>/alerts")
@permission_required("audit.view")
def api_server_alerts(server_id):
    """Paginated connection_pattern.* alert history for one server
    (Phase 6d Batch C). Reuses the same bounded-scan-then-Python-filter
    approach as api_summary's own alert counting (see the module
    docstring's "architectural wrinkle" section) — ONE indexed SQL query
    (event_type + a bounded time range, ix_audit_logs_event_type_
    timestamp), then an in-Python filter by the server_id recorded in
    each row's allowlisted detail JSON, since target_id on these rows is
    a fingerprint, never the server's primary key. Pagination is applied
    AFTER that filter, in Python, for the same reason — there is no
    portable, indexed way to OFFSET/LIMIT on a condition that lives
    inside a JSON text column."""
    server = Server.query.get_or_404(server_id)

    alert_type = (request.args.get("alert_type") or "").strip()
    if alert_type and alert_type not in ALERT_EVENT_TYPES:
        # An unrecognized value matches nothing rather than silently
        # falling back to "all" — same philosophy as _filtered_servers'
        # own invalid-engine handling, for the same reason (a caller's
        # typo should never silently widen the result set back to
        # everything).
        event_types_filter = ()
    elif alert_type:
        event_types_filter = (alert_type,)
    else:
        event_types_filter = ALERT_EVENT_TYPES

    hours = _bounded_hours(request.args.get("hours"), DEFAULT_ALERT_HISTORY_HOURS, MAX_ALERT_HISTORY_HOURS)
    now = _utcnow()
    cutoff = now - timedelta(hours=hours)

    page = _bounded_page(request.args.get("page"))
    per_page = _bounded_per_page(request.args.get("per_page"))

    scan_truncated = False
    scanned_back_to = None
    rows = []
    if event_types_filter:
        rows = (
            AuditLog.query
            .filter(AuditLog.event_type.in_(event_types_filter))
            .filter(AuditLog.timestamp >= cutoff)
            .order_by(AuditLog.timestamp.desc(), AuditLog.id.desc())
            .with_entities(
                AuditLog.event_type, AuditLog.timestamp, AuditLog.outcome,
                AuditLog.correlation_id, AuditLog.detail,
            )
            .limit(ALERT_HISTORY_SCAN_ROW_LIMIT + 1)
            .all()
        )
        if len(rows) > ALERT_HISTORY_SCAN_ROW_LIMIT:
            scan_truncated = True
            rows = rows[:ALERT_HISTORY_SCAN_ROW_LIMIT]
            # Rows are ordered timestamp DESC, so the LAST kept row is the
            # oldest one actually scanned — surfacing it (Batch D hardening,
            # a small, additive, backward-compatible field) lets the UI
            # tell the caller exactly how far back a truncated result
            # really reaches, rather than leaving "some results might be
            # missing" unquantified. See the Batch D report's documented
            # proposal for the real fix (an indexed server-reference
            # column) that would remove this cap entirely.
            scanned_back_to = rows[-1][1].isoformat()

    matching = []
    for event_type, timestamp, outcome, correlation_id, detail in rows:
        if _parse_detail_server_id(detail) != server_id:
            continue
        entry = {
            "event_type": event_type,
            "timestamp": timestamp.isoformat(),
            "outcome": outcome,
            "correlation_id": correlation_id,
        }
        entry.update(_extract_alert_detail_fields(event_type, detail))
        matching.append(entry)

    total = len(matching)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    start = (page - 1) * per_page
    page_rows = matching[start:start + per_page]

    return jsonify({
        "ok": True,
        "server": {"id": server.id, "name": server.name, "engine": server.db_type.value},
        "alert_type": alert_type,
        "window_hours": hours,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "scan_truncated": scan_truncated,
        "scanned_back_to": scanned_back_to,
        "alerts": page_rows,
    })


# ── Client IP Connection Analysis (Stage 1) ────────────────────────────
#
# Gated by the dedicated `connection_ip.view` permission, NOT audit.view
# like the rest of this module -- client IPs observed connecting to a
# monitored database are customer-network-identifying data, a separate
# sensitivity class from aggregate connection counts/alerts, per the
# approved Phase B design review. Not granted to any existing non-admin
# role by default (app/rbac_v2_seed.py) -- an explicit, separate access
# decision. Same global-permission-no-project-scoping caveat as
# audit.view applies equally here (see this module's own docstring).
#
# Both endpoints are pure reads of this app's own inventory tables
# (ClientIp*, populated by app/services/client_ip_capture.py from the
# existing Health -> Connections on-demand check) -- no customer
# database connection is made by anything in this module, now or before.

@connection_patterns_bp.route("/api/servers/<int:server_id>/client-ips")
@permission_required("connection_ip.view")
def api_server_client_ips(server_id):
    """Ranked top-N client IPs, new/disappeared IPs, and sample coverage
    for one server's Client IP Connection Analysis section (Stage 1,
    on-demand snapshots only — Stage 2 background sampling is not
    implemented)."""
    from app.services.client_ip_query import (
        get_new_and_disappeared_ips, get_sample_coverage, get_top_ips,
    )

    server = Server.query.get_or_404(server_id)
    hours = _bounded_hours(request.args.get("hours"), DEFAULT_TREND_HOURS, MAX_TREND_HOURS)

    coverage = get_sample_coverage(server_id, hours)

    response = {
        "ok": True,
        "generated_at": _utcnow().isoformat(),
        "server": {"id": server.id, "name": server.name, "engine": server.db_type.value},
        "window_hours": hours,
        "coverage": coverage,
    }

    if coverage["insufficient_samples"]:
        # Mirrors api_server_trend's own "nothing to show yet" shape —
        # never a fabricated empty top_ips/new/disappeared result dressed
        # up as real data.
        response["top_ips"] = None
        response["new_and_disappeared"] = None
        return jsonify(response)

    response["top_ips"] = get_top_ips(server_id, hours)
    response["new_and_disappeared"] = get_new_and_disappeared_ips(server_id, hours)
    return jsonify(response)


@connection_patterns_bp.route("/api/servers/<int:server_id>/client-ips/runs")
@permission_required("connection_ip.view")
def api_server_client_ip_runs(server_id):
    """Recent sample-run history (success/empty/failed/partial, on-demand
    only) for the coverage/sparse-vs-regular UI badge."""
    from app.models.client_ip_pattern import ClientIpSampleRun

    server = Server.query.get_or_404(server_id)
    hours = _bounded_hours(request.args.get("hours"), DEFAULT_TREND_HOURS, MAX_TREND_HOURS)
    now = _utcnow()
    cutoff = now - timedelta(hours=hours)

    rows = (
        ClientIpSampleRun.query
        .filter(ClientIpSampleRun.server_id == server_id)
        .filter(ClientIpSampleRun.sampled_at >= cutoff)
        .order_by(ClientIpSampleRun.sampled_at.desc())
        .limit(200)
        .with_entities(
            ClientIpSampleRun.sampled_at, ClientIpSampleRun.status,
            ClientIpSampleRun.sample_source, ClientIpSampleRun.ip_count,
            ClientIpSampleRun.total_observed_connections, ClientIpSampleRun.error_category,
        )
        .all()
    )

    return jsonify({
        "ok": True,
        "server": {"id": server.id, "name": server.name, "engine": server.db_type.value},
        "window_hours": hours,
        "runs": [
            {
                "sampled_at": sampled_at.isoformat(),
                "status": status,
                "sample_source": sample_source,
                "ip_count": ip_count,
                "total_observed_connections": total_observed_connections,
                "error_category": error_category,
            }
            for sampled_at, status, sample_source, ip_count,
                total_observed_connections, error_category in rows
        ],
    })
