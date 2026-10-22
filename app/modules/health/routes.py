"""
Health module.

Two routes, deliberately split per the "runtime troubleshooting" requirement:

  GET /health/                  -> instant page listing servers, NO checks run
  GET /health/check/<server_id> -> runs ONE live check, returns an HTML
                                    fragment for that single server only

The list page never blocks on a slow/unreachable server. Each card has a
"Check" button that fetches its own fragment via a tiny vanilla-JS call
(see app/static/js/health.js) - clicking one server's button never loads
or waits on any other server.
"""

import logging

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import current_user

from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server
from app.modules.health.checks import run_health_check

logger = logging.getLogger(__name__)

health_bp = Blueprint("health", __name__, template_folder="../../templates/health")


@health_bp.route("/")
@permission_required("health.view")
def index():
    """Instant-loading list of active servers, grouped by project. No DB connections made here."""
    project_id_filter = request.args.get("project_id", type=int)

    query = Server.query.filter_by(is_active=True)
    if project_id_filter:
        query = query.filter_by(project_id=project_id_filter)
    servers = query.order_by(Server.project_id, Server.name).all()

    projects = Project.query.order_by(Project.name.asc()).all()

    return render_template(
        "health/index.html",
        servers=servers,
        projects=projects,
        selected_project_id=project_id_filter,
    )


@health_bp.route("/check/<int:server_id>")
@permission_required("health.view")
def check_server(server_id: int):
    """
    Run a live health check against exactly one server and return an HTML
    fragment (not a full page) - this is what the "Check" button fetches.
    """
    server = Server.query.get_or_404(server_id)

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    try:
        result = run_health_check(server, connect_timeout, query_timeout)
    except Exception:
        logger.exception("Unexpected error running health check for server id=%s", server_id)
        result = {
            "status": "critical",
            "connected": False,
            "message": "Unexpected internal error while checking this server.",
            "version": None,
            "uptime_seconds": None,
            "current_connections": None,
            "max_connections": None,
            "threads_running": None,
            "slow_queries": None,
            "aborted_connects": None,
            "is_replica": False,
            "replication_lag_seconds": None,
            "replica_io_running": None,
            "replica_sql_running": None,
            "response_ms": None,
        }

    return jsonify(result)


@health_bp.route("/connections/<int:server_id>")
@permission_required("health.view")
def connections_page(server_id: int):
    """Full-page connection breakdown for one server."""
    server = Server.query.get_or_404(server_id)
    return render_template("health/connections.html", server=server)


@health_bp.route("/api/connections/<int:server_id>")
@permission_required("health.view")
def connections_api(server_id: int):
    """JSON: where this server's connections come from.

    Also persists one Client IP Connection Analysis Stage 1 snapshot from
    this same result (see app/services/client_ip_capture.py) -- purely
    additive, best-effort, and never allowed to affect this response: the
    JSON below is built from `result` before the persistence call, and
    the persistence call can only log-and-swallow a failure, never raise
    past this route.
    """
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    from app.modules.health.connections import get_connection_details
    result = get_connection_details(server, connect_timeout, query_timeout)

    from app.services.client_ip_capture import record_client_ip_snapshot
    record_client_ip_snapshot(
        server, server.db_type.value, result,
        triggered_by_user_id=getattr(current_user, "id", None),
    )

    return jsonify(result)


@health_bp.route("/check-multiple", methods=["POST"])
@permission_required("health.view")
def check_multiple():
    """JSON: run health checks on multiple servers at once."""
    data = request.get_json() or {}
    server_ids = data.get("server_ids", [])
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    results = {}
    for sid in server_ids[:20]:  # cap at 20 servers
        server = Server.query.get(sid)
        if not server:
            continue
        try:
            result = run_health_check(server, connect_timeout, query_timeout)
        except Exception as exc:
            result = {"status":"critical","connected":False,"message":str(exc)}
        results[str(sid)] = result
    return jsonify(results)


@health_bp.route("/incident")
@permission_required("health.view")
def incident_view():
    """Full incident comparison page for selected servers."""
    server_ids_raw = request.args.get("servers", "")
    server_ids = [int(x) for x in server_ids_raw.split(",") if x.strip().isdigit()]
    servers = Server.query.filter(Server.id.in_(server_ids)).all() if server_ids else []
    # Preserve order from URL param
    server_map = {s.id: s for s in servers}
    ordered = [server_map[i] for i in server_ids if i in server_map]
    return render_template("health/incident.html", servers=ordered)


@health_bp.route("/api/incident/<int:server_id>")
@permission_required("health.view")
def incident_server_api(server_id: int):
    """Full incident data for one server — all metrics combined."""
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    from app.modules.health.incident_checks import collect_incident_data
    data = collect_incident_data(server, connect_timeout, query_timeout)
    return jsonify(data)
