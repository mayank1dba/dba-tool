"""Query Monitor routes — check, explain, kill, bulk preview/kill.

RBAC note: explain/kill/bulk-kill require ToolRole.DBA via the existing
min_role_required decorator (app/auth.py), which — same as everywhere
else it's used in this app — redirects (302) an unauthorized request to
"/" rather than returning a JSON 403. That's consistent with today's
app-wide RBAC decorator and is not changed here. TODO: these are JSON
API endpoints, not pages, so a future change to make RBAC API-aware
(return a JSON 403 for /api/* routes instead of an HTML redirect) would
be a better fit here — out of scope for this change set, which only
adds authorization to previously-ungated routes.
"""

import logging

from flask_login import login_required
from app.auth import min_role_required
from app.models.tool_user import ToolRole
from flask import Blueprint, current_app, jsonify, render_template, request

from app.models.project import Project
from app.models.server import Server
from app.modules.query_monitor.checks import (
    DEFAULT_THRESHOLD, preview_bulk_kill_mysql, run_check,
)
from app.modules.query_monitor.killer import bulk_kill_mysql, kill_single

logger = logging.getLogger(__name__)

query_monitor_bp = Blueprint(
    "query_monitor", __name__,
    template_folder="../../templates/query_monitor",
)


@query_monitor_bp.route("/")
@login_required
def index():
    project_id_filter = request.args.get("project_id", type=int)
    query = Server.query.filter_by(is_active=True)
    if project_id_filter:
        query = query.filter_by(project_id=project_id_filter)
    servers = query.order_by(Server.project_id, Server.name).all()
    projects = Project.query.order_by(Project.name.asc()).all()
    return render_template(
        "query_monitor/index.html",
        servers=servers,
        projects=projects,
        selected_project_id=project_id_filter,
        default_threshold=DEFAULT_THRESHOLD,
    )


@query_monitor_bp.route("/api/check/<int:server_id>", methods=["POST"])
@login_required
def check_server(server_id: int):
    server = Server.query.get_or_404(server_id)
    data = request.get_json() or {}
    threshold    = int(data.get("threshold", DEFAULT_THRESHOLD))
    user_filter  = (data.get("user_filter") or "").strip()
    db_filter    = (data.get("db_filter") or "").strip()

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    try:
        result = run_check(server, connect_timeout, query_timeout,
                           threshold, user_filter, db_filter)
    except Exception:
        logger.exception("Unexpected error in runtime check for server id=%s", server_id)
        result = {
            "status": "critical", "connected": False,
            "message": "Unexpected internal error.",
            "response_ms": None, "db_type": server.db_type.value,
            "long_running": [], "blocking": [], "locking": [],
            "summary": {"long_running_count": 0, "blocking_count": 0, "locking_count": 0},
        }
    return jsonify(result)


@query_monitor_bp.route("/api/explain", methods=["POST"])
@min_role_required(ToolRole.DBA)
def explain_query():
    data = request.get_json() or {}
    server_id    = data.get("server_id")
    query        = (data.get("query") or "").strip()
    db_name      = (data.get("db_name") or "").strip()
    explain_mode = data.get("explain_mode", "explain")
    command_doc  = data.get("command_doc") or {}

    if not server_id:
        return jsonify({"ok": False, "message": "server_id is required."})

    server = Server.query.get(server_id)
    if not server:
        return jsonify({"ok": False, "message": "Server not found."})

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    from app.modules.query_monitor.explainer import run_explain
    result = run_explain(server, query, db_name, explain_mode,
                         command_doc, connect_timeout, query_timeout)
    logger.info("Explain request: server_id=%s mode=%s ok=%s",
                server_id, explain_mode, result.get("ok"))
    return jsonify(result)


@query_monitor_bp.route("/api/kill", methods=["POST"])
@min_role_required(ToolRole.DBA)
def kill_query():
    data      = request.get_json() or {}
    server_id = data.get("server_id")
    thread_id = data.get("thread_id")
    kill_mode = data.get("kill_mode", "soft")

    if not server_id or thread_id is None:
        return jsonify({"ok": False, "message": "server_id and thread_id are required."})

    server = Server.query.get(server_id)
    if not server:
        return jsonify({"ok": False, "message": "Server not found."})

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    result = kill_single(server, thread_id, kill_mode, connect_timeout, query_timeout)
    logger.info("Kill: server_id=%s thread=%s mode=%s ok=%s",
                server_id, thread_id, kill_mode, result.get("ok"))
    return jsonify(result)


@query_monitor_bp.route("/api/bulk-preview", methods=["POST"])
@login_required
def bulk_preview():
    data      = request.get_json() or {}
    server_id = data.get("server_id")
    server    = Server.query.get(server_id)
    if not server:
        return jsonify({"ok": False, "message": "Server not found.", "candidates": []})

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    candidates = preview_bulk_kill_mysql(
        server, connect_timeout, query_timeout,
        state=data.get("state", ""),
        min_time=data.get("min_time", 0),
        user=data.get("user", ""),
        host=data.get("host", ""),
        db=data.get("db", ""),
        command=data.get("command", ""),
    )
    return jsonify({"ok": True, "candidates": candidates, "count": len(candidates)})


@query_monitor_bp.route("/api/bulk-kill", methods=["POST"])
@min_role_required(ToolRole.DBA)
def bulk_kill():
    data       = request.get_json() or {}
    server_id  = data.get("server_id")
    thread_ids = data.get("thread_ids", [])
    kill_mode  = data.get("kill_mode", "soft")

    if not server_id or not thread_ids:
        return jsonify({"ok": False, "message": "server_id and thread_ids are required."})

    server = Server.query.get(server_id)
    if not server:
        return jsonify({"ok": False, "message": "Server not found."})

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    result = bulk_kill_mysql(server, thread_ids, connect_timeout, query_timeout, kill_mode)
    logger.info("Bulk kill: server_id=%s count=%s killed=%s",
                server_id, len(thread_ids), result.get("killed_count"))
    return jsonify(result)
