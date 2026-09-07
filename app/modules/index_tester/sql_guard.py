"""
sql_guard — shared, engine-agnostic SQL validation for Index Impact Tester
free-text fields (`index_ddl`, `benchmark_query`, and the four custom-mode
op queries `insert_query`/`update_query`/`delete_query`/`select_query`).

Every one of these fields is eventually handed to `cur.execute(...)` more
or less verbatim (see load_runner.py) — there is no way to bind-parameter
an arbitrary caller-supplied DDL/DML statement, since the statement text
itself is the input, not a literal value inside a fixed query shape. This
mirrors exactly the situation Query Monitor's EXPLAIN endpoint was in
(see app/modules/query_monitor/sql_guard.py, Security Change Set 01) —
this module reuses the same approach (sqlparse-based single-statement
validation, an allow-list rather than a deny-list) rather than inventing
a second, differently-shaped SQL parser.

Unlike Query Monitor's guard, each field here has exactly ONE legitimate
statement shape given what the load runner actually does with it:
  - index_ddl           -> CREATE INDEX / CREATE UNIQUE INDEX, optionally
                           CONCURRENTLY (Postgres) — nothing else. This is
                           the module's core purpose; DROP/ALTER/TRUNCATE/
                           GRANT/REVOKE/CREATE DATABASE/CREATE TABLE/etc.
                           are never legitimate here.
  - benchmark_query     -> SELECT (optionally WITH/CTE) only — it is read
                           and measured, never expected to write.
  - insert_query        -> INSERT only
  - update_query        -> UPDATE only
  - delete_query        -> DELETE only
  - select_query        -> SELECT (optionally WITH/CTE) only

Each of these is validated against an explicit single allowed keyword (or
small set), not a generic "not obviously destructive" deny-list — an
allow-list rejects anything the tester wasn't actually built to run,
including engine-specific statement types this module's author never
anticipated.

MongoDB's `index_ddl` is a small JSON index spec, not SQL (Mongo has no
DDL) — validated separately by validate_index_spec_json().
"""

import json

import sqlparse
from sqlparse.tokens import DML, Comment

_INDEX_KEYWORDS = {"CREATE"}
_SQL_QUERY_KEYWORDS = {
    "insert": {"INSERT"},
    "update": {"UPDATE"},
    "delete": {"DELETE"},
    "select": {"SELECT", "WITH"},
    "benchmark": {"SELECT", "WITH"},
}


class SqlValidationError(ValueError):
    """Raised when a free-text workload field fails validation.

    The message is always safe to return to the caller as-is — generic,
    never includes credentials or a raw traceback.
    """


def _first_statement_and_keyword(sql: str, field_name: str):
    if sql is None or not sql.strip():
        raise SqlValidationError(f"{field_name} is required.")

    statements = [s for s in sqlparse.split(sql) if s.strip()]
    if not statements:
        raise SqlValidationError(f"{field_name} is required.")
    if len(statements) > 1:
        raise SqlValidationError(f"{field_name} must be a single SQL statement.")

    parsed = sqlparse.parse(statements[0])
    if not parsed:
        raise SqlValidationError(f"{field_name} is required.")
    if len(parsed) > 1:
        # Defense in depth — sqlparse.split() already caught this above
        # in every case observed, but never trust one signal alone.
        raise SqlValidationError(f"{field_name} must be a single SQL statement.")

    stmt = parsed[0]
    first_token = stmt.token_first(skip_cm=True)
    if first_token is None:
        raise SqlValidationError(f"{field_name} is required.")

    cleaned = statements[0].strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned:
        raise SqlValidationError(f"{field_name} is required.")

    return stmt, cleaned, first_token.value.upper()


def validate_single_statement_shape(sql: str, allowed_first_keywords: set, field_name: str) -> str:
    """
    Validate that `sql` is exactly one statement whose leading keyword is
    in `allowed_first_keywords`, and (for WITH/CTE statements) that its
    body contains no data-modifying statement. Returns the cleaned,
    trimmed statement text on success. Never sanitizes — raises
    SqlValidationError on any failure instead.
    """
    stmt, cleaned, keyword = _first_statement_and_keyword(sql, field_name)
    if keyword not in allowed_first_keywords:
        allowed = "/".join(sorted(allowed_first_keywords))
        raise SqlValidationError(f"{field_name} must be a {allowed} statement.")

    if keyword == "WITH":
        for token in stmt.flatten():
            if token.ttype is DML and token.value.upper() != "SELECT":
                raise SqlValidationError(
                    f"{field_name}: data-modifying statements inside a WITH clause "
                    f"are not allowed."
                )

    return cleaned


def validate_create_index_sql(sql: str, field_name: str = "index_ddl") -> str:
    """
    Validate that `sql` is exactly one CREATE INDEX statement (optionally
    CREATE UNIQUE INDEX, optionally CONCURRENTLY for Postgres) — nothing
    else. CREATE TABLE/CREATE DATABASE/CREATE USER and every other CREATE
    variant are rejected, along with any non-CREATE statement.
    """
    stmt, cleaned, keyword = _first_statement_and_keyword(sql, field_name)
    if keyword not in _INDEX_KEYWORDS:
        raise SqlValidationError(f"{field_name} must be a CREATE INDEX statement.")

    # Walk the significant (non-whitespace, non-comment) tokens right after
    # CREATE to confirm the next keyword(s) spell out INDEX / UNIQUE INDEX /
    # INDEX CONCURRENTLY / UNIQUE INDEX CONCURRENTLY — this is what actually
    # rules out CREATE TABLE, CREATE DATABASE, CREATE USER, etc., since the
    # single leading "CREATE" keyword alone doesn't distinguish any of them.
    significant = [t for t in stmt.tokens if not t.is_whitespace and t.ttype not in Comment]
    words = [t.value.upper() for t in significant[:4]]
    # words[0] is always "CREATE" (already checked above).
    rest = words[1:]
    if rest[:1] == ["UNIQUE"]:
        rest = rest[1:]
    if rest[:1] != ["INDEX"]:
        raise SqlValidationError(f"{field_name} must be a CREATE INDEX statement.")

    return cleaned


def validate_index_spec_json(text: str, field_name: str = "index_ddl") -> str:
    """
    MongoDB has no DDL — `index_ddl` there is a small JSON spec:
        {"keys": [["field", 1]], "unique": false, "name": "optional"}
    Validates it parses as JSON and has the one required "keys" field,
    shaped as a list. Returns the original (trimmed) text on success.
    """
    if text is None or not text.strip():
        raise SqlValidationError(f"{field_name} is required.")
    text = text.strip()
    try:
        spec = json.loads(text)
    except (ValueError, TypeError):
        raise SqlValidationError(f"{field_name} must be valid JSON.")
    if not isinstance(spec, dict) or not isinstance(spec.get("keys"), list) or not spec["keys"]:
        raise SqlValidationError(f'{field_name} must be a JSON object with a non-empty "keys" list.')
    return text


def sql_query_allowed_keywords(op: str) -> set:
    """Allowed first-keyword set for one of insert/update/delete/select/benchmark."""
    return _SQL_QUERY_KEYWORDS[op]
