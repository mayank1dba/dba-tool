"""
Storage & Growth module.

Same pattern as Health and Replication: instant-loading list page, no
connections made just by opening it, and a per-server JSON check endpoint
that the page's JS fetches independently per card.
"""

import csv
import io
import logging

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server
from app.modules.storage.checks import run_storage_check
from app.modules.storage.drilldown import (
    list_all_databases,
    list_columns_for_table,
    list_indexes_for_table,
    list_tables_in_database,
)

logger = logging.getLogger(__name__)

storage_bp = Blueprint("storage", __name__, template_folder="../../templates/storage")


@storage_bp.route("/")
@permission_required("storage.view")
def index():
    project_id_filter = request.args.get("project_id", type=int)

    query = Server.query.filter_by(is_active=True)
    if project_id_filter:
        query = query.filter_by(project_id=project_id_filter)
    servers = query.order_by(Server.project_id, Server.name).all()

    projects = Project.query.order_by(Project.name.asc()).all()

    return render_template(
        "storage/index.html",
        servers=servers,
        projects=projects,
        selected_project_id=project_id_filter,
    )


@storage_bp.route("/check/<int:server_id>")
@permission_required("storage.view")
def check_server(server_id: int):
    server = Server.query.get_or_404(server_id)

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    try:
        result = run_storage_check(server, connect_timeout, query_timeout)
    except Exception:
        logger.exception("Unexpected error running storage check for server id=%s", server_id)
        result = {
            "status": "critical",
            "connected": False,
            "message": "Unexpected internal error while checking this server.",
            "response_ms": None,
            "databases": [],
            "largest_tables": [],
            "growth_warnings": [],
        }

    return jsonify(result)


@storage_bp.route("/server/<int:server_id>/databases")
@permission_required("storage.view")
def all_databases(server_id: int):
    """Dedicated full-page list of every database/schema on this server, no LIMIT."""
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    error = None
    databases = []
    try:
        databases = list_all_databases(server, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to list databases for server id=%s: %s", server_id, exc)
        error = str(exc)

    return render_template(
        "storage/databases.html", server=server, databases=databases, error=error
    )


@storage_bp.route("/server/<int:server_id>/database/<db_name>/tables")
@permission_required("storage.view")
def database_tables(server_id: int, db_name: str):
    """Dedicated full-page list of every table/collection in one database."""
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    error = None
    tables = []
    try:
        tables = list_tables_in_database(server, db_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to list tables for server id=%s db=%s: %s", server_id, db_name, exc
        )
        error = str(exc)

    return render_template(
        "storage/tables.html", server=server, db_name=db_name, tables=tables, error=error
    )


@storage_bp.route("/server/<int:server_id>/table/<db_name>/<table_name>/indexes")
@permission_required("storage.view")
def table_indexes(server_id: int, db_name: str, table_name: str):
    """Dedicated full-page list of indexes for one table/collection."""
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    error = None
    indexes = []
    try:
        indexes = list_indexes_for_table(server, db_name, table_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to list indexes for server id=%s table=%s.%s: %s",
            server_id, db_name, table_name, exc,
        )
        error = str(exc)

    return render_template(
        "storage/indexes.html",
        server=server, db_name=db_name, table_name=table_name, indexes=indexes, error=error,
    )


@storage_bp.route("/server/<int:server_id>/table/<db_name>/<table_name>/columns")
@permission_required("storage.view")
def table_columns(server_id: int, db_name: str, table_name: str):
    """Dedicated full-page list of columns for one table (MySQL/PostgreSQL only)."""
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    error = None
    columns = []
    try:
        columns = list_columns_for_table(server, db_name, table_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to list columns for server id=%s table=%s.%s: %s",
            server_id, db_name, table_name, exc,
        )
        error = str(exc)

    return render_template(
        "storage/columns.html",
        server=server, db_name=db_name, table_name=table_name, columns=columns, error=error,
    )


# ── CSV export for the drill-down pages ──────────────────────────────────
# These pages are server-rendered (no JSON already in the browser like the
# main check card), so — unlike the main card's client-side export — this
# re-queries the server the same way the page itself did, via the same
# drilldown.py functions, and streams a CSV response (log_manual's
# export_csv is the established pattern for this).

def _csv_response(filename: str, header: list, rows: list) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for row in rows:
        w.writerow(row)
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


@storage_bp.route("/server/<int:server_id>/databases/export.csv")
@permission_required("storage.export")
def export_databases_csv(server_id: int):
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    try:
        databases = list_all_databases(server, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 502

    return _csv_response(
        f"{server.name}_databases.csv",
        ["database", "size_mb", "table_count"],
        [[d.get("name"), d.get("size_mb"), d.get("table_count")] for d in databases],
    )


@storage_bp.route("/server/<int:server_id>/database/<db_name>/tables/export.csv")
@permission_required("storage.export")
def export_tables_csv(server_id: int, db_name: str):
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    try:
        tables = list_tables_in_database(server, db_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 502

    return _csv_response(
        f"{server.name}_{db_name}_tables.csv",
        ["table", "data_mb", "index_mb", "total_mb", "row_estimate", "engine", "frag_pct"],
        [[t.get("table"), t.get("data_mb"), t.get("index_mb"), t.get("total_mb"),
          t.get("row_estimate"), t.get("engine"), t.get("frag_pct")] for t in tables],
    )


@storage_bp.route("/server/<int:server_id>/table/<db_name>/<table_name>/indexes/export.csv")
@permission_required("storage.export")
def export_indexes_csv(server_id: int, db_name: str, table_name: str):
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    try:
        indexes = list_indexes_for_table(server, db_name, table_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 502

    return _csv_response(
        f"{server.name}_{db_name}_{table_name}_indexes.csv",
        ["name", "unique", "columns", "index_type", "size_mb", "usage_ops",
         "usage_method", "unused", "drop_command"],
        [[
            idx.get("name"), idx.get("unique"), "; ".join(idx.get("columns") or []),
            idx.get("index_type"), idx.get("size_mb"), idx.get("usage_ops"),
            idx.get("usage_method"), idx.get("unused"), idx.get("drop_command"),
        ] for idx in indexes],
    )


@storage_bp.route("/server/<int:server_id>/table/<db_name>/<table_name>/columns/export.csv")
@permission_required("storage.export")
def export_columns_csv(server_id: int, db_name: str, table_name: str):
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    try:
        columns = list_columns_for_table(server, db_name, table_name, connect_timeout, query_timeout)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 502

    return _csv_response(
        f"{server.name}_{db_name}_{table_name}_columns.csv",
        ["name", "type", "nullable", "default", "key", "extra"],
        [[c.get("name"), c.get("type"), c.get("nullable"), c.get("default"),
          c.get("key"), c.get("extra")] for c in columns],
    )
