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
    # card/modal markup and its data-bearing badge instead, which are
    # fully gated on ADMIN server-side.
    assert 'id="em-card-toggle"' not in body
    assert 'id="em-modal"' not in body
    assert _badge_text(body, "em-card-badge") is None


def test_status_not_configured_when_disabled_and_empty(app, db):
    client = _login(app, db, ToolRole.ADMIN, "status_admin1")
    resp = client.get("/settings/")
    assert _badge_text(resp.get_data(as_text=True), "em-card-badge") == "Not configured"


# ── card + modal markup: collapsed-by-default, method selector, RBAC-safe ──

def test_config_modal_collapsed_by_default(app, db):
    """The modal is a Bootstrap `.modal` (hidden by default via Bootstrap's
    own CSS, `.fade` + no `.show` class) regardless of enabled/configured
    state — nothing auto-opens it server-side. Only its trigger button and
    the compact card are visible on page load."""
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "collapsed_admin")
    body = client.get("/settings/").get_data(as_text=True)
    match = re.search(r'<div class="modal fade st-em-modal" id="em-modal"[^>]*>', body)
    assert match is not None
    assert 'class="modal show' not in body  # Bootstrap only shows a modal via the "show" class


def test_no_configure_text_link_exists(app, db):
    """The old "Configure"/"Edit config(uration)" text link must be gone
    entirely — the toggle is the only primary control, and editing an
    existing config happens via the gear icon only."""
    _configure_mail(app)  # check both the never-configured AND configured render paths
    client = _login(app, db, ToolRole.ADMIN, "no_link_admin_1")
    body = client.get("/settings/").get_data(as_text=True)
    assert "em-toggle-btn" not in body
    assert ">Configure<" not in body
    assert ">Edit config<" not in body
    assert ">Edit configuration<" not in body


def test_no_configure_text_link_when_never_configured(app, db):
    client = _login(app, db, ToolRole.ADMIN, "no_link_admin_2")
    body = client.get("/settings/").get_data(as_text=True)
    assert "em-toggle-btn" not in body
    assert ">Configure<" not in body


def test_gear_icon_hidden_when_never_configured(app, db):
    client = _login(app, db, ToolRole.ADMIN, "gear_hidden_admin")
    body = client.get("/settings/").get_data(as_text=True)
    match = re.search(r'id="em-edit-gear"[^>]*style="([^"]*)"', body)
    assert match is not None
    assert "display:none" in match.group(1).replace(" ", "")


def test_gear_icon_visible_once_configured(app, db):
    """Editing an existing config happens via the gear icon, wired to the
    same modal — visible once something has actually been saved."""
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "gear_visible_admin")
    body = client.get("/settings/").get_data(as_text=True)
    match = re.search(r'id="em-edit-gear"[^>]*style="([^"]*)"', body)
    assert match is not None
    assert "display:none" not in match.group(1).replace(" ", "")
    assert 'onclick="emOpenModal()"' in body
    assert 'aria-label="Edit Outbound Email configuration"' in body


def test_gear_icon_visible_when_configured_but_disabled(app, db):
    """Gear must stay reachable for Configured • Disabled too — editing
    an existing-but-off integration is exactly the "already configured"
    case, not the never-configured one."""
    _configure_mail(app, MAIL_ENABLED=False)
    client = _login(app, db, ToolRole.ADMIN, "gear_disabled_admin")
    body = client.get("/settings/").get_data(as_text=True)
    match = re.search(r'id="em-edit-gear"[^>]*style="([^"]*)"', body)
    assert match is not None
    assert "display:none" not in match.group(1).replace(" ", "")


def test_gear_icon_visible_on_configuration_error(app, db):
    """A previously-saved config with a real host that's since become
    unresolvable (e.g. an invalid security value set via direct API use)
    must still be reachable for editing — the toggle itself won't open
    the modal in this state (it's already on), so the gear is the only
    way back in."""
    _configure_mail(app, security="bogus")  # host stays real; resolve fails
    client = _login(app, db, ToolRole.ADMIN, "gear_error_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert _badge_text(body, "em-card-badge") == "Configuration error"
    match = re.search(r'id="em-edit-gear"[^>]*style="([^"]*)"', body)
    assert match is not None
    assert "display:none" not in match.group(1).replace(" ", "")


def test_modal_has_cancel_and_close_controls(app, db):
    client = _login(app, db, ToolRole.ADMIN, "close_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'data-bs-dismiss="modal"' in body  # Cancel button + header × close both use this
    assert ">Cancel<" in body


def test_modal_has_method_selector_smtp_and_ses(app, db):
    """First choice in the modal is SMTP vs Amazon SES (not a flat
    provider dropdown that includes SES as one option)."""
    client = _login(app, db, ToolRole.ADMIN, "method_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-method-smtp"' in body
    assert 'id="em-method-ses"' in body
    assert ">SMTP<" in body
    assert ">Amazon SES<" in body


def test_smtp_provider_dropdown_excludes_ses_visibly(app, db):
    """The visible SMTP provider dropdown offers Custom/M365/Gmail — SES
    is reachable only via the method selector, represented in the DOM as
    a `hidden` option so JS can still set it programmatically."""
    client = _login(app, db, ToolRole.ADMIN, "provider_dropdown_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert '<option value="custom"' in body
    assert '<option value="m365"' in body
    assert '<option value="gmail"' in body
    assert re.search(r'<option value="ses" hidden', body) is not None


def test_ses_fields_present_no_iam_keys_requested(app, db):
    """SES section must offer Region/derived endpoint/Port/STARTTLS/SES
    SMTP username+password — and must never ask for an AWS IAM Access
    Key or Secret Key (this backend is SES-SMTP-only, not the AWS API)."""
    client = _login(app, db, ToolRole.ADMIN, "ses_fields_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'id="em-ses-region"' in body
    assert 'id="em-ses-endpoint-display"' in body
    assert "not the AWS API" in body
    assert "never your IAM Access Key/Secret Key" in body
    assert "Access Key ID" not in body
    assert "Secret Access Key" not in body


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


def test_status_configured_bullet_disabled_when_off_but_previously_configured(app, db):
    """"Configured • Disabled" per the state model: a valid config saved,
    toggle off — config/credential preserved, never deleted."""
    _configure_mail(app, MAIL_ENABLED=False)
    client = _login(app, db, ToolRole.ADMIN, "status_admin4")
    resp = client.get("/settings/")
    body = resp.get_data(as_text=True)
    assert _badge_text(body, "em-card-badge") == "Configured • Disabled"
    assert re.search(r'id="em-card-toggle"[^>]*checked', body) is None


def test_card_toggle_is_never_server_side_disabled(app, db):
    """The toggle is always a real, interactive checkbox — whether it's
    allowed to turn on (not-yet-configured -> opens the modal instead)
    is entirely client-side JS logic, not an HTML `disabled` attribute,
    per the state model (clicking it must always do *something*
    meaningful, never silently nothing)."""
    client = _login(app, db, ToolRole.ADMIN, "never_disabled_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert re.search(r'id="em-card-toggle"[^>]*\bdisabled\b', body) is None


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
    assert data["status_label"] == "Configured • Disabled"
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
    # enabled=False here: clearing the only credential while auth is
    # required correctly can no longer resolve to a usable config, so
    # "Save & Enable" would (correctly) be rejected — this test is about
    # the clear action itself, not re-validating the enable gate.
    resp = client.post("/settings/api/email",
                       json=_minimal_payload(smtp_password="", clear_password=True, enabled=False))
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
    # RBAC V2 Phase 3A pilot: /settings/api/email* is now gated by
    # permission_required("settings.manage"), which returns 403 JSON for
    # a denied API request instead of the legacy 302 HTML redirect — see
    # app/auth.py::permission_required()'s docstring. Still a denial,
    # just a different (and more correct, for a JSON endpoint) shape.
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings is None or settings.smtp_host != "smtp.example.com"


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_test_connection(app, db, fake_smtp, role):
    _configure_mail(app)
    client = _login(app, db, role, f"noadmin_conn_{role.value}")
    resp = client.post("/settings/api/email/test-connection")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_send_test_email(app, db, fake_smtp, role):
    _configure_mail(app)
    client = _login(app, db, role, f"noadmin_send_{role.value}")
    resp = client.post("/settings/api/email/test-send", json={"to": "x@example.com"})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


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


# ── Save & Enable validation gate: invalid config never becomes enabled ────

def test_save_and_enable_rejects_incomplete_config_stays_unconfigured(app, db):
    """A never-configured integration must stay OFF/Not configured if the
    submitted config doesn't actually resolve — the core state-model
    guarantee: only a server-validated config may ever become enabled."""
    client = _login(app, db, ToolRole.ADMIN, "reject_admin")
    resp = client.post("/settings/api/email",
                       json=_minimal_payload(smtp_host="", enabled=True))
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["ok"] is False
    assert data.get("requires_configuration") is True

    with app.app_context():
        settings = EmailSettings.query.first()
        # get_settings() auto-creates an empty row on first access, but
        # the rejected save must not have persisted ANY of the submitted
        # field values (the whole point of the rollback) nor enabled=True.
        assert settings.enabled is False
        assert settings.smtp_host == ""


def test_save_and_enable_rejects_auth_required_without_password(app, db):
    client = _login(app, db, ToolRole.ADMIN, "reject_auth_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(
        smtp_password="", auth_required=True, enabled=True,
    ))
    assert resp.status_code == 400
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.enabled is False


def test_invalid_save_does_not_corrupt_a_previously_valid_saved_config(app, db):
    """A rejected edit (e.g. blanking the host by mistake while trying to
    re-save) must roll back cleanly, leaving the previously-working
    config exactly as it was — not a half-applied mix."""
    client = _login(app, db, ToolRole.ADMIN, "rollback_admin")
    client.post("/settings/api/email", json=_minimal_payload())
    with app.app_context():
        good_host = EmailSettings.query.first().smtp_host
        good_encrypted = EmailSettings.query.first().smtp_password_encrypted

    bad_resp = client.post("/settings/api/email",
                           json=_minimal_payload(smtp_host="", enabled=True))
    assert bad_resp.status_code == 400

    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.smtp_host == good_host
        assert settings.smtp_password_encrypted == good_encrypted
        assert settings.enabled is True  # unchanged from the earlier good save


# ── Card toggle endpoint: direct on/off, preserving config either way ──────

def test_toggle_on_succeeds_when_already_configured(app, db):
    client = _login(app, db, ToolRole.ADMIN, "toggle_on_admin")
    client.post("/settings/api/email", json=_minimal_payload(enabled=False))
    resp = client.post("/settings/api/email/toggle", json={"enabled": True})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["enabled"] is True
    assert data["status_label"] == "Configured"
    with app.app_context():
        assert EmailSettings.query.first().enabled is True


def test_toggle_off_always_succeeds_and_preserves_config(app, db):
    client = _login(app, db, ToolRole.ADMIN, "toggle_off_admin")
    client.post("/settings/api/email", json=_minimal_payload(enabled=True))
    resp = client.post("/settings/api/email/toggle", json={"enabled": False})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["enabled"] is False
    assert data["status_label"] == "Configured • Disabled"
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.enabled is False
        assert settings.smtp_host == "smtp.example.com"
        assert settings.has_credential is True


def test_toggle_on_refused_when_never_configured(app, db):
    """Turning on via the direct toggle endpoint (not the modal) must be
    refused with requires_configuration=true when there's no valid saved
    config yet — the frontend's cue to open the modal instead."""
    client = _login(app, db, ToolRole.ADMIN, "toggle_refuse_admin")
    resp = client.post("/settings/api/email/toggle", json={"enabled": True})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is False
    assert data["requires_configuration"] is True
    with app.app_context():
        assert EmailSettings.query.first().enabled is False


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_cannot_use_toggle_endpoint(app, db, role):
    client = _login(app, db, role, f"noadmin_toggle_{role.value}")
    resp = client.post("/settings/api/email/toggle", json={"enabled": True})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── Dry-run Test Connection / Send Test Email against unsaved form values ──

def test_test_connection_validates_unsaved_form_values(app, db, fake_smtp):
    """Nothing is saved yet (never configured) — Test Connection must
    still work against the modal's current, in-progress field values."""
    client = _login(app, db, ToolRole.ADMIN, "dryrun_conn_admin")
    resp = client.post("/settings/api/email/test-connection", json={
        "smtp_host": "smtp.example.com", "smtp_port": 587, "security": "starttls",
        "auth_required": True, "smtp_username": "svc@example.com",
        "smtp_password": "unsaved-password", "from_email": "noreply@example.com",
    })
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    with app.app_context():
        assert EmailSettings.query.first() is None or not EmailSettings.query.first().smtp_host
    assert fake_smtp.instances[0].login_args == ("svc@example.com", "unsaved-password")


def test_test_send_validates_unsaved_form_values_and_never_persists(app, db, fake_smtp):
    client = _login(app, db, ToolRole.ADMIN, "dryrun_send_admin")
    resp = client.post("/settings/api/email/test-send", json={
        "to": "recipient@example.com",
        "smtp_host": "smtp.example.com", "smtp_port": 587, "security": "starttls",
        "auth_required": True, "smtp_username": "svc@example.com",
        "smtp_password": "unsaved-password", "from_email": "noreply@example.com",
    })
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings is None or not settings.smtp_host


def test_dry_run_test_falls_back_to_saved_settings_when_no_form_values_sent(app, db, fake_smtp):
    """A plain POST with no smtp_host key (e.g. re-testing an already-
    saved config) still works, using the saved row — same as before this
    change set introduced the draft/dry-run path."""
    _configure_mail(app)
    client = _login(app, db, ToolRole.ADMIN, "fallback_admin")
    resp = client.post("/settings/api/email/test-connection")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_dry_run_test_reuses_stored_password_when_field_left_blank(app, db, fake_smtp):
    """Testing an edit-in-progress where the password field is blank (not
    replaced) must authenticate with the already-stored credential, not
    an empty one — mirrors Save's own password-preservation semantics."""
    _configure_mail(app, MAIL_PASSWORD="already-stored-password")
    client = _login(app, db, ToolRole.ADMIN, "dryrun_reuse_admin")
    resp = client.post("/settings/api/email/test-connection", json={
        "smtp_host": "smtp.example.com", "smtp_port": 587, "security": "starttls",
        "auth_required": True, "smtp_username": "svc@example.com",
        "smtp_password": "",  # blank -> reuse stored credential
        "from_email": "noreply@example.com",
    })
    assert resp.status_code == 200
    assert fake_smtp.instances[0].login_args == ("svc@example.com", "already-stored-password")


# ── SES: auth always forced server-side regardless of client input ────────

def test_ses_provider_forces_auth_required_true_even_if_client_sends_false(app, db):
    client = _login(app, db, ToolRole.ADMIN, "ses_auth_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(
        provider="ses", smtp_host="email-smtp.us-east-1.amazonaws.com",
        auth_required=False,  # SES SMTP always requires auth — must be ignored
    ))
    assert resp.status_code == 200
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.provider == "ses"
        assert settings.auth_required is True


def test_ses_save_and_enable_end_to_end(app, db, fake_smtp):
    client = _login(app, db, ToolRole.ADMIN, "ses_e2e_admin")
    resp = client.post("/settings/api/email", json=_minimal_payload(
        provider="ses", smtp_host="email-smtp.us-west-2.amazonaws.com",
        smtp_port=587, security="starttls", smtp_username="AKIASESEXAMPLE",
        smtp_password="ses-smtp-password", enabled=True,
    ))
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["status_label"] == "Configured"
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.provider == "ses"
        assert settings.smtp_host == "email-smtp.us-west-2.amazonaws.com"
        assert settings.enabled is True


# ── toggle-is-the-only-control: markup wiring + full state-machine flow ────

def test_toggle_is_wired_to_the_toggle_handler_not_a_direct_save(app, db):
    """The checkbox's own onchange must go through the client-side gate
    (emCardToggleChanged), never straight to a form submit/save — that
    gate is what makes "click toggle alone" incapable of prematurely
    enabling an unconfigured integration."""
    client = _login(app, db, ToolRole.ADMIN, "wiring_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert 'onchange="emCardToggleChanged()"' in body


def test_full_lifecycle_toggle_reject_then_save_then_off_then_on(app, db):
    """End-to-end state machine, exactly the user journey: click toggle
    while unconfigured (refused) -> Save & Enable (turns on) -> toggle
    off (preserves config) -> toggle on again (works directly, no modal
    needed since the config is still valid)."""
    client = _login(app, db, ToolRole.ADMIN, "lifecycle_admin")

    # 1. Not configured — toggle-on alone must be refused.
    r1 = client.post("/settings/api/email/toggle", json={"enabled": True})
    d1 = r1.get_json()
    assert d1["ok"] is False and d1["requires_configuration"] is True
    with app.app_context():
        assert EmailSettings.query.first().enabled is False

    # 2. Save & Enable via the modal's real payload -> turns ON.
    r2 = client.post("/settings/api/email", json=_minimal_payload(enabled=True))
    d2 = r2.get_json()
    assert d2["ok"] is True and d2["enabled"] is True and d2["status_label"] == "Configured"

    # 3. Toggle OFF -> preserves configuration.
    r3 = client.post("/settings/api/email/toggle", json={"enabled": False})
    d3 = r3.get_json()
    assert d3["ok"] is True and d3["enabled"] is False
    assert d3["status_label"] == "Configured • Disabled"
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings.smtp_host == "smtp.example.com"
        assert settings.has_credential is True

    # 4. Toggle back ON -> works directly (still valid), no modal needed.
    r4 = client.post("/settings/api/email/toggle", json={"enabled": True})
    d4 = r4.get_json()
    assert d4["ok"] is True and d4["enabled"] is True
    assert d4["status_label"] == "Configured"
    with app.app_context():
        assert EmailSettings.query.first().enabled is True


def test_cancel_never_calls_server_so_state_is_unaffected(app, db):
    """Cancel/close is pure client-side (Bootstrap's data-bs-dismiss) — it
    never issues a request, so a GET immediately after "cancelling"
    (i.e. simply never having POSTed) proves the integration is still
    exactly Not configured/OFF. This documents the guarantee rather than
    exercising JS, which this suite cannot execute."""
    client = _login(app, db, ToolRole.ADMIN, "cancel_admin")
    body = client.get("/settings/").get_data(as_text=True)
    assert _badge_text(body, "em-card-badge") == "Not configured"
    with app.app_context():
        settings = EmailSettings.query.first()
        assert settings is None or settings.enabled is False
