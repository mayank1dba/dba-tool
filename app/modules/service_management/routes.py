"""
Service Management module.

Manages the logical Service catalog only — a Service represents one
database instance/cluster (e.g. Tata's "Main MySQL" server), not a single
database (see app/models/service.py). Tagging a specific Server with a
Service (so Schema Diff knows which connection backs "Main MySQL" for a
given project+environment) happens on the Servers module's own create/edit
form (app/modules/servers/routes.py) and its "Export Extraction
Configuration" action — not here, since Server already owns all connection
metadata (host/port/credentials) and Schema Diff simply reuses it rather
than duplicating a second connection-storage mechanism.

Routes:
  GET  /service-management/                 - service catalog (list + add/edit/delete/toggle)
  GET  /service-management/new, /<id>/edit  - service form
  POST /service-management/new, /<id>/edit, /<id>/delete, /<id>/toggle

Mutating the catalog reshapes tool-wide configuration (every project's
extraction/comparison depends on it), so it requires ADMIN — mirroring the
admin blueprint's gate for anything at that scope.
"""

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.auth import permission_required
from app.extensions import db
from app.models.server import DatabaseType
from app.models.service import Service

service_management_bp = Blueprint("service_management", __name__)

ENGINE_LABELS = {"mysql": "MySQL", "mariadb": "MariaDB", "mongodb": "MongoDB", "postgresql": "PostgreSQL"}


@service_management_bp.route("/")
@permission_required("service_management.view")
def list_services():
    services = Service.query.order_by(Service.engine.asc(), Service.display_order.asc(), Service.name.asc()).all()
    by_engine = {}
    for s in services:
        by_engine.setdefault(s.engine.value, []).append(s)
    return render_template("service_management/services.html", by_engine=by_engine,
                            engine_labels=ENGINE_LABELS, engines=DatabaseType)


@service_management_bp.route("/new", methods=["GET", "POST"])
@permission_required("service_management.manage")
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

        from app.services.audit_service import record_event
        record_event(
            "service_management.created", "success",
            target_type="Service", target_id=service.id, target_label=service.name,
            detail_fields={"name": service.name},
        )
        flash(f"Service '{name}' created.", "success")
        return redirect(url_for("service_management.list_services"))

    return render_template("service_management/service_form.html", action="new",
                            form={}, engines=DatabaseType, engine_labels=ENGINE_LABELS)


@service_management_bp.route("/<int:service_id>/edit", methods=["GET", "POST"])
@permission_required("service_management.manage")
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

        old = {
            "name": service.name, "engine": service.engine, "description": service.description,
            "display_order": service.display_order, "is_active": service.is_active,
        }
        service.name = name
        service.engine = DatabaseType(engine)
        service.description = description or None
        service.display_order = int(display_order)
        service.is_active = is_active
        db.session.commit()

        changed_fields = [k for k, v in old.items() if getattr(service, k) != v]
        if changed_fields:
            from app.services.audit_service import record_event
            record_event(
                "service_management.edited", "success",
                target_type="Service", target_id=service.id, target_label=service.name,
                detail_fields={"name": service.name, "changed_fields": changed_fields},
            )
        flash(f"Service '{name}' updated.", "success")
        return redirect(url_for("service_management.list_services"))

    return render_template("service_management/service_form.html", action="edit", service=service,
                            form={}, engines=DatabaseType, engine_labels=ENGINE_LABELS)


@service_management_bp.route("/<int:service_id>/delete", methods=["POST"])
@permission_required("service_management.manage")
def delete_service(service_id):
    service = Service.query.get_or_404(service_id)
    name = service.name
    db.session.delete(service)
    db.session.commit()

    from app.services.audit_service import record_event
    record_event(
        "service_management.deleted", "success",
        target_type="Service", target_id=service_id, target_label=name,
        detail_fields={"name": name},
    )
    flash(f"Service '{name}' deleted.", "success")
    return redirect(url_for("service_management.list_services"))


@service_management_bp.route("/<int:service_id>/toggle", methods=["POST"])
@permission_required("service_management.manage")
def toggle_service(service_id):
    service = Service.query.get_or_404(service_id)
    service.is_active = not service.is_active
    db.session.commit()

    from app.services.audit_service import record_event
    record_event(
        "service_management.edited", "success",
        target_type="Service", target_id=service.id, target_label=service.name,
        detail_fields={"name": service.name, "changed_fields": ["is_active"]},
    )
    flash(f"Service '{service.name}' is now {'active' if service.is_active else 'inactive'}.", "success")
    return redirect(url_for("service_management.list_services"))
