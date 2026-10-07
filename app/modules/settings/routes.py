"""
Settings module.

- Per-account display preferences (theme + contrast) — any authenticated
  role can change their own, no RBAC gate beyond @login_required. NOT
  touched by RBAC V2 Phase 3A — ordinary settings behavior is explicitly
  out of scope for this phase's pilot.
- Settings -> Integrations -> Outbound Email — RBAC V2 (Phase 3A) pilot:
  Save/Toggle/Test Connection/Send Test Email are gated by
  permission_required("settings.manage") instead of the legacy
  role_required(ToolRole.ADMIN). The GET page's own context-inclusion
  check (further below, deciding whether to even pass the Outbound Email
  integration's data to the template at all) now ALSO uses
  current_user.has_permission("settings.manage") — previously it checked
  the legacy current_user.role == ToolRole.ADMIN directly, which meant a
  custom role explicitly granted settings.manage would never see the
  Integrations card at all (the template wraps the whole section in
  `{% if email_settings %}`, and that context var was only ever populated
  for the legacy admin enum). This is UI-only — the real security
  boundary remains the mutation endpoints' own permission_required()
  checks, unchanged — but it must track the same permission those
  endpoints enforce, not a different, legacy signal.
"""

from flask import Blueprint, jsonify, render_template, request
from flask_login import current_user, login_required

from app.auth import permission_required
from app.extensions import db
from app.models.email_settings import EmailSettings, PROVIDERS, SECURITY_MODES
from app.models.tool_user import is_valid_email, normalize_email
from app.services import email_service
from app.services.crypto_service import encrypt_password

settings_bp = Blueprint("settings", __name__)

THEMES = ["light", "dark", "navy", "slate"]
CONTRASTS = ["normal", "high"]

THEME_LABELS = {
    "light": "Light",
    "dark":  "Dark",
    "navy":  "Navy",
    "slate": "Slate",
}


@settings_bp.route("/")
@login_required
def index():
    context = dict(themes=THEMES, theme_labels=THEME_LABELS, contrasts=CONTRASTS)
    if current_user.has_permission("settings.manage"):
        settings = email_service.get_settings()
        status_label, status_variant, configured = email_service.describe_status(settings)
        context.update(
            email_settings=settings,
            email_configured=configured,
            # Distinct from "configured" (which requires the config to
            # currently *resolve*): true whenever an SMTP/SES host has
            # ever actually been saved, even if it's since broken
            # (Configuration error) — that's exactly when the gear-icon
            # edit entry point must still be reachable, since the toggle
            # itself won't open the modal for an already-enabled-but-
            # broken integration (see settings/index.html). Deliberately
            # keyed on smtp_host alone, not from_email: unlike smtp_host,
            # from_email has a non-blank bootstrap default in both
            # TestingConfig and config/.env.example, so it can't tell
            # "never configured" apart from "freshly seeded."
            email_has_saved_config=bool(settings.smtp_host),
            email_status_label=status_label,
            email_status_variant=status_variant,
            email_providers=PROVIDERS,
            email_security_modes=SECURITY_MODES,
        )
    return render_template("settings/index.html", **context)


@settings_bp.route("/api/preferences", methods=["POST"])
@login_required
def save_preferences():
    data     = request.get_json() or {}
    theme    = data.get("theme")
    contrast = data.get("contrast")

    if theme not in THEMES:
        return jsonify({"error": f"Invalid theme: {theme}"}), 400
    if contrast not in CONTRASTS:
        return jsonify({"error": f"Invalid contrast: {contrast}"}), 400

    current_user.theme    = theme
    current_user.contrast = contrast
    db.session.commit()

    return jsonify({"theme": theme, "contrast": contrast})


# --------------------------------------------------------------------------
# Outbound Email integration (Settings -> Integrations)
# --------------------------------------------------------------------------

def _bounded_int(value, lo, hi, field_name):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a whole number.")
    if not (lo <= n <= hi):
        raise ValueError(f"{field_name} must be between {lo} and {hi}.")
    return n


def _apply_common_fields(settings, data):
    """Validates and applies every field shared between the SMTP and SES
    forms, plus the SMTP-specific ones (host/port/security/auth/username)
    — SES also uses these same columns (see EmailSettings — "method" is a
    UI-level choice, not a separate schema). Returns an error message
    string if validation fails, else None (settings mutated in place,
    NOT yet committed — the caller decides whether/when to commit)."""
    provider = data.get("provider", "custom")
    if provider not in PROVIDERS:
        return f"Invalid provider '{provider}'."

    security = data.get("security", "starttls")
    if security not in SECURITY_MODES:
        return f"Invalid security mode '{security}'."

    from_email = normalize_email(data.get("from_email", ""))
    if from_email and not is_valid_email(from_email):
        return "From Email is not a valid address."

    app_base_url = (data.get("app_base_url") or "").strip().rstrip("/")
    if app_base_url and not app_base_url.startswith(("http://", "https://")):
        return "Application Base URL must start with http:// or https://."

    try:
        port = _bounded_int(data.get("smtp_port", 587), 1, 65535, "SMTP Port")
        reset_expiry = _bounded_int(data.get("password_reset_expiry_minutes", 60),
                                    1, 10080, "Password Reset Expiry")
        setup_expiry = _bounded_int(data.get("account_setup_expiry_minutes", 1440),
                                    1, 43200, "Account Setup Expiry")
        rate_limit = _bounded_int(data.get("rate_limit_per_minute", 30),
                                  0, 1000, "Emails per minute")
        cooldown = _bounded_int(data.get("per_recipient_cooldown_minutes", 15),
                                0, 1440, "Per-recipient cooldown")
    except ValueError as exc:
        return str(exc)

    settings.provider = provider
    settings.smtp_host = (data.get("smtp_host") or "").strip()
    settings.smtp_port = port
    settings.security = security
    # Amazon SES SMTP always requires authentication — the modal hides
    # the "Authentication required" toggle for that method and always
    # submits auth_required=true, but this is enforced here too rather
    # than trusted from the client.
    settings.auth_required = True if provider == "ses" else bool(data.get("auth_required"))
    settings.smtp_username = (data.get("smtp_username") or "").strip()
    settings.from_email = from_email
    settings.from_name = (data.get("from_name") or "").strip() or "DBA Tool"
    settings.app_base_url = app_base_url
    settings.password_reset_expiry_minutes = reset_expiry
    settings.account_setup_expiry_minutes = setup_expiry
    settings.rate_limit_per_minute = rate_limit
    settings.per_recipient_cooldown_minutes = cooldown

    # Password behavior: a blank field always PRESERVES whatever
    # credential is already stored — the browser is never shown the real
    # value to send back, so "blank" can only ever mean "leave it alone."
    # A non-blank value replaces it. clear_password is the only way to
    # actually remove a stored credential (for unauthenticated relays).
    new_password = data.get("smtp_password") or ""
    if new_password:
        settings.smtp_password_encrypted = encrypt_password(new_password)
    elif data.get("clear_password"):
        settings.smtp_password_encrypted = None
    return None


@settings_bp.route("/api/email", methods=["POST"])
@permission_required("settings.manage")
def save_email_settings():
    """
    The config modal's single "Save & Enable" action. `enabled` in the
    payload is always what the modal is asking for (true, in the normal
    "Save & Enable" case) — but a config that doesn't actually resolve to
    a usable SMTP setup is never allowed to persist as enabled: this is
    what guarantees "cancel or invalid config -> stays OFF/Not
    configured" from the UI spec. An already-enabled integration can
    still be saved with enabled unset/false (e.g. editing while off).
    """
    data = request.get_json(silent=True) or {}
    settings = email_service.get_settings()

    error = _apply_common_fields(settings, data)
    if error:
        db.session.rollback()
        return jsonify({"ok": False, "message": error}), 400

    requested_enabled = bool(data.get("enabled"))
    if requested_enabled:
        config_error = email_service.get_config_error(settings)
        if config_error:
            db.session.rollback()
            return jsonify({"ok": False, "message": config_error,
                            "requires_configuration": True}), 400

    settings.enabled = requested_enabled
    db.session.commit()

    status_label, status_variant, configured = email_service.describe_status(settings)
    return jsonify({
        "ok": True,
        "message": "Email settings saved.",
        "status": email_service.get_status(settings),
        "status_label": status_label,
        "status_variant": status_variant,
        "configured": configured,
        "enabled": settings.enabled,
        "has_credential": settings.has_credential,
    })


@settings_bp.route("/api/email/toggle", methods=["POST"])
@permission_required("settings.manage")
def toggle_email_enabled():
    """
    The card's direct ON/OFF switch — used only when the integration is
    already validly configured (turning OFF always preserves config/
    credentials; turning back ON re-enables in place). If the stored
    config is no longer valid (e.g. broken since it was last enabled),
    turning on is refused with requires_configuration=true so the
    frontend opens the full config modal instead of silently failing.
    """
    data = request.get_json(silent=True) or {}
    want_enabled = bool(data.get("enabled"))
    settings = email_service.get_settings()

    if want_enabled:
        config_error = email_service.get_config_error(settings)
        if config_error:
            status_label, status_variant, configured = email_service.describe_status(settings)
            return jsonify({
                "ok": False, "requires_configuration": True, "message": config_error,
                "status_label": status_label, "status_variant": status_variant,
                "configured": configured, "enabled": settings.enabled,
            })

    settings.enabled = want_enabled
    db.session.commit()
    status_label, status_variant, configured = email_service.describe_status(settings)
    return jsonify({
        "ok": True, "enabled": settings.enabled,
        "status_label": status_label, "status_variant": status_variant,
        "configured": configured,
    })


def _draft_settings_from_payload(data: dict, base: EmailSettings) -> EmailSettings:
    """
    Build a transient, never-persisted EmailSettings from the config
    modal's current (possibly unsaved) form values, falling back to the
    saved row for anything omitted — so Test Connection / Send Test
    Email can validate a brand-new configuration before it's ever saved,
    without writing anything to the database. Never added to the session,
    never committed.
    """
    draft = EmailSettings(
        provider=data.get("provider", base.provider),
        smtp_host=(data.get("smtp_host") if data.get("smtp_host") is not None else base.smtp_host) or "",
        smtp_port=int(data.get("smtp_port") or base.smtp_port),
        security=data.get("security", base.security),
        auth_required=bool(data.get("auth_required", base.auth_required)),
        smtp_username=(data.get("smtp_username") if data.get("smtp_username") is not None else base.smtp_username) or "",
        from_email=normalize_email(data.get("from_email")) if data.get("from_email") is not None else base.from_email,
        from_name=(data.get("from_name") or base.from_name),
    )
    new_password = data.get("smtp_password") or ""
    if new_password:
        draft.smtp_password_encrypted = encrypt_password(new_password)
    else:
        # Blank password field means "use whatever is already stored" —
        # identical semantics to Save's password handling.
        draft.smtp_password_encrypted = base.smtp_password_encrypted
    return draft


@settings_bp.route("/api/email/test-connection", methods=["POST"])
@permission_required("settings.manage")
def test_email_connection():
    """
    Tests the modal's current form values when provided (so an admin can
    validate a brand-new, not-yet-saved config), or the saved settings
    for a plain/empty POST. Never persists anything either way.
    """
    data = request.get_json(silent=True) or {}
    base = email_service.get_settings()
    draft = _draft_settings_from_payload(data, base) if "smtp_host" in data else base
    result = email_service.test_connection(draft)
    return jsonify({"ok": result.ok, "message": result.error or "Connection succeeded."})


@settings_bp.route("/api/email/test-send", methods=["POST"])
@permission_required("settings.manage")
def test_email_send():
    """Bypasses the enabled gate and the rate limiter — an admin-
    triggered test must never be blocked by the very cooldown meant for
    application-generated email. Tests the modal's current form values
    when provided, else the saved settings."""
    data = request.get_json(silent=True) or {}
    to = normalize_email(data.get("to", ""))
    if not is_valid_email(to):
        return jsonify({"ok": False, "message": "Enter a valid recipient email address."}), 400

    base = email_service.get_settings()
    draft = _draft_settings_from_payload(data, base) if "smtp_host" in data else base
    result = email_service.send_test_email(to, settings=draft)
    if result.sent:
        return jsonify({"ok": True, "message": f"Test email sent to {to}."})
    return jsonify({"ok": False, "message": result.skipped_reason or result.error})
