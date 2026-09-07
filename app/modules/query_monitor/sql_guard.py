"""
sql_guard — shared, engine-agnostic SQL validation for the EXPLAIN feature.

EXPLAIN (and especially EXPLAIN ANALYZE, which actually executes the
underlying query) is handed raw query text typed or copied by a DBA. That
text is embedded into an `EXPLAIN ...` command string because there is no
way to bind-parameter an arbitrary caller-supplied SELECT — the query
*is* the dynamic input, not a literal value inside a fixed query shape.

Because a naive `if ";" in query` check is defeated by semicolons that
legitimately occur inside string literals or comments, statement
splitting here uses `sqlparse` (a real SQL tokenizer) instead of manual
string scanning. This module rejects:
  - more than one SQL statement
  - any statement whose first keyword is not SELECT or WITH
  - a WITH (CTE) query whose body contains a data-modifying statement
    (Postgres allows INSERT/UPDATE/DELETE inside a CTE's own body, or as
    the statement that follows the CTE definitions)
  - empty / whitespace-only input

This is defense in depth, not a full SQL grammar validator — combined
with running EXPLAIN in a read-only transaction with a statement
timeout (see explainer.py), it is the layered mitigation for the
PostgreSQL EXPLAIN stacked-statement injection finding.
"""

import sqlparse
from sqlparse.tokens import DML

# Only these statement kinds may ever reach EXPLAIN / EXPLAIN ANALYZE.
# An allow-list is used (rather than trying to enumerate every dangerous
# keyword) so an engine-specific statement type this list doesn't already
# know about is rejected by default instead of silently permitted.
_ALLOWED_FIRST_KEYWORDS = {"SELECT", "WITH"}


class SqlValidationError(ValueError):
    """Raised when a query fails the single-statement / read-only-shape check.

    The message is always safe to return to the caller as-is — it never
    includes a traceback or any driver/internal detail.
    """


def validate_single_readonly_statement(query: str) -> str:
    """
    Validate that `query` is exactly one read-only SQL statement suitable
    for EXPLAIN, and return its trimmed text on success.

    Raises SqlValidationError (with a caller-safe message) on failure.
    """
    if query is None or not query.strip():
        raise SqlValidationError("Query is empty.")

    # sqlparse.split() tokenizes the whole input and splits on statement
    # boundaries, correctly ignoring semicolons inside string literals,
    # quoted identifiers, and comments.
    statements = [s for s in sqlparse.split(query) if s.strip()]
    if not statements:
        raise SqlValidationError("Query is empty.")
    if len(statements) > 1:
        raise SqlValidationError("Only a single SQL statement is allowed.")

    parsed = sqlparse.parse(statements[0])
    if not parsed:
        raise SqlValidationError("Query is empty.")
    if len(parsed) > 1:
        # Defense in depth: sqlparse.split() already caught this above in
        # every case observed, but never trust a single signal alone.
        raise SqlValidationError("Only a single SQL statement is allowed.")

    stmt = parsed[0]
    first_token = stmt.token_first(skip_cm=True)  # skip whitespace/comments
    if first_token is None:
        raise SqlValidationError("Query is empty.")

    keyword = first_token.value.upper()
    if keyword not in _ALLOWED_FIRST_KEYWORDS:
        raise SqlValidationError(
            "Only SELECT (optionally with a WITH / CTE clause) statements "
            "are allowed for EXPLAIN."
        )

    if keyword == "WITH":
        _reject_data_modifying_cte(stmt)

    cleaned = statements[0].strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned:
        raise SqlValidationError("Query is empty.")
    return cleaned


def _reject_data_modifying_cte(stmt) -> None:
    """
    Reject any WITH-clause statement whose token stream contains a
    data-modifying DML keyword (INSERT/UPDATE/DELETE). Scanning the full
    flattened token stream rather than only parsing CTE structure is a
    deliberately conservative choice: no legitimate EXPLAIN use case
    needs a data-modifying CTE, so a false positive here costs nothing.
    """
    for token in stmt.flatten():
        if token.ttype is DML and token.value.upper() != "SELECT":
            raise SqlValidationError(
                "Data-modifying statements (INSERT/UPDATE/DELETE) inside a "
                "WITH clause are not allowed for EXPLAIN."
            )
