"""
Unit tests for app/modules/index_tester/sql_guard.py.

Pure parsing logic — no Flask app context, no database, no network.
Mirrors the coverage style of tests/test_sql_guard.py (Query Monitor's
sibling guard, Security Change Set 01) applied to Index Impact Tester's
distinct per-field allow-lists.
"""

import pytest

from app.modules.index_tester.sql_guard import (
    SqlValidationError, sql_query_allowed_keywords, validate_create_index_sql,
    validate_index_spec_json, validate_single_statement_shape,
)


# ── validate_create_index_sql (index_ddl, SQL engines) ──────────────────

@pytest.mark.parametrize("sql", [
    "CREATE INDEX idx_orders_status ON orders (status)",
    "CREATE UNIQUE INDEX idx_orders_email ON orders (email)",
    "CREATE INDEX CONCURRENTLY idx_orders_status ON orders (status)",
    "CREATE UNIQUE INDEX CONCURRENTLY idx_x ON t (c)",
    "  create index idx_x on t (c)",
])
def test_supported_create_index_accepted(sql):
    assert validate_create_index_sql(sql) == sql.strip()


@pytest.mark.parametrize("sql", [
    "CREATE INDEX idx_x ON t (c); DROP TABLE t",
    "DROP TABLE t",
    "ALTER TABLE t ADD COLUMN x int",
    "TRUNCATE TABLE t",
    "CREATE TABLE t (id int)",
    "CREATE DATABASE evil",
    "DROP DATABASE t",
    "GRANT ALL ON t TO someone",
    "REVOKE ALL ON t FROM someone",
    "CREATE USER evil IDENTIFIED BY 'x'",
    "DROP INDEX idx_x",
    "INSERT INTO t VALUES (1)",
    "",
    "   ",
])
def test_unsupported_or_stacked_index_ddl_rejected(sql):
    with pytest.raises(SqlValidationError):
        validate_create_index_sql(sql)


def test_semicolon_inside_index_name_string_not_treated_as_stacked():
    # Defensive/documentation case: an index name is a bare identifier in
    # real SQL (no string literal possible there), but confirm a stray
    # quoted literal elsewhere in the statement doesn't itself trigger a
    # false "multiple statements" rejection.
    sql = "CREATE INDEX idx_x ON t (c) WHERE c != ';'"
    assert validate_create_index_sql(sql) == sql


# ── validate_single_statement_shape (benchmark_query, custom op queries) ─

def test_select_accepted_for_select_and_benchmark():
    for op in ("select", "benchmark"):
        sql = "SELECT * FROM orders WHERE status = 'active'"
        assert validate_single_statement_shape(
            sql, sql_query_allowed_keywords(op), f"{op}_query") == sql


def test_with_cte_select_accepted_for_select_and_benchmark():
    sql = "WITH recent AS (SELECT * FROM orders) SELECT * FROM recent"
    for op in ("select", "benchmark"):
        assert validate_single_statement_shape(
            sql, sql_query_allowed_keywords(op), f"{op}_query") == sql


def test_insert_query_requires_insert_keyword():
    ok = "INSERT INTO orders (status) VALUES ('active')"
    assert validate_single_statement_shape(
        ok, sql_query_allowed_keywords("insert"), "insert_query") == ok
    with pytest.raises(SqlValidationError):
        validate_single_statement_shape(
            "SELECT 1", sql_query_allowed_keywords("insert"), "insert_query")


def test_update_query_requires_update_keyword():
    ok = "UPDATE orders SET status = 'inactive' WHERE id = 1"
    assert validate_single_statement_shape(
        ok, sql_query_allowed_keywords("update"), "update_query") == ok
    with pytest.raises(SqlValidationError):
        validate_single_statement_shape(
            "DELETE FROM orders", sql_query_allowed_keywords("update"), "update_query")


def test_delete_query_requires_delete_keyword():
    ok = "DELETE FROM orders WHERE id = 1"
    assert validate_single_statement_shape(
        ok, sql_query_allowed_keywords("delete"), "delete_query") == ok
    with pytest.raises(SqlValidationError):
        validate_single_statement_shape(
            "UPDATE orders SET x=1", sql_query_allowed_keywords("delete"), "delete_query")


@pytest.mark.parametrize("sql", [
    "SELECT 1; DROP TABLE orders",
    "DROP TABLE orders",
    "ALTER TABLE orders ADD COLUMN x int",
    "TRUNCATE TABLE orders",
    "CREATE TABLE orders (id int)",
    "GRANT ALL ON orders TO someone",
    "REVOKE ALL ON orders FROM someone",
    "",
])
def test_stacked_and_ddl_rejected_for_select_and_benchmark(sql):
    for op in ("select", "benchmark"):
        with pytest.raises(SqlValidationError):
            validate_single_statement_shape(sql, sql_query_allowed_keywords(op), f"{op}_query")


def test_semicolon_inside_quoted_string_is_not_a_second_statement():
    sql = "SELECT * FROM orders WHERE note = 'a;b'"
    assert validate_single_statement_shape(
        sql, sql_query_allowed_keywords("select"), "select_query") == sql


def test_semicolon_inside_string_followed_by_real_second_statement_rejected():
    sql = "SELECT * FROM orders WHERE note = 'a;b'; DROP TABLE orders"
    with pytest.raises(SqlValidationError):
        validate_single_statement_shape(sql, sql_query_allowed_keywords("select"), "select_query")


def test_data_modifying_cte_rejected_for_select_and_benchmark():
    sql = "WITH deleted AS (DELETE FROM orders RETURNING *) SELECT * FROM deleted"
    for op in ("select", "benchmark"):
        with pytest.raises(SqlValidationError):
            validate_single_statement_shape(sql, sql_query_allowed_keywords(op), f"{op}_query")


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_empty_or_none_query_rejected(bad):
    with pytest.raises(SqlValidationError):
        validate_single_statement_shape(bad, sql_query_allowed_keywords("select"), "select_query")


# ── validate_index_spec_json (index_ddl, MongoDB) ───────────────────────

def test_valid_mongo_index_spec_accepted():
    spec = '{"keys": [["field", 1]], "unique": false}'
    assert validate_index_spec_json(spec) == spec


@pytest.mark.parametrize("bad", [
    "", "   ", "not json", "{}", '{"unique": false}', '{"keys": []}', '{"keys": "field"}',
])
def test_invalid_mongo_index_spec_rejected(bad):
    with pytest.raises(SqlValidationError):
        validate_index_spec_json(bad)


def test_error_messages_never_contain_traceback():
    try:
        validate_create_index_sql("DROP TABLE t")
    except SqlValidationError as exc:
        message = str(exc)
        assert "Traceback" not in message
        assert "File \"" not in message
