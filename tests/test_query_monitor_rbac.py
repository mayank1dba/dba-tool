"""
RBAC regression tests for Query Monitor's destructive actions.

Per the approved System Role Semantics & Least-Privilege contract
(app/rbac_v2_seed.py's ROLE_PERMISSIONS):
  admin    — full access including RBAC management and settings
  dba      — all monitoring + kill/explain queries; no RBAC/settings
  readonly — view + run checks + EXPLAIN/EXPLAIN ANALYZE (a verified
             non-mutating diagnostic action); no kill queries, no
             bulk-kill, no CRUD on servers/projects
  viewer   — dashboard/monitoring views only; no EXPLAIN, no kill

kill/bulk-kill are destructive, dba-tier-only capabilities. EXPLAIN
(both plain and ANALYZE — MongoDB's explain path never executes the
real operation either, see explainer.py) is read-only's own diagnostic
capability, not restricted to dba. Read-only observation (the server
list page and the runtime check/listing endpoint) remains reachable by
any logged-in role, matching existing behaviour elsewhere in the app.

These tests never connect to a real monitored database: destructive
routes are hit with an unreachable loopback port (same pattern already
used by tests/test_query_monitor.py), so an *authorized* request still
completes without touching a live server — the assertion is on whether
the RBAC gate let the request through to the business logic at all, not
on what the (deliberately unreachable) backend call itself returns.
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole


def _make_server(db, db_type=DatabaseType.MYSQL, port=39999):
    project = Project(name=f"QM RBAC Test {db_type.value}-{port}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id,
        name=f"{db_type.value}-qm-rbac-{port}",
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


# ── read-only observation stays open to any logged-in role ────────────

def test_viewer_can_load_index(client_as, db):
    client = client_as(ToolRole.VIEWER)
    response = client.get("/query-monitor/")
    assert response.status_code == 200


def test_viewer_can_reach_read_only_check_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post(f"/query-monitor/api/check/{server.id}", json={})
    # Not authorization-denied (that would be a 302 redirect) — the
    # request reaches run_check() and returns a JSON result, even though
    # the backend itself is unreachable.
    assert response.status_code == 200
    assert response.get_json()["connected"] is False


def test_viewer_can_reach_bulk_preview(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/bulk-preview",
                            json={"server_id": server.id})
    assert response.status_code == 200


# ── destructive actions require at least the dba role ──────────────────

def test_viewer_cannot_soft_cancel(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "soft"})
    # RBAC V2 Phase 3A pilot: /query-monitor/api/* is now gated by
    # permission_required(), which returns 403 JSON for a denied API
    # request instead of the legacy 302 HTML redirect — see
    # app/auth.py::permission_required()'s docstring. Still a denial,
    # just a different (and more correct, for a JSON endpoint) shape.
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_readonly_cannot_soft_cancel(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.READONLY)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "soft"})
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_viewer_cannot_hard_kill(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "hard"})
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_viewer_cannot_bulk_kill(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/bulk-kill",
                            json={"server_id": server.id, "thread_ids": [1, 2]})
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_viewer_cannot_explain(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain"})
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_viewer_cannot_explain_analyze(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain_analyze"})
    assert response.status_code == 403
    assert response.get_json()["ok"] is False


def test_readonly_can_explain_analyze(client_as, db):
    """Read-only holds query_monitor.explain under the approved contract
    -- EXPLAIN/EXPLAIN ANALYZE is a verified non-mutating diagnostic
    action, not a dba-tier capability."""
    server = _make_server(db)
    client = client_as(ToolRole.READONLY)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain_analyze"})
    assert response.status_code == 200


# ── dba and admin roles are still authorized ────────────────────────────

def test_dba_can_reach_kill_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.DBA)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "soft"})
    assert response.status_code == 200
    assert response.get_json()["ok"] is False  # unreachable backend, but authorized


def test_dba_can_reach_bulk_kill_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.DBA)
    response = client.post("/query-monitor/api/bulk-kill",
                            json={"server_id": server.id, "thread_ids": [1]})
    assert response.status_code == 200


def test_dba_can_reach_explain_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.DBA)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain"})
    assert response.status_code == 200


def test_dba_can_reach_explain_analyze_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.DBA)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain_analyze"})
    assert response.status_code == 200


def test_admin_can_reach_kill_endpoint(client_as, db):
    server = _make_server(db)
    client = client_as(ToolRole.ADMIN)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "hard"})
    assert response.status_code == 200


# ── denied requests must never reach the underlying backend operation ──
#
# The 302 assertions above prove the HTTP-level gate exists. These tests
# go one level deeper: they monkeypatch the actual kill/bulk-kill/explain
# functions the route handlers call, so a denied request that somehow
# fell through to business logic (e.g. a future refactor that changes
# the decorator's control flow) would be caught by an unexpected-call
# assertion here, not just by a status-code check.
#
# NOTE on patch targets: `kill_single` / `bulk_kill_mysql` are imported
# at module load time into app.modules.query_monitor.routes (`from
# app.modules.query_monitor.killer import ...`), so the name bound in
# ROUTES' own namespace must be patched — patching killer.kill_single
# itself would not affect the reference routes.py already holds.
# `run_explain` is imported inside the view function body on every call
# (`from app.modules.query_monitor.explainer import run_explain`), so
# patching the attribute on the explainer module is what's observed.

def test_viewer_denied_kill_does_not_call_kill_single(client_as, db, monkeypatch):
    import app.modules.query_monitor.routes as routes_module

    calls = []
    monkeypatch.setattr(routes_module, "kill_single",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "soft"})

    assert response.status_code == 403
    assert calls == []


def test_readonly_denied_hard_kill_does_not_call_kill_single(client_as, db, monkeypatch):
    import app.modules.query_monitor.routes as routes_module

    calls = []
    monkeypatch.setattr(routes_module, "kill_single",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.READONLY)
    response = client.post("/query-monitor/api/kill",
                            json={"server_id": server.id, "thread_id": 1,
                                  "kill_mode": "hard"})

    assert response.status_code == 403
    assert calls == []


def test_viewer_denied_bulk_kill_does_not_call_bulk_kill_mysql(client_as, db, monkeypatch):
    import app.modules.query_monitor.routes as routes_module

    calls = []
    monkeypatch.setattr(routes_module, "bulk_kill_mysql",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/bulk-kill",
                            json={"server_id": server.id, "thread_ids": [1, 2, 3]})

    assert response.status_code == 403
    assert calls == []


def test_readonly_denied_bulk_kill_does_not_call_bulk_kill_mysql(client_as, db, monkeypatch):
    import app.modules.query_monitor.routes as routes_module

    calls = []
    monkeypatch.setattr(routes_module, "bulk_kill_mysql",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.READONLY)
    response = client.post("/query-monitor/api/bulk-kill",
                            json={"server_id": server.id, "thread_ids": [1]})

    assert response.status_code == 403
    assert calls == []


def test_viewer_denied_explain_does_not_call_run_explain(client_as, db, monkeypatch):
    import app.modules.query_monitor.explainer as explainer_module

    calls = []
    monkeypatch.setattr(explainer_module, "run_explain",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain"})

    assert response.status_code == 403
    assert calls == []


def test_viewer_denied_explain_analyze_does_not_call_run_explain(client_as, db, monkeypatch):
    import app.modules.query_monitor.explainer as explainer_module

    calls = []
    monkeypatch.setattr(explainer_module, "run_explain",
                        lambda *a, **kw: calls.append(1))

    server = _make_server(db)
    client = client_as(ToolRole.VIEWER)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain_analyze"})

    assert response.status_code == 403
    assert calls == []


def test_readonly_allowed_explain_analyze_does_call_run_explain(client_as, db, monkeypatch):
    """Converse of the DBA-tier denial tests above: read-only's RBAC gate
    lets this request reach the real business logic, proving the 200
    isn't just an unrelated early-exit."""
    import app.modules.query_monitor.explainer as explainer_module

    calls = []
    monkeypatch.setattr(explainer_module, "run_explain",
                        lambda *a, **kw: (calls.append(1), {"ok": True})[1])

    server = _make_server(db)
    client = client_as(ToolRole.READONLY)
    response = client.post("/query-monitor/api/explain",
                            json={"server_id": server.id, "query": "SELECT 1",
                                  "explain_mode": "explain_analyze"})

    assert response.status_code == 200
    assert calls == [1]
