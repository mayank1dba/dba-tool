"""
Authenticated Change Password flow tests.
"""

from app.models.tool_user import ToolRole, ToolUser


def _make_client_with_user(app, db, username="cpuser", password="OldPass@1"):
    with app.app_context():
        user = ToolUser(username=username, email=f"{username}@example.com",
                        role=ToolRole.READONLY, is_active=True)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": username, "password": password})
    return client


# ── 35. login required ────────────────────────────────────────────────────

def test_login_required_for_change_password(app, db):
    client = app.test_client()
    resp = client.get("/change-password")
    assert resp.status_code == 302
    resp = client.post("/change-password", data={
        "current_password": "x", "new_password": "NewPassword1", "confirm_password": "NewPassword1",
    })
    assert resp.status_code == 302


# ── 36. correct current password accepted ─────────────────────────────────

def test_correct_current_password_changes_password(app, db):
    client = _make_client_with_user(app, db)
    resp = client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "NewPassword1",
        "confirm_password": "NewPassword1",
    }, follow_redirects=True)
    assert resp.status_code == 200
    assert "password has been changed" in resp.get_data(as_text=True)
    with app.app_context():
        user = ToolUser.query.filter_by(username="cpuser").first()
        assert user.check_password("NewPassword1")


# ── 37. wrong current password rejected ────────────────────────────────────

def test_wrong_current_password_rejected(app, db):
    client = _make_client_with_user(app, db)
    resp = client.post("/change-password", data={
        "current_password": "WrongPass1",
        "new_password": "NewPassword1",
        "confirm_password": "NewPassword1",
    })
    assert resp.status_code == 200
    assert "incorrect" in resp.get_data(as_text=True)
    with app.app_context():
        user = ToolUser.query.filter_by(username="cpuser").first()
        assert user.check_password("OldPass@1")


# ── 38. confirmation mismatch rejected ─────────────────────────────────────

def test_confirmation_mismatch_rejected(app, db):
    client = _make_client_with_user(app, db)
    resp = client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "NewPassword1",
        "confirm_password": "Different1",
    })
    assert resp.status_code == 200
    assert "do not match" in resp.get_data(as_text=True)
    with app.app_context():
        user = ToolUser.query.filter_by(username="cpuser").first()
        assert user.check_password("OldPass@1")


# ── 39. password policy enforced ───────────────────────────────────────────

def test_password_policy_enforced(app, db):
    client = _make_client_with_user(app, db)
    resp = client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "short",
        "confirm_password": "short",
    })
    assert resp.status_code == 200
    assert "at least 8 characters" in resp.get_data(as_text=True)


def test_new_password_identical_to_current_rejected(app, db):
    client = _make_client_with_user(app, db)
    resp = client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "OldPass@1",
        "confirm_password": "OldPass@1",
    })
    assert resp.status_code == 200
    assert "different from your current password" in resp.get_data(as_text=True)


# ── 40. plaintext never stored ─────────────────────────────────────────────

def test_plaintext_never_stored(app, db):
    client = _make_client_with_user(app, db)
    client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "NewPassword1",
        "confirm_password": "NewPassword1",
    })
    with app.app_context():
        user = ToolUser.query.filter_by(username="cpuser").first()
        assert "NewPassword1" not in user.password_hash


# ── 41. user cannot change another user's password (no such input exists) ──

def test_change_password_form_has_no_user_id_field(app, db):
    client = _make_client_with_user(app, db)
    resp = client.get("/change-password")
    body = resp.get_data(as_text=True)
    assert "user_id" not in body
    assert "username" not in body  # form only ever acts on current_user


def test_change_password_only_affects_the_logged_in_user(app, db):
    client_a = _make_client_with_user(app, db, username="victim", password="VictimPass1")
    client_b = _make_client_with_user(app, db, username="attacker", password="AttackPass1")

    # attacker changes their OWN password; victim's must be untouched
    client_b.post("/change-password", data={
        "current_password": "AttackPass1",
        "new_password": "NewAttackerPass1",
        "confirm_password": "NewAttackerPass1",
    })
    with app.app_context():
        victim = ToolUser.query.filter_by(username="victim").first()
        assert victim.check_password("VictimPass1")


# ── 42/43. old password fails afterward, new password authenticates ────────

def test_old_password_fails_new_password_authenticates(app, db):
    client = _make_client_with_user(app, db)
    client.post("/change-password", data={
        "current_password": "OldPass@1",
        "new_password": "NewPassword1",
        "confirm_password": "NewPassword1",
    })
    # Log the original client out first: Flask-Login caches the resolved
    # user on flask.g, which (per this test suite's `app` fixture) is
    # shared for the whole test's single held-open app context — so a
    # brand-new test_client() with its own empty cookie jar would
    # otherwise still see the earlier client's cached identity via that
    # shared g, short-circuiting login()'s "already authenticated" check
    # before credentials are even examined. Logging out resets g back to
    # anonymous (see flask_login.logout_user -> _update_request_context_
    # with_user()), which is also the realistic real-world sequence this
    # test means to exercise anyway.
    client.get("/logout")

    fresh_client = app.test_client()
    old_login = fresh_client.post("/login", data={"username": "cpuser", "password": "OldPass@1"})
    assert "Invalid username or password" in old_login.get_data(as_text=True)

    new_login = fresh_client.post("/login", data={"username": "cpuser", "password": "NewPassword1"})
    assert new_login.status_code == 302
