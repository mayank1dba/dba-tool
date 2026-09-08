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
    SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-in-.env")
    JSON_SORT_KEYS = False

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


class DevelopmentConfig(BaseConfig):
    ENV_NAME = "development"
    DEBUG = True
    SQLALCHEMY_ECHO = False


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    DEBUG = False


class TestingConfig(BaseConfig):
    ENV_NAME = "testing"
    TESTING = True
    DEBUG = True
    # Tests run against in-memory SQLite so the suite needs no external
    # MySQL/Postgres server and no driver packages installed.
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}  # SQLite doesn't support pool_size/max_overflow
    # Hardcoded (not read from the environment) for the same reason the
    # database URI above is — deterministic test behavior regardless of
    # whatever SSH_HOST_KEY_POLICY happens to be set on the host/CI runner.
    SSH_HOST_KEY_POLICY = "strict"
    SSH_KNOWN_HOSTS_FILE = None


_CONFIG_MAP = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestingConfig,
}


def get_config(config_name: str | None = None):
    """
    Resolve the active config class.

    Resolution order: explicit argument -> APP_ENV env var -> 'production'.
    """
    name = (config_name or os.environ.get("APP_ENV") or "production").lower()
    return _CONFIG_MAP.get(name, ProductionConfig)
