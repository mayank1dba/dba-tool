"""
Audit History Viewer (Phase 4) — admin-only read access to the audit_logs
table built in Phases 1-3, plus a CSV export of the same filtered view.

Deliberately all server-rendered GET requests, no client-side JS/fetch at
all: filters and pagination are plain query-string parameters, CSV export
is a plain link to a second GET route sharing the exact same query-
building function as the list page. This keeps a security-sensitive
feature's entire surface reviewable as ordinary Flask routes + Jinja
templates — no JSON API, no AJAX, nothing for a future XSS/CSRF review to
have to reason about beyond what every other server-rendered page here
already does.

Two new permission keys (app/rbac_v2_seed.py): audit.view (see the list),
audit.export (download CSV) — admin-only in the seeded catalog, exactly
like every other Administration-section permission; neither is granted to
viewer/readonly/dba.

Recording its own access: every GET / records one audit.viewer_accessed
event (operational tier, best-effort) — exactly once per page load,
regardless of how many rows are displayed, so viewing the log is itself
auditable without ever being recursive (the event write is a single
INSERT, never a query against this same route).
"""

import csv
import io
import logging
from datetime import datetime, timedelta

from flask import Blueprint, Response, flash, redirect, render_template, request, url_for
from sqlalchemy import or_

from app.auth import permission_required
from app.models.audit_log import AuditLog
from app.services.audit_events import ALL_EVENT_TYPES

logger = logging.getLogger(__name__)

audit_viewer_bp = Blueprint("audit_viewer", __name__, url_prefix="/admin/audit-log")

DEFAULT_PER_PAGE = 50
MAX_PER_PAGE = 100
MAX_EXPORT_ROWS = 10000

OUTCOMES = ("success", "failure", "denied")

# event_type -> a short note shown next to it in the UI, for the one
# existing case where "success" means "accepted" rather than "this
# background job finished" (see app/modules/index_tester/routes.py's
# api_start()) — there is no run_completed/run_failed event today, so
# this is purely a display clarification, not a new event.
ACCEPTANCE_ONLY_EVENTS = {
    "index_impact.run_started": "accepted — not run completion",
}

TIER_BADGE_CLASS = {
    "security_critical": "dba-badge-r",
    "administrative": "dba-badge-b",
    "operational": "dba-badge-g",
}
OUTCOME_BADGE_CLASS = {
    "success": "dba-badge-g",
    "failure": "dba-badge-r",
    "denied": "dba-badge-a",
}


def _parse_date(value: str, end_of_day: bool = False):
    if not value:
        return None
    try:
        dt = datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        return None
    if end_of_day:
        dt = dt + timedelta(days=1) - timedelta(microseconds=1)
    return dt


def _build_filtered_query(args):
    """Shared by the list page and the CSV export — the one place filter
    semantics are defined, so the two can never silently drift apart."""
    query = AuditLog.query
    applied = {}

    start = _parse_date(args.get("start_date", ""))
    if start:
        query = query.filter(AuditLog.timestamp >= start)
        applied["start_date"] = args.get("start_date")

    end = _parse_date(args.get("end_date", ""), end_of_day=True)
    if end:
        query = query.filter(AuditLog.timestamp <= end)
        applied["end_date"] = args.get("end_date")

    actor = (args.get("actor") or "").strip()
    if actor:
        query = query.filter(AuditLog.actor_username.ilike(f"%{actor}%"))
        applied["actor"] = actor

    event_type = (args.get("event_type") or "").strip()
    if event_type:
        query = query.filter(AuditLog.event_type == event_type)
        applied["event_type"] = event_type

    outcome = (args.get("outcome") or "").strip()
    if outcome:
        query = query.filter(AuditLog.outcome == outcome)
        applied["outcome"] = outcome

    target = (args.get("target") or "").strip()
    if target:
        query = query.filter(or_(
            AuditLog.target_label.ilike(f"%{target}%"),
            AuditLog.target_type.ilike(f"%{target}%"),
        ))
        applied["target"] = target

    correlation_id = (args.get("correlation_id") or "").strip()
    if correlation_id:
        query = query.filter(AuditLog.correlation_id == correlation_id)
        applied["correlation_id"] = correlation_id

    # id.desc() as a tiebreaker: timestamp alone (microsecond resolution,
    # but not guaranteed unique -- e.g. two events written within the
    # same request) does not guarantee a stable row order across repeated
    # queries/pagination on Postgres. id is the primary key, always
    # unique, so adding it as a secondary key makes ordering fully
    # deterministic regardless of timestamp ties.
    return query.order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()), applied


@audit_viewer_bp.route("/")
@permission_required("audit.view")
def index():
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    page = max(1, page)

    try:
        per_page = int(request.args.get("per_page", DEFAULT_PER_PAGE))
    except ValueError:
        per_page = DEFAULT_PER_PAGE
    per_page = max(1, min(per_page, MAX_PER_PAGE))

    query, applied_filters = _build_filtered_query(request.args)
    # order_by(None) drops the ORDER BY for the COUNT -- a pure row count
    # needs no ordering, on either SQLite or Postgres.
    total = query.order_by(None).count()
    rows = query.offset((page - 1) * per_page).limit(per_page).all()
    total_pages = max(1, (total + per_page - 1) // per_page)

    from app.services.audit_service import record_event
    record_event("audit.viewer_accessed", "success", detail_fields={"filters": applied_filters})

    return render_template(
        "audit_viewer/index.html",
        rows=rows, page=page, per_page=per_page, total=total, total_pages=total_pages,
        filters=request.args, event_types=sorted(ALL_EVENT_TYPES), outcomes=OUTCOMES,
        tier_badge_class=TIER_BADGE_CLASS, outcome_badge_class=OUTCOME_BADGE_CLASS,
        acceptance_only_events=ACCEPTANCE_ONLY_EVENTS,
        max_per_page=MAX_PER_PAGE,
    )


def _csv_safe(value) -> str:
    """Formula-injection guard: a cell beginning with =, +, -, or @ is
    treated as a formula by Excel/Sheets on open. Prefixing with a single
    quote forces it to render as literal text. Applied to every field,
    including `detail` (already allowlist-redacted, but defense in depth
    costs nothing here) -- csv.writer already handles delimiter/quote/
    newline escaping per RFC 4180 on its own, this only adds the part it
    doesn't cover."""
    s = "" if value is None else str(value)
    if s[:1] in ("=", "+", "-", "@"):
        return "'" + s
    return s


@audit_viewer_bp.route("/export.csv")
@permission_required("audit.export")
def export_csv():
    query, applied_filters = _build_filtered_query(request.args)
    # Fetch one row past the cap -- lets us detect "too many" with a single
    # bounded query instead of a separate, potentially-expensive COUNT()
    # over the whole filtered set.
    rows = query.limit(MAX_EXPORT_ROWS + 1).all()

    if len(rows) > MAX_EXPORT_ROWS:
        flash(
            f"That filter matches more than {MAX_EXPORT_ROWS:,} rows — "
            f"narrow the date range, event type, or actor and try again. "
            f"Nothing was exported.",
            "danger",
        )
        return redirect(url_for("audit_viewer.index", **request.args.to_dict()))

    # Extracted into plain tuples EAGERLY, while the request's session is
    # still alive -- `generate()` below is a lazy generator that Flask/
    # Werkzeug only actually iterates AFTER this view function returns,
    # by which point the request-scoped SQLAlchemy session has already
    # been torn down (teardown_appcontext). Touching `row.timestamp` (or
    # any other ORM-backed attribute) from inside the generator at that
    # point raises DetachedInstanceError -- confirmed for real against a
    # live Postgres-backed request (not reproducible against the test
    # suite's SQLite backend, where the `app` fixture keeps one app
    # context alive for the whole test function and so never tears down
    # mid-test). Materializing plain values up front avoids the ORM
    # entirely once streaming starts.
    plain_rows = [
        (
            row.timestamp.isoformat() if row.timestamp else "",
            row.event_type, row.event_tier, row.outcome, row.actor_username,
            row.source_ip, row.target_type, row.target_id, row.target_label,
            row.correlation_id, row.detail,
        )
        for row in rows
    ]

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "timestamp_utc", "event_type", "event_tier", "outcome", "actor_username",
            "source_ip", "target_type", "target_id", "target_label", "correlation_id", "detail",
        ])
        yield buf.getvalue()
        for values in plain_rows:
            buf.seek(0)
            buf.truncate(0)
            writer.writerow([_csv_safe(v) for v in values])
            yield buf.getvalue()

    from app.services.audit_service import record_event
    record_event(
        "audit.export", "success",
        detail_fields={"filters": applied_filters, "row_count": len(rows)},
    )

    resp = Response(generate(), mimetype="text/csv")
    filename = f"audit_log_export_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.csv"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp
