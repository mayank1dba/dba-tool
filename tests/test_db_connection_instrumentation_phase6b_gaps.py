"""
Phase 6c Batch 3 hardening — Task 2: closes the two confirmed Phase 6b
instrumentation gaps found via the Batch 3 engine-coverage matrix:
app/modules/slow_log/log_detector.py and
app/modules/health/incident_checks.py. Both modules are real, wired,
actively-used (log_detector from slow_log/routes.py, incident_checks
from health/routes.py) and previously opened real customer-DB
connections with zero db_connection.* instrumentation at all.

Same unreachable-address convention as every other Batch 1-5 test file
(proves the existing "never raise, always report an error in the
result dict" contract is completely unchanged by this instrumentation).
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, name_suffix="", port=39999):
    project = Project(name=f"P6bgaps {db_type.value}{name_suffix}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=f"{db_type.value}-unreachable{name_suffix}",
        environment=Environment.PRODUCTION, db_type=db_type, role=ServerRole.PRIMARY,
        hostname="127.0.0.1", port=port, username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _detail(row) -> dict:
    return json.loads(row.detail) if row.detail else {}


def _failures_for(app, server_id, category):
    with app.app_context():
        rows = AuditLog.query.filter_by(event_type="db_connection.failure", target_id=str(server_id)).all()
        return [r for r in rows if _detail(r).get("operation_category") == category]


# ── slow_log/log_detector.py ────────────────────────────────────────────

def test_detect_mysql_log_path_records_failure(app, db):
    from app.modules.slow_log.log_detector import detect_mysql_log_path
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL)
        server_id = server.id
        result = detect_mysql_log_path(server, connect_timeout=1, query_timeout=1)
        assert result["log_path"] is None  # existing "never raise" contract unchanged
        assert "error" in result

    rows = _failures_for(app, server_id, "slow_log_path_detection")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mysql"


def test_detect_mysql_log_path_records_failure_for_mariadb_with_correct_engine_label(app, db):
    from app.modules.slow_log.log_detector import detect_mysql_log_path
    with app.app_context():
        server = _make_server(db, DatabaseType.MARIADB)
        server_id = server.id
        detect_mysql_log_path(server, connect_timeout=1, query_timeout=1)

    rows = _failures_for(app, server_id, "slow_log_path_detection")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mariadb"  # own correct label, not silently "mysql"


def test_detect_mongodb_log_path_records_failure(app, db):
    from app.modules.slow_log.log_detector import detect_mongodb_log_path
    with app.app_context():
        server = _make_server(db, DatabaseType.MONGODB)
        server_id = server.id
        result = detect_mongodb_log_path(server, connect_timeout=1, query_timeout=1)
        assert result["log_path"] is None
        assert result["error"] is not None

    rows = _failures_for(app, server_id, "slow_log_path_detection")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mongodb"


def test_no_credentials_leak_from_log_detector(app, db):
    from app.modules.slow_log.log_detector import detect_mysql_log_path
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL, name_suffix="-nocreds")
        server_id = server.id
        detect_mysql_log_path(server, connect_timeout=1, query_timeout=1)

    rows = _failures_for(app, server_id, "slow_log_path_detection")
    assert len(rows) == 1
    assert "irrelevant" not in (rows[0].detail or "")
    assert "nobody" not in (rows[0].detail or "")


# ── health/incident_checks.py ────────────────────────────────────────────

def test_incident_check_mysql_records_failure(app, db):
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL, name_suffix="-incident")
        server_id = server.id
        result = collect_incident_data(server, ct=1, qt=1)
        assert result["ok"] is False  # existing "never raise" contract unchanged
        assert result["error"] is not None

    rows = _failures_for(app, server_id, "health_incident_check")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mysql"


def test_incident_check_mariadb_records_failure_with_correct_engine_label(app, db):
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MARIADB, name_suffix="-incident")
        server_id = server.id
        collect_incident_data(server, ct=1, qt=1)

    rows = _failures_for(app, server_id, "health_incident_check")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mariadb"


def test_incident_check_postgresql_records_failure(app, db):
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-incident")
        server_id = server.id
        result = collect_incident_data(server, ct=1, qt=1)
        assert result["ok"] is False

    rows = _failures_for(app, server_id, "health_incident_check")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "postgresql"


def test_incident_check_mongodb_records_failure(app, db):
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MONGODB, name_suffix="-incident")
        server_id = server.id
        result = collect_incident_data(server, ct=1, qt=1)
        assert result["ok"] is False

    rows = _failures_for(app, server_id, "health_incident_check")
    assert len(rows) == 1
    assert _detail(rows[0])["engine"] == "mongodb"


def test_no_credentials_leak_from_incident_checks(app, db):
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL, name_suffix="-incidentnocreds")
        server_id = server.id
        collect_incident_data(server, ct=1, qt=1)

    rows = _failures_for(app, server_id, "health_incident_check")
    assert len(rows) == 1
    assert "irrelevant" not in (rows[0].detail or "")
    assert "nobody" not in (rows[0].detail or "")


# ── Preserved behavior: exactly one connection attempt, return shape
#    unchanged, no new connections added ────────────────────────────────

def test_exactly_one_audit_row_per_check_no_extra_connection_attempts(app, db):
    """Confirms the instrumentation wraps the EXISTING single connect
    call -- never adds a second connection, never retries."""
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL, name_suffix="-onlyone")
        server_id = server.id
        collect_incident_data(server, ct=1, qt=1)

    with app.app_context():
        all_db_connection_rows = AuditLog.query.filter(
            AuditLog.event_type.in_(["db_connection.success", "db_connection.failure"]),
            AuditLog.target_id == str(server_id),
        ).all()
    assert len(all_db_connection_rows) == 1


def test_incident_check_response_shape_is_unchanged_by_instrumentation(app, db):
    """Direct proof for 'preserve the original connection behavior': the
    dict shape collect_incident_data returns on failure is identical to
    what it returned before Phase 6b wiring existed (same keys, same
    'ok'/'error'/'verdict' structure)."""
    from app.modules.health.incident_checks import collect_incident_data
    with app.app_context():
        server = _make_server(db, DatabaseType.MYSQL, name_suffix="-shape")
        result = collect_incident_data(server, ct=1, qt=1)

    for key in ("ok", "engine", "error", "version", "uptime_sec", "connections",
               "db_health", "replication", "long_running", "blocking", "verdict",
               "response_ms", "server_id", "server_name", "role", "host", "project", "environment"):
        assert key in result
    assert result["verdict"]["status"] in ("healthy", "warning", "critical", "unknown")
