"""
Service Management module.

Manages the logical Service catalog (Service CRUD) and each Project's
Service -> physical database name mapping, per environment. Schema Diff
reads Services + mappings only indirectly, via the extraction config this
module's "Export Extraction Configuration" action generates — the
comparison engine itself only ever reads already-generated snapshot files
(see app/modules/schema_diff/loader.py), never this module's tables.

Routes:
  GET  /service-management/                                  - service catalog (list + add/edit/delete/toggle)
  GET  /service-management/new, /<id>/edit                    - service form
  POST /service-management/new, /<id>/edit, /<id>/delete, /<id>/toggle
  GET  /service-management/mapping                             - per-project mapping page (?project_id=)
  GET  /service-management/mapping/api/data                    - JSON: services x environments matrix for one project
  POST /service-management/mapping/api/save                    - upsert a batch of (service, environment) -> database_name
  GET  /service-management/mapping/api/export-config            - downloadable extraction config JSON

Service Management is config that shapes every future extraction run
across every project, so mutating routes require DBA or above — same
privilege floor as the rest of the tool's operational (non-RBAC-CRUD)
actions; the Service *catalog* itself (naming/engine/active-flag) additionally
requires ADMIN, mirroring the admin blueprint's stricter gate for anything
that reshapes tool-wide configuration rather than one project's data.
"""

import json

from flask import Blueprint, Response, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from app.auth import min_role_required
from app.extensions import db
from app.models.tool_user import ToolRole
from app.models.project import Project
from app.models.project_service_mapping import ProjectServiceMapping
from app.models.server import DatabaseType, Server
from app.models.service import Service

service_management_bp = Blueprint("service_management", __name__)

ENGINE_LABELS = {"mysql": "MySQL", "mariadb": "MariaDB", "mongodb": "MongoDB", "postgresql": "PostgreSQL"}


# ── Service catalog (ADMIN only — tool-wide configuration) ────────────────

@service_management_bp.route("/")
@login_required
def list_services():
    services = Service.query.order_by(Service.engine.asc(), Service.display_order.asc(), Service.name.asc()).all()
    by_engine = {}
    for s in services:
        by_engine.setdefault(s.engine.value, []).append(s)
    return render_template("service_management/services.html", by_engine=by_engine,
                            engine_labels=ENGINE_LABELS, engines=DatabaseType)


@service_management_bp.route("/new", methods=["GET", "POST"])
@min_role_required(ToolRole.ADMIN)
def new_service():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        engine = request.form.get("engine", "")
        description = request.form.get("description", "").strip()
        display_order = request.form.get("display_order", "0").strip() or "0"
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not name:
            errors.append("Service name is required.")
        if engine not in DatabaseType._value2member_map_:
            errors.append("A valid database engine is required.")
        if not errors and Service.query.filter_by(name=name, engine=DatabaseType(engine)).first():
            errors.append(f"A '{engine}' service named '{name}' already exists.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("service_management/service_form.html", action="new",
                                    form=request.form, engines=DatabaseType, engine_labels=ENGINE_LABELS)

        service = Service(name=name, engine=DatabaseType(engine), description=description or None,
                           display_order=int(display_order), is_active=is_active)
        db.session.add(service)
        db.session.commit()
        flash(f"Service '{name}' created.", "success")
        return redirect(url_for("service_management.list_services"))

    return render_template("service_management/service_form.html", action="new",
                            form={}, engines=DatabaseType, engine_labels=ENGINE_LABELS)


@service_management_bp.route("/<int:service_id>/edit", methods=["GET", "POST"])
@min_role_required(ToolRole.ADMIN)
def edit_service(service_id):
    service = Service.query.get_or_404(service_id)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        engine = request.form.get("engine", "")
        description = request.form.get("description", "").strip()
        display_order = request.form.get("display_order", "0").strip() or "0"
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not name:
            errors.append("Service name is required.")
        if engine not in DatabaseType._value2member_map_:
            errors.append("A valid database engine is required.")
        if not errors:
            dup = Service.query.filter(
                Service.name == name, Service.engine == DatabaseType(engine), Service.id != service_id
            ).first()
            if dup:
                errors.append(f"A '{engine}' service named '{name}' already exists.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("service_management/service_form.html", action="edit",
                                    service=service, form=request.form, engines=DatabaseType,
                                    engine_labels=ENGINE_LABELS)

        service.name = name
        service.engine = DatabaseType(engine)
        service.description = description or None
        service.display_order = int(display_order)
        service.is_active = is_active
        db.session.commit()
        flash(f"Service '{name}' updated.", "success")
        return redirect(url_for("service_management.list_services"))

    return render_template("service_management/service_form.html", action="edit", service=service,
                            form={}, engines=DatabaseType, engine_labels=ENGINE_LABELS)


@service_management_bp.route("/<int:service_id>/delete", methods=["POST"])
@min_role_required(ToolRole.ADMIN)
def delete_service(service_id):
    service = Service.query.get_or_404(service_id)
    name = service.name
    db.session.delete(service)
    db.session.commit()
    flash(f"Service '{name}' deleted.", "success")
    return redirect(url_for("service_management.list_services"))


@service_management_bp.route("/<int:service_id>/toggle", methods=["POST"])
@min_role_required(ToolRole.ADMIN)
def toggle_service(service_id):
    service = Service.query.get_or_404(service_id)
    service.is_active = not service.is_active
    db.session.commit()
    flash(f"Service '{service.name}' is now {'active' if service.is_active else 'inactive'}.", "success")
    return redirect(url_for("service_management.list_services"))


# ── Project <-> Service database-name mapping ─────────────────────────────

@service_management_bp.route("/mapping")
@login_required
def mapping_page():
    projects = Project.query.filter_by(is_active=True).order_by(Project.name.asc()).all()
    selected_id = request.args.get("project_id", type=int)
    selected = Project.query.get(selected_id) if selected_id else None
    return render_template("service_management/mapping.html", projects=projects, selected=selected,
                            engine_labels=ENGINE_LABELS)


@service_management_bp.route("/mapping/api/data")
@login_required
def mapping_api_data():
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    services = Service.query.filter_by(is_active=True).order_by(
        Service.engine.asc(), Service.display_order.asc(), Service.name.asc()
    ).all()
    mappings = ProjectServiceMapping.query.filter_by(project_id=project.id).all()

    environments = sorted({m.environment for m in mappings}) or ["Production"]
    by_service_env = {(m.service_id, m.environment): m.database_name for m in mappings}

    by_engine = {}
    for s in services:
        by_engine.setdefault(s.engine.value, []).append({
            "service_id": s.id, "name": s.name,
            "mapping": {env: by_service_env.get((s.id, env), "") for env in environments},
        })

    return jsonify({"environments": environments, "engines": by_engine})


@service_management_bp.route("/mapping/api/save", methods=["POST"])
@min_role_required(ToolRole.DBA)
def mapping_api_save():
    data = request.get_json() or {}
    project = Project.query.get(data.get("project_id"))
    if not project:
        return jsonify({"error": "Unknown project_id"}), 400

    entries = data.get("entries") or []
    saved = 0
    for entry in entries:
        service_id = entry.get("service_id")
        environment = (entry.get("environment") or "").strip()
        database_name = (entry.get("database_name") or "").strip()
        if not service_id or not environment:
            continue
        if not Service.query.get(service_id):
            continue

        mapping = ProjectServiceMapping.query.filter_by(
            project_id=project.id, service_id=service_id, environment=environment
        ).first()

        if not database_name:
            if mapping:
                db.session.delete(mapping)
            continue

        if mapping:
            mapping.database_name = database_name
        else:
            db.session.add(ProjectServiceMapping(
                project_id=project.id, service_id=service_id,
                environment=environment, database_name=database_name,
            ))
        saved += 1

    db.session.commit()
    return jsonify({"saved": saved})


@service_management_bp.route("/mapping/api/export-config")
@login_required
def mapping_api_export_config():
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    environment = request.args.get("environment", "")
    engine = request.args.get("engine", "")
    if engine not in DatabaseType._value2member_map_:
        return jsonify({"error": f"Unknown engine: {engine}"}), 400
    if not environment:
        return jsonify({"error": "environment is required"}), 400

    mappings = (
        ProjectServiceMapping.query
        .join(Service, ProjectServiceMapping.service_id == Service.id)
        .filter(
            ProjectServiceMapping.project_id == project.id,
            ProjectServiceMapping.environment == environment,
            Service.engine == DatabaseType(engine),
            Service.is_active.is_(True),
        )
        .order_by(Service.display_order.asc(), Service.name.asc())
        .all()
    )
    if not mappings:
        return jsonify({"error": f"No services mapped for {project.name} / {environment} / {engine}"}), 404

    # Best-effort connection prefill from an existing Server row for this
    # project+engine+environment — convenience only. Password is never
    # auto-filled: the monitoring credential stored on Server may carry
    # broader privileges than the read-only account extraction should use,
    # so it's left blank for the operator to fill in deliberately.
    # Filtered in Python, not SQL: Server.environment is a fixed 4-value
    # enum (production/staging/development/dr) while Schema Diff's
    # environment is an arbitrary string, so an exact case-insensitive
    # match has to tolerate no match at all — safer than risking an enum/
    # text type-cast error against Postgres's native enum column type.
    candidates = [
        s for s in Server.query.filter(
            Server.project_id == project.id, Server.db_type == DatabaseType(engine), Server.is_active.is_(True),
        ).all()
        if s.environment.value.lower() == environment.lower()
    ]
    primary_roles = {"primary", "master"}
    server = next((s for s in candidates if s.role.value in primary_roles), None) or (candidates[0] if candidates else None)

    config = {
        "project": project.name,
        "environment": environment,
        "engine": engine,
        "connection": {
            "host": (server.hostname or server.ip_address) if server else "",
            "port": server.port if server else None,
            "user": server.username if server else "",
            "password": "",
            "password_file": None,
            "connect_timeout": 10,
        },
        "services": [
            {"service": m.service.name, "database": m.database_name} for m in mappings
        ],
        "out_dir": f"snapshots/{project.name}",
        "options": {},
    }

    resp = Response(json.dumps(config, indent=2), mimetype="application/json")
    filename = f"{project.name}-{environment}-{engine}.json".replace(" ", "_")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp
