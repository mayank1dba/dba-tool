"""
Admin module — RBAC user management (Admin role only).

Routes:
  GET  /admin/users          — list all tool users
  GET  /admin/users/new      — add user form
  POST /admin/users/new      — create user
  GET  /admin/users/<id>/edit  — edit user form
  POST /admin/users/<id>/edit  — update user
  POST /admin/users/<id>/delete — delete user
  GET  /admin/roles          — permission matrix
"""

from flask import (Blueprint, flash, redirect, render_template,
                   request, url_for, abort)
from flask_login import current_user

from app.extensions import db
from app.models.tool_user import ToolRole, ToolUser
from app.auth import role_required

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/users")
@role_required(ToolRole.ADMIN)
def list_users():
    users = ToolUser.query.order_by(ToolUser.username).all()
    return render_template("admin/users.html", users=users, roles=ToolRole)


@admin_bp.route("/users/new", methods=["GET", "POST"])
@role_required(ToolRole.ADMIN)
def new_user():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email    = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        role_val = request.form.get("role", ToolRole.READONLY.value)
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not username: errors.append("Username is required.")
        if not email:    errors.append("Email is required.")
        if not password: errors.append("Password is required.")
        if ToolUser.query.filter_by(username=username).first():
            errors.append(f"Username '{username}' is already taken.")
        if ToolUser.query.filter_by(email=email).first():
            errors.append(f"Email '{email}' is already registered.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("admin/user_form.html", action="new",
                                   form=request.form, roles=ToolRole)

        user = ToolUser(username=username, email=email,
                        role=ToolRole(role_val), is_active=is_active)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        flash(f"User '{username}' created.", "success")
        return redirect(url_for("admin.list_users"))

    return render_template("admin/user_form.html", action="new",
                           form={}, roles=ToolRole)


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@role_required(ToolRole.ADMIN)
def edit_user(user_id: int):
    user = ToolUser.query.get_or_404(user_id)

    if request.method == "POST":
        username  = request.form.get("username", "").strip()
        email     = request.form.get("email", "").strip()
        password  = request.form.get("password", "")
        role_val  = request.form.get("role", user.role.value)
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not username: errors.append("Username is required.")
        if not email:    errors.append("Email is required.")

        clash_u = ToolUser.query.filter_by(username=username).first()
        if clash_u and clash_u.id != user_id:
            errors.append(f"Username '{username}' is already taken.")
        clash_e = ToolUser.query.filter_by(email=email).first()
        if clash_e and clash_e.id != user_id:
            errors.append(f"Email '{email}' is already registered.")

        # Prevent removing the last admin
        if (ToolRole(role_val) != ToolRole.ADMIN and user.role == ToolRole.ADMIN):
            admin_count = ToolUser.query.filter_by(role=ToolRole.ADMIN,
                                                    is_active=True).count()
            if admin_count <= 1:
                errors.append("Cannot demote — at least one active Admin must remain.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("admin/user_form.html", action="edit",
                                   user=user, form=request.form, roles=ToolRole)

        user.username  = username
        user.email     = email
        user.role      = ToolRole(role_val)
        user.is_active = is_active
        if password:
            user.set_password(password)
        db.session.commit()
        flash(f"User '{username}' updated.", "success")
        return redirect(url_for("admin.list_users"))

    form_data = {"username": user.username, "email": user.email,
                 "role": user.role.value, "is_active": user.is_active}
    return render_template("admin/user_form.html", action="edit",
                           user=user, form=form_data, roles=ToolRole)


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@role_required(ToolRole.ADMIN)
def delete_user(user_id: int):
    user = ToolUser.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You cannot delete your own account.", "danger")
        return redirect(url_for("admin.list_users"))
    # Prevent removing last admin
    if user.role == ToolRole.ADMIN:
        admin_count = ToolUser.query.filter_by(role=ToolRole.ADMIN,
                                                is_active=True).count()
        if admin_count <= 1:
            flash("Cannot delete — at least one active Admin must remain.", "danger")
            return redirect(url_for("admin.list_users"))
    db.session.delete(user)
    db.session.commit()
    flash(f"User '{user.username}' deleted.", "success")
    return redirect(url_for("admin.list_users"))


@admin_bp.route("/roles")
@role_required(ToolRole.ADMIN)
def roles():
    return render_template("admin/roles.html", roles=ToolRole)
