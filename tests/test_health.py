"""
Tests for the Health module.

We deliberately point checks at an address that will refuse/timeout
(127.0.0.1 on an unused port) rather than mocking the DB driver, so these
tests also prove the "never raise, always report critical" contract in
app/modules/health/checks.py for real.
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, port=39999):
    project = Project(name=f"Health Test {db_type.value}")
    db.session.add(project)
    db.session.commit()

    server = Server(
        project_id=project.id,
        name=f"{db_type.value}-unreachable",
        environment=Environment.PRODUCTION,
        db_type=db_type,
        role=ServerRole.PRIMARY,
        hostname="127.0.0.1",
        port=port,
        username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def test_health_index_loads_without_connecting(authed_client, db):
    _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get("/health/")
    assert response.status_code == 200
    assert b"Not checked yet" in response.data
    assert b"unreachable" in response.data  # server name shown, no check run


def test_health_check_unreachable_mysql_reports_critical(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/health/check/{server.id}")
    assert response.status_code == 200
    data = response.get_json()
    assert data["status"] == "critical"
    assert data["connected"] is False


def test_health_check_unreachable_postgresql_reports_critical(authed_client, db):
    server = _make_server(db, DatabaseType.POSTGRESQL)
    response = authed_client.get(f"/health/check/{server.id}")
    assert response.status_code == 200
    assert response.get_json()["status"] == "critical"


def test_health_check_unknown_server_returns_404(authed_client, db):
    response = authed_client.get("/health/check/99999")
    assert response.status_code == 404


def test_replication_status_escalation():
    """
    Unit-level check of the status-escalation logic, independent of any
    real network connection. Covers the real-world case found in
    production: a healthy replica reporting Seconds_Behind_Source (new
    MySQL column name) rather than Seconds_Behind_Master, where IO/SQL
    thread state - not lag alone - is the authoritative signal.
    """
    from app.modules.health.checks import _apply_replication_status

    # Not a replica - never escalates.
    assert _apply_replication_status("ok", False, None) == "ok"

    # Replica, threads explicitly confirmed stopped - always critical,
    # regardless of whatever lag value (or lack thereof) came back.
    assert _apply_replication_status("ok", True, None, thread_stopped=True) == "critical"
    assert _apply_replication_status("ok", True, 0, thread_stopped=True) == "critical"

    # Replica, lag genuinely unknown (column name not recognized) but
    # threads were NOT confirmed stopped - warning, not critical, since
    # we can't be fully certain.
    assert _apply_replication_status("ok", True, None, thread_stopped=False) == "warning"

    # Replica with small lag and running threads stays ok.
    assert _apply_replication_status("ok", True, 5) == "ok"

    # Replica with moderate lag becomes warning.
    assert _apply_replication_status("ok", True, 90) == "warning"

    # Replica with large lag becomes critical.
    assert _apply_replication_status("ok", True, 600) == "critical"

    # Escalation never downgrades an already-worse connection-pressure status.
    assert _apply_replication_status("critical", True, 5) == "critical"


def test_check_mysql_handles_new_style_column_names(app, db, monkeypatch):
    """
    Regression test for a real production incident: a MySQL server returned
    SHOW REPLICA STATUS using the renamed 'Seconds_Behind_Source' /
    'Replica_IO_Running' / 'Replica_SQL_Running' columns (no legacy
    'Seconds_Behind_Master' key at all). The check must recognize this as a
    HEALTHY, in-sync replica - not wrongly report it as stopped.
    """
    import pymysql
    from app.modules.health import checks as checks_module

    project = Project(name="Regression Test Project")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id,
        name="new-style-replica",
        environment=Environment.PRODUCTION,
        db_type=DatabaseType.MYSQL,
        role=ServerRole.REPLICA,
        hostname="127.0.0.1",
        port=3306,
        username="monitor",
    )
    server.password = "x"
    db.session.add(server)
    db.session.commit()

    canned_rows = {
        "VERSION()": {"version": "8.0.39"},
        "Uptime": {"Value": "11696000"},
        "Threads_connected": {"Value": "1913"},
        "Threads_running": {"Value": "2"},
        "max_connections": {"Value": "25000"},
        "Slow_queries": {"Value": "322"},
        "Aborted_connects": {"Value": "16079"},
    }

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql

        def fetchone(self):
            sql = self._last_sql
            if "SHOW REPLICA STATUS" in sql:
                # Exact shape reported in production - no Seconds_Behind_Master,
                # only the new Seconds_Behind_Source / Replica_*_Running keys.
                return {
                    "Replica_IO_Running": "Yes",
                    "Replica_SQL_Running": "Yes",
                    "Seconds_Behind_Source": 0,
                    "Channel_Name": "",
                }
            for fragment, row in canned_rows.items():
                if fragment in sql:
                    return row
            return None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda *args, **kwargs: FakeConnection())

    with app.app_context():
        result = checks_module.check_mysql(server, connect_timeout=2, query_timeout=2)

    assert result["connected"] is True
    assert result["is_replica"] is True
    assert result["replica_io_running"] == "Yes"
    assert result["replica_sql_running"] == "Yes"
    assert result["replication_lag_seconds"] == 0
    assert result["status"] == "ok"
