"""
Projects module.

Basic CRUD for the top-level Project grouping. Working end-to-end so the
skeleton proves the full request -> form -> validation -> DB -> flash ->
redirect pattern that every future module will reuse.
"""

import logging

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from app.auth import permission_required
from app.extensions import db
from app.models.project import Project
from app.modules.schema_diff.loader import project_dir

logger = logging.getLogger(__name__)

projects_bp = Blueprint("projects", __name__, template_folder="../../templates/projects")


@projects_bp.route("/")
@permission_required("projects.view")
def list_projects():
    projects = Project.query.order_by(Project.name.asc()).all()

    # Per-project stats for the card grid: engine + environment breakdown
    stats = {}
    total_servers = 0
    for p in projects:
        servers = p.servers.filter_by(is_active=True).all()
        engines: dict = {}
        envs: dict = {}
        pmm_mapped = 0
        for s in servers:
            engines[s.db_type.value] = engines.get(s.db_type.value, 0) + 1
            envs[s.environment.value] = envs.get(s.environment.value, 0) + 1
            if getattr(s, "pmm_node_name", None):
                pmm_mapped += 1
        stats[p.id] = {
            "server_count": len(servers),
            "engines": engines,
            "envs": envs,
            "pmm_mapped": pmm_mapped,
        }
        total_servers += len(servers)

    return render_template(
        "projects/list.html",
        projects=projects,
        stats=stats,
        total_servers=total_servers,
    )


@projects_bp.route("/new", methods=["GET", "POST"])
@permission_required("projects.create")
def create_project():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        owner = request.form.get("owner", "").strip()

        if not name:
            flash("Project name is required.", "danger")
            return render_template("projects/form.html", project=None, form=request.form)

        if Project.query.filter_by(name=name).first():
            flash(f"A project named '{name}' already exists.", "danger")
            return render_template("projects/form.html", project=None, form=request.form)

        try:
            project = Project(name=name, description=description or None, owner=owner or None)
            db.session.add(project)
            db.session.commit()
            logger.info("Created project '%s'", name)

            # administrative tier, best-effort: the project is already
            # committed above, so a failure here only loses the audit
            # row, never the business action -- see
            # app/services/audit_service.py's record_event() docstring.
            from app.services.audit_service import record_event
            record_event(
                "project.created", "success",
                target_type="Project", target_id=project.id, target_label=project.name,
                detail_fields={"name": project.name},
            )

            # Skip under TESTING: the test suite creates real Project rows
            # against an in-memory DB that's discarded after each test, but
            # a mkdir() is a real filesystem side effect that wouldn't be —
            # it would otherwise pollute the real snapshot directory on every
            # test run (mirrors app/scheduler.py's own TESTING skip).
            if not current_app.config.get("TESTING"):
                try:
                    project_dir(project.name).mkdir(parents=True, exist_ok=True)
                except OSError:
                    logger.exception("Could not create snapshot directory for project '%s'", name)

            flash(f"Project '{name}' created.", "success")
            return redirect(url_for("projects.list_projects"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to create project '%s'", name)
            flash("Could not create the project due to a database error.", "danger")

    return render_template("projects/form.html", project=None, form={})


@projects_bp.route("/<int:project_id>/edit", methods=["GET", "POST"])
@permission_required("projects.edit")
def edit_project(project_id: int):
    project = Project.query.get_or_404(project_id)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        owner = request.form.get("owner", "").strip()
        is_active = request.form.get("is_active") == "on"

        if not name:
            flash("Project name is required.", "danger")
            return render_template("projects/form.html", project=project, form=request.form)

        duplicate = Project.query.filter(
            Project.name == name, Project.id != project_id
        ).first()
        if duplicate:
            flash(f"Another project is already named '{name}'.", "danger")
            return render_template("projects/form.html", project=project, form=request.form)

        old_name, old_description, old_owner, old_is_active = (
            project.name, project.description, project.owner, project.is_active)
        try:
            project.name = name
            project.description = description or None
            project.owner = owner or None
            project.is_active = is_active
            db.session.commit()
            logger.info("Updated project id=%s", project_id)

            changed_fields = []
            if project.name != old_name: changed_fields.append("name")
            if project.description != old_description: changed_fields.append("description")
            if project.owner != old_owner: changed_fields.append("owner")
            if project.is_active != old_is_active: changed_fields.append("is_active")
            if changed_fields:
                from app.services.audit_service import record_event
                record_event(
                    "project.edited", "success",
                    target_type="Project", target_id=project.id, target_label=project.name,
                    detail_fields={"name": project.name, "changed_fields": changed_fields},
                )
            flash(f"Project '{name}' updated.", "success")
            return redirect(url_for("projects.list_projects"))
        except Exception:
            db.session.rollback()
            logger.exception("Failed to update project id=%s", project_id)
            flash("Could not update the project due to a database error.", "danger")

    return render_template("projects/form.html", project=project, form=project.__dict__)


@projects_bp.route("/<int:project_id>/delete", methods=["POST"])
@permission_required("projects.delete")
def delete_project(project_id: int):
    project = Project.query.get_or_404(project_id)
    try:
        name = project.name
        db.session.delete(project)
        db.session.commit()
        logger.info("Deleted project '%s' (id=%s)", name, project_id)

        from app.services.audit_service import record_event
        record_event(
            "project.deleted", "success",
            target_type="Project", target_id=project_id, target_label=name,
            detail_fields={"name": name},
        )
        flash(f"Project '{name}' deleted.", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to delete project id=%s", project_id)
        flash("Could not delete the project - it may still have servers attached.", "danger")
    return redirect(url_for("projects.list_projects"))
