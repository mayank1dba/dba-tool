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
from datetime import datetime

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db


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
        return self.role.value.capitalize()

    def __repr__(self) -> str:
        return f"<ToolUser {self.username} ({self.role.value})>"
