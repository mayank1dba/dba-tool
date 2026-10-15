"""
Phase 6b Batch 5 (final) — connection instrumentation wired into
Users/Privileges checks. Same unreachable-address convention as
Batches 1-4. This completes the approved connection-point inventory.
"""

import json

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.audit_log import AuditLog


def _make_server(db, db_type, name_suffix="", port=39999):
    project = Project(name=f"P6b Batch5 {db_type.value}{name_suffix}")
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


def _failures_for(app, server_id):
    with app.app_context():
        return AuditLog.query.filter_by(
            event_type="db_connection.failure", target_id=str(server_id)).all()


def test_users_check_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL)
    rv = authed_client.get(f"/users/api/check/{server.id}")
    assert rv.status_code == 200
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "user_privilege_audit"


def test_users_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL)
    authed_client.get(f"/users/api/check/{server.id}")
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "postgresql"


def test_users_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB)
    authed_client.get(f"/users/api/check/{server.id}")
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "mongodb"


def test_no_credentials_leak_in_users_check(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-nocreds5")
    authed_client.get(f"/users/api/check/{server.id}")
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert "irrelevant" not in (rows[0].detail or "")
    assert "nobody" not in (rows[0].detail or "")
