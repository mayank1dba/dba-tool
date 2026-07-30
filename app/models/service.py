"""
Service model.

A Service is a logical application service within an engine (e.g. MySQL's
"Main MySQL", "Session DB", "Hopper"; MongoDB's "Lead MongoDB", "CDR
MongoDB") — NOT tied to any one project or physical database name. Managed
under the Service Management module (admin/DBA only). Every project then
maps each service it uses to its own physical database name via
ProjectServiceMapping — the same service can point at a differently named
database in every project.

Schema Diff compares by Service, never by physical database name — see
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

    mappings = db.relationship(
        "ProjectServiceMapping", backref="service", lazy="dynamic", cascade="all, delete-orphan"
    )

    __table_args__ = (
        db.UniqueConstraint("name", "engine", name="uq_service_name_per_engine"),
    )

    def __repr__(self) -> str:
        return f"<Service {self.name} ({self.engine.value})>"
