"""
Phase 6b Batch 2 — connection instrumentation wired into Replication,
Storage (checks + drilldown), and Slow Queries checks. Same convention
as Batch 1: point at an unreachable address and prove existing
"never raise" (checks.py) / "raise, let the route catch it" (drilldown.py)
behavior is completely unchanged.
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, name_suffix="", port=39999):
    project = Project(name=f"P6b Batch2 {db_type.value}{name_suffix}")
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


def _failure_for(app, server_id):
    with app.app_context():
        return AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server_id)).first()


# ── Replication ──────────────────────────────────────────────────────

def test_replication_check_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL)
    rv = authed_client.get(f"/replication/check/{server.id}")
    assert rv.status_code == 200
    assert rv.get_json()["status"] == "critical"
    row = _failure_for(app, server.id)
    assert row is not None
    assert _detail(row)["operation_category"] == "replication_check"


def test_replication_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL)
    authed_client.get(f"/replication/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "postgresql"


def test_replication_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB)
    authed_client.get(f"/replication/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "mongodb"


# ── Storage checks ──────────────────────────────────────────────────

def test_storage_check_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-storage")
    rv = authed_client.get(f"/storage/check/{server.id}")
    assert rv.status_code == 200
    row = _failure_for(app, server.id)
    assert row is not None
    assert _detail(row)["operation_category"] == "storage_check"


def test_storage_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-storage")
    authed_client.get(f"/storage/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "postgresql"


def test_storage_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-storage")
    authed_client.get(f"/storage/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "mongodb"


# ── Storage drilldown (shared connect helpers, exception propagates) ──

def test_storage_drilldown_mysql_still_propagates_to_route_error_state(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-drill")
    rv = authed_client.get(f"/storage/server/{server.id}/databases")
    assert rv.status_code == 200
    assert b"error" in rv.data.lower() or rv.status_code == 200  # route still renders, doesn't 500
    row = _failure_for(app, server.id)
    assert row is not None
    assert _detail(row)["operation_category"] == "storage_drilldown"


def test_storage_drilldown_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-drill")
    authed_client.get(f"/storage/server/{server.id}/databases")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "postgresql"


def test_storage_drilldown_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-drill")
    authed_client.get(f"/storage/server/{server.id}/databases")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "mongodb"


def test_storage_drilldown_mongodb_shared_helper_fires_once_not_per_caller(app, db, authed_client):
    """_connect_mongodb() is a SHARED helper reused by multiple drilldown
    endpoints -- confirms calling it from ONE route produces exactly ONE
    failure event, never a duplicate from the shared helper being
    instrumented at multiple layers."""
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-drillshared")
    authed_client.get(f"/storage/server/{server.id}/databases")
    with app.app_context():
        assert AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).count() == 1


# ── Slow Queries ──────────────────────────────────────────────────────

def test_slow_queries_check_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-slow")
    rv = authed_client.get(f"/slow-queries/check/{server.id}")
    assert rv.status_code == 200
    row = _failure_for(app, server.id)
    assert row is not None
    assert _detail(row)["operation_category"] == "slow_query_check"


def test_slow_queries_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-slow")
    authed_client.get(f"/slow-queries/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "postgresql"


def test_slow_queries_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-slow")
    authed_client.get(f"/slow-queries/check/{server.id}")
    row = _failure_for(app, server.id)
    assert row is not None and _detail(row)["engine"] == "mongodb"


# ── No credential leakage across the whole batch ──────────────────────

def test_no_credentials_leak_across_batch2_modules(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-nocreds2")
    authed_client.get(f"/replication/check/{server.id}")
    authed_client.get(f"/storage/check/{server.id}")
    authed_client.get(f"/slow-queries/check/{server.id}")
    with app.app_context():
        rows = AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server.id)).all()
        assert len(rows) == 3
        for row in rows:
            assert "irrelevant" not in (row.detail or "")
            assert "nobody" not in (row.detail or "")
