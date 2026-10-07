"""
Slow Queries module.

Same instant-list + click-to-check + JSON pattern as every other module.
The threshold parameter (how many seconds = "slow" for currently-running
query detection) is configurable per request via ?threshold=N, defaulting
to the checks module's DEFAULT_RUNNING_THRESHOLD_SECONDS.
"""

import logging

from flask import Blueprint, current_app, jsonify, render_template, request

from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server
from app.modules.slow_queries.checks import (
    DEFAULT_RUNNING_THRESHOLD_SECONDS,
    run_slow_query_check,
)

logger = logging.getLogger(__name__)

slow_queries_bp = Blueprint(
    "slow_queries", __name__, template_folder="../../templates/slow_queries"
)


@slow_queries_bp.route("/")
@permission_required("slow_queries.view")
def index():
    project_id_filter = request.args.get("project_id", type=int)

    query = Server.query.filter_by(is_active=True)
    if project_id_filter:
        query = query.filter_by(project_id=project_id_filter)
    servers = query.order_by(Server.project_id, Server.name).all()
    projects = Project.query.order_by(Project.name.asc()).all()

    return render_template(
        "slow_queries/index.html",
        servers=servers,
        projects=projects,
        selected_project_id=project_id_filter,
        default_threshold=DEFAULT_RUNNING_THRESHOLD_SECONDS,
    )


@slow_queries_bp.route("/check/<int:server_id>")
@permission_required("slow_queries.view")
def check_server(server_id: int):
    server = Server.query.get_or_404(server_id)

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    threshold = request.args.get(
        "threshold", default=DEFAULT_RUNNING_THRESHOLD_SECONDS, type=int
    )

    try:
        result = run_slow_query_check(server, connect_timeout, query_timeout, threshold)
    except Exception:
        logger.exception("Unexpected error running slow query check for server id=%s", server_id)
        result = {
            "status": "critical",
            "connected": False,
            "message": "Unexpected internal error while checking this server.",
            "response_ms": None,
            "config": {},
            "top_patterns": [],
            "running_now": [],
            "profiling_enabled": None,
        }

    return jsonify(result)
