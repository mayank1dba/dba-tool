"""
RBAC V2 Phase 6 — custom role management business logic.

Centralizes the operations app/modules/admin/routes.py's Phase 6 routes
call, keeping routes.py a thin HTTP layer (validate request shape, call
here, translate the result into a JSON response) — the same separation
this app already uses for app/services/email_service.py and
app/services/crypto_service.py.

Nothing here is itself an authorization boundary: every caller sits
behind permission_required("rbac.manage")/("rbac.view") at the route
layer — these functions assume that's already been checked and focus
purely on the DB-level invariants: key uniqueness, system-role
protection, safe deletion, and safe ADMIN-template cloning.
"""

import re

from app.extensions import db
from app.models.rbac import Permission, Role, RolePermission
from app.models.tool_user import ToolUser

_SLUG_COLLAPSE_RE = re.compile(r"[^a-z0-9]+")

MAX_DISPLAY_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 1000


class RoleActionError(Exception):
    """Raised for any rejected role-management action; carries a safe,
    user-facing message and the HTTP status the route should return."""
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def slugify(display_name: str) -> str:
    """'L1 DBA' -> 'l1-dba'. Collapses runs of non [a-z0-9] into one '-'
    and strips leading/trailing '-'. Never returns an empty string for
    any non-blank input (falls back to 'role' if the name is all
    symbols/whitespace)."""
    s = _SLUG_COLLAPSE_RE.sub("-", display_name.strip().lower()).strip("-")
    return s or "role"


def unique_role_key(display_name: str) -> str:
    """
    Generates an immutable role key from display_name, resolving a
    case-insensitive collision against every existing Role.key (including
    the 4 system keys, so a custom role can never be named e.g. "Admin"
    and collide with/shadow the real system "admin" key — it becomes
    "admin-2" instead) by appending -2, -3, ... This is the ONLY place a
    key is ever derived; nothing lets a caller supply a key directly, and
    nothing ever renames one after creation.
    """
    base = slugify(display_name)
    existing = {k.lower() for (k,) in db.session.query(Role.key).all()}
    if base not in existing:
        return base
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _validate_display_name(display_name: str) -> str:
    display_name = (display_name or "").strip()
    if not display_name:
        raise RoleActionError("Display name is required.")
    if len(display_name) > MAX_DISPLAY_NAME_LENGTH:
        raise RoleActionError(
            f"Display name is too long (max {MAX_DISPLAY_NAME_LENGTH} characters).")
    return display_name


def _validate_description(description: str | None) -> str | None:
    description = (description or "").strip() or None
    if description and len(description) > MAX_DESCRIPTION_LENGTH:
        raise RoleActionError(
            f"Description is too long (max {MAX_DESCRIPTION_LENGTH} characters).")
    return description


def create_custom_role(display_name: str, description: str | None, is_active: bool,
                       copy_from_role_id, actor: ToolUser) -> Role:
    """
    Creates a new, non-system role. If `copy_from_role_id` is given, the
    new role starts with that role's current explicit permission grants.

    ADMIN can never be used as a copy-from template: its role_permissions
    rows are display/reporting-only (see app/models/rbac.py — the real
    "admin" system role's access comes entirely from Role.has_permission()'s
    is_system+key=="admin" shortcut, never from these rows). Copying them
    literally would produce a new role whose UI looks like "full access"
    but structurally behaves like none of ADMIN's actual implicit grant —
    a misleading trap. Rejected outright with a clear message; the admin
    creating the role picks permissions explicitly instead (via this
    create call with no template, then the Phase 5 permission matrix).
    """
    display_name = _validate_display_name(display_name)
    description = _validate_description(description)

    copy_keys: list[str] = []
    if copy_from_role_id is not None:
        source = Role.query.get(copy_from_role_id)
        if source is None:
            raise RoleActionError("The role to copy permissions from was not found.")
        if source.is_system and source.key == "admin":
            raise RoleActionError(
                "Admin cannot be used as a copy-from template — its access is "
                "implicit, not a real grant list. Choose a different role, or "
                "select permissions manually after creating this role.")
        copy_keys = [p.key for p in source.permissions]

    key = unique_role_key(display_name)
    role = Role(key=key, display_name=display_name, description=description,
               is_system=False, is_active=bool(is_active), created_by_id=actor.id)
    db.session.add(role)
    db.session.flush()  # assigns role.id for the RolePermission rows below

    if copy_keys:
        perms = {p.key: p for p in Permission.query.filter(Permission.key.in_(copy_keys)).all()}
        for pkey in copy_keys:
            perm = perms.get(pkey)
            if perm:
                db.session.add(RolePermission(role_id=role.id, permission_id=perm.id,
                                              granted_by_id=actor.id))

    from app.services.audit_service import record_security_critical_event
    record_security_critical_event(
        "rbac.role.created", "success",
        target_type="Role", target_id=role.id, target_label=role.display_name,
        detail_fields={"role_key": role.key, "display_name": role.display_name},
    )
    db.session.commit()
    return role


def update_role_metadata(role: Role, display_name: str, description: str | None,
                         is_active: bool) -> None:
    """Edits a custom role's display name/description/active flag. The
    key is never touched — immutable after creation (see unique_role_key)."""
    if role.is_system:
        raise RoleActionError("System roles cannot be edited here.")

    old_display_name, old_description, old_is_active = role.display_name, role.description, role.is_active
    role.display_name = _validate_display_name(display_name)
    role.description = _validate_description(description)
    role.is_active = bool(is_active)

    changed_fields = []
    if role.display_name != old_display_name: changed_fields.append("display_name")
    if role.description != old_description: changed_fields.append("description")
    if role.is_active != old_is_active: changed_fields.append("is_active")
    if changed_fields:
        from app.services.audit_service import record_security_critical_event
        record_security_critical_event(
            "rbac.role.edited", "success",
            target_type="Role", target_id=role.id, target_label=role.display_name,
            detail_fields={"role_key": role.key, "changed_fields": changed_fields},
        )
    db.session.commit()


def toggle_role_active(role: Role) -> bool:
    """Flips is_active for a custom role; returns the new value. A
    deactivated role grants zero permissions to every user assigned to it
    (Role.has_permission()'s own is_active check) — this never deletes or
    reassigns anything, purely flips the flag."""
    if role.is_system:
        raise RoleActionError("System roles cannot be deactivated.")
    role.is_active = not role.is_active

    from app.services.audit_service import record_security_critical_event
    record_security_critical_event(
        "rbac.role.edited", "success",
        target_type="Role", target_id=role.id, target_label=role.display_name,
        detail_fields={"role_key": role.key, "changed_fields": ["is_active"]},
    )
    db.session.commit()
    return role.is_active


def count_assigned_users(role: Role) -> int:
    return ToolUser.query.filter_by(role_id=role.id).count()


def delete_custom_role(role: Role) -> None:
    """
    Deletes a custom role and its role_permissions rows (ORM cascade via
    Role.role_permissions' delete-orphan — see app/models/rbac.py).
    Refuses if ANY ToolUser (active or not) still references it — the
    same invariant tool_users.role_id's FK (no ON DELETE clause, so
    RESTRICT) already enforces at the DB layer; this just gives a clear
    message instead of a raw IntegrityError.
    """
    if role.is_system:
        raise RoleActionError("System roles cannot be deleted.")
    assigned = count_assigned_users(role)
    if assigned:
        people = "user" if assigned == 1 else "users"
        them = "that user" if assigned == 1 else "those users"
        raise RoleActionError(
            f"This role is assigned to {assigned} {people}. "
            f"Reassign {them} before deleting it.")

    role_id, role_key, role_label = role.id, role.key, role.display_name
    db.session.delete(role)
    from app.services.audit_service import record_security_critical_event
    record_security_critical_event(
        "rbac.role.deleted", "success",
        target_type="Role", target_id=role_id, target_label=role_label,
        detail_fields={"role_key": role_key},
    )
    db.session.commit()
