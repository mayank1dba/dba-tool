"""
Replication module.

Same pattern as Health: the list page loads instantly with no connections
made, and each server's "Check" button fetches its own fragment
independently. See app/modules/health/routes.py for the original version
of this pattern.
"""

import logging

from flask import Blueprint, current_app, jsonify, render_template, request

from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server
from app.modules.replication.checks import check_replication

logger = logging.getLogger(__name__)

replication_bp = Blueprint(
    "replication", __name__, template_folder="../../templates/replication"
)


@replication_bp.route("/")
@permission_required("replication.view")
def index():
    """Instant-loading list of active servers, grouped by project. No connections made here."""
    project_id_filter = request.args.get("project_id", type=int)

    query = Server.query.filter_by(is_active=True)
    if project_id_filter:
        query = query.filter_by(project_id=project_id_filter)
    servers = query.order_by(Server.project_id, Server.name).all()

    projects = Project.query.order_by(Project.name.asc()).all()

    return render_template(
        "replication/index.html",
        servers=servers,
        projects=projects,
        selected_project_id=project_id_filter,
    )


@replication_bp.route("/check/<int:server_id>")
@permission_required("replication.view")
def check_server(server_id: int):
    """Run a live replication check against exactly one server, return an HTML fragment."""
    server = Server.query.get_or_404(server_id)

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    try:
        result = check_replication(server, connect_timeout, query_timeout)
    except Exception:
        logger.exception(
            "Unexpected error running replication check for server id=%s", server_id
        )
        result = {
            "status": "critical",
            "connected": False,
            "message": "Unexpected internal error while checking this server.",
            "response_ms": None,
            "view": None,
            "binlog_file": None,
            "binlog_position": None,
            "connected_replicas": [],
            "source_host": None,
            "lag_seconds": None,
            "io_running": None,
            "sql_running": None,
            "last_io_error": None,
            "last_sql_error": None,
            "rs_members": [],
        }

    return jsonify(result)
