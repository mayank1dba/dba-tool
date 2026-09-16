"""
Admin module — RBAC user management (Admin role only).

Routes:
  GET  /admin/users          — list all tool users
  GET  /admin/users/new      — add user form
  POST /admin/users/new      — create user
  GET  /admin/users/<id>/edit  — edit user form
  POST /admin/users/<id>/edit  — update user
  POST /admin/users/<id>/delete — delete user
  POST /admin/users/<id>/resend-setup — resend the account-setup email
  POST /admin/test-email     — ADMIN-only SMTP configuration smoke test
  GET  /admin/roles          — permission matrix
"""

import logging
import secrets
from datetime import datetime, timedelta

from flask import (Blueprint, flash, jsonify, redirect,
                   render_template, request, url_for, abort)
from flask_login import current_user

from app.extensions import db
from app.models.tool_user import (
    ToolRole, ToolUser, is_valid_email, normalize_email, validate_password_policy,
)
from app.auth import _build_trusted_url, role_required
from app.services import email_service
from app.services.email_service import (
    get_account_setup_expiry_minutes, send_account_created_email, send_test_email,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")
logger = logging.getLogger(__name__)


def _setup_token_ttl() -> timedelta:
    return timedelta(minutes=get_account_setup_expiry_minutes())


def _issue_setup_email(user: ToolUser) -> None:
    """
    Generate a fresh account-setup token (reusing the same reset_token/
    reset_token_expiry columns password-reset already uses — a "set your
    password" link and a "reset your password" link are the same
    operation from the token's point of view, so no schema change was
    needed for onboarding) and email it. Overwriting reset_token here
    invalidates any previously-issued setup/reset token for this user —
    see auth.py's forgot_password() for the identical reasoning.

    Never raises: on a skip/failure the caller (new_user/resend_setup_
    email) is expected to flash a warning from the returned MailResult,
    but account creation itself must not be rolled back over an email
    problem (see the change set report's "email failure transaction
    semantics" section) — so this only logs, it never surfaces an
    exception to its caller.
    """
    user.reset_token = secrets.token_urlsafe(32)
    ttl = _setup_token_ttl()
    user.reset_token_expiry = datetime.utcnow() + ttl
    db.session.commit()

    setup_url = _build_trusted_url(url_for("auth.reset_password", token=user.reset_token))
    result = send_account_created_email(
        to=user.email, username=user.username, role=user.role_label,
        setup_url=setup_url, expiry_hours=ttl.total_seconds() / 3600,
    )
    if not result.sent:
        logger.warning("Account setup email not delivered for %s: %s",
                       user.username, result.skipped_reason or result.error)
    return result


@admin_bp.route("/users")
@role_required(ToolRole.ADMIN)
def list_users():
    users = ToolUser.query.order_by(ToolUser.username).all()
    return render_template("admin/users.html", users=users, roles=ToolRole)


@admin_bp.route("/users/new", methods=["GET", "POST"])
@role_required(ToolRole.ADMIN)
def new_user():
    """
    Two supported creation paths, chosen by whether ADMIN fills in the
    password field — see the change set report's "User onboarding flow"
    section for why this is the minimal-compatible design rather than a
    full invitation-only redesign:

    - Password left blank (preferred, requires MAIL_ENABLED=true): the
      account is created with an unusable random password nobody is ever
      told, and a one-time "set your password" email is sent — the admin
      never sees or transmits a plaintext credential.
    - Password filled in (legacy path, always available): the admin sets
      the initial password directly, exactly as before this change set.
      No email is sent for this path — there is no link to send.
    """
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email    = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        role_val = request.form.get("role", ToolRole.READONLY.value)
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not username: errors.append("Username is required.")
        if not email:
            errors.append("Email is required.")
        elif not is_valid_email(email):
            errors.append("Email address is not valid.")
        if password:
            policy_error = validate_password_policy(password)
            if policy_error:
                errors.append(policy_error)
        elif not email_service.mail_enabled():
            errors.append(
                "Outbound email is disabled (Settings -> Integrations -> "
                "Outbound Email) — enter an initial password, or ask an "
                "administrator to enable email so a setup email can be "
                "sent instead."
            )
        if ToolUser.query.filter_by(username=username).first():
            errors.append(f"Username '{username}' is already taken.")
        if email and ToolUser.query.filter(db.func.lower(ToolUser.email) == email).first():
            errors.append(f"Email '{email}' is already registered.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("admin/user_form.html", action="new",
                                   form=request.form, roles=ToolRole)

        user = ToolUser(username=username, email=email,
                        role=ToolRole(role_val), is_active=is_active)
        if password:
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            flash(f"User '{username}' created.", "success")
        else:
            # Unusable placeholder: a random value no one is ever shown,
            # long enough that set_password's hash cost is the only
            # meaningful defense needed — this hash is never intended to
            # authenticate anything, only to satisfy password_hash's
            # NOT NULL constraint until the user sets their own via the
            # setup email link.
            user.set_password(secrets.token_urlsafe(32))
            db.session.add(user)
            db.session.commit()
            # Account creation is committed regardless of what happens
            # next — email delivery failing must never roll back or
            # duplicate the user row (see report, Phase 15).
            result = _issue_setup_email(user)
            if result.sent:
                flash(f"User '{username}' created. A setup email was sent to {email}.", "success")
            else:
                flash(
                    f"User '{username}' created, but the setup email could not be sent "
                    f"({result.skipped_reason or result.error}). Use \"Resend setup email\" "
                    f"once SMTP is configured.", "warning",
                )
        return redirect(url_for("admin.list_users"))

    return render_template("admin/user_form.html", action="new",
                           form={}, roles=ToolRole, mail_enabled=email_service.mail_enabled())


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@role_required(ToolRole.ADMIN)
def edit_user(user_id: int):
    user = ToolUser.query.get_or_404(user_id)

    if request.method == "POST":
        username  = request.form.get("username", "").strip()
        email     = normalize_email(request.form.get("email", ""))
        password  = request.form.get("password", "")
        role_val  = request.form.get("role", user.role.value)
        is_active = request.form.get("is_active") == "on"

        errors = []
        if not username: errors.append("Username is required.")
        if not email:
            errors.append("Email is required.")
        elif not is_valid_email(email):
            errors.append("Email address is not valid.")
        if password:
            policy_error = validate_password_policy(password)
            if policy_error:
                errors.append(policy_error)

        clash_u = ToolUser.query.filter_by(username=username).first()
        if clash_u and clash_u.id != user_id:
            errors.append(f"Username '{username}' is already taken.")
        clash_e = ToolUser.query.filter(db.func.lower(ToolUser.email) == email).first() if email else None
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


@admin_bp.route("/users/<int:user_id>/resend-setup", methods=["POST"])
@role_required(ToolRole.ADMIN)
def resend_setup_email(user_id: int):
    """
    Re-send the "set your password" email for a user who hasn't completed
    onboarding yet, without creating a second account. Generating a fresh
    reset_token overwrites (and therefore invalidates) any token already
    outstanding for this user — see _issue_setup_email's docstring.
    """
    user = ToolUser.query.get_or_404(user_id)
    if not user.is_active:
        flash(f"Cannot send a setup email — '{user.username}' is inactive.", "danger")
        return redirect(url_for("admin.list_users"))

    result = _issue_setup_email(user)
    if result.sent:
        flash(f"Setup email re-sent to {user.email}.", "success")
    else:
        flash(f"Could not send setup email to {user.email}: "
              f"{result.skipped_reason or result.error}", "danger")
    return redirect(url_for("admin.list_users"))


@admin_bp.route("/test-email", methods=["POST"])
@role_required(ToolRole.ADMIN)
def test_email():
    """
    ADMIN-only SMTP smoke test — sends a single test email to an address
    the admin explicitly supplies (never a stored/guessed address), so an
    admin can confirm MAIL_* configuration works without waiting for a
    real onboarding/reset email. Never echoes MAIL_PASSWORD or any other
    SMTP config value back in the response.
    """
    data = request.get_json(silent=True) or {}
    to = normalize_email(data.get("to", ""))
    if not is_valid_email(to):
        return jsonify({"ok": False, "message": "Enter a valid email address."}), 400

    result = send_test_email(to)
    if result.sent:
        return jsonify({"ok": True, "message": f"Test email sent to {to}."})
    return jsonify({"ok": False, "message": result.skipped_reason or result.error})


@admin_bp.route("/roles")
@role_required(ToolRole.ADMIN)
def roles():
    return render_template("admin/roles.html", roles=ToolRole)
