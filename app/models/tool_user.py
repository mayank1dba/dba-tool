"""
ToolUser — accounts for the DBA Ops Tool itself (not the monitored DB users).

Roles (ordered by privilege level, highest first):
  admin     — full access including RBAC management and settings
  dba       — all monitoring + kill/explain queries; no RBAC/settings
  readonly  — view + run checks; no kill queries, no CRUD on servers/projects
  viewer    — dashboard only

Passwords are hashed with werkzeug's pbkdf2:sha256 (256 000 iterations).
"""

import enum
import re
from datetime import datetime

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db

# Deliberately permissive shape check (not a full RFC 5322 parser) — good
# enough to reject obvious typos/garbage without rejecting a legitimate
# address a stricter regex might miss.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# The ONE password policy for this app — applied identically everywhere a
# password is set (admin create/edit, self-service reset, self-service
# change). This is the pre-existing policy (auth.py's reset_password route
# already enforced "at least 8 characters" before this change set); nothing
# stricter is introduced here, only centralized and applied consistently —
# previously admin/routes.py's create/edit-user forms enforced no length
# requirement at all.
PASSWORD_MIN_LENGTH = 8


def normalize_email(value: str | None) -> str:
    """Trim + lowercase. Applied at every write path so 'Admin@X.com' and
    'admin@x.com' can never become two different accounts/reset identities
    going forward. Does not retroactively rewrite rows created before this
    change set — see the email onboarding change set report."""
    return (value or "").strip().lower()


def is_valid_email(value: str) -> bool:
    value = (value or "").strip()
    return bool(value) and len(value) <= 255 and bool(_EMAIL_RE.match(value))


def validate_password_policy(password: str) -> str | None:
    """Return an error message if `password` violates policy, else None."""
    if not password:
        return "Password is required."
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters."
    return None


class ToolRole(str, enum.Enum):
    ADMIN    = "admin"
    DBA      = "dba"
    READONLY = "readonly"
    VIEWER   = "viewer"


# Ordered privilege level — higher index = more privilege
_ROLE_LEVEL = {
    ToolRole.VIEWER:   0,
    ToolRole.READONLY: 1,
    ToolRole.DBA:      2,
    ToolRole.ADMIN:    3,
}


class ToolUser(UserMixin, db.Model):
    __tablename__ = "tool_users"

    id            = db.Column(db.Integer, primary_key=True)
    username      = db.Column(db.String(80),  nullable=False, unique=True)
    email         = db.Column(db.String(255), nullable=False, unique=True)
    password_hash = db.Column(db.String(256), nullable=False)
    role          = db.Column(db.Enum(ToolRole), nullable=False, default=ToolRole.READONLY)
    is_active     = db.Column(db.Boolean, nullable=False, default=True)
    last_login    = db.Column(db.DateTime, nullable=True)
    created_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    theme         = db.Column(db.String(20), nullable=False, default="light")
    contrast      = db.Column(db.String(20), nullable=False, default="normal")

    # --- Password reset ---------------------------------------------------
    reset_token          = db.Column(db.String(100), nullable=True, unique=True)
    reset_token_expiry   = db.Column(db.DateTime, nullable=True)
    # Simple rolling-window counter for rate limiting (max 3 requests/hour) —
    # reset when the window is older than an hour, incremented otherwise.
    reset_request_count       = db.Column(db.Integer, nullable=False, default=0)
    reset_request_window_start = db.Column(db.DateTime, nullable=True)

    # --- RBAC V2 (foundation only — see app/models/rbac.py) ---------------
    # Nullable and unenforced by any route yet: every existing decorator
    # (role_required/min_role_required, app/auth.py) still reads the
    # `role` enum above, completely unchanged. Named `rbac_role` rather
    # than `role` specifically so it can never be confused with, or
    # silently shadow, the existing column at any call site.
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"), nullable=True, index=True)
    rbac_role = db.relationship("Role", foreign_keys=[role_id])

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    def has_role(self, *roles: ToolRole) -> bool:
        """Return True if user's role matches any of the given roles."""
        return self.role in roles

    def has_min_role(self, min_role: ToolRole) -> bool:
        """Return True if user's privilege level >= min_role."""
        return _ROLE_LEVEL.get(self.role, 0) >= _ROLE_LEVEL.get(min_role, 0)

    @property
    def role_label(self) -> str:
        """
        RBAC V2 Phase 6: for a user assigned a CUSTOM role (role_id set,
        rbac_role.is_system False), shows that role's own display_name
        ("Intern", "L1 DBA", ...) instead of the inert legacy enum
        placeholder (always ToolRole.VIEWER for a custom-role user — see
        app/modules/admin/routes.py::_legacy_role_for()) which would
        otherwise misleadingly read "Viewer" everywhere this label is
        shown (topbar, onboarding email, etc.).

        Deliberately UNCHANGED for every system-role user (admin/dba/
        readonly/viewer), even when role_id is set: falls through to the
        exact same `self.role.value.capitalize()` as before RBAC V2
        existed, so no existing surface (e.g. the account-setup email's
        role text) changes wording for any pre-existing account type.
        """
        if self.rbac_role is not None and not self.rbac_role.is_system:
            return self.rbac_role.display_name
        return self.role.value.capitalize()

    def has_permission(self, permission_key: str) -> bool:
        """
        RBAC V2 (foundation only, see app/models/rbac.py) — not called by
        any route yet; every current route still enforces via
        has_role()/has_min_role() above, completely unchanged.

        Never caches anything from the Flask session: always re-reads
        self.rbac_role (and, through it, its permissions) fresh from the
        DB-backed relationship on every call, so a permission change
        takes effect on this user's very next request with no re-login
        required — the same freshness property the existing role system
        already has (see app/auth.py's user_loader, unchanged).
        """
        if not self.is_active:
            return False
        role = self.rbac_role
        if role is None:
            # Compatibility fallback for an account not yet backfilled to
            # role_id (e.g. created after the one-time backfill script
            # ran, before a later phase sets role_id directly on
            # creation). Resolves the equivalent SYSTEM role from the
            # legacy `role` enum at call time instead of failing closed
            # outright. This can only ever grant exactly what the
            # account's own existing legacy role already implies via
            # role_required()/min_role_required() elsewhere — never
            # more — so it carries no privilege-escalation risk: it
            # exists purely so an unbackfilled account doesn't end up
            # with a DIFFERENT (and in particular never a GREATER)
            # permission set than a backfilled account with the same
            # legacy role would have.
            from app.models.rbac import Role
            role = Role.query.filter_by(key=self.role.value, is_system=True).first()
        if role is None:
            return False
        return role.has_permission(permission_key)

    def __repr__(self) -> str:
        return f"<ToolUser {self.username} ({self.role.value})>"
