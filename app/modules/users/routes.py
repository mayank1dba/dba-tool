from flask import Blueprint, render_template, jsonify, current_app
from app.auth import permission_required
from app.models.project import Project
from app.models.server import Server

users_bp = Blueprint("users", __name__, url_prefix="/users")


@users_bp.route("/")
@permission_required("users_privileges.view")
def index():
    projects = Project.query.filter_by(is_active=True).order_by(Project.name).all()
    servers  = Server.query.filter_by(is_active=True).order_by(Server.name).all()
    return render_template("users/index.html", servers=servers, projects=projects,
                           selected_project_id=None)


@users_bp.route("/api/check/<int:server_id>")
@permission_required("users_privileges.view")
def check_api(server_id: int):
    server = Server.query.get_or_404(server_id)
    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout   = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]
    from app.modules.users.checks import check_users
    return jsonify(check_users(server, connect_timeout, query_timeout))
