"""
Security configuration hardening — SECRET_KEY fail-fast validation and
session/remember-cookie policy per environment.

Root cause this closes: app/config.py's BaseConfig used to define
SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-in-.env") — a
hardcoded, publicly-known-from-this-repo's-own-history fallback inherited
by every environment including ProductionConfig, with zero validation
anywhere in the startup path. Since Flask signs the session cookie (and
this app's CSRF token lives inside that session) with SECRET_KEY, a
production deployment that forgot to set it would silently run with a
session-forgeable, CSRF-forgeable secret. Session/remember cookies also
had no SESSION_COOKIE_SECURE/HTTPONLY/SAMESITE or
REMEMBER_COOKIE_SECURE/HTTPONLY/SAMESITE configured anywhere.

Tests here call the real app.create_app() factory for the end-to-end
proofs (A/B/C/E) rather than just unit-testing validate_production_secret_key()
in isolation, so a regression in the actual wiring (not just the
validator function) would be caught. app.scheduler.init_scheduler is
monkeypatched to a no-op in every one of those -- without it, the first
create_app("production"/"development") call in the whole test session
would start a real background APScheduler thread (harmless in principle,
since app.scheduler's own module-level singleton guard prevents a
second one, but a real daemon thread has no business being spawned by a
config unit test).
"""

import pytest

from app.config import (
    DevelopmentConfig,
    ProductionConfig,
    TestingConfig,
    validate_production_secret_key,
)


def _noop_init_scheduler(monkeypatch):
    import app.scheduler as scheduler_module
    monkeypatch.setattr(scheduler_module, "init_scheduler", lambda app: None)


# ── A/B/C/H: validate_production_secret_key() as a pure function ─────────

def test_production_rejects_missing_secret_key():
    with pytest.raises(RuntimeError, match="Refusing to start"):
        validate_production_secret_key("production", None)


def test_production_rejects_blank_secret_key():
    with pytest.raises(RuntimeError, match="Refusing to start"):
        validate_production_secret_key("production", "   ")


@pytest.mark.parametrize("placeholder", [
    "change-me-in-.env",                  # this file's own former hardcoded default
    "replace-with-a-long-random-string",  # config/.env.example's literal example value
    "changeme", "CHANGEME", "Change-Me",  # case-insensitive
    "secret", "dev", "test", "password",
])
def test_production_rejects_known_insecure_defaults(placeholder):
    with pytest.raises(RuntimeError, match="Refusing to start"):
        validate_production_secret_key("production", placeholder)


def test_production_accepts_a_real_explicit_secret_key():
    # Must not raise.
    validate_production_secret_key("production", "a-real-random-secret-key-1234567890abcdef")


def test_non_production_environments_are_never_validated():
    """development/testing each define their own explicit policy instead
    (see D/E below) -- this function is a no-op for them regardless of
    what secret_key value is passed, including the insecure placeholders."""
    validate_production_secret_key("development", None)
    validate_production_secret_key("development", "change-me-in-.env")
    validate_production_secret_key("testing", None)
    validate_production_secret_key("testing", "change-me-in-.env")


def test_secret_key_value_never_appears_in_the_raised_error():
    """The error must describe the PROBLEM, never echo the configured
    value back -- even when that value is itself one of the known
    placeholders, which an attacker reading a log/traceback could
    otherwise use to confirm the exact insecure string in play."""
    distinctive_bad_value = "change-me-in-.env"
    with pytest.raises(RuntimeError) as exc_info:
        validate_production_secret_key("production", distinctive_bad_value)
    assert distinctive_bad_value not in str(exc_info.value)

    distinctive_blank = "\t\n  "
    with pytest.raises(RuntimeError) as exc_info2:
        validate_production_secret_key("production", distinctive_blank)
    assert distinctive_blank not in str(exc_info2.value)


# ── A/B/C end-to-end through the real create_app() factory ───────────────

def test_create_app_production_fails_startup_without_secret_key(monkeypatch):
    _noop_init_scheduler(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    from app import create_app
    with pytest.raises(RuntimeError, match="Refusing to start"):
        create_app()


def test_create_app_production_fails_startup_with_known_placeholder(monkeypatch):
    _noop_init_scheduler(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "change-me-in-.env")
    monkeypatch.setenv("APP_ENV", "production")
    from app import create_app
    with pytest.raises(RuntimeError, match="Refusing to start"):
        create_app()


def test_create_app_production_succeeds_with_a_valid_secret_key(monkeypatch):
    _noop_init_scheduler(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "a-real-random-secret-key-1234567890abcdef")
    monkeypatch.setenv("APP_ENV", "production")
    from app import create_app
    app = create_app()
    assert app.config["SECRET_KEY"] == "a-real-random-secret-key-1234567890abcdef"


# ── D: test environment initializes safely with explicit test config ────

def test_create_app_testing_initializes_safely_even_without_secret_key_env(monkeypatch):
    """TestingConfig hardcodes its own SECRET_KEY (see app/config.py) --
    proves this doesn't silently depend on tests/conftest.py's own env
    var injection to stay deterministic."""
    _noop_init_scheduler(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    app = create_app_for_testing()


def create_app_for_testing():
    from app import create_app
    app = create_app("testing")
    assert app.config["SECRET_KEY"] == "testing-only-secret-key-not-for-production"
    assert app.config["TESTING"] is True
    return app


# ── E: development remains intentionally supported ───────────────────────

def test_create_app_development_works_without_any_secret_key_configured(monkeypatch):
    _noop_init_scheduler(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_ENV", "development")
    from app import create_app
    app = create_app()
    assert app.config["SECRET_KEY"] == "dev-only-insecure-secret-key-DO-NOT-USE-IN-PRODUCTION"


def test_create_app_development_prefers_a_real_configured_secret_key(monkeypatch):
    """The dev-only fallback only applies when nothing is set -- an
    operator's real .env value still wins."""
    _noop_init_scheduler(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "a-dev-operator-configured-key")
    monkeypatch.setenv("APP_ENV", "development")
    from app import create_app
    app = create_app()
    assert app.config["SECRET_KEY"] == "a-dev-operator-configured-key"


# ── F/G: session + remember-cookie policy per environment ────────────────

def test_production_session_and_remember_cookie_policy_is_hardened():
    assert ProductionConfig.SESSION_COOKIE_SECURE is True
    assert ProductionConfig.SESSION_COOKIE_HTTPONLY is True
    assert ProductionConfig.SESSION_COOKIE_SAMESITE == "Lax"
    assert ProductionConfig.REMEMBER_COOKIE_SECURE is True
    assert ProductionConfig.REMEMBER_COOKIE_HTTPONLY is True
    assert ProductionConfig.REMEMBER_COOKIE_SAMESITE == "Lax"


def test_development_session_cookie_is_not_secure_so_local_http_still_works():
    """Explicit False, not merely 'unset' -- must never accidentally
    inherit ProductionConfig's True and break local HTTP login."""
    assert DevelopmentConfig.SESSION_COOKIE_SECURE is False
    assert DevelopmentConfig.REMEMBER_COOKIE_SECURE is False
    # HttpOnly/SameSite are still hardened even over plain HTTP -- only
    # the Secure flag (which requires HTTPS to function at all) differs.
    assert DevelopmentConfig.SESSION_COOKIE_HTTPONLY is True
    assert DevelopmentConfig.SESSION_COOKIE_SAMESITE == "Lax"


def test_testing_session_cookie_is_not_secure_and_independent_of_production():
    assert TestingConfig.SESSION_COOKIE_SECURE is False
    assert TestingConfig.REMEMBER_COOKIE_SECURE is False


def test_create_app_development_session_cookies_match_development_config(monkeypatch):
    """End-to-end confirmation that the running app -- not just the
    Config class -- actually carries the development policy."""
    _noop_init_scheduler(monkeypatch)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_ENV", "development")
    from app import create_app
    app = create_app()
    assert app.config["SESSION_COOKIE_SECURE"] is False
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_create_app_production_session_cookies_match_production_config(monkeypatch):
    _noop_init_scheduler(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "a-real-random-secret-key-1234567890abcdef")
    monkeypatch.setenv("APP_ENV", "production")
    from app import create_app
    app = create_app()
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert app.config["REMEMBER_COOKIE_SECURE"] is True
    assert app.config["REMEMBER_COOKIE_HTTPONLY"] is True
    assert app.config["REMEMBER_COOKIE_SAMESITE"] == "Lax"
