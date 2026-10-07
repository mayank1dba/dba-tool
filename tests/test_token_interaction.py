"""
Cross-mechanism token interaction tests: account-setup tokens and
password-reset tokens share ToolUser.reset_token/reset_token_expiry.
Verifies that a forgot-password request invalidates an outstanding setup
token, and vice versa, since the two flows are otherwise tested only in
isolation elsewhere.
"""

from app.models.rbac import Role
from app.models.tool_user import ToolRole, ToolUser
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401


def _role_id(app, key):
    """
    RBAC V2 Phase 6: admin/users/new and .../edit now take role_id (not
    the legacy 'role' enum value) — see app/modules/admin/routes.py's
    _resolve_assignable_role(). Tests across this suite were updated to
    resolve the matching system role's id instead of posting a bare
    enum value.
    """
    with app.app_context():
        return Role.query.filter_by(key=key, is_system=True).first().id


def _login_admin(app, db):
    admin = ToolUser(username="tok_admin", email="tok_admin@example.com",
                     role=ToolRole.ADMIN, is_active=True)
    admin.set_password("TestPass@1")
    db.session.add(admin)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": "tok_admin", "password": "TestPass@1"})
    return client


# A. a forgot-password request invalidates a prior admin-issued setup token

def test_forgot_password_invalidates_prior_setup_token(app, db, fake_smtp):
    _configure_mail(app)
    admin_client = _login_admin(app, db)
    admin_client.post("/admin/users/new", data={
        "username": "crossuser", "email": "crossuser@example.com",
        "password": "", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    })
    with app.app_context():
        setup_token = ToolUser.query.filter_by(username="crossuser").first().reset_token
    assert setup_token is not None

    public_client = app.test_client()
    public_client.post("/forgot-password", data={"email": "crossuser@example.com"})

    with app.app_context():
        user = ToolUser.query.filter_by(username="crossuser").first()
        assert user.reset_token != setup_token

    # The original setup link is dead.
    resp = public_client.get(f"/reset-password/{setup_token}", follow_redirects=True)
    assert "invalid or has expired" in resp.get_data(as_text=True)


# B. resending the setup email invalidates a prior forgot-password token

def test_resend_setup_invalidates_prior_reset_token(app, db, fake_smtp):
    _configure_mail(app)
    admin_client = _login_admin(app, db)
    admin_client.post("/admin/users/new", data={
        "username": "crossuser2", "email": "crossuser2@example.com",
        "password": "StartPass1", "role_id": str(_role_id(app, "readonly")), "is_active": "on",
    })
    public_client = app.test_client()
    public_client.post("/forgot-password", data={"email": "crossuser2@example.com"})
    with app.app_context():
        uid = ToolUser.query.filter_by(username="crossuser2").first().id
        reset_token = ToolUser.query.get(uid).reset_token
    assert reset_token is not None

    admin_client.post(f"/admin/users/{uid}/resend-setup")
    with app.app_context():
        user = ToolUser.query.get(uid)
        assert user.reset_token != reset_token

    resp = public_client.get(f"/reset-password/{reset_token}", follow_redirects=True)
    assert "invalid or has expired" in resp.get_data(as_text=True)
