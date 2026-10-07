"""
Shared pytest fixtures.

Tests use an in-memory SQLite database instead of the real MySQL/Postgres
inventory server, so `pytest` can run anywhere with zero external
dependencies. The production app still uses MySQL/Postgres as configured
in .env - SQLite here is purely a test-isolation choice via SQLAlchemy's
engine-agnostic ORM layer.
"""

import os
import secrets
import weakref

import pytest

os.environ["FERNET_KEY"] = "jUyu1qMGTsiAPk1z5HnYcHcnzEQ35aZFOIhty9Gy8J4="
os.environ["SECRET_KEY"] = "test-secret"

from app import create_app  # noqa: E402
from app.extensions import db as _db  # noqa: E402

# ── CSRF-aware test client ──────────────────────────────────────────────
#
# App-wide CSRF enforcement (app/auth.py's _csrf_before_request) now
# requires a valid X-CSRF-Token/csrf_token on every non-safe-method
# request. Hand-editing every one of the hundreds of client.post/put/
# patch/delete calls across the suite to carry a token would be a huge,
# error-prone mechanical change for no added test signal (those tests
# are about RBAC/business logic, not about CSRF itself). Instead,
# FlaskClient.open is wrapped once, here, so every test client
# transparently gets a real, valid, session-bound token injected as the
# X-CSRF-Token header on any mutating request that doesn't already
# specify one -- it still goes through the exact same
# validate_csrf_token() code path as a real browser request; nothing in
# app code is bypassed or weakened.
#
# A test that specifically wants to prove CSRF rejection passes its own
# X-CSRF-Token value explicitly (missing/garbage/cross-session) -- since
# this wrapper only fills in the header when the caller didn't already
# set it, an explicit (even empty-string) header always wins. For a test
# that needs a *fully absent* token (no header, no form field), pass
# `_omit_csrf=True` to the client call (e.g. `client.post(url, ...,
# _omit_csrf=True)`) to skip auto-injection entirely for that one call.
from flask.testing import FlaskClient  # noqa: E402

_CSRF_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_csrf_token_by_client = weakref.WeakKeyDictionary()
_original_client_open = FlaskClient.open


def seed_csrf_token(client):
    """Returns this test client's (lazily seeded) CSRF token -- the exact
    value the auto-injecting wrapper below uses/would use. CSRF-specific
    tests call this directly to get a real token to assert against, e.g.
    to prove a token seeded for one client/session is rejected on
    another."""
    token = _csrf_token_by_client.get(client)
    if token is None:
        token = secrets.token_urlsafe(32)
        with client.session_transaction() as sess:
            sess["_csrf_token"] = token
        _csrf_token_by_client[client] = token
    return token


def _open_with_auto_csrf(self, *args, **kwargs):
    omit = kwargs.pop("_omit_csrf", False)
    method = str(kwargs.get("method", "GET")).upper()
    if not omit and method in _CSRF_MUTATING_METHODS:
        token = seed_csrf_token(self)
        from werkzeug.datastructures import Headers
        headers = Headers(kwargs.get("headers") or {})
        if "X-CSRF-Token" not in headers:
            headers.set("X-CSRF-Token", token)
        kwargs["headers"] = headers
    return _original_client_open(self, *args, **kwargs)


if not getattr(FlaskClient.open, "_is_csrf_auto_injecting", False):
    # Guards against double-wrapping: this file has no `tests/__init__.py`
    # package marker, so pytest's own conftest auto-discovery imports it
    # as a bare top-level "conftest" module, while any test file that
    # does `from tests.conftest import ...` (an established pattern in
    # this suite, e.g. test_forgot_password.py importing from
    # tests.test_email_service) creates a SECOND, separate module object
    # for the same file via Python's implicit namespace-package
    # resolution -- re-running this module's top-level code a second
    # time. For every other cross-file import in this suite that's
    # harmless (they only define fixtures/helpers); here it would wrap
    # FlaskClient.open twice, with each wrapper's own independent
    # `_csrf_token_by_client` cache racing to reseed the session,
    # corrupting the very token it's supposed to keep consistent.
    _open_with_auto_csrf._is_csrf_auto_injecting = True
    FlaskClient.open = _open_with_auto_csrf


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
