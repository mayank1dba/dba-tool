"""
RBAC tightening regression tests for the slow_log SSH wizard (Security
Change Set 05, follow-up).

Per app/models/tool_user.py's documented role hierarchy (admin > dba >
readonly > viewer) — readonly = "view + run checks", viewer = "dashboard
only" — every slow_log route that runs the wizard/check workflow (opening
an SSH connection, even read-only) is now min_role_required(ToolRole.
READONLY), not merely login_required. VIEWER must never be able to cause
an SSH connection attempt through this module at all. Only /api/process
(the one route that actually mutates a customer server) stays at DBA
minimum, unchanged from the initial Security Change Set 05 pass.

All paramiko access is mocked via the same FakeSSHClient used in
test_slow_log_ssh_safety.py — no real SSH connection is ever attempted.
"""

import pytest

import app.modules.slow_log.ssh_service as ssh_service_module
from app.models.tool_user import ToolRole
from tests.test_slow_log_ssh_safety import FakeSSHClient, _creds, _process_payload


@pytest.fixture()
def fake_ssh(monkeypatch):
    holder = {}

    def _factory(*a, **kw):
        client = holder.get("client")
        if client is None:
            client = FakeSSHClient()
            holder["client"] = client
        return client

    monkeypatch.setattr(ssh_service_module.paramiko, "SSHClient", _factory)
    return holder


def _no_op_thread(monkeypatch):
    import app.modules.slow_log.routes as routes_module
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())


# ── 1. viewer cannot access the wizard page ──────────────────────────────

def test_viewer_cannot_access_wizard_page(client_as, db):
    resp = client_as(ToolRole.VIEWER).get("/slow-log/")
    assert resp.status_code == 302


# ── 2–4. viewer cannot call test-ssh / detect-log / estimate ────────────

def test_viewer_cannot_call_test_ssh(client_as, db, fake_ssh):
    resp = client_as(ToolRole.VIEWER).post("/slow-log/api/test-ssh", json=_creds())
    # RBAC V2 Phase 3B: /slow-log/api/* now uses permission_required(),
    # which returns 403 JSON for a denied API request instead of the
    # legacy 302 HTML redirect.
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_cannot_call_detect_log(client_as, db, fake_ssh):
    resp = client_as(ToolRole.VIEWER).post(
        "/slow-log/api/detect-log", json={**_creds(), "server_id": 1})
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_cannot_call_estimate(client_as, db, fake_ssh):
    resp = client_as(ToolRole.VIEWER).post("/slow-log/api/estimate", json=_process_payload())
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 5. viewer denial never invokes SSH client creation ──────────────────

def test_viewer_denial_never_creates_ssh_client(client_as, db, monkeypatch):
    calls = []

    def spy(*a, **kw):
        calls.append(1)
        raise AssertionError("SSHClient must never be constructed for a denied request")

    monkeypatch.setattr(ssh_service_module.paramiko, "SSHClient", spy)

    for path, payload in [
        ("/slow-log/api/test-ssh", _creds()),
        ("/slow-log/api/detect-log", {**_creds(), "server_id": 1}),
        ("/slow-log/api/estimate", _process_payload()),
        ("/slow-log/api/process", _process_payload()),
    ]:
        resp = client_as(ToolRole.VIEWER).post(path, json=payload)
        assert resp.status_code == 403, f"{path} did not deny viewer"

    assert calls == []


# ── 6. readonly can access the wizard/check routes ───────────────────────

def test_readonly_can_access_wizard_page(client_as, db):
    resp = client_as(ToolRole.READONLY).get("/slow-log/")
    assert resp.status_code == 200


# ── 7. readonly can test SSH via mocked client ───────────────────────────

def test_readonly_can_call_test_ssh(client_as, db, fake_ssh):
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/test-ssh", json=_creds())
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


# ── 8. readonly can detect/estimate via mocked client ────────────────────

def test_readonly_can_call_estimate(client_as, db, fake_ssh):
    resp = client_as(ToolRole.READONLY).post(
        "/slow-log/api/estimate", json=_process_payload())
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_readonly_can_call_detect_log(client_as, db, fake_ssh):
    # Proves the RBAC gate lets READONLY through to business logic — not a
    # full happy-path proof of DB detection succeeding (that already runs
    # against an unused loopback port here and fails fast/safely, same
    # "unreachable backend but authorized" convention used throughout this
    # test suite since Security Change Set 01, e.g.
    # test_check_unreachable_returns_critical). The key assertion is
    # "not a 302 denial", not "ok: true".
    from app.models.project import Project
    from app.models.server import DatabaseType, Environment, Server, ServerRole

    project = Project(name="RBAC detect-log test")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name="srv-detect", environment=Environment.PRODUCTION,
        db_type=DatabaseType.MYSQL, role=ServerRole.PRIMARY,
        hostname="127.0.0.1", port=39999, username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()

    resp = client_as(ToolRole.READONLY).post(
        "/slow-log/api/detect-log", json={**_creds(), "server_id": server.id})
    assert resp.status_code == 200
    assert "ok" in resp.get_json()  # reached the route and returned a real JSON body


# ── 9. readonly still cannot call /api/process ───────────────────────────

def test_readonly_cannot_call_process(client_as, db, fake_ssh):
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/process", json=_process_payload())
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 10. DBA can call /api/process ────────────────────────────────────────

def test_dba_can_call_process(client_as, db, fake_ssh, monkeypatch):
    _no_op_thread(monkeypatch)
    resp = client_as(ToolRole.DBA).post("/slow-log/api/process", json=_process_payload())
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


# ── 11. viewer cannot read status/results/export ─────────────────────────

def test_viewer_cannot_read_status(client_as, db):
    resp = client_as(ToolRole.VIEWER).get("/slow-log/api/status/abc12345")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_cannot_read_results(client_as, db):
    resp = client_as(ToolRole.VIEWER).get("/slow-log/api/results/abc12345")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_viewer_cannot_export(client_as, db):
    resp = client_as(ToolRole.VIEWER).get("/slow-log/api/export/abc12345")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 12. readonly can read status/results/export ──────────────────────────

def test_readonly_can_read_status(client_as, db):
    resp = client_as(ToolRole.READONLY).get("/slow-log/api/status/nonexistent")
    assert resp.status_code == 200  # not a 302 — job-not-found is a 200 {"status": "not_found"}
    assert resp.get_json()["status"] == "not_found"


def test_readonly_can_read_results(client_as, db):
    resp = client_as(ToolRole.READONLY).get("/slow-log/api/results/nonexistent")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is False  # job not found, but reachable — not a 302 denial


def test_readonly_can_export(client_as, db):
    resp = client_as(ToolRole.READONLY).get("/slow-log/api/export/nonexistent")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is False


# ── 13. cleanup follows the selected minimum-role policy (READONLY) ─────

def test_viewer_cannot_call_cleanup(client_as, db):
    resp = client_as(ToolRole.VIEWER).post("/slow-log/api/cleanup/abc12345")
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


def test_readonly_can_call_cleanup(client_as, db):
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/cleanup/nonexistent")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is False  # job not found, but route itself is reachable


# ── 14. no denied route invokes backend SSH or mutation functions ───────

def test_denied_estimate_never_calls_exec_command(client_as, db, monkeypatch):
    calls = []
    monkeypatch.setattr(ssh_service_module, "exec_command",
                        lambda *a, **kw: calls.append(1))
    resp = client_as(ToolRole.VIEWER).post("/slow-log/api/estimate", json=_process_payload())
    assert resp.status_code == 403
    assert calls == []


def test_denied_process_never_calls_run_job(client_as, db, monkeypatch):
    import app.modules.slow_log.routes as routes_module
    calls = []
    monkeypatch.setattr(routes_module, "_run_job", lambda *a, **kw: calls.append(1))
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda target, args=(), daemon=None: calls.append(("thread", target)) or
                        type("F", (), {"start": lambda self: None})())
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/process", json=_process_payload())
    assert resp.status_code == 403
    assert calls == []


def test_denied_detect_log_never_calls_get_client(client_as, db, monkeypatch):
    calls = []

    def spy(*a, **kw):
        calls.append(1)
        raise AssertionError("get_client must never be called for a denied request")

    monkeypatch.setattr(ssh_service_module, "get_client", spy)
    resp = client_as(ToolRole.VIEWER).post(
        "/slow-log/api/detect-log", json={**_creds(), "server_id": 1})
    assert resp.status_code == 403
    assert calls == []
