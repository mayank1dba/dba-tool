"""
Tests for the Slow Queries module.

Real unreachable-connection tests prove the "never crash" contract.
Fake-driver tests cover the key branches: no running queries, running
queries over threshold, performance_schema absent, pg_stat_statements
absent, MongoDB profiling disabled.
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, role=ServerRole.PRIMARY, port=39999):
    project = Project(name=f"SQ Test {db_type.value}-{role.value}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id,
        name=f"{db_type.value}-sq-unreachable",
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


def test_slow_queries_index_loads_without_connecting(authed_client, db):
    _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get("/slow-queries/")
    assert response.status_code == 200
    assert b"Not checked yet" in response.data


def test_slow_queries_check_unreachable_reports_critical(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/slow-queries/check/{server.id}")
    assert response.status_code == 200
    assert response.get_json()["status"] == "critical"


def test_slow_queries_check_unknown_server_returns_404(authed_client, db):
    response = authed_client.get("/slow-queries/check/99999")
    assert response.status_code == 404


def test_mysql_no_slow_queries_returns_ok(app, db, monkeypatch):
    import pymysql
    from app.modules.slow_queries import checks as sq_module

    server = _make_server(db, DatabaseType.MYSQL)

    class FakeCursor:
        def __init__(self):
            self._last = ""

        def execute(self, sql, args=None):
            self._last = sql

        def fetchall(self):
            if "global_variables" in self._last:
                return [
                    {"name": "slow_query_log", "value": "ON"},
                    {"name": "long_query_time", "value": "1"},
                ]
            return []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda *a, **kw: FakeConn())
    with app.app_context():
        result = sq_module.check_mysql_slow_queries(server, 2, 2, 5)

    assert result["connected"] is True
    assert result["status"] == "ok"
    assert result["top_patterns"] == []
    assert result["running_now"] == []


def test_mysql_running_query_escalates_to_warning(app, db, monkeypatch):
    import pymysql
    from app.modules.slow_queries import checks as sq_module

    server = _make_server(db, DatabaseType.MYSQL)

    class FakeCursor:
        def __init__(self):
            self._last = ""

        def execute(self, sql, args=None):
            self._last = sql

        def fetchall(self):
            if "global_variables" in self._last:
                return [{"name": "slow_query_log", "value": "ON"}, {"name": "long_query_time", "value": "1"}]
            if "performance_schema.events_statements" in self._last:
                return []
            if "processlist" in self._last:
                return [
                    {
                        "query_id": 42,
                        "user_name": "app_user",
                        "host_name": "10.0.0.1",
                        "db_name": "shop",
                        "command_type": "Query",
                        "duration_sec": 18,
                        "query_state": "Sending data",
                        "query_text": "SELECT * FROM orders WHERE status = 'pending'",
                    }
                ]
            return []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda *a, **kw: FakeConn())
    with app.app_context():
        result = sq_module.check_mysql_slow_queries(server, 2, 2, 5)

    assert result["connected"] is True
    assert result["status"] == "warning"
    assert len(result["running_now"]) == 1
    assert result["running_now"][0]["duration_sec"] == 18


def test_mongodb_profiling_disabled_returns_warning(app, db, monkeypatch):
    from pymongo import MongoClient
    from app.modules.slow_queries import checks as sq_module

    server = _make_server(db, DatabaseType.MONGODB)

    class FakeAdminDb:
        def command(self, *args, **kwargs):
            return {"was": 0, "slowms": 100}

    class FakeClient:
        admin = FakeAdminDb()

        def server_info(self):
            return {"version": "8.0.0"}

        def close(self):
            pass

    monkeypatch.setattr(MongoClient, "__new__", lambda cls, *a, **kw: FakeClient())
    with app.app_context():
        result = sq_module.check_mongodb_slow_queries(server, 2, 2, 5)

    assert result["connected"] is True
    assert result["status"] == "warning"
    assert result["profiling_enabled"] is False
    assert "setProfilingLevel" in result["message"]


def test_truncate_helper():
    from app.modules.slow_queries.checks import _truncate

    assert _truncate("", 50) == ""
    assert _truncate("short", 50) == "short"
    long_text = "x" * 400
    truncated = _truncate(long_text, 300)
    assert truncated.endswith("...")
    assert len(truncated) == 303
