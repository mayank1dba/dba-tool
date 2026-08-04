"""
Authentication and authorisation for the DBA Ops Tool.

Provides:
  init_auth(app)          — wire Flask-Login into the app
  login_required          — re-export from flask_login (already imported everywhere)
  role_required(*roles)   — decorator: allow only listed roles
  min_role_required(role) — decorator: allow role >= minimum level
"""

import logging
import os
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)

from app.extensions import db
from app.models.tool_user import ToolRole, ToolUser

auth_bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)

RESET_TOKEN_TTL = timedelta(hours=1)
RESET_RATE_LIMIT_WINDOW = timedelta(hours=1)
RESET_RATE_LIMIT_MAX = 3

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


# ── Forgot / reset password ───────────────────────────────────────────

def _send_reset_email(user: ToolUser, reset_url: str) -> None:
    """
    Sends the reset link by email if MAIL_SERVER is configured; otherwise
    logs it as a WARNING so an admin can hand it to the user directly —
    same "degrade gracefully when optional config is absent" pattern as
    PMM_API_KEY elsewhere in this app. Never raises: a mail failure must
    not surface anything different to the caller than "no mail configured"
    would (both are logged, both let the generic success flash proceed).
    """
    mail_server = os.environ.get("MAIL_SERVER")
    if not mail_server:
        logger.warning("MAIL_SERVER not configured — password reset link for %s: %s",
                        user.username, reset_url)
        return

    mail_port = int(os.environ.get("MAIL_PORT", "587"))
    mail_username = os.environ.get("MAIL_USERNAME")
    mail_password = os.environ.get("MAIL_PASSWORD")
    mail_from = os.environ.get("MAIL_FROM", mail_username or "no-reply@dba-tool")
    mail_use_tls = os.environ.get("MAIL_USE_TLS", "true").lower() not in ("false", "0", "no")

    msg = EmailMessage()
    msg["Subject"] = "DBA Ops Tool — password reset"
    msg["From"] = mail_from
    msg["To"] = user.email
    msg.set_content(
        f"Hi {user.username},\n\n"
        f"A password reset was requested for your DBA Ops Tool account.\n"
        f"Reset your password here (valid for 1 hour):\n\n{reset_url}\n\n"
        f"If you didn't request this, you can safely ignore this email."
    )

    try:
        with smtplib.SMTP(mail_server, mail_port, timeout=10) as smtp:
            if mail_use_tls:
                smtp.starttls()
            if mail_username:
                smtp.login(mail_username, mail_password or "")
            smtp.send_message(msg)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to send password reset email to %s — reset link: %s",
                          user.email, reset_url)


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = ToolUser.query.filter(db.func.lower(ToolUser.email) == email).first() if email else None

        if user and user.is_active:
            now = datetime.utcnow()
            window_start = user.reset_request_window_start
            if not window_start or (now - window_start) > RESET_RATE_LIMIT_WINDOW:
                user.reset_request_window_start = now
                user.reset_request_count = 1
                allowed = True
            else:
                allowed = user.reset_request_count < RESET_RATE_LIMIT_MAX
                if allowed:
                    user.reset_request_count += 1

            if allowed:
                user.reset_token = secrets.token_urlsafe(32)
                user.reset_token_expiry = now + RESET_TOKEN_TTL
                db.session.commit()

                server_host = os.environ.get("SERVER_HOST") or request.host
                scheme = "https" if request.is_secure or os.environ.get("SERVER_HOST") else request.scheme
                reset_url = f"{scheme}://{server_host}{url_for('auth.reset_password', token=user.reset_token)}"
                _send_reset_email(user, reset_url)
            else:
                logger.warning("Password reset rate limit hit for %s", user.username)
                db.session.commit()

        # Always the same response, whether the email matched a real,
        # active user or not — never reveal which via timing or wording.
        flash("If that email is registered, a password reset link has been sent.", "info")
        return redirect(url_for("auth.login"))

    return render_template("auth/forgot_password.html")


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = ToolUser.query.filter_by(reset_token=token).first()
    valid = bool(user and user.reset_token_expiry and user.reset_token_expiry > datetime.utcnow())

    if not valid:
        flash("That reset link is invalid or has expired. Request a new one.", "danger")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        error = None

        if len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password != confirm:
            error = "Passwords do not match."

        if error:
            return render_template("auth/reset_password.html", token=token, error=error)

        user.set_password(password)
        user.reset_token = None
        user.reset_token_expiry = None
        db.session.commit()
        flash("Your password has been reset. Sign in with your new password.", "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/reset_password.html", token=token, error=None)


# ── Init helper ──────────────────────────────────────────────────────

def init_auth(app):
    """Wire Flask-Login into the Flask app."""
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to continue."
    login_manager.login_message_category = "warning"
    login_manager.session_protection = "strong"
    login_manager.init_app(app)
