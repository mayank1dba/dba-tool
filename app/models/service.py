"""
Service model.

A Service represents one database INSTANCE or cluster (e.g. Tata's "Main
MySQL" server, its separate "Session DB" server, its "Hopper" server) —
NOT a single database. One instance can (and usually does) host many
application databases/schemas; the extraction scripts auto-discover all of
them (see scripts/schema_diff/extract_*.py), excluding system databases.

A Service is a pure logical label (name + engine + description), reusable
across every project — connection info is never stored here. Instead, an
existing Server row (app/models/server.py — the same connection metadata
every other module already uses to reach a customer's DB) is tagged with
`Server.service_id` to say "this Server is the connection for this Service,
in this Server's project+environment". Managed under the Service
Management module (admin-only CRUD); tagging a Server with a Service
happens on the Servers module's own create/edit form.

Schema Diff compares by Service across projects — see
app/modules/schema_diff/ and docs/schema_diff_snapshots.md.
"""

from datetime import datetime

from app.extensions import db
from app.models.server import DatabaseType


class Service(db.Model):
    __tablename__ = "services"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    engine = db.Column(db.Enum(DatabaseType), nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    display_order = db.Column(db.Integer, default=0, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    # Server.service_id -> this. A Service can be backed by many Servers
    # (one per project+environment that runs it); see Server model.
    servers = db.relationship("Server", backref="service", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("name", "engine", name="uq_service_name_per_engine"),
    )

    def __repr__(self) -> str:
        return f"<Service {self.name} ({self.engine.value})>"
