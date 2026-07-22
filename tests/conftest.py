"""
Shared pytest fixtures.

Tests use an in-memory SQLite database instead of the real MySQL/Postgres
inventory server, so `pytest` can run anywhere with zero external
dependencies. The production app still uses MySQL/Postgres as configured
in .env - SQLite here is purely a test-isolation choice via SQLAlchemy's
engine-agnostic ORM layer.
"""

import os

import pytest

os.environ["FERNET_KEY"] = "jUyu1qMGTsiAPk1z5HnYcHcnzEQ35aZFOIhty9Gy8J4="
os.environ["SECRET_KEY"] = "test-secret"

from app import create_app  # noqa: E402
from app.extensions import db as _db  # noqa: E402


@pytest.fixture()
def app():
    flask_app = create_app("testing")

    with flask_app.app_context():
        _db.create_all()
        yield flask_app
        _db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    return _db


@pytest.fixture()
def authed_client(app):
    """Test client pre-logged-in as an admin tool user."""
    from app.models.tool_user import ToolUser, ToolRole
    with app.app_context():
        admin = ToolUser(username="testadmin", email="admin@test.com",
                         role=ToolRole.ADMIN, is_active=True)
        admin.set_password("TestPass@1")
        _db.session.add(admin)
        _db.session.commit()

    client = app.test_client()
    with app.app_context():
        from flask_login import login_user
        from app.models.tool_user import ToolUser
        with client.session_transaction() as sess:
            pass  # ensure session exists
        # Login via the route
        rv = client.post("/login",
                         data={"username": "testadmin", "password": "TestPass@1"},
                         follow_redirects=False)
        # If it redirects (302) login worked; if not something failed
    return client
