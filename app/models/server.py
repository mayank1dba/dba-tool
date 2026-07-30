"""
Server model.

One row per database node the tool knows about, regardless of engine
(MySQL, MariaDB, MongoDB, PostgreSQL, ...) or role (primary, replica,
hidden, arbiter, standby, etc.). This single flexible table is what every
future module (Health, Replication, Backup, Locks, ...) will query to
know which servers exist and how to connect to them - no agent installed
on the servers themselves, just connection metadata stored here.

The password is never stored in plaintext - see app/services/crypto_service.py.
"""

import enum
from datetime import datetime

from app.extensions import db
from app.services.crypto_service import decrypt_password, encrypt_password


class DatabaseType(str, enum.Enum):
    MYSQL = "mysql"
    MARIADB = "mariadb"
    MONGODB = "mongodb"
    POSTGRESQL = "postgresql"


class Environment(str, enum.Enum):
    PRODUCTION = "production"
    STAGING = "staging"
    DEVELOPMENT = "development"
    DR = "dr"  # disaster recovery


class ServerRole(str, enum.Enum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    REPLICA = "replica"
    HIDDEN = "hidden"
    ARBITER = "arbiter"
    STANDBY = "standby"
    MASTER = "master"  # for master-master topologies


class Server(db.Model):
    __tablename__ = "servers"

    id = db.Column(db.Integer, primary_key=True)

    project_id = db.Column(
        db.Integer, db.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # Optional: tags this Server as the connection to use when extracting
    # a Schema Diff Service's snapshot for this project+environment (see
    # app/models/service.py). Most Servers have no Service association —
    # this is purely a Schema Diff concern, unrelated to monitoring.
    service_id = db.Column(
        db.Integer, db.ForeignKey("services.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # --- Identity -------------------------------------------------------
    name = db.Column(db.String(120), nullable=False)  # friendly label, e.g. "mysql-prod-01"
    environment = db.Column(db.Enum(Environment), nullable=False, default=Environment.PRODUCTION)
    db_type = db.Column(db.Enum(DatabaseType), nullable=False, index=True)
    role = db.Column(db.Enum(ServerRole), nullable=False, default=ServerRole.PRIMARY)

    # --- Connection -------------------------------------------------------
    hostname = db.Column(db.String(255), nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)  # IPv4 or IPv6
    port = db.Column(db.Integer, nullable=False)
    username = db.Column(db.String(120), nullable=False)
    _encrypted_password = db.Column("encrypted_password", db.String(500), nullable=True)

    # SSH is only needed for the handful of checks that cannot be done via
    # the DB protocol itself (e.g. reading OS-level disk/CPU/RAM, or tailing
    # an error log file). Optional and only used when present.
    ssh_host = db.Column(db.String(255), nullable=True)
    ssh_port = db.Column(db.Integer, nullable=True, default=22)
    ssh_username = db.Column(db.String(120), nullable=True)
    _ssh_encrypted_password = db.Column("ssh_encrypted_password", db.String(500), nullable=True)
    ssh_key_path = db.Column(db.String(500), nullable=True)  # alternative to password auth

    # --- Metadata -------------------------------------------------------
    location = db.Column(db.String(120), nullable=True)  # e.g. datacenter / cloud region
    tags = db.Column(db.String(255), nullable=True)  # comma-separated, kept simple on purpose
    owner = db.Column(db.String(120), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # --- PMM integration ------------------------------------------------
    # The node_name label as it appears in PMM / VictoriaMetrics.
    # Example: "AcefoneUkhopper", "AcefoneUkmainDB1"
    # When set, the dashboard pulls live CPU/memory/disk/connections for
    # this server from PMM. When blank, PMM metrics are skipped for this
    # server and it falls back to direct DB checks.
    pmm_node_name = db.Column(db.String(255), nullable=True)
    is_docker     = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    __table_args__ = (
        db.UniqueConstraint("project_id", "name", name="uq_server_name_per_project"),
    )

    # ------------------------------------------------------------------
    # Password helpers - callers should never touch _encrypted_password
    # directly. This keeps encryption/decryption in exactly one place.
    # ------------------------------------------------------------------
    @property
    def password(self) -> str:
        return decrypt_password(self._encrypted_password) if self._encrypted_password else ""

    @password.setter
    def password(self, plaintext: str) -> None:
        self._encrypted_password = encrypt_password(plaintext) if plaintext else None

    @property
    def ssh_password(self) -> str:
        return (
            decrypt_password(self._ssh_encrypted_password)
            if self._ssh_encrypted_password
            else ""
        )

    @ssh_password.setter
    def ssh_password(self, plaintext: str) -> None:
        self._ssh_encrypted_password = encrypt_password(plaintext) if plaintext else None

    def __repr__(self) -> str:
        return f"<Server {self.name} ({self.db_type.value}/{self.role.value})>"
