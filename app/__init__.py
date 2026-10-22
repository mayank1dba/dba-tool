"""
DBA Operations Tool - Application Factory

Production deployment assumption (relevant to session-cookie hardening
in app/config.py): this app is expected to run behind a TLS-terminating
reverse proxy / load balancer, with gunicorn itself bound to a plain-HTTP
internal address (per the gunicorn command this repo documents — see
CLAUDE.md). SESSION_COOKIE_SECURE/REMEMBER_COOKIE_SECURE govern what the
browser does with the cookie on its own connection to that public
HTTPS endpoint, which holds regardless of what scheme gunicorn itself
sees — no ProxyFix/X-Forwarded-Proto handling is required for that flag
to behave correctly, and none is added here. If a route ever needs an
accurate request.is_secure/url_for(_external=True) scheme, that is a
separate, not-yet-needed concern.
"""

import logging
import os
from logging.handlers import RotatingFileHandler

from flask import Flask, g

from app.config import get_config, resolve_secret_key, validate_production_secret_key
from app.extensions import db


def create_app(config_name: str | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)

    config_object = get_config(config_name)
    app.config.from_object(config_object)
    # Overwrites whatever (possibly stale — see resolve_secret_key()'s
    # docstring) SECRET_KEY the class attribute lookup above produced,
    # with a value read fresh from the environment right now.
    app.config["SECRET_KEY"] = resolve_secret_key(app.config.get("ENV_NAME"))
    validate_production_secret_key(app.config.get("ENV_NAME"), app.config["SECRET_KEY"])

    _configure_logging(app)

    # Extensions
    db.init_app(app)

    # RBAC V2 foundation models (Role/Permission/RolePermission) — imported
    # here, explicitly and eagerly, purely so they're registered on
    # SQLAlchemy's metadata before any db.create_all() runs (app startup,
    # tests, or init_rbac_v2.py). Not used for any route authorization yet
    # — see app/models/rbac.py's module docstring.
    from app.models import rbac  # noqa: F401

    # Audit Logging (Phase 1) — same eager-import-for-create_all() reason
    # as rbac above. Nothing writes to this table yet (Phase 1 is schema +
    # service layer only) — see app/models/audit_log.py's module docstring.
    from app.models import audit_log  # noqa: F401

    # Phase 6a — auth pattern detection's known-source-IP table. Same
    # eager-import-for-create_all() reason as above.
    from app.models import auth_pattern  # noqa: F401

    # Phase 6c Batch 1 — connection-pattern rollup tables (Category B,
    # DBA_TOOL -> customer-DB connection telemetry; unrelated to
    # auth_pattern above, which is Category A only). Same eager-import-
    # for-create_all() reason as above. The rollup job itself is
    # registered in app/scheduler.py, disabled by default
    # (CONNECTION_ROLLUP_ENABLED) -- importing this module has no
    # behavioral side effect on its own.
    from app.models import connection_pattern  # noqa: F401

    # Client IP Connection Analysis Stage 1 — four new tables (raw
    # per-snapshot samples, sample-run metadata, hourly rollup, and the
    # never-capped known-IP table). Same eager-import-for-create_all()
    # reason as every model above. Persistence is wired into the
    # existing Health -> Connections request path
    # (app/services/client_ip_capture.py), not triggered by this import
    # -- importing this module has no behavioral side effect on its own.
    from app.models import client_ip_pattern  # noqa: F401

    # Assigns a fresh correlation id to every request, stored in Flask's
    # request-scoped `g` — see app/services/audit_service.py's module
    # docstring ("Correlation IDs") for exactly what this is for and its
    # background-thread limitation. Registered before CSRF purely so a
    # correlation id exists even for a request CSRF goes on to reject.
    @app.before_request
    def _assign_audit_correlation_id():
        from app.services.audit_service import new_correlation_id
        g.correlation_id = new_correlation_id()

    # Auth (Flask-Login)
    from app.auth import init_auth, init_csrf_protection, auth_bp
    init_auth(app)
    app.register_blueprint(auth_bp)

    # App-wide CSRF protection (see app/auth.py's docstring on
    # init_csrf_protection/_csrf_before_request for exactly what this
    # does and does not cover) — registered before blueprints purely for
    # readability; before_request hooks apply to every request regardless
    # of registration order relative to the routes they guard.
    init_csrf_protection(app)

    # Blueprints
    _register_blueprints(app)

    # Error handlers
    _register_error_handlers(app)

    @app.context_processor
    def inject_nav_sections():
        """
        RBAC V2 Phase 4 — makes `nav_sections` available to every template
        (base.html's sidebar) without every view function passing it in
        explicitly. Computed fresh from current_user on every request —
        never cached — so a permission/role change is reflected on the
        user's very next page load with no re-login needed. See
        app/navigation.py for the full design rationale; this is a
        presentation convenience only, never a security boundary.
        """
        from flask_login import current_user
        from app.navigation import visible_nav_sections
        return {"nav_sections": visible_nav_sections(current_user)}

    @app.shell_context_processor
    def make_shell_context():
        from app.models.project import Project
        from app.models.server import Server
        from app.models.tool_user import ToolUser
        from app.models.service import Service
        return {"db": db, "Project": Project, "Server": Server, "ToolUser": ToolUser,
                "Service": Service}

    app.logger.info("DBA Operations Tool started in '%s' mode", app.config.get("ENV_NAME"))

    # Background scheduler
    from app.scheduler import init_scheduler
    init_scheduler(app)

    return app


def _configure_logging(app: Flask) -> None:
    log_dir = app.config["LOG_DIR"]
    os.makedirs(log_dir, exist_ok=True)
    log_level = getattr(logging, app.config.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, "dba_tool.log"), maxBytes=5 * 1024 * 1024, backupCount=5)
    file_handler.setFormatter(formatter)
    file_handler.setLevel(log_level)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(log_level)
    app.logger.handlers.clear()
    app.logger.addHandler(file_handler)
    app.logger.addHandler(console_handler)
    app.logger.setLevel(log_level)
    if log_level != logging.DEBUG:
        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def _register_blueprints(app: Flask) -> None:
    from app.modules.dashboard.routes   import dashboard_bp
    from app.modules.health.routes      import health_bp
    from app.modules.pmm.routes         import pmm_bp
    from app.modules.projects.routes    import projects_bp
    from app.modules.query_monitor.routes import query_monitor_bp
    from app.modules.replication.routes import replication_bp
    from app.modules.servers.routes     import servers_bp
    from app.modules.slow_log.routes    import slow_log_bp
    from app.modules.log_analyzer.routes import log_analyzer_bp
    from app.modules.log_manual.routes import log_manual_bp
    from app.modules.slow_queries.routes import slow_queries_bp
    from app.modules.storage.routes     import storage_bp
    from app.modules.users.routes       import users_bp
    from app.modules.admin.routes       import admin_bp
    from app.modules.settings.routes    import settings_bp
    from app.modules.schema_diff.routes import schema_diff_bp
    from app.modules.service_management.routes import service_management_bp
    from app.modules.index_tester.routes import index_tester_bp
    from app.modules.audit_viewer.routes import audit_viewer_bp
    from app.modules.connection_patterns.routes import connection_patterns_bp

    app.register_blueprint(dashboard_bp)
    app.register_blueprint(health_bp,       url_prefix="/health")
    app.register_blueprint(pmm_bp,          url_prefix="/pmm")
    app.register_blueprint(projects_bp,     url_prefix="/projects")
    app.register_blueprint(query_monitor_bp, url_prefix="/query-monitor")
    app.register_blueprint(replication_bp,  url_prefix="/replication")
    app.register_blueprint(servers_bp,      url_prefix="/servers")
    app.register_blueprint(slow_log_bp,     url_prefix="/slow-log")
    app.register_blueprint(log_analyzer_bp, url_prefix="/slow-log-insights")
    app.register_blueprint(log_manual_bp,    url_prefix="/log-manual")
    app.register_blueprint(slow_queries_bp, url_prefix="/slow-queries")
    app.register_blueprint(storage_bp,      url_prefix="/storage")
    app.register_blueprint(users_bp,        url_prefix="/users")
    app.register_blueprint(admin_bp)
    app.register_blueprint(settings_bp,     url_prefix="/settings")
    app.register_blueprint(schema_diff_bp,  url_prefix="/schema-diff")
    app.register_blueprint(service_management_bp, url_prefix="/service-management")
    app.register_blueprint(index_tester_bp, url_prefix="/index-tester")
    app.register_blueprint(audit_viewer_bp)
    app.register_blueprint(connection_patterns_bp)


def _register_error_handlers(app: Flask) -> None:
    from flask import render_template

    @app.errorhandler(404)
    def not_found(error):
        return render_template("common/error.html", code=404, message="Page not found"), 404

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled server error")
        return render_template("common/error.html", code=500, message="Internal server error"), 500
