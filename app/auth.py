"""
Authentication and authorisation for the DBA Ops Tool.

Provides:
  init_auth(app)          — wire Flask-Login into the app
  login_required          — re-export from flask_login (already imported everywhere)
  role_required(*roles)   — decorator: allow only listed roles (legacy, ToolRole-based)
  min_role_required(role) — decorator: allow role >= minimum level (legacy, ToolRole-based)
  permission_required(key) — decorator: allow only current_user.has_permission(key)
                             (RBAC V2, Phase 3A — see its own docstring below)
"""

import logging
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)

from app.extensions import db
from app.models.tool_user import ToolRole, ToolUser, validate_password_policy
from app.services.email_service import (
    get_app_base_url, get_password_reset_expiry_minutes, send_password_reset_email,
)

auth_bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)

RESET_RATE_LIMIT_WINDOW = timedelta(hours=1)
RESET_RATE_LIMIT_MAX = 3


def _reset_token_ttl() -> timedelta:
    return timedelta(minutes=get_password_reset_expiry_minutes())


def _build_trusted_url(path: str) -> str:
    """
    Build an absolute URL for a security-sensitive link (password reset /
    account setup) from the trusted, server-side-configured APP_BASE_URL
    whenever it's set — never from the request's Host header, which is
    attacker-controllable (Host-header poisoning of a reset link an admin
    or victim then clicks). Falls back to the incoming request's own
    host/scheme only when APP_BASE_URL is not configured — acceptable for
    single-origin local dev, not for anything reachable through an
    unpinned reverse proxy (see the change set report's Host-header note).
    """
    base = get_app_base_url()
    # Only trust it if it actually looks like an absolute http(s) origin —
    # guards against a misconfigured value (e.g. a bare hostname with no
    # scheme, or a stray leading "//") silently producing a scheme-relative
    # or malformed link; falls back to the request-derived origin instead,
    # exactly as if APP_BASE_URL had been left unset.
    if base and base.startswith(("http://", "https://")):
        return f"{base}{path}"
    scheme = "https" if request.is_secure else request.scheme
    return f"{scheme}://{request.host}{path}"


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


# ── RBAC V2 — permission_required (Phase 3A) ────────────────────────────
#
# A parallel, permission-key-based gate alongside role_required/
# min_role_required above — both of which remain completely unchanged
# and in use everywhere except this phase's two pilot modules (Query
# Monitor, Settings email administration). See app/models/rbac.py's
# module docstring for why the two systems coexist.
#
# The one real behavior difference from the legacy decorators: an
# *authenticated but unauthorized* request to a JSON/API-shaped path
# gets a 403 JSON body instead of an HTML redirect — the legacy
# decorators' "always redirect, even for /api/* JSON endpoints" behavior
# is a known, separately-tracked app-wide gap (see query_monitor/
# routes.py's own pre-existing docstring) that this phase deliberately
# starts closing, ONLY for the routes it migrates. An *unauthenticated*
# request is untouched either way — @login_required's own
# unauthorized_handler (above) still runs first and still redirects to
# the login page, exactly as before.

def _wants_json_response() -> bool:
    """
    Heuristic for "this looks like an API/AJAX call, not a page
    navigation" — consistent with this app's own existing URL
    convention (every AJAX/fetch endpoint in every module puts "/api/"
    in its path; confirmed across all 18 blueprints during the Phase 1
    audit), plus a standard Accept-header fallback for any request that
    doesn't follow that convention (e.g. a raw `fetch()` that sets
    `Accept: application/json` against a non-"/api/" path).
    """
    if "/api/" in request.path:
        return True
    if request.is_json:
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json"


def _deny_unauthorized(message: str):
    """
    The one centralized "authenticated but not permitted" response,
    shared by permission_required below. Deliberately NOT retrofitted
    into role_required/min_role_required in this phase — doing so would
    change denial behavior for every route still using them (i.e.
    everything outside this phase's two pilot modules), which is exactly
    the kind of unscoped, hard-to-review behavior change Phase 3A's
    instructions rule out. It's written as a standalone function
    specifically so a later phase CAN point the legacy decorators at it
    too, without duplicating this logic again at that time.
    """
    if _wants_json_response():
        return jsonify({"ok": False, "message": message}), 403
    flash(message, "danger")
    return redirect(url_for("dashboard.index"))


def permission_required(permission_key: str):
    """
    RBAC V2 (Phase 3A) — gate a route on a specific permission key
    (app/models/rbac.py's Permission catalog) rather than a role tier.

    Fails safe for a programming/configuration error: if `permission_key`
    doesn't exist in the Permission table at all, the request is denied
    for EVERY user, including ADMIN — a typo'd or removed permission key
    must never silently become either "nobody can reach this" being
    mistaken for a real access-control decision, or (worse) "everybody
    can reach this" via some fallback. This is checked fresh on every
    call (not cached at decoration time), so it also catches a
    permission that existed when the route was written but was later
    removed from the catalog. The ADMIN implicit-all shortcut
    (ToolUser.has_permission() -> Role.has_permission(), see
    app/models/rbac.py) is never even reached in this case — the
    catalog-existence check runs first.
    """
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            from app.models.rbac import Permission  # local import: RBAC V2 models
                                                      # must not become a hard,
                                                      # module-load-time dependency
                                                      # of app/auth.py itself
            if Permission.query.filter_by(key=permission_key).first() is None:
                logger.error(
                    "permission_required() references unknown permission key "
                    "%r (method=%s path=%s) — denying unconditionally. This is "
                    "a programming/configuration error, not an access-control "
                    "decision: fix the decorator's permission_key or add the "
                    "missing Permission row.",
                    permission_key, request.method, request.path,
                )
                return _deny_unauthorized("This action is not available.")

            if not current_user.has_permission(permission_key):
                # WARNING-level, user+permission+method+path only — never
                # the request body (which could carry a password/SMTP
                # credential/token on these very routes).
                logger.warning(
                    "Permission denied: user=%s permission=%s method=%s path=%s",
                    current_user.username, permission_key, request.method, request.path,
                )
                return _deny_unauthorized("You don't have permission to do that.")

            return fn(*args, **kwargs)
        return wrapper
    return decorator


# ── Minimal session-bound CSRF token (Phase 5) ──────────────────────────
#
# This application has NO CSRF framework anywhere (no Flask-WTF, no
# CSRFProtect, no csrf_token on any existing form/fetch call — confirmed
# by grep across the whole codebase during Phase 5). That is a real,
# pre-existing, app-wide gap affecting every mutating route in every
# module, not something introduced here, and fixing it everywhere is a
# large, separately-reviewable change (it touches every POST/DELETE/PATCH
# route and every template that submits one). Pulling in a full framework
# silently, scoped to one new endpoint, would be exactly the kind of
# unrequested, unrelated-seeming change this project's conventions avoid.
#
# What IS added here, narrowly, for Phase 5's new role-permission mutation
# endpoint only: a small session-bound random token (`generate_csrf_token`,
# exposed to Jinja as the `csrf_token()` global — the same function name
# Flask-WTF itself uses, so adopting that framework later would not even
# need a template rename), checked via `validate_csrf_token` against an
# `X-CSRF-Token` request header. This blocks a classic cross-site form
# POST (which cannot read the page to obtain the token, and cannot set a
# custom header cross-origin without triggering a CORS preflight this app
# never answers), without claiming to be a general CSRF solution — it
# protects exactly the one endpoint it is applied to, and no other.
#
# Flagging prominently: every other existing mutating endpoint in this
# application (Projects/Servers CRUD, Service Management, Index Impact
# Tester, Admin user management, Settings, Slow Log, etc.) remains
# unprotected against CSRF today. Extending this — or adopting a real
# framework — application-wide is a separate, explicit decision for a
# future phase, not something this change silently expands to cover.

def generate_csrf_token() -> str:
    """Returns this session's CSRF token, creating one on first use.
    Exposed to templates as the `csrf_token()` Jinja global."""
    from flask import session
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def validate_csrf_token(submitted) -> bool:
    """Constant-time comparison against this session's own token. False
    for a missing/blank submitted value or a session with no token yet
    (i.e. the page was never actually loaded in this session first)."""
    from flask import session
    expected = session.get("_csrf_token")
    if not submitted or not expected:
        return False
    return secrets.compare_digest(str(submitted), expected)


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

        # Email is normalized (trim + lowercase) at every write path as of
        # this change set (see tool_user.normalize_email) — matching it
        # case-insensitively here too means a user who signs in with the
        # email address they were invited at, typed in whatever case,
        # still matches. Username matching stays exact/case-sensitive,
        # unchanged from before.
        user = ToolUser.query.filter(
            (ToolUser.username == username) | (db.func.lower(ToolUser.email) == username.lower())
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
                # Overwriting reset_token here — rather than appending a
                # second record — is what makes any previously-issued
                # token for this user single-use-by-construction: once a
                # new one is generated, the old string no longer matches
                # any row and reset_password() below rejects it outright.
                user.reset_token = secrets.token_urlsafe(32)
                ttl = _reset_token_ttl()
                user.reset_token_expiry = now + ttl
                db.session.commit()

                reset_url = _build_trusted_url(url_for("auth.reset_password", token=user.reset_token))
                result = send_password_reset_email(
                    to=user.email, username=user.username, reset_url=reset_url,
                    expiry_hours=ttl.total_seconds() / 3600,
                )
                if not result.sent:
                    # Operator-safe: reason only ("disabled" / config error /
                    # SMTP failure), never the token or reset_url itself.
                    logger.warning("Password reset email not delivered for %s: %s",
                                   user.username, result.skipped_reason or result.error)
            else:
                logger.warning("Password reset rate limit hit for %s", user.username)
                db.session.commit()

        # Always the same response, whether the email matched a real,
        # active user or not — never reveal which via timing or wording
        # (account-enumeration prevention).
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

        error = validate_password_policy(password)
        if not error and password != confirm:
            error = "Passwords do not match."

        if error:
            return render_template("auth/reset_password.html", token=token, error=error)

        user.set_password(password)
        # Single-use: cleared immediately on success, so replaying the
        # same POST (or a captured/logged copy of the URL) can never
        # reset the password a second time.
        user.reset_token = None
        user.reset_token_expiry = None
        db.session.commit()
        flash("Your password has been reset. Sign in with your new password.", "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/reset_password.html", token=token, error=None)


# ── Change password (authenticated self-service) ──────────────────────

@auth_bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        error = None
        if not current_user.check_password(current_password):
            error = "Current password is incorrect."
        elif not (error := validate_password_policy(new_password)):
            if new_password != confirm_password:
                error = "New password and confirmation do not match."
            elif current_user.check_password(new_password):
                error = "New password must be different from your current password."

        if error:
            return render_template("auth/change_password.html", error=error)

        # current_user is the authenticated ToolUser row itself (Flask-
        # Login's proxy), so this mutates and commits the real record —
        # a user can only ever reach this branch as themselves, there is
        # no user-id/username input anywhere on this form to tamper with.
        current_user.set_password(new_password)
        db.session.commit()
        flash("Your password has been changed.", "success")
        return redirect(url_for("settings.index"))

    return render_template("auth/change_password.html", error=None)


# ── Init helper ──────────────────────────────────────────────────────

def init_auth(app):
    """Wire Flask-Login into the Flask app."""
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to continue."
    login_manager.login_message_category = "warning"
    login_manager.session_protection = "strong"
    login_manager.init_app(app)
