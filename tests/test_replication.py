"""
Tests for the Replication module.

Mirrors the Health module's test approach: real (unmocked) connection
attempts to an unreachable address to prove the "never crash" contract,
plus fake-driver regression tests for the two distinct MySQL topology
views (primary vs replica).
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, role=ServerRole.PRIMARY, port=39999):
    project = Project(name=f"Repl Test {db_type.value}-{role.value}")
    db.session.add(project)
    db.session.commit()

    server = Server(
        project_id=project.id,
        name=f"{db_type.value}-{role.value}-unreachable",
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


def test_replication_index_loads_without_connecting(authed_client, db):
    _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get("/replication/")
    assert response.status_code == 200
    assert b"Not checked yet" in response.data


def test_replication_check_unreachable_reports_critical(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/replication/check/{server.id}")
    assert response.status_code == 200
    assert response.get_json()["status"] == "critical"


def test_replication_check_unknown_server_returns_404(authed_client, db):
    response = authed_client.get("/replication/check/99999")
    assert response.status_code == 404


def test_mysql_primary_view_lists_connected_replicas(app, db, monkeypatch):
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL, role=ServerRole.PRIMARY)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql

        def fetchone(self):
            if "SHOW BINARY LOG STATUS" in self._last_sql:
                return {"File": "binlog.000123", "Position": 98765}
            return None

        def fetchall(self):
            if "SHOW REPLICAS" in self._last_sql:
                return [
                    {"Host": "10.0.0.5", "Server_id": 101, "Port": 3306},
                    {"Host": "10.0.0.6", "Server_id": 102, "Port": 3306},
                ]
            return []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda *a, **kw: FakeConnection())

    with app.app_context():
        result = checks_module.check_mysql_replication(server, 2, 2)

    assert result["connected"] is True
    assert result["view"] == "primary"
    assert result["binlog_file"] == "binlog.000123"
    assert len(result["connected_replicas"]) == 2
    assert result["status"] == "ok"


def test_mysql_replica_view_reports_thread_error_as_critical(app, db, monkeypatch):
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL, role=ServerRole.REPLICA)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql

        def fetchone(self):
            if "SHOW REPLICA STATUS" in self._last_sql:
                return {
                    "Source_Host": "10.0.0.1",
                    "Replica_IO_Running": "Yes",
                    "Replica_SQL_Running": "No",
                    "Seconds_Behind_Source": None,
                    "Last_SQL_Error": "Duplicate entry '5' for key 'PRIMARY'",
                }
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

    monkeypatch.setattr(pymysql, "connect", lambda *a, **kw: FakeConnection())

    with app.app_context():
        result = checks_module.check_mysql_replication(server, 2, 2)

    assert result["connected"] is True
    assert result["view"] == "replica"
    assert result["sql_running"] == "No"
    assert result["status"] == "critical"
    assert "Duplicate entry" in result["last_sql_error"]
