"""
Reset-password (token) flow tests: token validity/expiry/tamper/cross-user
binding, password policy, hashing, and single-use enforcement.
"""

from datetime import datetime, timedelta

from werkzeug.security import check_password_hash

from app.models.tool_user import ToolRole, ToolUser


def _user_with_token(app, db, username="rpuser", minutes_valid=60, token="valid-token-abc"):
    with app.app_context():
        user = ToolUser(username=username, email=f"{username}@example.com",
                        role=ToolRole.READONLY, is_active=True)
        user.set_password("OldPass@1")
        user.reset_token = token
        user.reset_token_expiry = datetime.utcnow() + timedelta(minutes=minutes_valid)
        db.session.add(user)
        db.session.commit()
    return username


# ── 25. valid token accepted ──────────────────────────────────────────────

def test_valid_token_accepted(app, db):
    _user_with_token(app, db, token="tok-valid")
    client = app.test_client()
    resp = client.get("/reset-password/tok-valid")
    assert resp.status_code == 200


# ── 26. expired token rejected ────────────────────────────────────────────

def test_expired_token_rejected(app, db):
    _user_with_token(app, db, token="tok-expired", minutes_valid=-5)
    client = app.test_client()
    resp = client.get("/reset-password/tok-expired", follow_redirects=True)
    assert "invalid or has expired" in resp.get_data(as_text=True)


# ── 27. tampered token rejected ───────────────────────────────────────────

def test_tampered_token_rejected(app, db):
    _user_with_token(app, db, token="tok-real")
    client = app.test_client()
    resp = client.get("/reset-password/tok-real-tampered", follow_redirects=True)
    assert "invalid or has expired" in resp.get_data(as_text=True)


# ── 28. token for user A cannot reset user B ──────────────────────────────

def test_token_for_user_a_cannot_reset_user_b(app, db):
    _user_with_token(app, db, username="userA", token="tok-a")
    _user_with_token(app, db, username="userB", token="tok-b")
    client = app.test_client()
    client.post("/reset-password/tok-a", data={
        "password": "BrandNewPass1", "confirm_password": "BrandNewPass1",
    })
    with app.app_context():
        user_b = ToolUser.query.filter_by(username="userB").first()
        assert user_b.check_password("OldPass@1")  # untouched
        assert not user_b.check_password("BrandNewPass1")


# ── 29. confirmation mismatch rejected ────────────────────────────────────

def test_confirmation_mismatch_rejected(app, db):
    _user_with_token(app, db, token="tok-mismatch")
    client = app.test_client()
    resp = client.post("/reset-password/tok-mismatch", data={
        "password": "BrandNewPass1", "confirm_password": "Different1",
    })
    assert resp.status_code == 200
    assert "do not match" in resp.get_data(as_text=True)
    with app.app_context():
        user = ToolUser.query.filter_by(username="rpuser").first()
        assert user.check_password("OldPass@1")


# ── 30. password policy enforced ──────────────────────────────────────────

def test_password_policy_enforced(app, db):
    _user_with_token(app, db, token="tok-short")
    client = app.test_client()
    resp = client.post("/reset-password/tok-short", data={
        "password": "short", "confirm_password": "short",
    })
    assert resp.status_code == 200
    assert "at least 8 characters" in resp.get_data(as_text=True)


# ── 31. password stored hashed ────────────────────────────────────────────

def test_password_stored_hashed(app, db):
    _user_with_token(app, db, token="tok-hash")
    client = app.test_client()
    client.post("/reset-password/tok-hash", data={
        "password": "BrandNewPass1", "confirm_password": "BrandNewPass1",
    })
    with app.app_context():
        user = ToolUser.query.filter_by(username="rpuser").first()
        assert user.password_hash != "BrandNewPass1"
        assert check_password_hash(user.password_hash, "BrandNewPass1")


# ── 32/33. old password fails, new password succeeds ──────────────────────

def test_old_password_fails_new_password_succeeds_after_reset(app, db):
    _user_with_token(app, db, token="tok-swap")
    client = app.test_client()
    client.post("/reset-password/tok-swap", data={
        "password": "BrandNewPass1", "confirm_password": "BrandNewPass1",
    })
    with app.app_context():
        user = ToolUser.query.filter_by(username="rpuser").first()
        assert not user.check_password("OldPass@1")
        assert user.check_password("BrandNewPass1")

    login_resp = client.post("/login", data={"username": "rpuser", "password": "BrandNewPass1"})
    assert login_resp.status_code == 302  # redirected to dashboard = success


# ── 34. reset token cannot be reused ──────────────────────────────────────

def test_reset_token_cannot_be_reused(app, db):
    _user_with_token(app, db, token="tok-once")
    client = app.test_client()
    first = client.post("/reset-password/tok-once", data={
        "password": "FirstPass1", "confirm_password": "FirstPass1",
    })
    assert first.status_code == 302  # success -> redirect to login

    second = client.post("/reset-password/tok-once", data={
        "password": "SecondPass1", "confirm_password": "SecondPass1",
    }, follow_redirects=True)
    assert "invalid or has expired" in second.get_data(as_text=True)

    with app.app_context():
        user = ToolUser.query.filter_by(username="rpuser").first()
        assert user.check_password("FirstPass1")
        assert not user.check_password("SecondPass1")
