"""
Settings module — per-account display preferences (theme + contrast).

Purely cosmetic, self-service preferences. Any authenticated role can
change their own; there is no RBAC gate beyond @login_required.
"""

from flask import Blueprint, jsonify, render_template, request
from flask_login import current_user, login_required

from app.extensions import db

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
    return render_template(
        "settings/index.html",
        themes=THEMES,
        theme_labels=THEME_LABELS,
        contrasts=CONTRASTS,
    )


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
