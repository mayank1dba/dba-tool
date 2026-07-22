"""
One-time setup script: creates the inventory tables (projects, servers) on
the configured MySQL/PostgreSQL server.

Run once after setting up .env:
    python init_db.py

This uses SQLAlchemy's create_all() rather than a full migration framework
(Alembic/Flask-Migrate) to keep the dependency list minimal for this
skeleton. If the schema needs to evolve later with zero-downtime migrations,
add Flask-Migrate at that point (see README "Future Improvements").

IMPORTANT: This script does NOT touch any customer database server. It only
creates tables in the tool's own inventory database, where the connection
details for customer servers will be stored as rows.
"""

from dotenv import load_dotenv

load_dotenv()

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models.project import Project  # noqa: E402,F401
from app.models.server import Server  # noqa: E402,F401


def main() -> None:
    app = create_app()
    with app.app_context():
        db.create_all()
        print("Inventory tables created (or already existed): projects, servers")


if __name__ == "__main__":
    app = create_app()
    with app.app_context():
        db.create_all()
        _run_migrations()
        _init_rbac()
        print("Database initialised successfully.")
