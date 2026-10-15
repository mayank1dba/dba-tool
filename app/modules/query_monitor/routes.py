"""Query Monitor routes — check, explain, kill, bulk preview/kill.

RBAC V2 (Phase 3A) pilot module: every route below is gated by
permission_required() (app/auth.py) instead of the legacy
login_required/min_role_required decorators — this is one of the two
Phase 3A pilot modules, chosen because it already had a clean view/
explain/kill separation to map onto permission keys:

  query_monitor.view     — index, check_server, bulk_preview
  query_monitor.explain  — explain_query
  query_monitor.kill     — kill_query, bulk_kill

Per the RBAC V2 Phase 1 compatibility matrix, this is a same-net-effect
migration for all four legacy roles (viewer/readonly/dba/admin) — see
the Phase 3A report. The one real behavior change: a denied /api/*
request now gets a 403 JSON body instead of a 302 HTML redirect (see
permission_required()'s own docstring) — previously documented right
here as a known, separately-tracked gap; this pilot is where it starts
closing.
"""

import logging

from app.auth import permission_required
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
@permission_required("query_monitor.view")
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
@permission_required("query_monitor.view")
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
@permission_required("query_monitor.explain")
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
@permission_required("query_monitor.kill")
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

    # administrative tier, best-effort: the kill itself already happened
    # (or failed) against the remote server by the time we get here --
    # this just records the outcome, never SQL text (kill_single/killer.py
    # only ever handle a thread/connection id, never the query body).
    from app.services.audit_service import record_event
    record_event(
        "query_monitor.kill", "success" if result.get("ok") else "failure",
        target_type="Server", target_id=server.id, target_label=server.name,
        detail_fields={"server_name": server.name, "thread_id": thread_id, "kill_mode": kill_mode},
    )
    return jsonify(result)


@query_monitor_bp.route("/api/bulk-preview", methods=["POST"])
@permission_required("query_monitor.view")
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
@permission_required("query_monitor.kill")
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

    from app.services.audit_service import record_event
    record_event(
        "query_monitor.bulk_kill", "success" if result.get("ok") else "failure",
        target_type="Server", target_id=server.id, target_label=server.name,
        detail_fields={"server_name": server.name, "count": len(thread_ids)},
    )
    return jsonify(result)
