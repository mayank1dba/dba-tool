"""
Dashboard module — serves the main page and the server-counts API endpoint.

server-counts returns live data from our inventory DB (always available).
PMM metrics are fetched separately by the frontend from /pmm/api/metrics.
"""

from flask import Blueprint, jsonify, render_template

from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server, DatabaseType

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.route("/")
@permission_required("dashboard.view")
def index():
    return render_template("dashboard/index.html")


@dashboard_bp.route("/api/server-counts")
@permission_required("dashboard.view")
def server_counts():
    """
    Live server inventory counts from our DB.
    No DB connections to production servers — this is just metadata.
    Used by the dashboard JS to populate KPI cards and engine bars.
    """
    active_servers = Server.query.filter_by(is_active=True).all()
    total_projects = Project.query.filter_by(is_active=True).count()

    # Engine breakdown
    engines: dict[str, int] = {}
    for s in active_servers:
        key = s.db_type.value.lower()
        engines[key] = engines.get(key, 0) + 1

    return jsonify({
        "total":    len(active_servers),
        "projects": total_projects,
        # Health status placeholders — real values come from PMM or last
        # health check result. Until PMM is connected or Health module has
        # been run, we show 0 so the dashboard renders cleanly.
        "healthy":  0,
        "warning":  0,
        "critical": 0,
        "engines":  engines,
    })
