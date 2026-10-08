"""
Configuration
=============

All configuration is sourced from environment variables (typically via a
.env file loaded by python-dotenv in run.py). Nothing sensitive is
hardcoded here.

IMPORTANT: The "tool's own database" (this Config's SQLALCHEMY_DATABASE_URI)
is where the application stores its OWN metadata - the Project/Server
inventory, encrypted credentials, future audit logs, etc. This is a
SEPARATE concern from the customer MySQL/MongoDB/PostgreSQL servers that
the tool will connect to and inspect (those connection details are rows
inside this inventory database, not config here).

Per your decision, the inventory database is an existing MySQL or
PostgreSQL server you already operate - NOT a local SQLite file.
"""

import os
from datetime import timedelta


def _build_sqlalchemy_uri() -> str:
    """
    Build the SQLAlchemy connection URI for the tool's inventory database
    from discrete environment variables, so credentials never need to be
    written directly into a URI string in .env.

    Supports MySQL/MariaDB (via PyMySQL) or PostgreSQL (via psycopg2),
    selected with INVENTORY_DB_ENGINE.
    """
    engine = os.environ.get("INVENTORY_DB_ENGINE", "mysql").lower()
    host = os.environ.get("INVENTORY_DB_HOST", "127.0.0.1")
    port = os.environ.get("INVENTORY_DB_PORT")
    name = os.environ.get("INVENTORY_DB_NAME", "dba_tool")
    user = os.environ.get("INVENTORY_DB_USER", "dba_tool")
    password = os.environ.get("INVENTORY_DB_PASSWORD", "")

    if engine in ("mysql", "mariadb"):
        port = port or "3306"
        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{name}?charset=utf8mb4"
    elif engine in ("postgres", "postgresql"):
        port = port or "5432"
        return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{name}"
    else:
        raise ValueError(
            f"Unsupported INVENTORY_DB_ENGINE='{engine}'. Use 'mysql', 'mariadb', or 'postgresql'."
        )


class BaseConfig:
    """Shared configuration across all environments."""

    ENV_NAME = "base"

    # --- Flask core -----------------------------------------------------
    # No insecure fallback here, deliberately: a hardcoded default on the
    # shared base class is exactly how a placeholder value quietly reaches
    # production. Each environment below states its own SECRET_KEY policy
    # explicitly; ProductionConfig has none at all (see
    # validate_production_secret_key(), called from create_app()), which
    # is what makes an unset/placeholder value fail startup instead of
    # silently resolving to something usable.
    JSON_SORT_KEYS = False

    # --- Session / remember-me cookie hardening --------------------------
    # Safe in every environment regardless of HTTP vs HTTPS, so these live
    # on the base class rather than being repeated per-environment:
    #   HttpOnly - never readable from JS, blocks session-cookie theft via XSS.
    #   SameSite=Lax - sent on top-level navigation/GET but not on a
    #     cross-site POST/fetch, the standard baseline CSRF-defense-in-depth
    #     cookie attribute (on top of, never instead of, this app's own
    #     app-wide CSRF token enforcement in app/auth.py).
    # SESSION_COOKIE_SECURE/REMEMBER_COOKIE_SECURE are NOT set here: a
    # Secure-flagged cookie is silently dropped by the browser over plain
    # HTTP, so that one single flag must be environment-specific (True in
    # ProductionConfig, explicitly False in DevelopmentConfig/TestingConfig)
    # rather than inherited — see each class below.
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"

    # --- Inventory database (the tool's own metadata store) -------------
    SQLALCHEMY_DATABASE_URI = _build_sqlalchemy_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        # Connection pooling - kept small and sane for an internal tool
        # hitting a handful of users, not a public-facing app.
        "pool_size": int(os.environ.get("INVENTORY_DB_POOL_SIZE", 5)),
        "max_overflow": int(os.environ.get("INVENTORY_DB_MAX_OVERFLOW", 5)),
        "pool_recycle": 1800,  # avoid stale connections after MySQL wait_timeout
        "pool_pre_ping": True,
    }

    # --- Credential encryption -------------------------------------------
    # Fernet symmetric key used to encrypt stored DB credentials at rest.
    # Generate one with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    FERNET_KEY = os.environ.get("FERNET_KEY")

    # --- Remote connection behaviour (used by future Health/Replication modules) ---
    # All remote DB connections the tool makes are short-lived, read-only,
    # and use a tight timeout - we never want a hung customer server to
    # hang this dashboard.
    REMOTE_CONNECT_TIMEOUT_SECONDS = int(os.environ.get("REMOTE_CONNECT_TIMEOUT_SECONDS", 5))
    REMOTE_QUERY_TIMEOUT_SECONDS = int(os.environ.get("REMOTE_QUERY_TIMEOUT_SECONDS", 10))

    # --- Logging ----------------------------------------------------------
    LOG_DIR = os.environ.get("LOG_DIR", os.path.join(os.getcwd(), "logs"))

    # Log Analyzer working files (logs/slow_logs/*) older than this many
    # days are deleted automatically before each new analysis run.
    # Override in .env: SLOW_LOG_RETENTION_DAYS=14
    SLOW_LOG_RETENTION_DAYS = int(os.environ.get("SLOW_LOG_RETENTION_DAYS", 7))

    # Log Insight Manually diagnostic reports (logs/.meta/*) older than this
    # many days are deleted nightly. Longer than SLOW_LOG_RETENTION_DAYS by
    # default since these are computed reports a DBA may want to revisit,
    # not raw working files. Override in .env: LOG_MANUAL_RETENTION_DAYS=60
    LOG_MANUAL_RETENTION_DAYS = int(os.environ.get("LOG_MANUAL_RETENTION_DAYS", 30))
    LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

    # --- Session ------------------------------------------------------------
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)

    # --- PMM (Percona Monitoring and Management) --------------------------
    # Set these in .env to enable live metrics on the dashboard.
    # PMM_URL     = https://<pmm-server-ip>:443
    # PMM_API_KEY = eyJrIjoi...  (Grafana API key, Admin role)
    # PMM_VERIFY_SSL = false     (set true only if PMM has a valid SSL cert)
    PMM_URL        = os.environ.get("PMM_URL", "")
    PMM_API_KEY    = os.environ.get("PMM_API_KEY", "")
    PMM_VERIFY_SSL = os.environ.get("PMM_VERIFY_SSL", "false").lower() == "true"

    # --- SSH host-key verification (Slow Log SSH wizard) -------------------
    # "strict" (the default, and the only safe choice for production): load
    # the system known_hosts (silently skipped if absent — normal in a
    # container) plus an optional app-specific SSH_KNOWN_HOSTS_FILE, then
    # reject any host whose key isn't already known (paramiko.RejectPolicy).
    # A changed/mismatched key always fails closed, regardless of policy —
    # that check is paramiko's own and isn't something a policy can disable.
    # "auto_add" restores the old trust-on-first-use behavior (paramiko.
    # AutoAddPolicy) — insecure, must be explicitly opted into, and logs a
    # warning on every connection. Never silently falls back to auto_add:
    # an unrecognized value fails closed in ssh_service.py.
    SSH_HOST_KEY_POLICY = os.environ.get("SSH_HOST_KEY_POLICY", "strict")
    # Optional path to an application-specific known_hosts file, merged
    # with the system known_hosts. Server-side configuration only — this
    # value must never be derived from request data (see ssh_service.py).
    SSH_KNOWN_HOSTS_FILE = os.environ.get("SSH_KNOWN_HOSTS_FILE") or None

    # --- Outbound email (account onboarding / password reset) --------------
    # MAIL_ENABLED=false (the default) is a legitimate, fully-supported mode
    # for dev/test/air-gapped deployments — see app/services/email_service.py
    # for exactly what degrades (nothing pretends to have sent an email; the
    # caller always gets back a MailResult it can act on). It is NOT read as
    # a fallback anywhere — an unset/false value always means "don't send."
    MAIL_ENABLED = os.environ.get("MAIL_ENABLED", "false").lower() == "true"
    MAIL_SERVER  = os.environ.get("MAIL_SERVER", "")
    MAIL_PORT    = int(os.environ.get("MAIL_PORT", 587))
    # TLS (STARTTLS on a plaintext-then-upgraded connection) and SSL
    # (SMTPS, encrypted from the first byte) are mutually exclusive —
    # email_service.py rejects MAIL_USE_TLS=true + MAIL_USE_SSL=true as a
    # configuration error rather than silently picking one.
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").lower() == "true"
    MAIL_USE_SSL = os.environ.get("MAIL_USE_SSL", "false").lower() == "true"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER      = os.environ.get("MAIL_DEFAULT_SENDER", "")
    MAIL_DEFAULT_SENDER_NAME = os.environ.get("MAIL_DEFAULT_SENDER_NAME", "DBA Tool")
    MAIL_CONNECT_TIMEOUT_SECONDS = int(os.environ.get("MAIL_CONNECT_TIMEOUT_SECONDS", 10))

    # --- Trusted application origin -----------------------------------------
    # Used to build security-sensitive links (password reset / account setup)
    # instead of the request's Host header, which is attacker-controlled and
    # must never be trusted for that purpose once this is configured. Empty
    # by default (falls back to the incoming request's own host — fine for
    # local dev over a single known origin, not safe behind an unpinned
    # reverse proxy — see app/auth.py::_build_trusted_url).
    APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")

    # --- Password reset / account setup token lifetime ----------------------
    PASSWORD_RESET_EXPIRY_MINUTES = int(os.environ.get("PASSWORD_RESET_EXPIRY_MINUTES", 60))
    # Longer than a reset link by default: an admin-issued invite is often
    # not opened the same day, unlike a reset the user just requested.
    ACCOUNT_SETUP_EXPIRY_MINUTES = int(os.environ.get("ACCOUNT_SETUP_EXPIRY_MINUTES", 60 * 24))


class DevelopmentConfig(BaseConfig):
    ENV_NAME = "development"
    DEBUG = True
    SQLALCHEMY_ECHO = False
    # SECRET_KEY is deliberately NOT set here as a class attribute (a
    # class body only runs once, at this module's first import — baking
    # in os.environ.get("SECRET_KEY") here would freeze whatever value
    # was present at that moment for the rest of the process, which is
    # wrong both for a long-lived gunicorn worker whose .env could in
    # principle differ across restarts and, concretely, for this app's
    # own test suite, which calls create_app() repeatedly with different
    # SECRET_KEY env values in one process). See resolve_secret_key()
    # below, which create_app() calls fresh on every invocation instead —
    # development's own fallback (a clearly-named, obviously-not-a-real-
    # secret default) lives there, applied only when nothing real is set.
    #
    # Local development is plain HTTP by default (`python run.py`) — a
    # Secure-flagged cookie would be silently dropped by the browser over
    # HTTP, breaking login entirely. Explicit, not inherited, and never
    # reachable in production (ProductionConfig sets True below).
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    DEBUG = False
    # No SECRET_KEY class attribute here, for the same freshness reason as
    # DevelopmentConfig above — resolve_secret_key() applies no fallback
    # at all for production, so an unset/blank/placeholder value reaches
    # validate_production_secret_key() (called from create_app()) exactly
    # as the operator left it, which turns it into a loud startup failure
    # instead of a silently-insecure running app.
    #
    # Production is assumed to sit behind a TLS-terminating reverse proxy
    # (see create_app()'s docstring note on this) — the browser's own
    # connection to that public endpoint is HTTPS, which is what the
    # Secure flag actually governs (browser-to-server, not proxy-to-app),
    # so this is correct even without a ProxyFix layer in front of Flask.
    SESSION_COOKIE_SECURE = True
    REMEMBER_COOKIE_SECURE = True


class TestingConfig(BaseConfig):
    ENV_NAME = "testing"
    TESTING = True
    DEBUG = True
    # SECRET_KEY is resolved by resolve_secret_key() (always
    # "testing-only-secret-key-not-for-production" for this ENV_NAME,
    # unconditionally — the one env where even an operator-set
    # SECRET_KEY env var is deliberately ignored, same determinism
    # rationale as every other TestingConfig override below). Not a
    # class attribute here for the same reason noted on
    # DevelopmentConfig/ProductionConfig above.
    #
    # Werkzeug's test client doesn't enforce the browser-side Secure-cookie
    # semantics either way, but set explicitly for the same reason as
    # DevelopmentConfig: this value must never be inherited from
    # ProductionConfig by accident.
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False
    # Tests run against in-memory SQLite so the suite needs no external
    # MySQL/Postgres server and no driver packages installed.
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}  # SQLite doesn't support pool_size/max_overflow
    # Hardcoded (not read from the environment) for the same reason the
    # database URI above is — deterministic test behavior regardless of
    # whatever SSH_HOST_KEY_POLICY happens to be set on the host/CI runner.
    SSH_HOST_KEY_POLICY = "strict"
    SSH_KNOWN_HOSTS_FILE = None
    # Same determinism rationale as SSH_HOST_KEY_POLICY above: the test
    # suite must never depend on whatever MAIL_*/APP_BASE_URL happen to be
    # set on the host/CI runner, and must never attempt a real SMTP send.
    MAIL_ENABLED = False
    MAIL_SERVER = ""
    MAIL_USERNAME = ""
    MAIL_PASSWORD = ""
    MAIL_DEFAULT_SENDER = "no-reply@dba-tool.test"
    MAIL_DEFAULT_SENDER_NAME = "DBA Tool"
    APP_BASE_URL = "http://testserver"
    PASSWORD_RESET_EXPIRY_MINUTES = 60
    ACCOUNT_SETUP_EXPIRY_MINUTES = 1440


_CONFIG_MAP = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestingConfig,
}


def get_config(config_name: str | None = None):
    """
    Resolve the active config class.

    Resolution order: explicit argument -> APP_ENV env var -> 'production'.
    Unset APP_ENV therefore fails CLOSED to production (the strictest,
    most-validated config), never to development — an operator who
    forgets to set APP_ENV gets validate_production_secret_key()'s
    startup check, not a silently permissive local-dev config.
    """
    name = (config_name or os.environ.get("APP_ENV") or "production").lower()
    return _CONFIG_MAP.get(name, ProductionConfig)


# Known placeholder/insecure SECRET_KEY values that must never be accepted
# in production, checked case-insensitively after stripping whitespace.
# Includes this file's own former hardcoded default ("change-me-in-.env")
# and config/.env.example's literal example value, since both are values a
# real operator could plausibly end up running with if a step was missed.
_INSECURE_SECRET_KEY_VALUES = {
    "change-me-in-.env",
    "replace-with-a-long-random-string",
    "changeme", "change-me", "change_me",
    "secret", "dev", "development", "test", "testing",
    "password", "insecure", "default",
}

_DEV_SECRET_KEY_FALLBACK = "dev-only-insecure-secret-key-DO-NOT-USE-IN-PRODUCTION"
_TESTING_SECRET_KEY = "testing-only-secret-key-not-for-production"


def resolve_secret_key(env_name: str) -> str | None:
    """
    Resolves the effective SECRET_KEY for env_name, reading os.environ
    fresh on every call rather than relying on a Config class attribute
    (which is fixed once at this module's first import — see the
    comments on DevelopmentConfig/ProductionConfig/TestingConfig above
    for why that would be wrong here). create_app() calls this once,
    right after app.config.from_object(...), and overwrites
    app.config["SECRET_KEY"] with the result — the Config classes'
    SECRET_KEY-related comments describe policy; this function is where
    that policy actually executes.

    testing: always the same hardcoded value, ignoring any environment
      SECRET_KEY entirely — deterministic regardless of host/CI.
    development: the real env var if one is set, else a clearly-named
      dev-only fallback — never silently falls back to anything
      production would accept as valid.
    production (and any other/unrecognized env_name): the real env var,
      completely unmodified, no fallback — validate_production_secret_key()
      is what turns a missing/blank/placeholder value into a startup
      failure; this function itself never second-guesses it.
    """
    if env_name == "testing":
        return _TESTING_SECRET_KEY
    raw = os.environ.get("SECRET_KEY")
    if env_name == "development":
        return raw or _DEV_SECRET_KEY_FALLBACK
    return raw


def validate_production_secret_key(env_name: str, secret_key) -> None:
    """
    Fails startup loudly for a production run with a missing, blank, or
    known-placeholder SECRET_KEY — called from create_app() right after
    resolve_secret_key() has produced the effective value.

    A no-op for any non-production env_name — development/testing each
    get their own explicit, intentional SECRET_KEY policy from
    resolve_secret_key() instead.

    Never includes the actual configured value in the raised error,
    regardless of what it is — only whether it's missing/blank/a
    placeholder, which is enough for an operator to fix it without this
    error itself becoming a secret-exposure vector in a log/traceback.
    """
    if env_name != "production":
        return
    normalized = (secret_key or "").strip()
    if not normalized or normalized.lower() in _INSECURE_SECRET_KEY_VALUES:
        raise RuntimeError(
            "Refusing to start: SECRET_KEY is not set, or is set to a known "
            "placeholder/insecure value, while running in production "
            "(APP_ENV=production). Set a real, random SECRET_KEY in the "
            "environment before starting the application, e.g.: "
            "python -c \"import secrets; print(secrets.token_hex(32))\""
        )
