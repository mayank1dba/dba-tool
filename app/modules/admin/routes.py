"""
Admin module — RBAC user management.

RBAC V2 (Phase 3B): list_users/roles (read-only) now require
permission_required("rbac.view"); new_user/edit_user/delete_user/
resend_setup_email (all mutate ToolUser rows or role assignment) now
require permission_required("rbac.manage"). Both are admin-only in the
seeded catalog today, so no effective access changed.

RBAC V2 (Phase 3C): test_email is now gated by
permission_required("settings.manage") instead of the legacy
role_required(ToolRole.ADMIN). It calls the exact same
app.services.email_service.send_test_email() helper, with the same
subject/body and the same bypass-rate-limit/enabled-gate semantics, as
Settings -> Integrations -> Outbound Email's own "Send Test Email"
action (settings/routes.py::test_email_send, already gated by
settings.manage) — functionally equivalent, not a separate concern, so no
new permission key was invented. (This route also has no frontend caller
anywhere in app/templates or app/static/js — it is reachable only via a
direct API call or the test suite, likely a pre-Settings-integration
leftover.) Both routes are admin-only in the seeded catalog today, so no
effective access changed.

The last-active-admin protection in edit_user/delete_user (the raw
`ToolUser.query.filter_by(role=ToolRole.ADMIN, is_active=True).count()`
checks) is untouched by this migration — it is orthogonal to which
decorator gates the route, and Phase 2's generalized
count_active_users_with_system_role() helper was NOT substituted in here
per the Phase 3B instruction to only do so after proving equivalence,
which was out of scope for this pass.

Routes:
  GET  /admin/users          — list all tool users
  GET  /admin/users/new      — add user form
  POST /admin/users/new      — create user
  GET  /admin/users/<id>/edit  — edit user form
  POST /admin/users/<id>/edit  — update user
  POST /admin/users/<id>/delete — delete user
  POST /admin/users/<id>/resend-setup — resend the account-setup email
  POST /admin/test-email     — SMTP configuration smoke test (permission_required("settings.manage"))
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
from app.auth import _build_trusted_url, permission_required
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


def _resolve_assignable_role(role_id_raw, allow_if_unchanged_from=None):
    """
    Validates a role_id submitted from the user create/edit form. Only an
    existing, ACTIVE role (system or custom) may be newly assigned —
    never trusted blindly, never silently falls back to a default on a
    bad value. The one exception: `allow_if_unchanged_from` (the user's
    own CURRENT role_id, passed by edit_user) lets re-submitting that
    same role_id through even if it has since been deactivated — purely
    so editing an otherwise-unrelated field (username, password, active
    flag) on an account whose role was deactivated out from under it
    doesn't force an unintended, unrequested role change just because
    that role no longer appears among the active choices. Returns
    (Role, None) or (None, error_message).
    """
    from app.models.rbac import Role
    try:
        role_id = int(role_id_raw)
    except (TypeError, ValueError):
        return None, "Please choose a valid role."
    role = Role.query.get(role_id)
    if role is None:
        return None, "Please choose a valid, active role."
    if not role.is_active and role_id != allow_if_unchanged_from:
        return None, "Please choose a valid, active role."
    return role, None


def _assignable_roles_for_edit(user):
    """Active roles, plus the user's own current role even if it has
    since been deactivated (see _resolve_assignable_role's docstring) —
    so it still appears, pre-selected, in the edit dropdown instead of
    silently vanishing."""
    from app.models.rbac import Role
    roles = Role.query.filter_by(is_active=True).all()
    if user.rbac_role is not None and not user.rbac_role.is_active:
        roles.append(user.rbac_role)
    return roles


def _legacy_role_for(role) -> ToolRole:
    """
    RBAC V2 Phase 6 — the legacy ToolRole enum value to keep
    ToolUser.role (NOT NULL, never removed) in sync with the real role_id
    assignment:
      - a system role maps 1:1 (its `key` IS a ToolRole value). This is
        also what keeps the existing last-active-ADMIN count query
        (ToolUser.query.filter_by(role=ToolRole.ADMIN, ...), unchanged
        since before RBAC V2) fully accurate without switching to Phase
        2's generalized role_id-based helper: every user whose role_id
        points at the system admin role also always has role==ADMIN here.
      - a custom role has no legacy equivalent, so ToolRole.VIEWER (the
        lowest-privilege value) is stored as an inert placeholder. It is
        NEVER consulted for authorization: ToolUser.has_permission()
        always uses self.rbac_role (role_id) whenever role_id is set, and
        only falls back to this column when role_id is NULL (see that
        method's own docstring) — so a custom-role user can never
        accidentally inherit Viewer's permissions through this column.
    """
    if role.is_system:
        return ToolRole(role.key)
    return ToolRole.VIEWER


@admin_bp.route("/users")
@permission_required("rbac.view")
def list_users():
    users = ToolUser.query.order_by(ToolUser.username).all()
    return render_template("admin/users.html", users=users, roles=ToolRole)


@admin_bp.route("/users/new", methods=["GET", "POST"])
@permission_required("rbac.manage")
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
    from app.models.rbac import Role

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email    = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        is_active = request.form.get("is_active") == "on"
        selected_role, role_error = _resolve_assignable_role(request.form.get("role_id"))

        errors = []
        if not username: errors.append("Username is required.")
        if not email:
            errors.append("Email is required.")
        elif not is_valid_email(email):
            errors.append("Email address is not valid.")
        if role_error:
            errors.append(role_error)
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
                                   form=request.form,
                                   assignable_roles=Role.query.filter_by(is_active=True).all())

        from app.services.audit_service import record_security_critical_event

        user = ToolUser(username=username, email=email,
                        role=_legacy_role_for(selected_role), role_id=selected_role.id,
                        is_active=is_active)
        if password:
            user.set_password(password)
            db.session.add(user)
            db.session.flush()  # assigns user.id for the audit row's target_id
            record_security_critical_event(
                "rbac.user.created", "success",
                target_type="ToolUser", target_id=user.id, target_label=user.username,
                detail_fields={"username": user.username, "role_key": selected_role.key},
            )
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

    default_role = Role.query.filter_by(key=ToolRole.READONLY.value, is_system=True).first()
    return render_template(
        "admin/user_form.html", action="new", form={},
        assignable_roles=Role.query.filter_by(is_active=True).all(),
        default_role_id=default_role.id if default_role else None,
        mail_enabled=email_service.mail_enabled(),
    )


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@permission_required("rbac.manage")
def edit_user(user_id: int):
    from app.models.rbac import Role

    user = ToolUser.query.get_or_404(user_id)

    if request.method == "POST":
        username  = request.form.get("username", "").strip()
        email     = normalize_email(request.form.get("email", ""))
        password  = request.form.get("password", "")
        is_active = request.form.get("is_active") == "on"
        selected_role, role_error = _resolve_assignable_role(
            request.form.get("role_id", user.role_id), allow_if_unchanged_from=user.role_id)

        errors = []
        if not username: errors.append("Username is required.")
        if not email:
            errors.append("Email is required.")
        elif not is_valid_email(email):
            errors.append("Email address is not valid.")
        if role_error:
            errors.append(role_error)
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

        # Prevent removing the last admin. user.role (legacy enum) is the
        # source of truth for "is this user CURRENTLY admin" — see
        # _legacy_role_for()'s docstring on why it's always kept in sync
        # with role_id for system roles, so this check (unchanged since
        # before RBAC V2) remains fully accurate for Phase 6 role_id-based
        # assignment too.
        if selected_role and not errors:
            becomes_non_admin = not (selected_role.is_system and selected_role.key == "admin")
            if user.role == ToolRole.ADMIN and becomes_non_admin:
                admin_count = ToolUser.query.filter_by(role=ToolRole.ADMIN,
                                                        is_active=True).count()
                if admin_count <= 1:
                    errors.append("Cannot demote — at least one active Admin must remain.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("admin/user_form.html", action="edit",
                                   user=user, form=request.form,
                                   assignable_roles=_assignable_roles_for_edit(user))

        from app.services.audit_service import record_security_critical_event

        # Captured before mutation: old_role is a Python object, so its
        # .key stays correct even after user.role_id is reassigned below.
        old_role = user.rbac_role
        changed_fields = []
        if user.username != username: changed_fields.append("username")
        if user.email != email: changed_fields.append("email")
        if user.is_active != is_active: changed_fields.append("is_active")
        if password: changed_fields.append("password")
        role_changed = user.role_id != selected_role.id

        user.username  = username
        user.email     = email
        user.role      = _legacy_role_for(selected_role)
        user.role_id   = selected_role.id
        user.is_active = is_active
        if password:
            user.set_password(password)

        # Two distinct event types, per the Phase 2 scope's requirement to
        # distinguish a role change (security-sensitive privilege change)
        # from a generic field edit — both may fire for one request (e.g.
        # an admin changes email AND role in the same save), each coupled
        # with this same commit below.
        if role_changed:
            record_security_critical_event(
                "rbac.user.role_changed", "success",
                target_type="ToolUser", target_id=user.id, target_label=user.username,
                detail_fields={
                    "username": user.username,
                    "old_role_key": old_role.key if old_role else None,
                    "new_role_key": selected_role.key,
                },
            )
        if changed_fields:
            record_security_critical_event(
                "rbac.user.edited", "success",
                target_type="ToolUser", target_id=user.id, target_label=user.username,
                detail_fields={"username": user.username, "changed_fields": changed_fields},
            )
        db.session.commit()
        flash(f"User '{username}' updated.", "success")
        return redirect(url_for("admin.list_users"))

    current_role_id = user.role_id
    if current_role_id is None:
        # Unbackfilled legacy account (role_id never set) — preselect the
        # matching system role so the dropdown shows something sensible
        # rather than nothing; saving will set role_id explicitly from
        # here on, same as every other account.
        fallback = Role.query.filter_by(key=user.role.value, is_system=True).first()
        current_role_id = fallback.id if fallback else None

    form_data = {"username": user.username, "email": user.email,
                 "role_id": current_role_id, "is_active": user.is_active}
    return render_template("admin/user_form.html", action="edit", user=user, form=form_data,
                           assignable_roles=_assignable_roles_for_edit(user))


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@permission_required("rbac.manage")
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
    from app.services.audit_service import record_security_critical_event

    deleted_id, deleted_username = user.id, user.username
    db.session.delete(user)
    # Coupled with the delete's commit below: target_id/target_label are
    # captured as plain strings (not a live FK), so this audit row
    # survives the deletion it describes, same as any other audit row
    # referencing a since-removed ToolUser via actor_user_id's ON DELETE
    # SET NULL (see app/models/audit_log.py's module docstring).
    record_security_critical_event(
        "rbac.user.deleted", "success",
        target_type="ToolUser", target_id=deleted_id, target_label=deleted_username,
        detail_fields={"username": deleted_username},
    )
    db.session.commit()
    flash(f"User '{user.username}' deleted.", "success")
    return redirect(url_for("admin.list_users"))


@admin_bp.route("/users/<int:user_id>/resend-setup", methods=["POST"])
@permission_required("rbac.manage")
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
@permission_required("settings.manage")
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


_SYSTEM_ROLE_DISPLAY_ORDER = {"admin": 0, "dba": 1, "readonly": 2, "viewer": 3}


@admin_bp.route("/roles")
@permission_required("rbac.view")
def roles():
    """
    RBAC V2 Phase 5/6 — real, database-driven Roles & Permissions matrix.
    Loads the 4 seeded system roles AND every custom role (Phase 6), plus
    the full permission catalog grouped by module per app/rbac_ui.py's
    presentation metadata, each role's currently-granted permission keys,
    its assigned-ToolUser count, and (for custom roles) who may safely
    Edit/Duplicate/Delete it. ADMIN renders as a locked/read-only "always
    full access" row; DBA/Read-only/Viewer and every custom role are
    editable, saved via update_role_permissions() below.
    """
    from app.models.rbac import Permission, Role
    from app.rbac_ui import MODULE_ORDER, action_label
    from app.services.rbac_service import count_assigned_users

    system_roles = Role.query.filter_by(is_system=True).all()
    system_roles.sort(key=lambda r: _SYSTEM_ROLE_DISPLAY_ORDER.get(r.key, 99))
    custom_roles = Role.query.filter_by(is_system=False).order_by(Role.display_name.asc()).all()
    all_roles = system_roles + custom_roles

    all_permissions = Permission.query.order_by(Permission.module.asc(), Permission.key.asc()).all()
    perms_by_module: dict[str, list] = {}
    for p in all_permissions:
        perms_by_module.setdefault(p.module, []).append(p)

    permission_groups = []
    for module_key, label, icon in MODULE_ORDER:
        mod_perms = perms_by_module.get(module_key, [])
        if not mod_perms:
            continue
        permission_groups.append({
            "module": module_key,
            "label": label,
            "icon": icon,
            "permissions": [
                {
                    "key": p.key,
                    "action_label": action_label(p.key),
                    "risk_level": p.risk_level,
                    "description": p.description,
                }
                for p in mod_perms
            ],
        })

    # ADMIN's own row is ignored by the template (it always shows every
    # permission checked+locked, regardless of what's actually seeded
    # here — see Role.has_permission() and this route's own docstring:
    # the UI must never imply ADMIN's access depends on these rows).
    roles_payload = [
        {
            "id": role.id,
            "key": role.key,
            "display_name": role.display_name,
            "description": role.description,
            "is_admin": role.is_system and role.key == "admin",
            "is_system": role.is_system,
            "is_active": role.is_active,
            "granted": sorted(rp.permission.key for rp in role.role_permissions),
            "assigned_user_count": count_assigned_users(role),
        }
        for role in all_roles
    ]

    # Candidate "copy permissions from" templates for the Create Role
    # modal — every role except the real ADMIN (see
    # app/services/rbac_service.py::create_custom_role's docstring for
    # why that one is rejected outright rather than offered).
    copy_from_candidates = [
        {"id": r["id"], "display_name": r["display_name"]}
        for r in roles_payload if not r["is_admin"]
    ]

    return render_template(
        "admin/roles.html",
        system_roles=system_roles,
        custom_roles=custom_roles,
        roles_payload=roles_payload,
        copy_from_candidates=copy_from_candidates,
        permission_groups=permission_groups,
        total_permission_count=len(all_permissions),
        # RBAC V2 UI-consistency fix: the ONLY correct signal for whether
        # mutation controls (Create/Edit/Duplicate/Activate-Deactivate/
        # Delete/Save) should render is the LOGGED-IN VIEWER's own
        # rbac.manage grant — never the selected role's own fields
        # (is_system/is_admin tell you whether a role CAN be mutated at
        # all, not whether THIS user is allowed to mutate it). Computed
        # once, server-side, from the same permission check the mutation
        # routes themselves enforce.
        can_manage_rbac=current_user.has_permission("rbac.manage"),
    )


@admin_bp.route("/api/roles/<int:role_id>/permissions", methods=["POST"])
@permission_required("rbac.manage")
def update_role_permissions(role_id: int):
    """
    RBAC V2 Phase 5 — saves a role's full desired permission set
    (replace semantics: the request's `permission_keys` list becomes
    exactly what the role grants afterward, nothing merged in from the
    old state beyond what's still listed).

    Security properties, all enforced server-side regardless of what the
    UI does or doesn't show:
      - role_id is validated against the DB, not trusted — any existing
        role may be edited EXCEPT the real system ADMIN (is_system and
        key=="admin"), which keeps ADMIN's implicit-all semantics
        un-editable: no client input can ever reach its row. RBAC V2
        Phase 6 extends this from system-roles-only to include custom
        roles (app/services/rbac_service.py's create_custom_role()),
        since there's now something else for it to apply to.
      - every submitted permission key is checked against the live
        Permission catalog; ANY unknown key fails the entire request
        closed (no partial apply) — same fail-closed posture as
        permission_required() itself.
      - the add/remove diff is applied and committed as one transaction;
        any failure rolls back the whole change, never a partial write.
      - a session-bound CSRF token (X-CSRF-Token header) is required —
        enforced app-wide by app/auth.py's before_request hook, not a
        local check here (see that module's docstring for exactly what
        this does and does not protect against).
    """
    from app.models.rbac import Permission, Role, RolePermission

    role = Role.query.get(role_id)
    if role is None or (role.is_system and role.key == "admin"):
        logger.warning(
            "RBAC permission-matrix save rejected: role_id=%s is not editable "
            "(actor=%s)", role_id, current_user.username,
        )
        return jsonify({"ok": False, "message": "This role cannot be edited."}), 400

    data = request.get_json(silent=True) or {}
    submitted = data.get("permission_keys")
    if not isinstance(submitted, list) or not all(isinstance(k, str) for k in submitted):
        return jsonify({"ok": False, "message": "Invalid request payload."}), 400

    submitted_set = set(submitted)
    catalog = {p.key: p for p in Permission.query.all()}
    unknown = submitted_set - catalog.keys()
    if unknown:
        logger.error(
            "RBAC permission-matrix save rejected: unknown permission key(s) %s "
            "(actor=%s role=%s) — denying the entire request.",
            sorted(unknown), current_user.username, role.key,
        )
        return jsonify({"ok": False,
                        "message": f"Unknown permission key(s): {', '.join(sorted(unknown))}"}), 400

    current_rps = {rp.permission.key: rp for rp in role.role_permissions}
    to_add = submitted_set - current_rps.keys()
    to_remove = current_rps.keys() - submitted_set

    try:
        for key in to_remove:
            db.session.delete(current_rps[key])
        for key in to_add:
            db.session.add(RolePermission(
                role_id=role.id, permission_id=catalog[key].id,
                granted_by_id=current_user.id,
            ))
        if to_add or to_remove:
            from app.services.audit_service import record_security_critical_event
            record_security_critical_event(
                "rbac.role.permissions_changed", "success",
                target_type="Role", target_id=role.id, target_label=role.display_name,
                detail_fields={"role_key": role.key, "added": sorted(to_add), "removed": sorted(to_remove)},
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception(
            "RBAC permission-matrix save failed for role=%s (actor=%s)",
            role.key, current_user.username,
        )
        return jsonify({"ok": False, "message": "Could not save changes due to a server error."}), 500

    # WARNING-level audit trail: actor, target role, exact permission keys
    # changed — never any request body beyond these keys, never a secret.
    logger.warning(
        "RBAC permission grant change: actor=%s role=%s added=%s removed=%s",
        current_user.username, role.key, sorted(to_add), sorted(to_remove),
    )

    return jsonify({
        "ok": True,
        "role_id": role.id,
        "granted": sorted(submitted_set),
        "added": sorted(to_add),
        "removed": sorted(to_remove),
        "total": len(submitted_set),
    })


# ── RBAC V2 Phase 6 — custom role management ────────────────────────────
#
# Every mutation route below:
#   - requires permission_required("rbac.manage") (view-only listing
#     already happens inside roles() above, gated by rbac.view);
#   - requires a valid X-CSRF-Token header, enforced app-wide by
#     app/auth.py's before_request hook (not a local check here);
#   - delegates the actual DB-invariant logic to
#     app/services/rbac_service.py, which raises RoleActionError for any
#     rejected action with a safe, user-facing message;
#   - logs actor + target role at WARNING (ERROR for a rejection caused by
#     bad/unvalidated client input), never a request body or secret.

@admin_bp.route("/api/roles", methods=["POST"])
@permission_required("rbac.manage")
def create_role():
    """Creates a new custom role — see rbac_service.create_custom_role()
    for the full set of invariants (key derivation/uniqueness, the ADMIN-
    as-template rejection, validation)."""
    from app.services.rbac_service import RoleActionError, create_custom_role

    data = request.get_json(silent=True) or {}
    copy_from = data.get("copy_from_role_id")
    if copy_from is not None and not isinstance(copy_from, int):
        return jsonify({"ok": False, "message": "Invalid copy_from_role_id."}), 400

    try:
        role = create_custom_role(
            display_name=data.get("display_name", ""),
            description=data.get("description", ""),
            is_active=bool(data.get("is_active", True)),
            copy_from_role_id=copy_from,
            actor=current_user,
        )
    except RoleActionError as exc:
        logger.warning(
            "RBAC role creation rejected: %s (actor=%s)", exc.message, current_user.username,
        )
        return jsonify({"ok": False, "message": exc.message}), exc.status

    logger.warning(
        "RBAC role created: actor=%s role=%s display_name=%r copied_from=%s",
        current_user.username, role.key, role.display_name, copy_from,
    )
    return jsonify({
        "ok": True,
        "role": {
            "id": role.id, "key": role.key, "display_name": role.display_name,
            "description": role.description, "is_active": role.is_active,
            "is_system": False, "is_admin": False,
            "granted": sorted(p.key for p in role.permissions),
            "assigned_user_count": 0,
        },
    }), 201


@admin_bp.route("/api/roles/<int:role_id>/metadata", methods=["POST"])
@permission_required("rbac.manage")
def update_role_metadata_route(role_id: int):
    """Edits a custom role's display name/description/active flag (not
    its key, which is immutable, and not system roles)."""
    from app.models.rbac import Role
    from app.services.rbac_service import RoleActionError, update_role_metadata

    role = Role.query.get(role_id)
    if role is None:
        return jsonify({"ok": False, "message": "Role not found."}), 404

    data = request.get_json(silent=True) or {}
    try:
        update_role_metadata(
            role,
            display_name=data.get("display_name", ""),
            description=data.get("description", ""),
            is_active=bool(data.get("is_active", role.is_active)),
        )
    except RoleActionError as exc:
        logger.warning(
            "RBAC role metadata update rejected for role_id=%s: %s (actor=%s)",
            role_id, exc.message, current_user.username,
        )
        return jsonify({"ok": False, "message": exc.message}), exc.status

    logger.warning(
        "RBAC role metadata updated: actor=%s role=%s display_name=%r is_active=%s",
        current_user.username, role.key, role.display_name, role.is_active,
    )
    return jsonify({
        "ok": True,
        "role": {"id": role.id, "display_name": role.display_name,
                 "description": role.description, "is_active": role.is_active},
    })


@admin_bp.route("/api/roles/<int:role_id>/toggle", methods=["POST"])
@permission_required("rbac.manage")
def toggle_role_route(role_id: int):
    """Quick activate/deactivate for a custom role, independent of the
    full metadata-edit modal."""
    from app.models.rbac import Role
    from app.services.rbac_service import RoleActionError, toggle_role_active

    role = Role.query.get(role_id)
    if role is None:
        return jsonify({"ok": False, "message": "Role not found."}), 404

    try:
        new_state = toggle_role_active(role)
    except RoleActionError as exc:
        logger.warning(
            "RBAC role toggle rejected for role_id=%s: %s (actor=%s)",
            role_id, exc.message, current_user.username,
        )
        return jsonify({"ok": False, "message": exc.message}), exc.status

    logger.warning(
        "RBAC role %s: actor=%s role=%s",
        "activated" if new_state else "deactivated", current_user.username, role.key,
    )
    return jsonify({"ok": True, "role_id": role.id, "is_active": new_state})


@admin_bp.route("/api/roles/<int:role_id>/delete", methods=["POST"])
@permission_required("rbac.manage")
def delete_role_route(role_id: int):
    """Deletes a custom role that has no assigned users (transactionally,
    along with its role_permissions rows). See
    rbac_service.delete_custom_role()'s docstring for the safety checks."""
    from sqlalchemy.exc import IntegrityError

    from app.models.rbac import Role
    from app.services.rbac_service import RoleActionError, delete_custom_role

    role = Role.query.get(role_id)
    if role is None:
        return jsonify({"ok": False, "message": "Role not found."}), 404

    role_key = role.key  # captured before delete for logging
    try:
        delete_custom_role(role)
    except RoleActionError as exc:
        logger.warning(
            "RBAC role deletion rejected for role_id=%s: %s (actor=%s)",
            role_id, exc.message, current_user.username,
        )
        return jsonify({"ok": False, "message": exc.message}), exc.status
    except IntegrityError:
        # Belt-and-braces: a user could be assigned to this role between
        # our own count check and the DELETE (e.g. a concurrent request).
        # tool_users.role_id's FK (no ON DELETE clause -> RESTRICT) is the
        # real backstop here, same safety net as the pre-check above.
        db.session.rollback()
        logger.warning(
            "RBAC role deletion blocked at the database level for role_id=%s "
            "(actor=%s) — likely a concurrent user assignment.",
            role_id, current_user.username,
        )
        return jsonify({"ok": False,
                        "message": "This role is now assigned to a user. Reassign them before deleting it."}), 409

    logger.warning("RBAC role deleted: actor=%s role=%s", current_user.username, role_key)
    return jsonify({"ok": True, "role_id": role_id})
