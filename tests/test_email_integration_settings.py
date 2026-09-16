"""
Settings -> Integrations -> Outbound Email tests: card rendering, status
badges, persistence, provider presets, password preservation, and RBAC.
No real SMTP/network calls — smtplib is fully mocked via the fake from
test_email_service.py, and Test Connection/Send Test Email are only ever
exercised against that fake.
"""

import re

import pytest

from app.models.email_settings import EmailSettings
from app.models.tool_user import ToolRole, ToolUser
from app.services.crypto_service import decrypt_password
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401


def _badge_text(body: str, element_id: str) -> str | None:
    """Extract the text content of <span id="{element_id}">...</span>,
    tolerant of the Jinja-rendered whitespace/indentation around it."""
    match = re.search(
        rf'id="{re.escape(element_id)}"[^>]*>\s*(.*?)\s*</span>', body, re.DOTALL)
    return match.group(1).strip() if match else None


def _login(app, db, role, name):
    user = ToolUser(username=name, email=f"{name}@example.com", role=role, is_active=True)
    user.set_password("TestPass@1")
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    client.post("/login", data={"username": name, "password": "TestPass@1"})
    return client


def _minimal_payload(**overrides):
    payload = {
        "enabled": True,
        "provider": "custom",
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "security": "starttls",
        "auth_required": True,
        "smtp_username": "svc@example.com",
        "smtp_password": "a-new-smtp-password",
        "from_email": "noreply@example.com",
        "from_name": "DBA Tool",
        "app_base_url": "https://dba-tool.example.com",
        "password_reset_expiry_minutes": 60,
        "account_setup_expiry_minutes": 1440,
        "rate_limit_per_minute": 30,
        "per_recipient_cooldown_minutes": 15,
    }
    payload.update(overrides)
    return payload


# ── integration card renders / status states ──────────────────────────────

def test_integration_card_renders_for_admin(app, db):
    client = _login(app, db, ToolRole.ADMIN, "card_admin")
    resp = client.get("/settings/")
    body = resp.get_data(as_text=True)
    assert "Outbound Email" in body
    assert "SMTP or Amazon SES" in body


def test_integration_card_hidden_for_non_admin(app, db):
    client = _login(app, db, ToolRole.DBA, "card_dba")
    resp = client.get("/settings/")
    body = resp.get_data(as_text=True)
    # The CSS class/JS function names are defined unconditionally (dead
    # code for a non-admin, no data in them) — assert on the actual
    # card/panel markup and its data-bearing badge instead, which are
    # fully gated on ADMIN server-side.
    assert 'id="em-card-toggle"' not in body
    assert 'id="em-panel"' not in body
    assert _badge_text(body, "em-card-badge") is None


def test_status_not_configured_when_disabled_and_empty(app, db):
    client = _login(app, db, ToolRole.ADMIN, "status_admin1")
    resp = client.get("/settings/")
    assert _badge_text(resp.get_data(as_text=True), "em-card-badge") == "Not configured"


# ── collapse/expand, toggle disabling, accessibility markup ───────────────

def test_config_panel_collapsed_by_default(app, db):
    """Panel starts collapsed regardless of enabled/configured state —
    even a fully-configured, enabled integration doesn't auto-expand."""
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "collapsed_admin")
    body = client.get("/settings/").get_data(as_text=True)
    match = re.search(r'id="em-panel"[^>]*style="([^"]*)"', body)
    assert match is not None
    assert "display:none" in match.group(1).replace(" ", "")


def test_configure_control_present_and_toggles_panel_client_side(app, db):
    """Configure/Edit config is a real, focusable, ARIA-described control
    wired to the client-side expand/collapse — server can't assert the
    resulting DOM change (no JS execution here), only that the control
    and its wiring exist and are correct."""
    client = _login(app, db, ToolRole.ADMIN, "toggle_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-toggle-btn"' in body
    assert 'aria-controls="em-panel"' in body
    assert 'aria-expanded="false"' in body
    assert "onclick=\"emTogglePanel()\"" in body
    assert ">Configure<" in body


def test_edit_config_label_shown_once_configured(app, db):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "editcfg_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert ">Edit config<" in body


def test_panel_has_close_control(app, db):
    client = _login(app, db, ToolRole.ADMIN, "close_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert "Close" in body
    assert "Collapse Outbound Email configuration" in body


def test_toggle_disabled_when_not_configured(app, db):
    client = _login(app, db, ToolRole.ADMIN, "disabled_toggle_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert re.search(r'id="em-card-toggle"[^>]*\bdisabled\b', body) is not None


def test_toggle_enabled_when_configured(app, db):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "enabled_toggle_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert re.search(r'id="em-card-toggle"[^>]*\bdisabled\b', body) is None


def test_form_labels_connected_to_inputs(app, db):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "a11y_admin")
    body = client.get("/settings/").get_data(as_text=True)
    for field_id in ["em-smtp-host", "em-smtp-port", "em-from-email", "em-app-base-url"]:
        assert f'for="{field_id}"' in body, f"missing <label for=\"{field_id}\">"
        assert f'id="{field_id}"' in body


def test_toggle_checkboxes_have_accessible_labels(app, db):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "a11y_toggle_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-card-toggle" aria-label="Enable outbound email delivery"' in body
    assert 'id="em-auth-required" aria-label="Authentication required"' in body


def test_status_configured_when_enabled_and_valid(app, db):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "status_admin2")
    resp = client.get("/settings/")
    assert _badge_text(resp.get_data(as_text=True), "em-card-badge") == "Configured"


def test_status_configuration_error_when_enabled_but_incomplete(app, db):
    _configure_mail(app, MAIL_SERVER="")
    client = _login(app, db, ToolRole.ADMIN, "status_admin3")
    resp = client.get("/settings/")
    body = resp.get_data(as_text=True)
    assert _badge_text(body, "em-card-badge") == "Configuration error"
    assert "Configuration incomplete" in body


def test_status_configured_with_toggle_off_when_disabled_but_previously_configured(app, db):
    # Per the "CONFIGURED + DISABLED" row of the status table: badge says
    # Configured (a valid config is saved) independent of the toggle,
    # which itself reflects the separate on/off state.
    _configure_mail(app, MAIL_ENABLED=False)
    client = _login(app, db, ToolRole.ADMIN, "status_admin4")
    resp = client.get("/settings/")
    body = resp.get_data(as_text=True)
    assert _badge_text(body, "em-card-badge") == "Configured"
    assert re.search(r'id="em-card-toggle"[^>]*checked', body) is None
    # Configured, so the toggle itself must not be disabled.
    assert re.search(r'id="em-card-toggle"[^>]*disabled', body) is None


# ── persistence / save ─────────────────────────────────────────────────────

def test_admin_can_save_email_settings(app, db):
    client = _login(app, db, ToolRole.ADMIN, "save_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["status"] == "configured"

    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.smtp_host == "smtp.example.com"
        assert settings.from_email == "noreply@example.com"
        assert settings.enabled is True
        assert decrypt_password(settings.smtp_password_encrypted) == "a-new-smtp-password"


def test_save_response_includes_status_label_and_configured_flag(app, db):
    client = _login(app, db, ToolRole.ADMIN, "statusfields_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload())
    data = resp.get_json()
    assert data["status_label"] == "Configured"
    assert data["status_variant"] == "ok"
    assert data["configured"] is True


def test_disabling_integration_preserves_configuration(app, db):
    """Turning the toggle off must not delete/blank the saved SMTP
    config — only the enabled flag changes."""
    client = _login(app, db, ToolRole.ADMIN, "disable_preserve_admin")
    client.post("/settings/api/email", json=_minimal_payload(enabled=True))
    resp = client.post("/settings/api/email", json=_minimal_payload(enabled=False))
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["configured"] is True  # config itself is still valid/present
    assert data["status_label"] == "Configured"
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.enabled is False
        assert settings.smtp_host == "smtp.example.com"
        assert settings.from_email == "noreply@example.com"
        assert settings.has_credential is True


def test_save_validates_smtp_port_range(app, db):
    client = _login(app, db, ToolRole.ADMIN, "port_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(smtp_port=99999))
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_save_validates_security_mode(app, db):
    client = _login(app, db, ToolRole.ADMIN, "sec_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(security="bogus"))
    assert resp.status_code == 400


def test_save_validates_provider(app, db):
    client = _login(app, db, ToolRole.ADMIN, "prov_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(provider="bogus"))
    assert resp.status_code == 400


def test_save_validates_from_email_shape(app, db):
    client = _login(app, db, ToolRole.ADMIN, "from_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(from_email="not-an-email"))
    assert resp.status_code == 400


def test_save_validates_app_base_url_scheme(app, db):
    client = _login(app, db, ToolRole.ADMIN, "url_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(app_base_url="evil.example.com"))
    assert resp.status_code == 400


@pytest.mark.parametrize("field,bad_value", [
    ("password_reset_expiry_minutes", 0),
    ("account_setup_expiry_minutes", 999999),
    ("rate_limit_per_minute", -1),
    ("per_recipient_cooldown_minutes", -5),
])
def test_save_validates_numeric_bounds(app, db, field, bad_value):
    client = _login(app, db, ToolRole.ADMIN, f"bound_admin_{field}")
    resp = client.post("/settings/api/email", json=_minimal_payload(**{field: bad_value}))
    assert resp.status_code == 400


# ── password preservation / clear ─────────────────────────────────────────

def test_blank_password_preserves_existing_credential(app, db):
    client = _login(app, db, ToolRole.ADMIN, "preserve_admin")
    client.post("/settings/api/email", json=_minimal_payload(smtp_password="first-password"))
    with app.app_context():
        first_encrypted = EmailSettings.query.first().smtp_password_encrypted

    resp = client.post("/settings/api/email", json=_minimal_payload(smtp_password="", smtp_host="smtp2.example.com"))
    assert resp.status_code == 200
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.smtp_host == "smtp2.example.com"
        assert settings.smtp_password_encrypted == first_encrypted
        assert decrypt_password(settings.smtp_password_encrypted) == "first-password"


def test_new_password_replaces_existing_credential(app, db):
    client = _login(app, db, ToolRole.ADMIN, "replace_admin")
    client.post("/settings/api/email", json=_minimal_payload(smtp_password="first-password"))
    client.post("/settings/api/email", json=_minimal_payload(smtp_password="second-password"))
    with app.app_context():
        settings = EmailSettings.query.first()
        assert decrypt_password(settings.smtp_password_encrypted) == "second-password"


def test_clear_password_action_removes_credential(app, db):
    client = _login(app, db, ToolRole.ADMIN, "clear_admin")
    client.post("/settings/api/email", json=_minimal_payload(smtp_password="first-password"))
    resp = client.post("/settings/api/email", json=_minimal_payload(smtp_password="", clear_password=True))
    assert resp.status_code == 200
    assert resp.get_json()["has_credential"] is False
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.smtp_password_encrypted is None


def test_password_never_rendered_in_page(app, db):
    client = _login(app, db, ToolRole.ADMIN, "hide_admin")
    client.post("/settings/api/email", json=_minimal_payload(smtp_password="super-secret-value"))
    resp = client.get("/settings/")
    assert "super-secret-value" not in resp.get_data(as_text=True)
    assert "Password saved" in resp.get_data(as_text=True)


# ── RBAC ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_save_email_settings(app, db, role):
    client = _login(app, db, role, f"noadmin_save_{role.value}")
    resp = client.post("/settings/api/email", json=_minimal_payload())
    assert resp.status_code == 302
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings is None or settings.smtp_host != "smtp.example.com"


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_test_connection(app, db, fake_smtp, role):
    _configure_mail(app)
    client = _login(app, db, role, f"noadmin_conn_{role.value}")
    resp = client.post("/settings/api/email/test-connection")
    assert resp.status_code == 302


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_send_test_email(app, db, fake_smtp, role):
    _configure_mail(app)
    client = _login(app, db, role, f"noadmin_send_{role.value}")
    resp = client.post("/settings/api/email/test-send", json={"to": "x@example.com"})
    assert resp.status_code == 302


def test_admin_can_test_connection(app, db, fake_smtp):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "conn_admin")
    resp = client.post("/settings/api/email/test-connection")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_admin_can_send_test_email(app, db, fake_smtp):
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "send_admin")
    resp = client.post("/settings/api/email/test-send", json={"to": "recipient@example.com"})
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert len(fake_smtp.instances) == 1


def test_credential_never_exposed_via_api_response(app, db):
    client = _login(app, db, ToolRole.ADMIN, "api_hide_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(smtp_password="super-secret-value"))
    assert "super-secret-value" not in resp.get_data(as_text=True)


# ── provider persistence ────────────────────────────────────────────────
#
# Provider is a UI convenience preset (see settings/index.html's JS
# EM_PRESETS/emProviderChanged) — the server only validates and stores
# the chosen value; the actual host/port/security autofill happens
# client-side, which this pytest-only suite cannot exercise without a
# browser (see the change set report's Remaining risks).

@pytest.mark.parametrize("provider", ["custom", "m365", "ses", "gmail"])
def test_provider_value_round_trips_through_save(app, db, provider):
    client = _login(app, db, ToolRole.ADMIN, f"provider_admin_{provider}")
    resp = client.post("/settings/api/email", json=_minimal_payload(provider=provider))
    assert resp.status_code == 200
    with app.app_context():
        assert EmailSettings.query.first().provider == provider


def test_switching_provider_does_not_touch_existing_password(app, db):
    client = _login(app, db, ToolRole.ADMIN, "provider_switch_admin")
    client.post("/settings/api/email",
               json=_minimal_payload(provider="custom", smtp_password="original-password"))
    with app.app_context():
        original_encrypted = EmailSettings.query.first().smtp_password_encrypted

    # Switching provider with a blank password field (as the UI sends when
    # the admin hasn't retyped it) must preserve the stored credential.
    client.post("/settings/api/email",
               json=_minimal_payload(provider="m365", smtp_host="smtp.office365.com", smtp_password=""))
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.provider == "m365"
        assert settings.smtp_password_encrypted == original_encrypted
        assert decrypt_password(settings.smtp_password_encrypted) == "original-password"
