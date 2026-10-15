"""
Servers module.

CRUD for the Server inventory - the connection metadata (host, port,
credentials, role, etc.) that every future operational module (Health,
Replication, Backup, Locks, ...) will read in order to connect to
customer database servers remotely. No agents, no software on those
servers - just rows here.

Also the connection source for Schema Diff's Services: a Server can
optionally be tagged with a Service (app/models/service.py) via
Server.service_id, saying "this Server is the connection to use when
extracting that Service's snapshot for this Server's project+environment".
Schema Diff never gets its own credential storage — it reuses this
module's existing encrypted-password handling entirely (see
export_extraction_config() below).
"""

import json
import logging

from flask import Blueprint, Response, flash, jsonify, redirect, render_template, request, url_for

from app.auth import permission_required
from app.extensions import db
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.service import Service
from app.modules.schema_diff.loader import project_dir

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
        "service_id": server.service_id or "",
    }


def _services_for_dropdown():
    """Active services, for the optional "tag with a Service" dropdown on
    the Server form — grouped by engine client-side isn't worth the extra
    plumbing here, so each option's label just includes its engine."""
    return Service.query.filter_by(is_active=True).order_by(
        Service.engine.asc(), Service.display_order.asc(), Service.name.asc()
    ).all()


@servers_bp.route("/")
@permission_required("servers.view")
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
@permission_required("servers.create")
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
                roles=_enum_choices(ServerRole), services=_services_for_dropdown(),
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
                service_id=int(form["service_id"]) if form.get("service_id") else None,
            )
            server.password = form.get("password", "")

            db.session.add(server)
            db.session.commit()
            logger.info("Created server '%s' in project_id=%s", server.name, server.project_id)

            from app.services.audit_service import record_event
            record_event(
                "server.created", "success",
                target_type="Server", target_id=server.id, target_label=server.name,
                detail_fields={"name": server.name, "hostname": server.hostname,
                              "port": server.port, "db_type": server.db_type.value},
            )
            flash(f"Server '{server.name}' added.", "success")
            return redirect(url_for("servers.list_servers"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to create server")
            flash("Could not create the server due to a database error.", "danger")

    return render_template(
        "servers/form.html", server=None, form={}, projects=projects,
        db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
        roles=_enum_choices(ServerRole), services=_services_for_dropdown(),
    )


@servers_bp.route("/<int:server_id>/edit", methods=["GET", "POST"])
@permission_required("servers.edit")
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
                roles=_enum_choices(ServerRole), services=_services_for_dropdown(),
            )

        old = {
            "project_id": server.project_id, "name": server.name,
            "environment": server.environment, "db_type": server.db_type, "role": server.role,
            "hostname": server.hostname, "ip_address": server.ip_address, "port": server.port,
            "username": server.username, "location": server.location, "tags": server.tags,
            "owner": server.owner, "notes": server.notes, "pmm_node_name": server.pmm_node_name,
            "is_docker": server.is_docker, "is_active": server.is_active,
            "service_id": server.service_id,
        }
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
            server.service_id = int(form["service_id"]) if form.get("service_id") else None

            # Only re-encrypt if a new password was actually entered -
            # leaving it blank on edit keeps the existing stored password.
            new_password = form.get("password", "")
            password_changed = bool(new_password)
            if new_password:
                server.password = new_password

            db.session.commit()
            logger.info("Updated server id=%s", server_id)

            changed_fields = [k for k, v in old.items() if getattr(server, k) != v]
            if password_changed:
                changed_fields.append("password")  # flag only -- never the value
            if changed_fields:
                from app.services.audit_service import record_event
                record_event(
                    "server.edited", "success",
                    target_type="Server", target_id=server.id, target_label=server.name,
                    detail_fields={"name": server.name, "changed_fields": changed_fields},
                )
            flash(f"Server '{server.name}' updated.", "success")
            return redirect(url_for("servers.list_servers"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to update server id=%s", server_id)
            flash("Could not update the server due to a database error.", "danger")

    return render_template(
        "servers/form.html", server=server, form=_values_from_server(server), projects=projects,
        db_types=_enum_choices(DatabaseType), environments=_enum_choices(Environment),
        roles=_enum_choices(ServerRole), services=_services_for_dropdown(),
    )


@servers_bp.route("/<int:server_id>/delete", methods=["POST"])
@permission_required("servers.delete")
def delete_server(server_id: int):
    server = Server.query.get_or_404(server_id)
    try:
        name = server.name
        db.session.delete(server)
        db.session.commit()
        logger.info("Deleted server '%s' (id=%s)", name, server_id)

        from app.services.audit_service import record_event
        record_event(
            "server.deleted", "success",
            target_type="Server", target_id=server_id, target_label=name,
            detail_fields={"name": name},
        )
        flash(f"Server '{name}' deleted.", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to delete server id=%s", server_id)
        flash("Could not delete the server due to a database error.", "danger")
    return redirect(url_for("servers.list_servers"))


@servers_bp.route("/<int:server_id>/detail")
@permission_required("servers.view")
def server_detail(server_id: int):
    server = Server.query.get_or_404(server_id)
    return render_template("servers/detail.html", server=server)


@servers_bp.route("/<int:server_id>/export-schema-diff-config")
@permission_required("servers.export_credentials")
def export_schema_diff_config(server_id: int):
    """
    Downloadable extraction config JSON for scripts/schema_diff/extract_*.py
    --config, generated from THIS Server's own connection info — only
    meaningful once this Server is tagged with a Service (Server.service_id).
    Includes the real decrypted password (unlike an earlier revision of
    this feature): a Service now represents the exact same scope as a
    Server (one whole instance), so reusing the same credential this
    Server already stores for monitoring is the same connection, not a
    privilege escalation — hence gating this at DBA+, since it's a real
    credential leaving the system as a plain file.
    """
    server = Server.query.get_or_404(server_id)
    if not server.service_id:
        flash("This server isn't tagged with a Service yet — edit it and pick one first.", "danger")
        return redirect(url_for("servers.list_servers"))

    # Server.environment is a fixed lowercase enum (production/staging/
    # development/dr); Schema Diff's environment is a free-form,
    # case-sensitive folder name conventionally written like "Production"/
    # "DR" — bridge the two with a sane display casing rather than writing
    # a lowercase folder that won't match an existing "Production" one.
    env_display = {"dr": "DR"}.get(server.environment.value, server.environment.value.capitalize())

    config = {
        "project": server.project.name,
        "environment": env_display,
        "engine": server.db_type.value,
        "service": server.service.name,
        "connection": {
            "host": server.hostname or server.ip_address,
            "port": server.port,
            "user": server.username,
            "password": server.password,
            "password_file": None,
            "connect_timeout": 10,
        },
        # Always absolute — this app knows its own SNAPSHOT_STORE_PATH, so
        # there's no reason to emit a relative path that would depend on
        # whatever directory the extractor happens to be run from.
        "out_dir": str(project_dir(server.project.name)),
        "options": {},
    }
    # security_critical, standalone (no coupled mutation -- this route is
    # read-only): a real decrypted credential is about to leave the
    # system as a downloadable file, so this must be recorded regardless
    # of anything else, but there's nothing to fail closed WITH. Logged
    # with the server name only -- never the config dict itself, which
    # contains the plaintext password.
    from app.services.audit_service import record_standalone_security_event
    record_standalone_security_event(
        "server.credentials_exported", "success",
        target_type="Server", target_id=server.id, target_label=server.name,
        detail_fields={"server_name": server.name},
    )

    resp = Response(json.dumps(config, indent=2), mimetype="application/json")
    filename = f"{server.project.name}-{env_display}-{server.service.name}.json".replace(" ", "_")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


@servers_bp.route("/<int:server_id>/detail/api")
@permission_required("servers.view")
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

    service_id = form.get("service_id")
    if service_id:
        service = Service.query.get(service_id)
        if not service:
            errors.append("Unknown Service selected.")
        else:
            try:
                if service.engine != DatabaseType(form.get("db_type", "")):
                    errors.append(
                        f"Service '{service.name}' is a {service.engine.value} service — "
                        f"it can't be tagged on a {form.get('db_type', '?')} server."
                    )
            except ValueError:
                pass  # db_type error already reported above

    return errors
