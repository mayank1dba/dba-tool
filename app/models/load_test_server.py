"""
LoadTestServer model.

One row per DEDICATED load-testing database server/instance — never a
production server. Index Impact Tester (app/modules/index_tester/) only
ever runs load against servers registered here, deliberately kept in a
separate table from app/models/server.py's `Server` (which backs every
other monitoring module) so there is zero chance of a load test being
pointed at a server the rest of the tool considers a production node.

The password is never stored in plaintext — same encrypted-property
pattern as `Server` (see app/services/crypto_service.py), since this
column holds a real database credential just like Server's does.
"""

from datetime import datetime

from app.extensions import db
from app.services.crypto_service import decrypt_password, encrypt_password


class LoadTestServer(db.Model):
    __tablename__ = "load_test_servers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    engine = db.Column(db.String(20), nullable=False)  # mysql/mariadb/mongodb/postgresql
    hostname = db.Column(db.String(200), nullable=False)
    port = db.Column(db.Integer, nullable=False)
    username = db.Column(db.String(100), nullable=False)
    _encrypted_password = db.Column("password", db.String(500), nullable=False)
    database_name = db.Column(db.String(100))
    max_connections = db.Column(db.Integer, default=1000)
    environment = db.Column(db.String(50), default="staging")
    notes = db.Column(db.Text)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    runs = db.relationship("LoadTestRun", backref="server", lazy="dynamic")

    @property
    def password(self) -> str:
        return decrypt_password(self._encrypted_password) if self._encrypted_password else ""

    @password.setter
    def password(self, plaintext: str) -> None:
        self._encrypted_password = encrypt_password(plaintext) if plaintext else ""

    def __repr__(self) -> str:
        return f"<LoadTestServer {self.name} ({self.engine}) {self.environment}>"
