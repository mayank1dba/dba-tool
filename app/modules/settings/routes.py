"""
Settings module.

- Per-account display preferences (theme + contrast) — any authenticated
  role can change their own, no RBAC gate beyond @login_required.
- Settings -> Integrations -> Outbound Email — ADMIN-only SMTP/SES
  configuration, backed by app/models/email_settings.py and
  app/services/email_service.py. Save/Test Connection/Send Test Email are
  all gated by role_required(ToolRole.ADMIN); the GET page only includes
  the integration section in its response at all for an ADMIN viewer.
"""

from flask import Blueprint, jsonify, render_template, request
from flask_login import current_user, login_required

from app.auth import role_required
from app.extensions import db
from app.models.email_settings import PROVIDERS, SECURITY_MODES
from app.models.tool_user import ToolRole, is_valid_email, normalize_email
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
    if current_user.role == ToolRole.ADMIN:
        settings = email_service.get_settings()
        status_label, status_variant, configured = email_service.describe_status(settings)
        context.update(
            email_settings=settings,
            email_configured=configured,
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


@settings_bp.route("/api/email", methods=["POST"])
@role_required(ToolRole.ADMIN)
def save_email_settings():
    data = request.get_json(silent=True) or {}
    settings = email_service.get_settings()

    provider = data.get("provider", "custom")
    if provider not in PROVIDERS:
        return jsonify({"ok": False, "message": f"Invalid provider '{provider}'."}), 400

    security = data.get("security", "starttls")
    if security not in SECURITY_MODES:
        return jsonify({"ok": False, "message": f"Invalid security mode '{security}'."}), 400

    from_email = normalize_email(data.get("from_email", ""))
    if from_email and not is_valid_email(from_email):
        return jsonify({"ok": False, "message": "From Email is not a valid address."}), 400

    app_base_url = (data.get("app_base_url") or "").strip().rstrip("/")
    if app_base_url and not app_base_url.startswith(("http://", "https://")):
        return jsonify({"ok": False,
                        "message": "Application Base URL must start with http:// or https://."}), 400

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
        return jsonify({"ok": False, "message": str(exc)}), 400

    settings.provider = provider
    settings.smtp_host = (data.get("smtp_host") or "").strip()
    settings.smtp_port = port
    settings.security = security
    settings.auth_required = bool(data.get("auth_required"))
    settings.smtp_username = (data.get("smtp_username") or "").strip()
    settings.from_email = from_email
    settings.from_name = (data.get("from_name") or "").strip() or "DBA Tool"
    settings.app_base_url = app_base_url
    settings.password_reset_expiry_minutes = reset_expiry
    settings.account_setup_expiry_minutes = setup_expiry
    settings.rate_limit_per_minute = rate_limit
    settings.per_recipient_cooldown_minutes = cooldown
    settings.enabled = bool(data.get("enabled"))

    # Password behavior: a blank field on save always PRESERVES whatever
    # credential is already stored — the browser is never shown the real
    # value to send back, so "blank" can only ever mean "leave it alone."
    # A non-blank value replaces it. clear_password is the only way to
    # actually remove a stored credential (for unauthenticated relays).
    new_password = data.get("smtp_password") or ""
    if new_password:
        settings.smtp_password_encrypted = encrypt_password(new_password)
    elif data.get("clear_password"):
        settings.smtp_password_encrypted = None

    db.session.commit()

    status_label, status_variant, configured = email_service.describe_status(settings)
    return jsonify({
        "ok": True,
        "message": "Email settings saved.",
        "status": email_service.get_status(settings),
        "status_label": status_label,
        "status_variant": status_variant,
        "configured": configured,
        "has_credential": settings.has_credential,
    })


@settings_bp.route("/api/email/test-connection", methods=["POST"])
@role_required(ToolRole.ADMIN)
def test_email_connection():
    """Uses SAVED settings only — the frontend must Save first if the form
    has unsaved edits (enforced client-side; see settings/index.html)."""
    result = email_service.test_connection()
    return jsonify({"ok": result.ok, "message": result.error or "Connection succeeded."})


@settings_bp.route("/api/email/test-send", methods=["POST"])
@role_required(ToolRole.ADMIN)
def test_email_send():
    """Uses SAVED settings only. Bypasses the enabled gate and the rate
    limiter — an admin-triggered test must never be blocked by the very
    cooldown meant for application-generated email."""
    data = request.get_json(silent=True) or {}
    to = normalize_email(data.get("to", ""))
    if not is_valid_email(to):
        return jsonify({"ok": False, "message": "Enter a valid recipient email address."}), 400

    result = email_service.send_test_email(to)
    if result.sent:
        return jsonify({"ok": True, "message": f"Test email sent to {to}."})
    return jsonify({"ok": False, "message": result.skipped_reason or result.error})
