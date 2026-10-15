"""
Phase 6b Batch 1 — connection instrumentation wired into Health checks,
Health connection-details, and Servers detail-drilldown. Every test
points at an unreachable address (127.0.0.1 on an unused port, same
convention as tests/test_health.py) rather than mocking the driver, so
these also prove the existing "never raise, always report critical"
contract is completely unchanged.
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, name_suffix="", port=39999):
    project = Project(name=f"P6b Batch1 {db_type.value}{name_suffix}")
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


# ── Health checks (app/modules/health/checks.py) ───────────────────────

def test_health_check_mysql_records_failure_and_preserves_existing_response(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL)
    rv = authed_client.get(f"/health/check/{server.id}")
    assert rv.status_code == 200
    data = rv.get_json()
    assert data["status"] == "critical"  # unchanged existing behavior
    assert data["connected"] is False

    with app.app_context():
        matching = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).all()
        assert len(matching) == 1  # exactly one connection attempt, never a duplicate/extra one
        row = matching[0]
        detail = _detail(row)
        assert detail["engine"] == "mysql"
        assert detail["operation_category"] == "health_check"
        assert "error_category" in detail
        assert AuditLog.query.filter_by(event_type="db_connection.success").count() == 0


def test_health_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL)
    rv = authed_client.get(f"/health/check/{server.id}")
    assert rv.get_json()["status"] == "critical"
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "postgresql"


def test_health_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB)
    rv = authed_client.get(f"/health/check/{server.id}")
    assert rv.get_json()["status"] == "critical"
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "mongodb"


def test_health_check_records_actor_from_the_real_request(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-actor")
    authed_client.get(f"/health/check/{server.id}")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row.actor_username == "testadmin"  # authed_client fixture's own admin


def test_health_check_never_leaks_credentials_or_raw_driver_text(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-nocreds")
    authed_client.get(f"/health/check/{server.id}")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert "irrelevant" not in (row.detail or "")  # the server's password
        assert "nobody" not in (row.detail or "")      # the server's username


# ── Health connection-details (app/modules/health/connections.py) ─────

def test_connections_api_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-conns")
    rv = authed_client.get(f"/health/api/connections/{server.id}")
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is False  # unchanged existing behavior
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["operation_category"] == "connection_detail_view"


def test_connections_api_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-conns")
    authed_client.get(f"/health/api/connections/{server.id}")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "postgresql"


def test_connections_api_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-conns")
    authed_client.get(f"/health/api/connections/{server.id}")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "mongodb"


# ── Servers detail drilldown (app/modules/servers/checks.py) ──────────

def test_server_detail_api_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-detail")
    rv = authed_client.get(f"/servers/{server.id}/detail/api")
    assert rv.status_code == 200
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["operation_category"] == "server_detail_drilldown"


def test_server_detail_api_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-detail")
    authed_client.get(f"/servers/{server.id}/detail/api")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "postgresql"


def test_server_detail_api_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-detail")
    authed_client.get(f"/servers/{server.id}/detail/api")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row is not None
        assert _detail(row)["engine"] == "mongodb"


# ── Retention tier unchanged ────────────────────────────────────────────

def test_db_connection_events_remain_administrative_tier(app, db, authed_client):
    """Phase 6b must not touch the existing 15-day administrative
    retention policy -- confirmed these events still classify the same
    tier they were scaffolded with in Phase 1."""
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-tier")
    authed_client.get(f"/health/check/{server.id}")
    with app.app_context():
        row = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).first()
        assert row.event_tier == "administrative"
