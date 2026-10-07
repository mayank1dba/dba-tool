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
        # RBAC V2 (Phase 2+): seed the Role/Permission/RolePermission
        # catalog here, once per test, so permission_required()-gated
        # routes (Phase 3A's pilot modules) behave as they would in any
        # real deployment — where an operator has already run
        # `init_rbac_v2.py` once. Without this, permission_required()'s
        # deliberate fail-closed-on-unknown-permission-key behavior
        # (app/auth.py) would deny every request, including ADMIN's, in
        # every test touching a migrated route — not a reflection of
        # real app behavior, just an artifact of the catalog being
        # empty. Cheap and fully idempotent (app/rbac_v2_seed.py).
        from app.rbac_v2_seed import seed_rbac_v2
        seed_rbac_v2(flask_app)
        yield flask_app
        _db.drop_all()


@pytest.fixture(autouse=True)
def _reset_email_rate_limiter():
    """
    email_service's outbound-email rate limiter (global per-minute cap +
    per-recipient cooldown) is deliberately in-memory/module-level, same
    as slow_log's _jobs dict — it must never leak state between tests
    (e.g. two different test functions both sending to
    "user@example.com" would otherwise see the second one blocked by a
    cooldown left over from the first).
    """
    from app.services import email_service
    email_service.reset_rate_limit_state()
    yield
    email_service.reset_rate_limit_state()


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


@pytest.fixture()
def client_as(app):
    """
    Factory fixture for RBAC tests: client_as(ToolRole.VIEWER) returns a
    test client logged in (via the real /login route, same as
    authed_client) as a freshly created ToolUser with that role. Each
    call creates a distinct user so multiple roles can be exercised
    within one test without username collisions.
    """
    from app.models.tool_user import ToolUser

    counter = {"n": 0}

    def _make(role):
        counter["n"] += 1
        username = f"rbac_{role.value}_{counter['n']}"
        with app.app_context():
            user = ToolUser(username=username, email=f"{username}@test.com",
                            role=role, is_active=True)
            user.set_password("TestPass@1")
            _db.session.add(user)
            _db.session.commit()

        client = app.test_client()
        client.post("/login",
                    data={"username": username, "password": "TestPass@1"},
                    follow_redirects=False)
        return client

    return _make
