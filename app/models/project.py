"""
Project model.

A Project represents one customer/environment grouping (e.g. "Project A").
Each project owns many Servers of potentially different database types
and topologies, exactly as described in the requirements (one project may
have MySQL primary/replicas, MongoDB replica sets, PostgreSQL standby,
MariaDB master-master, all independently).
"""

from datetime import datetime

from app.extensions import db


class Project(db.Model):
    __tablename__ = "projects"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True)
    owner = db.Column(db.String(120), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    servers = db.relationship(
        "Server", backref="project", lazy="dynamic", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Project {self.name}>"

    def server_count(self) -> int:
        return self.servers.count()
