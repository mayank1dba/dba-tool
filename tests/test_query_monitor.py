"""Tests for the Query Monitor module."""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY, port=39999):
    project = Project(name=f"QM Test {db_type.value}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id,
        name=f"{db_type.value}-qm",
        environment=Environment.PRODUCTION,
        db_type=db_type,
        role=role,
        hostname="127.0.0.1",
        port=port,
        username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def test_query_monitor_index_loads(authed_client, db):
    _make_server(db)
    response = authed_client.get("/query-monitor/")
    assert response.status_code == 200


def test_check_unreachable_returns_critical(authed_client, db):
    server = _make_server(db)
    response = authed_client.post(
        f"/query-monitor/api/check/{server.id}",
        json={"threshold": 5},
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data["status"] == "critical"
    assert data["connected"] is False


def test_check_unknown_server_returns_404(authed_client, db):
    response = authed_client.post("/query-monitor/api/check/99999", json={})
    assert response.status_code == 404


def test_kill_missing_params(authed_client, db):
    response = authed_client.post("/query-monitor/api/kill", json={"server_id": 1})
    assert response.get_json()["ok"] is False


def test_bulk_preview_unknown_server(authed_client, db):
    response = authed_client.post(
        "/query-monitor/api/bulk-preview",
        json={"server_id": 99999, "state": "Sleep", "min_time": 60},
    )
    data = response.get_json()
    assert data["ok"] is False


def test_compute_status_logic():
    from app.modules.query_monitor.checks import _compute_status

    assert _compute_status({"summary": {"long_running_count": 0, "blocking_count": 0, "locking_count": 0}}) == "ok"
    assert _compute_status({"summary": {"long_running_count": 2, "blocking_count": 0, "locking_count": 0}}) == "warning"
    assert _compute_status({"summary": {"long_running_count": 1, "blocking_count": 1, "locking_count": 0}}) == "critical"
