"""
Servers module.

CRUD for the Server inventory - the connection metadata (host, port,
credentials, role, etc.) that every future operational module (Health,
Replication, Backup, Locks, ...) will read in order to connect to
customer database servers remotely. No agents, no software on those
servers - just rows here.
"""

import logging

from flask_login import login_required
from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.extensions import db
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole

logger = logging.getLogger(__name__)

servers_bp = Blueprint("servers", __name__, template_folder="../../templates/servers")


def _enum_choices(enum_cls):
    """Helper to feed (value, label) pairs to template <select> elements."""
    return [(member.value, member.value.replace("_", " ").title()) for member in enum_cls]


def _values_from_server(server: Server) -> dict:
    """Flatten a Server model into plain strings the template can render in inputs."""
    return {
        "project_id": server.project_id,
        "name": server.name,
        "environment": server.environment.value,
        "db_type": server.db_type.value,
        "role": server.role.value,
        "hostname": server.hostname or "",
        "ip_address": server.ip_address or "",
        "port": server.port,
        "username": server.username,
        "location": server.location or "",
        "tags": server.tags or "",
        "owner": server.owner or "",
        "notes": server.notes or "",
        "is_active": server.is_active,
        "pmm_node_name": server.pmm_node_name or "",
    }


@servers_bp.route("/")
@login_required
def list_servers():
    project_id = request.args.get("project_id", type=int)
    query = Server.query
    if project_id:
        query = query.filter_by(project_id=project_id)
    servers = query.order_by(Server.name.asc()).all()
    projects = Project.query.order_by(Project.name.asc()).all()
    return render_template(
        "servers/list.html", servers=servers, projects=projects, selected_project_id=project_id
    )


@servers_bp.route("/new", methods=["GET", "POST"])
@login_required
def create_server():
    projects = Project.query.filter_by(is_active=True).order_by(Project.name.asc()).all()

    if request.method == "POST":
        form = request.form
        errors = _validate_server_form(form)

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template(
                "servers/form.html", server=None, form=form, projects=projects,
                db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
                roles=_enum_choices(ServerRole),
            )

        try:
            server = Server(
                project_id=int(form["project_id"]),
                name=form["name"].strip(),
                environment=Environment(form["environment"]),
                db_type=DatabaseType(form["db_type"]),
                role=ServerRole(form["role"]),
                hostname=form.get("hostname", "").strip() or None,
                ip_address=form.get("ip_address", "").strip() or None,
                port=int(form["port"]),
                username=form["username"].strip(),
                location=form.get("location", "").strip() or None,
                tags=form.get("tags", "").strip() or None,
                owner=form.get("owner", "").strip() or None,
                notes=form.get("notes", "").strip() or None,
                pmm_node_name=form.get("pmm_node_name", "").strip() or None,
                is_docker=("is_docker" in request.form),
            )
            server.password = form.get("password", "")

            db.session.add(server)
            db.session.commit()
            logger.info("Created server '%s' in project_id=%s", server.name, server.project_id)
            flash(f"Server '{server.name}' added.", "success")
            return redirect(url_for("servers.list_servers"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to create server")
            flash("Could not create the server due to a database error.", "danger")

    return render_template(
        "servers/form.html", server=None, form={}, projects=projects,
        db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
        roles=_enum_choices(ServerRole),
    )


@servers_bp.route("/<int:server_id>/edit", methods=["GET", "POST"])
@login_required
def edit_server(server_id: int):
    server = Server.query.get_or_404(server_id)
    projects = Project.query.order_by(Project.name.asc()).all()

    if request.method == "POST":
        form = request.form
        errors = _validate_server_form(form)

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template(
                "servers/form.html", server=server, form=form, projects=projects,
                db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
                roles=_enum_choices(ServerRole),
            )

        try:
            server.project_id = int(form["project_id"])
            server.name = form["name"].strip()
            server.environment = Environment(form["environment"])
            server.db_type = DatabaseType(form["db_type"])
            server.role = ServerRole(form["role"])
            server.hostname = form.get("hostname", "").strip() or None
            server.ip_address = form.get("ip_address", "").strip() or None
            server.port = int(form["port"])
            server.username = form["username"].strip()
            server.location = form.get("location", "").strip() or None
            server.tags = form.get("tags", "").strip() or None
            server.owner = form.get("owner", "").strip() or None
            server.notes = form.get("notes", "").strip() or None
            server.pmm_node_name = form.get("pmm_node_name", "").strip() or None
            server.is_docker     = "is_docker" in request.form
            server.is_active = form.get("is_active") == "on"

            # Only re-encrypt if a new password was actually entered -
            # leaving it blank on edit keeps the existing stored password.
            new_password = form.get("password", "")
            if new_password:
                server.password = new_password

            db.session.commit()
            logger.info("Updated server id=%s", server_id)
            flash(f"Server '{server.name}' updated.", "success")
            return redirect(url_for("servers.list_servers"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to update server id=%s", server_id)
            flash("Could not update the server due to a database error.", "danger")

    return render_template(
        "servers/form.html", server=server, form=_values_from_server(server), projects=projects,
        db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
        roles=_enum_choices(ServerRole),
    )


@servers_bp.route("/<int:server_id>/delete", methods=["POST"])
@login_required
def delete_server(server_id: int):
    server = Server.query.get_or_404(server_id)
    try:
        name = server.name
        db.session.delete(server)
        db.session.commit()
        logger.info("Deleted server '%s' (id=%s)", name, server_id)
        flash(f"Server '{name}' deleted.", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to delete server id=%s", server_id)
        flash("Could not delete the server due to a database error.", "danger")
    return redirect(url_for("servers.list_servers"))


@servers_bp.route("/<int:server_id>/detail")
@login_required
def server_detail(server_id: int):
    server = Server.query.get_or_404(server_id)
    return render_template("servers/detail.html", server=server)


@servers_bp.route("/<int:server_id>/detail/api")
@login_required
def server_detail_api(server_id: int):
    from flask import jsonify, current_app, request as req
    from app.modules.servers.checks import collect_server_detail
    server = Server.query.get_or_404(server_id)
    # Time range params from JS time range selector
    hours = req.args.get("hours", 24, type=int)
    step  = req.args.get("step", "1800")
    pmm = None
    try:
        from app.modules.pmm.pmm_service import get_pmm_service
        pmm = get_pmm_service()
    except Exception:
        pass
    data = collect_server_detail(server, pmm, hours=hours, step=step)
    return jsonify(data)



    """Centralized validation so create/edit stay consistent and DRY."""
    errors = []

    if not form.get("project_id"):
        errors.append("Project is required.")
    if not form.get("name", "").strip():
        errors.append("Server name is required.")
    if not form.get("hostname", "").strip() and not form.get("ip_address", "").strip():
        errors.append("Either hostname or IP address is required.")
    if not form.get("username", "").strip():
        errors.append("Database username is required.")

    port = form.get("port", "")
    if not port.isdigit() or not (1 <= int(port) <= 65535):
        errors.append("Port must be a number between 1 and 65535.")

    try:
        DatabaseType(form.get("db_type", ""))
    except ValueError:
        errors.append("A valid database type is required.")

    try:
        Environment(form.get("environment", ""))
    except ValueError:
        errors.append("A valid environment is required.")

    try:
        ServerRole(form.get("role", ""))
    except ValueError:
        errors.append("A valid server role is required.")

    return errors


def _validate_server_form(form) -> list[str]:
    """Centralized validation so create/edit stay consistent and DRY."""
    errors = []
    if not form.get("project_id"):
        errors.append("Project is required.")
    if not form.get("name", "").strip():
        errors.append("Server name is required.")
    if not form.get("hostname", "").strip() and not form.get("ip_address", "").strip():
        errors.append("Either hostname or IP address is required.")
    if not form.get("username", "").strip():
        errors.append("Database username is required.")
    port = form.get("port", "")
    if not str(port).isdigit() or not (1 <= int(port) <= 65535):
        errors.append("Port must be a number between 1 and 65535.")
    try:
        DatabaseType(form.get("db_type", ""))
    except ValueError:
        errors.append("A valid database type is required.")
    try:
        Environment(form.get("environment", ""))
    except ValueError:
        errors.append("A valid environment is required.")
    try:
        ServerRole(form.get("role", ""))
    except ValueError:
        errors.append("A valid server role is required.")
    return errors
