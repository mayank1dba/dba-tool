"""
RBAC V2 foundation — Role / Permission / RolePermission.

Phase 2 of the RBAC V2 change set: this file defines the DATA MODEL only.
Nothing in the running application reads from these tables for real
authorization yet — every existing route still uses the legacy
ToolUser.role enum via role_required()/min_role_required() (app/auth.py),
completely unchanged. See ToolUser.has_permission() (app/models/
tool_user.py) for the one new model-level method Phase 2 adds, itself
unused by any route until a later phase.

Why a parallel system instead of replacing ToolUser.role outright: the
Phase 1 audit found real page-vs-action gaps (e.g. VIEWER can currently
create/edit/delete Projects/Servers via direct URL) that must NOT be
silently tightened or loosened by a schema change — a later phase makes
that an explicit, separately-reviewed decision. Keeping both systems live
side by side (this phase) is what makes that possible without a
flag-day cutover, and keeps this phase safely revertible (see
app/rbac_v2_seed.py's module docstring for the migration/rollback shape).

System-role protection (admin/dba/readonly/viewer: not renameable,
not deletable, "admin" not disable-able, a role in use by any ToolUser
not deletable) is DELIBERATELY NOT implemented here via SQLAlchemy event
listeners — that's the kind of "fragile ORM magic" that's easy to get
subtly wrong and hard to debug. The one piece that matters at this phase
(a Role referenced by a ToolUser can't be deleted) is enforced for real,
at the database level, by `tool_users.role_id`'s foreign key (see
app/models/tool_user.py — no ON DELETE clause given, which defaults to
RESTRICT/NO ACTION on every engine this app supports). The rest
(renaming/deleting a system role, disabling "admin") has no UI or API
that could violate it yet — those protections belong at the service/UI
layer in the phase that actually builds that UI, not pre-built here
against nothing.
"""

from datetime import datetime

from app.extensions import db
from app.models.tool_user import ToolUser

# The four built-in roles every ToolUser.role enum value maps to.
SYSTEM_ROLE_KEYS = ("admin", "dba", "readonly", "viewer")


class Role(db.Model):
    __tablename__ = "roles"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False, index=True)
    display_name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)
    # System roles (admin/dba/readonly/viewer) are seeded once by
    # app/rbac_v2_seed.py and are not renameable/deletable through any
    # future UI — is_system is the only signal for that; see this file's
    # module docstring for why no model-level event enforces it yet.
    is_system = db.Column(db.Boolean, nullable=False, default=False)
    # Meaningful for custom roles; always True for the four system
    # roles (nothing ever sets it False for them — see module docstring,
    # "admin cannot be disabled" is a future service/UI-layer rule, not a
    # DB CHECK constraint, since the only thing that could violate it is
    # an admin UI action that doesn't exist yet).
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # use_alter=True: roles.created_by_id -> tool_users.id and (below)
    # tool_users.role_id -> roles.id form a two-table FK cycle. Without
    # this, SQLAlchemy can't determine a create/drop order on backends
    # without ALTER-based constraint deferral and warns on every
    # db.drop_all() (harmless in practice, but noisy in every test run).
    created_by_id = db.Column(db.Integer, db.ForeignKey(
        "tool_users.id", ondelete="SET NULL", use_alter=True, name="fk_roles_created_by_id"
    ), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True, onupdate=datetime.utcnow)

    created_by = db.relationship("ToolUser", foreign_keys=[created_by_id])
    role_permissions = db.relationship(
        "RolePermission",
        back_populates="role",
        # Deletes only this role's own junction rows if the role itself
        # is ever deleted — never cascades to a Permission or a ToolUser.
        # (Deleting a Role that's still referenced by a ToolUser is
        # independently blocked by tool_users.role_id's FK — see above.)
        cascade="all, delete-orphan",
    )

    @property
    def permissions(self):
        """Permission objects currently granted to this role."""
        return [rp.permission for rp in self.role_permissions]

    def has_permission(self, permission_key: str) -> bool:
        """
        The real ADMIN system role is implicitly all-permissions — this
        is the ONE place that shortcut lives; nothing should ever depend
        on `admin`'s role_permissions rows being complete/correct (they
        may be seeded for UI/reporting display only — see
        app/rbac_v2_seed.py). Any OTHER role (including a future custom
        role someone names/displays "Admin") always falls through to a
        real permissions lookup — the shortcut is keyed on `is_system and
        key == "admin"`, never on display_name or is_active alone.
        """
        if self.is_system and self.key == "admin":
            return True
        if not self.is_active:
            return False
        return any(rp.permission.key == permission_key for rp in self.role_permissions)

    def __repr__(self) -> str:
        return f"<Role {self.key}>"


class Permission(db.Model):
    __tablename__ = "permissions"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    module = db.Column(db.String(50), nullable=False, index=True)
    action = db.Column(db.String(20), nullable=False)       # VIEW/EXECUTE/CREATE/MODIFY/DELETE/ADMINISTER
    risk_level = db.Column(db.String(20), nullable=False)   # LOW/MEDIUM/HIGH/CRITICAL
    description = db.Column(db.Text, nullable=True)

    def __repr__(self) -> str:
        return f"<Permission {self.key}>"


class RolePermission(db.Model):
    __tablename__ = "role_permissions"

    role_id = db.Column(db.Integer, db.ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True)
    # No ON DELETE clause -> RESTRICT/NO ACTION (the default on every
    # engine this app supports): a Permission referenced by any
    # role_permissions row cannot be deleted out from under it — this is
    # the "deleting a Permission must not silently create inconsistent
    # state" requirement, enforced at the DB layer, not app logic.
    permission_id = db.Column(db.Integer, db.ForeignKey("permissions.id"), primary_key=True)
    granted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    granted_by_id = db.Column(db.Integer, db.ForeignKey(
        "tool_users.id", ondelete="SET NULL", use_alter=True, name="fk_role_permissions_granted_by_id"
    ), nullable=True)

    role = db.relationship("Role", back_populates="role_permissions")
    permission = db.relationship("Permission")
    granted_by = db.relationship("ToolUser", foreign_keys=[granted_by_id])

    def __repr__(self) -> str:
        return f"<RolePermission role_id={self.role_id} permission_id={self.permission_id}>"


def count_active_users_with_system_role(role_key: str) -> int:
    """
    Phase 3/5 enforcement-point helper: counts active ToolUsers currently
    linked (via role_id) to the named system role. NOT used by any route
    yet — exists so a later phase generalizing the existing legacy
    last-admin protection (app/modules/admin/routes.py's ToolRole.ADMIN-
    based counts, entirely unchanged by this phase) to the new role_id-
    based model has a ready-made, tested building block instead of
    re-deriving the query from scratch. Also the natural place a future
    fix for the deactivation gap Phase 1 found (the last ADMIN can
    currently be deactivated — only delete/demote are blocked today)
    should hook in.
    """
    return (
        ToolUser.query
        .join(Role, ToolUser.role_id == Role.id)
        .filter(Role.key == role_key, Role.is_system.is_(True), ToolUser.is_active.is_(True))
        .count()
    )
