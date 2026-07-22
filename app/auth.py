"""
Authentication and authorisation for the DBA Ops Tool.

Provides:
  init_auth(app)          — wire Flask-Login into the app
  login_required          — re-export from flask_login (already imported everywhere)
  role_required(*roles)   — decorator: allow only listed roles
  min_role_required(role) — decorator: allow role >= minimum level
"""

from functools import wraps

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)

from app.models.tool_user import ToolRole, ToolUser

auth_bp = Blueprint("auth", __name__)

login_manager = LoginManager()


# ── Flask-Login callbacks ────────────────────────────────────────────

@login_manager.user_loader
def load_user(user_id: str):
    return ToolUser.query.get(int(user_id))


@login_manager.unauthorized_handler
def unauthorized():
    return redirect(url_for("auth.login", next=request.path))


# ── Decorators ───────────────────────────────────────────────────────

def role_required(*roles: ToolRole):
    """Allow only users whose role is in the given list."""
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if not current_user.has_role(*roles):
                flash("You don't have permission to access that page.", "danger")
                return redirect(url_for("dashboard.index"))
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def min_role_required(min_role: ToolRole):
    """Allow users whose role is at or above min_role in the hierarchy."""
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if not current_user.has_min_role(min_role):
                flash("You don't have permission to access that page.", "danger")
                return redirect(url_for("dashboard.index"))
            return fn(*args, **kwargs)
        return wrapper
    return decorator


# ── Login / logout routes ─────────────────────────────────────────────

@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        remember = bool(request.form.get("remember"))

        user = ToolUser.query.filter(
            (ToolUser.username == username) | (ToolUser.email == username)
        ).first()

        if user and user.is_active and user.check_password(password):
            from datetime import datetime
            user.last_login = datetime.utcnow()
            from app.extensions import db
            db.session.commit()
            login_user(user, remember=remember)
            next_page = request.args.get("next") or url_for("dashboard.index")
            # Safety: only allow relative redirects
            if not next_page.startswith("/"):
                next_page = url_for("dashboard.index")
            return redirect(next_page)

        if user and not user.is_active:
            error = "Your account is inactive. Contact an administrator."
        else:
            error = "Invalid username or password."

    return render_template("auth/login.html", error=error)


@auth_bp.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("auth.login"))


# ── Init helper ──────────────────────────────────────────────────────

def init_auth(app):
    """Wire Flask-Login into the Flask app."""
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to continue."
    login_manager.login_message_category = "warning"
    login_manager.session_protection = "strong"
    login_manager.init_app(app)
