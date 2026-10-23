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


def test_mariadb_primary_view_never_attempts_mysql_only_syntax(app, db, monkeypatch):
    """Phase C1 fix: MariaDB has never implemented SHOW BINARY LOG STATUS /
    SHOW REPLICAS at any version -- for a MariaDB server, the legacy
    commands must be used directly, never attempted-then-fallen-back-from."""
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MARIADB, role=ServerRole.PRIMARY)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql
            if "BINARY LOG STATUS" in sql or sql.strip() == "SHOW REPLICAS":
                raise AssertionError(
                    f"MariaDB must never attempt MySQL-8.0.22-only syntax: {sql!r}")

        def fetchone(self):
            if "SHOW MASTER STATUS" in self._last_sql:
                return {"File": "mariadb-bin.000042", "Position": 555}
            return None

        def fetchall(self):
            if "SHOW SLAVE HOSTS" in self._last_sql:
                return [{"Host": "10.0.0.9", "Server_id": 9, "Port": 3306}]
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
    assert result["binlog_file"] == "mariadb-bin.000042"
    assert len(result["connected_replicas"]) == 1
    assert result["status"] == "ok"


def test_mariadb_replica_view_never_attempts_mysql_only_syntax(app, db, monkeypatch):
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MARIADB, role=ServerRole.REPLICA)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql
            if "REPLICA STATUS" in sql:
                raise AssertionError(
                    f"MariaDB must never attempt SHOW REPLICA STATUS here: {sql!r}")

        def fetchone(self):
            if "SHOW SLAVE STATUS" in self._last_sql:
                return {
                    "Master_Host": "10.0.0.1",
                    "Slave_IO_Running": "Yes",
                    "Slave_SQL_Running": "Yes",
                    "Seconds_Behind_Master": 0,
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
    assert result["source_host"] == "10.0.0.1"
    assert result["io_running"] == "Yes"
    assert result["status"] == "ok"


def test_mysql_primary_view_falls_back_on_programming_error_not_just_operational(app, db, monkeypatch):
    """The actual confirmed root cause: a MySQL/MariaDB syntax error (1064)
    is raised by pymysql as ProgrammingError, a SIBLING of OperationalError,
    not a subclass -- the original `except OperationalError` alone never
    caught it. This proves the widened except clause does."""
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL, role=ServerRole.PRIMARY)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql
            if sql == "SHOW BINARY LOG STATUS":
                raise pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax")
            if sql == "SHOW REPLICAS":
                raise pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax")

        def fetchone(self):
            if "SHOW MASTER STATUS" in self._last_sql:
                return {"File": "binlog.000001", "Position": 4}
            return None

        def fetchall(self):
            if "SHOW SLAVE HOSTS" in self._last_sql:
                return []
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

    # Before the fix, this ProgrammingError would propagate uncaught all
    # the way to the outer handler, reporting a false "critical /
    # Connection failed" for a perfectly healthy, reachable server.
    assert result["connected"] is True
    assert result["status"] == "ok"
    assert result["binlog_file"] == "binlog.000001"


def test_mysql_replica_view_falls_back_on_programming_error(app, db, monkeypatch):
    import pymysql
    from app.modules.replication import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL, role=ServerRole.REPLICA)

    class FakeCursor:
        def __init__(self):
            self._last_sql = ""

        def execute(self, sql, *args, **kwargs):
            self._last_sql = sql
            if sql == "SHOW REPLICA STATUS":
                raise pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax")

        def fetchone(self):
            if "SHOW SLAVE STATUS" in self._last_sql:
                return {
                    "Master_Host": "10.0.0.2",
                    "Slave_IO_Running": "Yes",
                    "Slave_SQL_Running": "Yes",
                    "Seconds_Behind_Master": 2,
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
    assert result["source_host"] == "10.0.0.2"
    assert result["status"] == "ok"


def test_zero_lag_is_reported_as_ok_not_warning(app, db, monkeypatch):
    """Regression for a pre-existing bug found while fixing the Phase C1
    MariaDB issue: Seconds_Behind_Master == 0 (fully caught up) is falsy
    in Python, so the old `row.get(...) or row.get(...)` chain silently
    discarded a real 0 and reported lag_seconds as None -- which
    _mysql_status() then treats as "warning" for a server that is
    actually perfectly healthy."""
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
                    "Replica_SQL_Running": "Yes",
                    "Seconds_Behind_Source": 0,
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

    assert result["lag_seconds"] == 0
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
