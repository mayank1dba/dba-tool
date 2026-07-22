"""Tests for the Settings module (per-account theme/contrast preference)."""

from app.models.tool_user import ToolUser


def test_settings_index_requires_login(client):
    response = client.get("/settings/")
    assert response.status_code == 302


def test_settings_index_loads_when_authenticated(authed_client):
    response = authed_client.get("/settings/")
    assert response.status_code == 200
    assert b"Appearance" in response.data


def test_save_preferences_updates_user(authed_client, app, db):
    response = authed_client.post("/settings/api/preferences",
                                   json={"theme": "navy", "contrast": "high"})
    assert response.status_code == 200
    assert response.get_json() == {"theme": "navy", "contrast": "high"}

    with app.app_context():
        user = ToolUser.query.filter_by(username="testadmin").first()
        assert user.theme == "navy"
        assert user.contrast == "high"


def test_save_preferences_rejects_invalid_theme(authed_client, app, db):
    response = authed_client.post("/settings/api/preferences",
                                   json={"theme": "neon", "contrast": "normal"})
    assert response.status_code == 400

    with app.app_context():
        user = ToolUser.query.filter_by(username="testadmin").first()
        assert user.theme == "light"


def test_save_preferences_rejects_invalid_contrast(authed_client, app, db):
    response = authed_client.post("/settings/api/preferences",
                                   json={"theme": "dark", "contrast": "extreme"})
    assert response.status_code == 400

    with app.app_context():
        user = ToolUser.query.filter_by(username="testadmin").first()
        assert user.contrast == "normal"
