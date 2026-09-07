"""
Unit tests for app/modules/query_monitor/sql_guard.py.

Pure parsing logic — no Flask app context, no database, no network
required. Covers the single-statement / read-only-shape validation used
by Query Monitor's EXPLAIN endpoint for MySQL/MariaDB and PostgreSQL.
"""

import pytest

from app.modules.query_monitor.sql_guard import (
    SqlValidationError, validate_single_readonly_statement,
)


# ── accepted ─────────────────────────────────────────────────────────

def test_plain_select_accepted():
    assert validate_single_readonly_statement("SELECT * FROM orders") == \
        "SELECT * FROM orders"


def test_select_with_leading_comment_accepted():
    cleaned = validate_single_readonly_statement(
        "-- fetch recent orders\nSELECT * FROM orders WHERE id = 1"
    )
    assert "SELECT * FROM orders WHERE id = 1" in cleaned


def test_select_with_block_comment_accepted():
    cleaned = validate_single_readonly_statement("/* note */ SELECT 1")
    assert "SELECT 1" in cleaned


def test_with_cte_select_accepted():
    query = "WITH recent AS (SELECT * FROM orders) SELECT * FROM recent"
    assert validate_single_readonly_statement(query) == query


def test_trailing_semicolon_is_stripped_but_accepted():
    cleaned = validate_single_readonly_statement("SELECT 1;")
    assert cleaned == "SELECT 1"


def test_lowercase_select_accepted():
    assert validate_single_readonly_statement("select * from t") == \
        "select * from t"


# ── stacked / multi-statement rejection ─────────────────────────────────

def test_stacked_statement_rejected():
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement("SELECT 1; DROP TABLE x")


def test_semicolon_inside_quoted_string_is_not_a_second_statement():
    # The semicolon here is data, inside a string literal — must not be
    # mistaken for a statement separator by a naive `";" in query` check.
    query = "SELECT * FROM t WHERE note = 'a;b'"
    assert validate_single_readonly_statement(query) == query


def test_semicolon_inside_quoted_string_followed_by_real_second_statement():
    query = "SELECT * FROM t WHERE note = 'a;b'; DROP TABLE t"
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


# ── statement-type rejection ────────────────────────────────────────────

@pytest.mark.parametrize("query", [
    "INSERT INTO t VALUES (1)",
    "UPDATE t SET x = 1",
    "DELETE FROM t",
    "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET x = 1",
    "DROP TABLE t",
    "ALTER TABLE t ADD COLUMN x int",
    "TRUNCATE TABLE t",
    "CREATE TABLE t (id int)",
    "GRANT SELECT ON t TO someone",
    "REVOKE SELECT ON t FROM someone",
    "COPY t TO STDOUT",
    "CALL some_procedure()",
    "DO $$ BEGIN NULL; END $$",
])
def test_destructive_or_non_select_statement_types_rejected(query):
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


def test_data_modifying_cte_rejected():
    query = "WITH deleted AS (DELETE FROM t RETURNING *) SELECT * FROM deleted"
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


def test_data_modifying_cte_insert_rejected():
    query = "WITH ins AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM ins"
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


# ── hardening-review edge cases: literal content must not be mistaken
#    for SQL structure ─────────────────────────────────────────────────

def test_semicolon_as_a_selected_literal_value_accepted():
    """A semicolon that is the *value* of a selected literal, not a
    statement separator, must not cause a false single-statement failure."""
    query = "SELECT ';' AS value"
    assert validate_single_readonly_statement(query) == query


def test_sql_keywords_inside_a_string_literal_accepted():
    """The literal text 'DROP TABLE x;' is data being selected, not a
    second statement — the query is still one read-only SELECT."""
    query = "SELECT 'DROP TABLE x;' AS value"
    assert validate_single_readonly_statement(query) == query


def test_comment_containing_semicolon_then_select_accepted():
    query = "-- comment ;\nSELECT 1"
    cleaned = validate_single_readonly_statement(query)
    assert "SELECT 1" in cleaned


def test_multiline_data_modifying_cte_rejected():
    query = (
        "WITH x AS (\n"
        "    DELETE FROM t RETURNING *\n"
        ")\n"
        "SELECT * FROM x"
    )
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


# ── empty / malformed input ──────────────────────────────────────────────

@pytest.mark.parametrize("query", ["", "   ", "\n\t  \n", None])
def test_empty_query_rejected(query):
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(query)


def test_only_semicolons_rejected():
    with pytest.raises(SqlValidationError):
        validate_single_readonly_statement(";;;")


def test_error_messages_are_plain_strings_no_traceback():
    try:
        validate_single_readonly_statement("DROP TABLE t")
    except SqlValidationError as exc:
        message = str(exc)
        assert "Traceback" not in message
        assert "File \"" not in message
