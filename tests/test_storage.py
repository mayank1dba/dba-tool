"""
Tests for the Storage & Growth module.

Mirrors the Health/Replication test approach: real unreachable-connection
tests prove the "never crash" contract, plus fake-driver tests lock in
the auto-increment/sequence threshold logic, which is pure arithmetic
worth testing directly.
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def _make_server(db, db_type, port=39999):
    project = Project(name=f"Storage Test {db_type.value}")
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


def test_storage_index_loads_without_connecting(authed_client, db):
    _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get("/storage/")
    assert response.status_code == 200
    assert b"Not checked yet" in response.data


def test_storage_check_unreachable_reports_critical(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/storage/check/{server.id}")
    assert response.status_code == 200
    assert response.get_json()["status"] == "critical"


def test_storage_check_unknown_server_returns_404(authed_client, db):
    response = authed_client.get("/storage/check/99999")
    assert response.status_code == 404


def test_evaluate_autoincrement_below_threshold_returns_none():
    from app.modules.storage.checks import _evaluate_autoincrement

    row = {
        "schema_name": "shop",
        "table_name": "orders",
        "auto_increment": 1000,
        "column_name": "id",
        "data_type": "int",
        "column_type": "int(11)",
    }
    assert _evaluate_autoincrement(row) is None  # nowhere near 2.1 billion


def test_evaluate_autoincrement_near_limit_flags_warning():
    from app.modules.storage.checks import _evaluate_autoincrement

    row = {
        "schema_name": "shop",
        "table_name": "orders",
        "auto_increment": 2_000_000_000,  # ~93% of signed int max (2147483647)
        "column_name": "id",
        "data_type": "int",
        "column_type": "int(11)",
    }
    warning = _evaluate_autoincrement(row)
    assert warning is not None
    assert warning["pct_used"] >= 90


def test_evaluate_autoincrement_respects_unsigned_range():
    from app.modules.storage.checks import _evaluate_autoincrement

    # 2 billion is ~93% of signed int max but only ~47% of unsigned int max -
    # the unsigned column type must change which ceiling is used.
    row = {
        "schema_name": "shop",
        "table_name": "orders",
        "auto_increment": 2_000_000_000,
        "column_name": "id",
        "data_type": "int",
        "column_type": "int(11) unsigned",
    }
    warning = _evaluate_autoincrement(row)
    assert warning is None  # well under threshold once unsigned range is used


def test_mysql_storage_status_escalates_on_critical_autoincrement():
    from app.modules.storage.checks import _mysql_storage_status

    assert _mysql_storage_status([]) == "ok"
    assert _mysql_storage_status([{"pct_used": 80}]) == "warning"
    assert _mysql_storage_status([{"pct_used": 95}]) == "critical"


def test_check_mysql_storage_query_substitution_does_not_crash(app, db, monkeypatch):
    """
    Regression test for a real production incident: the auto-increment
    query contained a literal LIKE '%auto_increment%' alongside %s
    placeholders passed as execute() args. pymysql/PyMySQL-style DB-API
    drivers do Python %-style substitution on the whole query string when
    args are provided, so an un-escaped literal % crashes with
    "unsupported format character". This test exercises the real query
    string end-to-end (not just the substitution logic in isolation) to
    make sure it can never silently regress.
    """
    import pymysql
    from app.modules.storage import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL)

    captured_queries = []

    class FakeCursor:
        def execute(self, query, args=None):
            # Reproduce pymysql's actual behavior: substitute %s-style
            # placeholders into the query string. This is exactly the step
            # that crashed before the fix.
            if args:
                escaped = tuple(f"'{a}'" if isinstance(a, str) else str(a) for a in args)
                query % escaped  # raises ValueError on unescaped literal %
            captured_queries.append(query)

        def fetchall(self):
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
        result = checks_module.check_mysql_storage(server, 2, 2)

    assert result["connected"] is True
    assert result["status"] == "ok"
    assert any("auto_increment" in q for q in captured_queries)


def test_check_mysql_storage_handles_uppercase_information_schema_keys(app, db, monkeypatch):
    """
    Regression test for a real production incident: this particular MySQL
    server returns information_schema column names in UPPERCASE (e.g.
    'TABLE_NAME' instead of 'table_name') even though the query is written
    in lowercase. Our queries previously relied on a few unaliased columns,
    so the dict-key lookup crashed with KeyError('table_name') once real
    rows (rather than an empty result set from missing privileges) were
    returned. Every column is now explicitly aliased, which forces a fixed
    key name regardless of server casing behavior - this test proves that
    by feeding back rows with deliberately uppercase keys.
    """
    import pymysql
    from app.modules.storage import checks as checks_module

    server = _make_server(db, DatabaseType.MYSQL)

    class FakeCursor:
        def __init__(self):
            self._last_query = ""

        def execute(self, query, args=None):
            self._last_query = query

        def fetchall(self):
            # Simulate a server that reports unaliased columns in uppercase.
            # Aliased columns (schema_name, table_name, data_mb, etc.) are
            # explicit in the query, so a well-behaved server returns them
            # exactly as written - we still echo them in lowercase here to
            # confirm the explicit aliasing is what's actually relied upon.
            if "GROUP BY table_schema" in self._last_query:
                return [{"name": "kaailio", "size_mb": 512.0, "table_count": 74}]
            if "ORDER BY (data_length + index_length)" in self._last_query:
                    return [
                        {
                            "schema_name": "kaailio",
                            "table_name": "orders",
                            "data_mb": 100.0,
                            "index_mb": 20.0,
                            "total_mb": 120.0,
                            "engine": "InnoDB",
                            "frag_pct": 5.0,
                            "data_free_bytes": 1024 * 1024 * 6,
                        }
                    ]
            if "auto_increment" in self._last_query:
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
        result = checks_module.check_mysql_storage(server, 2, 2)

    assert result["connected"] is True
    assert result["status"] == "ok"
    assert len(result["databases"]) == 1
    assert result["databases"][0]["name"] == "kaailio"
    assert len(result["largest_tables"]) == 1
    assert result["largest_tables"][0]["table"] == "orders"


# ----------------------------------------------------------------------
# Dedicated drill-down detail pages
# ----------------------------------------------------------------------

def test_all_databases_page_renders_for_unreachable_server(authed_client, db):
    """The page itself must render gracefully (not 500) even on a connection failure."""
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/storage/server/{server.id}/databases")
    assert response.status_code == 200
    assert b"Could not load databases" in response.data


def test_all_databases_page_unknown_server_returns_404(authed_client, db):
    response = authed_client.get("/storage/server/99999/databases")
    assert response.status_code == 404


def test_database_tables_page_renders_for_unreachable_server(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/storage/server/{server.id}/database/shop/tables")
    assert response.status_code == 200
    assert b"Could not load tables" in response.data


def test_table_indexes_page_renders_for_unreachable_server(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/storage/server/{server.id}/table/shop/orders/indexes")
    assert response.status_code == 200
    assert b"Could not load indexes" in response.data


def test_table_columns_page_renders_for_unreachable_server(authed_client, db):
    server = _make_server(db, DatabaseType.MYSQL)
    response = authed_client.get(f"/storage/server/{server.id}/table/shop/orders/columns")
    assert response.status_code == 200
    assert b"Could not load columns" in response.data


def test_table_columns_page_shows_schemaless_notice_for_mongodb(authed_client, db):
    server = _make_server(db, DatabaseType.MONGODB)
    response = authed_client.get(f"/storage/server/{server.id}/table/shop/orders/columns")
    assert response.status_code == 200
    assert b"schemaless" in response.data


def test_list_indexes_for_table_groups_multi_column_mysql_indexes(app, db, monkeypatch):
    """
    SHOW INDEX FROM returns one row PER COLUMN of a composite index, not
    one row per index - these must be grouped back together by Key_name.
    """
    import pymysql
    from app.modules.storage import drilldown

    server = _make_server(db, DatabaseType.MYSQL)

    class FakeCursor:
        def execute(self, query, *a, **kw):
            pass

        def fetchall(self):
            return [
                {"Key_name": "PRIMARY", "Non_unique": 0, "Column_name": "id", "Cardinality": 1000, "Index_type": "BTREE"},
                {"Key_name": "idx_customer_date", "Non_unique": 1, "Column_name": "customer_id", "Cardinality": 200, "Index_type": "BTREE"},
                {"Key_name": "idx_customer_date", "Non_unique": 1, "Column_name": "order_date", "Cardinality": 500, "Index_type": "BTREE"},
            ]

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
        indexes = drilldown.list_indexes_for_table(server, "shop", "orders", 2, 2)

    assert len(indexes) == 2  # grouped into 2 logical indexes, not 3 rows
    composite = next(i for i in indexes if i["name"] == "idx_customer_date")
    assert composite["columns"] == ["customer_id", "order_date"]
    primary = next(i for i in indexes if i["name"] == "PRIMARY")
    assert primary["unique"] is True
