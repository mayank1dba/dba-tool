"""
Concurrency and network-target bound regression tests for Index Impact
Tester (Security Change Set 03).

Concurrency: MAX_WORKER_THREADS (load_runner.py, unchanged — already the
correct real-OS-thread ceiling, enforced at runtime via min()) is distinct
from MAX_CONNECTIONS_INPUT (routes.py, new) — the documented UI ceiling
for what a DBA may *request* the tester simulate (the Setup page's own
"Connections" dropdown tops out at 40,000 — see app/static/js/
index_tester.js). Both are exercised here.

Network target: host/port validation is explicitly a shape/format check,
not an SSRF control (see _validate_host_port's docstring in routes.py) —
RFC1918/private addresses must remain fully usable for an authorized
admin, since this tool legitimately targets private database networks.
"""

from app.models.tool_user import ToolRole


def _payload(server_id, **overrides):
    base = {
        "server_id": server_id, "database_name": "testdb", "table_name": "orders",
        "connections": 5, "duration_seconds": 60,
        "index_ddl": "CREATE INDEX idx_orders_status ON orders (status)",
        "acknowledge_index_creation": True,
        "insert_mode": "disabled", "update_mode": "disabled",
        "delete_mode": "disabled", "select_mode": "disabled",
    }
    base.update(overrides)
    return base


def _make_load_test_server(db, max_connections=1000):
    from app.models.load_test_server import LoadTestServer
    server = LoadTestServer(
        name="lt-bounds-test", engine="mysql", hostname="127.0.0.1", port=39999,
        username="nobody", database_name="testdb", max_connections=max_connections,
        environment="staging",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _no_op_thread(monkeypatch):
    import app.modules.index_tester.routes as routes_module
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())


# ── concurrency (connections) ───────────────────────────────────────────

def test_valid_connections_accepted(client_as, db, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=50))
    assert resp.status_code == 201


def test_zero_connections_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=0))
    assert resp.status_code == 400
    assert "connections" in resp.get_json()["error"]


def test_negative_connections_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=-5))
    assert resp.status_code == 400


def test_above_maximum_connections_rejected(client_as, db):
    # max_connections set well above 40,000 so this exercises the absolute
    # input ceiling specifically, not the (separate, pre-existing)
    # per-server cap check.
    server = _make_load_test_server(db, max_connections=100_000)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=40_001))
    assert resp.status_code == 400
    assert "connections" in resp.get_json()["error"]


def test_at_maximum_connections_accepted(client_as, db, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_load_test_server(db, max_connections=100_000)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=40_000))
    assert resp.status_code == 201


def test_noninteger_connections_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections="lots"))
    assert resp.status_code == 400


def test_connections_still_bounded_by_server_max_connections(client_as, db):
    # Pre-existing behavior, confirmed still intact alongside the new
    # absolute ceiling above.
    server = _make_load_test_server(db, max_connections=10)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, connections=20))
    assert resp.status_code == 400
    assert "max_connections" in resp.get_json()["error"]


# ── duration / warmup / rampup bounds ───────────────────────────────────

def test_valid_duration_accepted(client_as, db, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, duration_seconds=900))
    assert resp.status_code == 201


def test_zero_duration_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, duration_seconds=0))
    assert resp.status_code == 400


def test_negative_duration_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, duration_seconds=-1))
    assert resp.status_code == 400


def test_above_maximum_duration_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, duration_seconds=86_401))
    assert resp.status_code == 400


def test_noninteger_duration_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, duration_seconds="forever"))
    assert resp.status_code == 400


def test_warmup_exceeding_duration_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start",
        json=_payload(server.id, duration_seconds=60, warmup_seconds=120))
    assert resp.status_code == 400
    assert "warmup_seconds" in resp.get_json()["error"]


def test_negative_rampup_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, rampup_seconds=-1))
    assert resp.status_code == 400


def test_op_pct_out_of_range_rejected(client_as, db):
    server = _make_load_test_server(db)
    resp = client_as(ToolRole.DBA).post(
        "/index-tester/api/start", json=_payload(server.id, insert_pct=150))
    assert resp.status_code == 400
    assert "insert_pct" in resp.get_json()["error"]


# ── network target (host/port shape) ────────────────────────────────────

def test_malformed_port_rejected_on_create(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "bad-port", "engine": "mysql", "hostname": "10.0.0.5",
        "port": "not-a-port", "username": "u", "password": "p",
    })
    assert resp.status_code == 400


def test_out_of_range_port_rejected_on_create(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "bad-port-range", "engine": "mysql", "hostname": "10.0.0.5",
        "port": 70000, "username": "u", "password": "p",
    })
    assert resp.status_code == 400


def test_empty_host_rejected_on_create(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "bad-host-empty", "engine": "mysql", "hostname": "",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 400


def test_malformed_host_with_path_characters_rejected_on_create(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "bad-host-shape", "engine": "mysql", "hostname": "10.0.0.5/evil",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 400


def test_rfc1918_private_ip_remains_allowed_for_admin(client_as, db):
    # Explicitly NOT blocked — this tool legitimately targets private
    # database networks; the mitigation here is ADMIN-only gating (see
    # tests/test_index_tester_rbac.py), not an IP allow/deny list.
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "private-net-ok", "engine": "mysql", "hostname": "10.0.0.5",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 201


def test_ipv6_loopback_remains_allowed_for_admin(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "ipv6-ok", "engine": "mysql", "hostname": "::1",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 201


def test_plain_hostname_remains_allowed_for_admin(client_as, db):
    resp = client_as(ToolRole.ADMIN).post("/index-tester/api/servers", json={
        "name": "hostname-ok", "engine": "mysql", "hostname": "loadtest-db-01.internal",
        "port": 3306, "username": "u", "password": "p",
    })
    assert resp.status_code == 201
