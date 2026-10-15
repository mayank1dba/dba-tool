"""
Phase 6b Batch 3 — connection instrumentation wired into Query Monitor
(list/check, kill, explain, bulk-kill preview). Same unreachable-address
convention as Batches 1-2.
"""

import json

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, name_suffix="", port=39999):
    project = Project(name=f"P6b Batch3 {db_type.value}{name_suffix}")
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


# ── Query Monitor list/check ───────────────────────────────────────────

def test_qm_check_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL)
    rv = authed_client.post(f"/query-monitor/api/check/{server.id}", json={"threshold": 5})
    assert rv.status_code == 200
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "query_monitor_list"


def test_qm_check_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL)
    authed_client.post(f"/query-monitor/api/check/{server.id}", json={"threshold": 5})
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "postgresql"


def test_qm_check_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB)
    authed_client.post(f"/query-monitor/api/check/{server.id}", json={"threshold": 5})
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "mongodb"


# ── Query Monitor kill ──────────────────────────────────────────────────

def test_kill_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-kill")
    rv = authed_client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1, "kill_mode": "soft"})
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is False
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "query_kill"


def test_kill_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-kill")
    authed_client.post("/query-monitor/api/kill",
                       json={"server_id": server.id, "thread_id": 1, "kill_mode": "soft"})
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "postgresql"


def test_kill_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-kill")
    authed_client.post("/query-monitor/api/kill",
                       json={"server_id": server.id, "thread_id": 1, "kill_mode": "soft"})
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "mongodb"


def test_bulk_kill_shared_helper_fires_once_per_call_not_per_thread_id(app, db, authed_client):
    """bulk_kill_mysql reuses killer.py's shared _connect_mysql helper
    across potentially many thread_ids -- confirms exactly ONE connection
    event per bulk-kill call, never one per thread_id killed."""
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-bulk")
    rv = authed_client.post("/query-monitor/api/bulk-kill",
                            json={"server_id": server.id, "thread_ids": [1, 2, 3, 4, 5],
                                  "kill_mode": "soft"})
    assert rv.status_code == 200
    rows = _failures_for(app, server.id)
    assert len(rows) == 1


def test_bulk_kill_preview_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-preview")
    rv = authed_client.post("/query-monitor/api/bulk-preview",
                            json={"server_id": server.id, "state": "Sleep", "min_time": 60})
    assert rv.status_code == 200
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "bulk_kill_preview"


# ── Query Monitor explain ───────────────────────────────────────────────

def test_explain_mysql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-explain")
    rv = authed_client.post("/query-monitor/api/explain", json={
        "server_id": server.id, "query": "SELECT 1", "db_name": "test", "explain_mode": "explain",
    })
    assert rv.status_code == 200
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert _detail(rows[0])["operation_category"] == "explain"


def test_explain_postgresql_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.POSTGRESQL, name_suffix="-explain")
    authed_client.post("/query-monitor/api/explain", json={
        "server_id": server.id, "query": "SELECT 1", "db_name": "test", "explain_mode": "explain",
    })
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "postgresql"


def test_explain_mongodb_records_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MONGODB, name_suffix="-explain")
    authed_client.post("/query-monitor/api/explain", json={
        "server_id": server.id, "query": "", "db_name": "test", "explain_mode": "explain",
        "command_doc": {"find": "orders", "filter": {}},
    })
    rows = _failures_for(app, server.id)
    assert len(rows) == 1 and _detail(rows[0])["engine"] == "mongodb"


# ── No credential / no raw query leakage ────────────────────────────────

def test_no_raw_query_text_or_credentials_leak_in_explain_failure(app, db, authed_client):
    server = _make_server(db, DatabaseType.MYSQL, name_suffix="-nocreds3")
    secret_query = "SELECT ssn_number_12345 FROM sensitive_customer_table"
    authed_client.post("/query-monitor/api/explain", json={
        "server_id": server.id, "query": secret_query, "db_name": "test", "explain_mode": "explain",
    })
    rows = _failures_for(app, server.id)
    assert len(rows) == 1
    assert "irrelevant" not in (rows[0].detail or "")
    assert "ssn_number_12345" not in (rows[0].detail or "")
    assert "sensitive_customer_table" not in (rows[0].detail or "")
