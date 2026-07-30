"""
ProjectServiceMapping model.

Maps (Project, Environment, Service) -> physical database name. This is
purely extraction-time configuration metadata — Schema Diff's comparison
engine and loader never read this table at compare time, they only ever
read already-generated snapshot files (see app/modules/schema_diff/loader.py).
This table's only consumer is the Service Management module's "Export
Extraction Configuration" action, which bundles the mappings for one
Project+Environment+Engine into a JSON config file for the standalone
extraction scripts (scripts/schema_diff/extract_*.py --config ...).

"Environment" is deliberately a free-form string here, not a foreign key
to any Environment table — same rationale as Schema Diff's own environment
handling (see loader.py's module docstring): it only needs to match
whatever folder name the resulting snapshot is written under
(SNAPSHOT_STORE_PATH/<project>/<environment>/<engine>.json), and keeping
it a plain string means adding a new environment is a config change, not
a schema migration.
"""

from datetime import datetime

from app.extensions import db


class ProjectServiceMapping(db.Model):
    __tablename__ = "project_service_mappings"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    service_id = db.Column(
        db.Integer, db.ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    environment = db.Column(db.String(60), nullable=False)
    database_name = db.Column(db.String(255), nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    project = db.relationship("Project", backref=db.backref(
        "service_mappings", lazy="dynamic", cascade="all, delete-orphan"
    ))

    __table_args__ = (
        db.UniqueConstraint("project_id", "service_id", "environment",
                             name="uq_mapping_per_project_service_environment"),
    )

    def __repr__(self) -> str:
        return f"<ProjectServiceMapping project={self.project_id} service={self.service_id} env={self.environment} -> {self.database_name}>"
