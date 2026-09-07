"""
Execution-safety regression tests for PostgreSQL EXPLAIN.

Covers, with a mocked psycopg2 (never a real database connection):
  - the shared sql_guard validation runs before any connection is opened,
    so a stacked-statement payload never reaches the database at all
  - the PostgreSQL session is put into a read-only transaction
  - a statement timeout is requested on every connection
  - a database-layer exception surfaces as a safe JSON message, never a
    raw Python traceback
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.modules.query_monitor.explainer import run_explain


def _make_pg_server(db):
    project = Project(name="Explainer PG Test")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id,
        name="pg-explainer-test",
        environment=Environment.PRODUCTION,
        db_type=DatabaseType.POSTGRESQL,
        role=ServerRole.PRIMARY,
        hostname="127.0.0.1",
        port=5432,
        username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


class _FakeCursor:
    def __init__(self, rows=None, raise_exc=None):
        self._rows = rows or [("Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)",)]
        self._raise_exc = raise_exc

    def execute(self, sql, *args, **kwargs):
        if self._raise_exc:
            raise self._raise_exc

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConnection:
    def __init__(self, rows=None, raise_exc=None):
        self.set_session_calls = []
        self.closed_called = False
        self._rows = rows
        self._raise_exc = raise_exc

    def set_session(self, **kwargs):
        self.set_session_calls.append(kwargs)

    def cursor(self):
        return _FakeCursor(self._rows, self._raise_exc)

    def close(self):
        self.closed_called = True


def test_readonly_transaction_requested_for_plain_explain(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)
    connections = []

    def fake_connect(*a, **kw):
        conn = _FakeConnection()
        connections.append((conn, kw))
        return conn

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1", "", "explain", None, 2, 2)

    assert result["ok"] is True
    conn, kwargs = connections[0]
    # Read-only transaction protection (defense in depth on top of
    # sql_guard's statement-shape validation).
    assert conn.set_session_calls, "expected conn.set_session(readonly=True, ...) to be called"
    assert conn.set_session_calls[0].get("readonly") is True


def test_statement_timeout_requested_for_explain_analyze(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)
    connections = []

    def fake_connect(*a, **kw):
        conn = _FakeConnection()
        connections.append((conn, kw))
        return conn

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1", "", "explain_analyze", None, 2, 5)

    assert result["ok"] is True
    _, kwargs = connections[0]
    assert "statement_timeout=" in kwargs.get("options", "")


def test_stacked_statement_never_reaches_the_database(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)
    connect_calls = []
    monkeypatch.setattr(psycopg2, "connect",
                        lambda *a, **kw: connect_calls.append(1) or _FakeConnection())

    with app.app_context():
        result = run_explain(server, "SELECT 1; DROP TABLE t", "", "explain", None, 2, 2)

    assert result["ok"] is False
    assert connect_calls == [], "validation must reject before opening any connection"


def test_destructive_statement_never_reaches_the_database(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)
    connect_calls = []
    monkeypatch.setattr(psycopg2, "connect",
                        lambda *a, **kw: connect_calls.append(1) or _FakeConnection())

    with app.app_context():
        result = run_explain(server, "DROP TABLE t", "", "explain_analyze", None, 2, 2)

    assert result["ok"] is False
    assert connect_calls == []


def test_db_exception_returns_safe_json_without_traceback(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)

    def fake_connect(*a, **kw):
        return _FakeConnection(raise_exc=psycopg2.OperationalError("connection refused"))

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1", "", "explain", None, 2, 2)

    assert result["ok"] is False
    assert "Traceback" not in result["message"]
    assert "File \"" not in result["message"]
    assert "connection refused" in result["message"]


def test_connection_error_before_query_returns_safe_json(app, db, monkeypatch):
    import psycopg2

    server = _make_pg_server(db)

    def fake_connect(*a, **kw):
        raise psycopg2.OperationalError("could not connect to server")

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1", "", "explain", None, 2, 2)

    assert result["ok"] is False
    assert "Traceback" not in result["message"]


# ── SELECT INTO residual-risk coverage ──────────────────────────────────
#
# `SELECT 1 INTO test_table` is a real PostgreSQL statement that CREATES A
# TABLE from a query — a write operation whose first keyword is still
# "SELECT". sql_guard's shape classifier only inspects the first keyword
# (see sql_guard.py), so this statement passes the single-statement /
# SELECT-only check and is NOT rejected before reaching the database.
#
# This is intentional, not an oversight: the actual write is prevented by
# a second, independent layer — the PostgreSQL session being forced READ
# ONLY (conn.set_session(readonly=True, ...), see explain_postgresql).
# PostgreSQL itself raises `ReadOnlySqlTransaction` ("cannot execute
# SELECT INTO in a read-only transaction") for any data-writing statement
# attempted inside a read-only session, including SELECT INTO.
#
# IMPORTANT LIMITATION: this test suite uses a mocked psycopg2 and never
# connects to a real PostgreSQL server. The tests below can prove:
#   (a) sql_guard's classifier does NOT catch SELECT INTO (a real gap in
#       that one layer, demonstrated directly against sql_guard), and
#   (b) our code still requests a read-only session for this exact query,
#       and correctly turns a read-only-violation exception into a safe
#       JSON error rather than crashing or leaking a traceback.
# They CANNOT prove that a real PostgreSQL server actually enforces the
# read-only restriction for SELECT INTO — that would require an
# integration test against a live PostgreSQL instance, which the task
# explicitly disallows here. Test (c) below asserts the real error text
# PostgreSQL is documented to raise, from psycopg2's own error class, so
# the mock reflects real driver behavior rather than an invented message
# — but it is still a mock, not a live-server assertion.

def test_select_into_passes_the_sql_guard_classifier():
    """(a) Documents the known limitation: the shape classifier alone does
    not stop SELECT INTO, because it only inspects the first keyword."""
    from app.modules.query_monitor.sql_guard import validate_single_readonly_statement

    # Does not raise — this is the gap the READ ONLY session layer covers.
    cleaned = validate_single_readonly_statement("SELECT 1 INTO test_table")
    assert cleaned == "SELECT 1 INTO test_table"


def test_select_into_still_requests_a_readonly_session(app, db, monkeypatch):
    """(b) The defense-in-depth control (READ ONLY session) is engaged
    for this exact query shape, same as for any other EXPLAIN request."""
    import psycopg2

    server = _make_pg_server(db)
    connections = []

    def fake_connect(*a, **kw):
        conn = _FakeConnection()
        connections.append(conn)
        return conn

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1 INTO test_table", "",
                             "explain_analyze", None, 2, 2)

    assert result["ok"] is True  # the mock cursor doesn't reject it — see next test
    assert connections[0].set_session_calls[0].get("readonly") is True


def test_select_into_rejected_by_readonly_transaction_is_handled_safely(app, db, monkeypatch):
    """(c) If (as real PostgreSQL does) the database rejects a SELECT INTO
    attempted in a read-only session, the error surfaces as a safe JSON
    message — it is not swallowed into a crash or a leaked traceback.
    The exception type/message here is psycopg2's own ReadOnlySqlTransaction
    class with the exact text PostgreSQL is documented to raise, so the
    mock is representative — but see the module-level note above: this
    does not by itself prove real PostgreSQL enforces it."""
    import psycopg2
    import psycopg2.errors

    server = _make_pg_server(db)
    pg_error = psycopg2.errors.ReadOnlySqlTransaction(
        "cannot execute SELECT INTO in a read-only transaction"
    )

    def fake_connect(*a, **kw):
        return _FakeConnection(raise_exc=pg_error)

    monkeypatch.setattr(psycopg2, "connect", fake_connect)

    with app.app_context():
        result = run_explain(server, "SELECT 1 INTO test_table", "",
                             "explain_analyze", None, 2, 2)

    assert result["ok"] is False
    assert "read-only transaction" in result["message"]
    assert "Traceback" not in result["message"]
    assert "File \"" not in result["message"]
