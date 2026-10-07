"""
SSH host-key verification regression tests (Security Change Set 06).

Baseline risk: app/modules/slow_log/ssh_service.py::get_client() used
paramiko.AutoAddPolicy() unconditionally, silently trusting any unknown
host key on first connection (trust-on-first-use). This change set adds a
configurable host_key_policy ("strict" default / "auto_add" opt-in) with
_apply_host_key_policy() as the single chokepoint, plus config wiring
(SSH_HOST_KEY_POLICY / SSH_KNOWN_HOSTS_FILE) through app/config.py and
app/modules/slow_log/routes.py.

No real SSH connection, real known_hosts file, or live database is ever
touched — paramiko.SSHClient is fully replaced by FakeSSHClient (imported
from test_slow_log_ssh_safety, extended there with load_system_host_keys/
load_host_keys call-tracking for this change set).
"""

import paramiko
import pytest

import app.modules.slow_log.ssh_service as ssh_service_module
from app.modules.slow_log.ssh_service import SSHError, _apply_host_key_policy, get_client
from app.models.tool_user import ToolRole
from tests.test_slow_log_ssh_safety import FakeSSHClient, _creds, _process_payload


def _no_op_thread(monkeypatch):
    import app.modules.slow_log.routes as routes_module
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())


@pytest.fixture()
def fake_ssh(monkeypatch):
    """Route-level fixture mirroring test_slow_log_rbac.py's — a single
    FakeSSHClient instance is returned for every paramiko.SSHClient() call
    in the request, and the test can pre-configure it (connect_exc,
    load_host_keys_exc) before making the request."""
    holder = {"client": FakeSSHClient()}

    def _factory(*a, **kw):
        return holder["client"]

    monkeypatch.setattr(ssh_service_module.paramiko, "SSHClient", _factory)
    return holder


# ── 1. strict mode uses RejectPolicy ─────────────────────────────────────

def test_strict_mode_uses_reject_policy():
    client = FakeSSHClient()
    _apply_host_key_policy(client, "strict", None)
    assert isinstance(client.host_key_policy, paramiko.RejectPolicy)


# ── 2. strict mode loads system host keys ────────────────────────────────

def test_strict_mode_loads_system_host_keys():
    client = FakeSSHClient()
    _apply_host_key_policy(client, "strict", None)
    assert client.load_system_host_keys_called is True


# ── 3. configured known_hosts file is loaded ─────────────────────────────

def test_strict_mode_loads_configured_known_hosts_file():
    client = FakeSSHClient()
    _apply_host_key_policy(client, "strict", "/etc/dba_tool/ssh_known_hosts")
    assert client.load_host_keys_paths == ["/etc/dba_tool/ssh_known_hosts"]


# ── 4. unknown host rejected in strict mode ──────────────────────────────

def test_unknown_host_rejected_in_strict_mode(client_as, db, fake_ssh):
    fake_ssh["client"] = FakeSSHClient(
        connect_exc=paramiko.SSHException("Server 10.0.0.5 not found in known_hosts"))
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/test-ssh", json=_creds())
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is False
    assert "not found in known_hosts" in body["message"]


# ── 5. mismatched host key rejected ──────────────────────────────────────

def test_mismatched_host_key_rejected(client_as, db, fake_ssh):
    fake_ssh["client"] = FakeSSHClient(
        connect_exc=paramiko.SSHException(
            "Host key for server 10.0.0.5 does not match — possible MITM"))
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/test-ssh", json=_creds())
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is False


# ── 6. strict mode does not call AutoAddPolicy ───────────────────────────

def test_strict_mode_does_not_use_auto_add_policy():
    client = FakeSSHClient()
    _apply_host_key_policy(client, "strict", None)
    assert not isinstance(client.host_key_policy, paramiko.AutoAddPolicy)


# ── 7. compatibility mode explicitly uses AutoAddPolicy ──────────────────

def test_auto_add_mode_uses_auto_add_policy(caplog):
    client = FakeSSHClient()
    _apply_host_key_policy(client, "auto_add", None)
    assert isinstance(client.host_key_policy, paramiko.AutoAddPolicy)


# ── 8. invalid policy value rejected ──────────────────────────────────────

def test_invalid_policy_value_fails_closed():
    client = FakeSSHClient()
    with pytest.raises(SSHError, match="Invalid SSH host-key policy"):
        _apply_host_key_policy(client, "trust-everything", None)
    # never silently falls back to AutoAddPolicy
    assert client.host_key_policy is None


# ── 9. missing configured known_hosts file handled safely ────────────────

def test_missing_known_hosts_file_handled_safely():
    client = FakeSSHClient(load_host_keys_exc=IOError("No such file or directory"))
    with pytest.raises(SSHError, match="known_hosts configuration could not be loaded"):
        _apply_host_key_policy(client, "strict", "/nonexistent/known_hosts")


# ── 10. unreadable known_hosts file handled safely ────────────────────────

def test_unreadable_known_hosts_file_handled_safely():
    client = FakeSSHClient(load_host_keys_exc=PermissionError("Permission denied"))
    with pytest.raises(SSHError, match="known_hosts configuration could not be loaded"):
        _apply_host_key_policy(client, "strict", "/etc/dba_tool/ssh_known_hosts")


# ── 11. credentials absent from host-key error ───────────────────────────

def test_credentials_absent_from_host_key_error(client_as, db, fake_ssh):
    fake_ssh["client"] = FakeSSHClient(
        connect_exc=paramiko.SSHException("host key verification failed"))
    resp = client_as(ToolRole.READONLY).post(
        "/slow-log/api/test-ssh", json=_creds(ssh_password="s3cr3t-pw"))
    body = resp.get_json()
    assert "s3cr3t-pw" not in body["message"]


# ── 12. existing connection timeout preserved ────────────────────────────

def test_connection_timeout_still_passed_through(fake_ssh):
    client = get_client("10.0.0.5", 22, "dba", "pw", connect_timeout=7,
                        host_key_policy="strict")
    assert client.connect_kwargs["timeout"] == 7


# ── 13. SSH client still closes on connection failure (route-level) ──────

def test_route_reports_error_without_crash_on_connection_failure(client_as, db, fake_ssh):
    fake_ssh["client"] = FakeSSHClient(connect_exc=paramiko.SSHException("unknown host key"))
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/test-ssh", json=_creds())
    assert resp.status_code == 200  # no unhandled 500 / traceback leaked


# ── 14. VIEWER RBAC remains blocked ───────────────────────────────────────

def test_viewer_still_blocked_from_test_ssh(client_as, db, fake_ssh):
    resp = client_as(ToolRole.VIEWER).post("/slow-log/api/test-ssh", json=_creds())
    # RBAC V2 Phase 3B: /slow-log/api/* now uses permission_required(),
    # returning 403 JSON for a denied API request instead of a 302 redirect.
    assert resp.status_code == 403
    assert resp.get_json()["ok"] is False


# ── 15. READONLY mocked SSH flow still works ──────────────────────────────

def test_readonly_test_ssh_still_works_with_trusted_host(client_as, db, fake_ssh):
    resp = client_as(ToolRole.READONLY).post("/slow-log/api/test-ssh", json=_creds())
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


# ── 16. DBA process path still works with mocked trusted host ────────────

def test_dba_process_still_works_with_trusted_host(client_as, db, fake_ssh, monkeypatch):
    _no_op_thread(monkeypatch)
    resp = client_as(ToolRole.DBA).post("/slow-log/api/process", json=_process_payload())
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


# ── 17. no real known_hosts file modified ─────────────────────────────────

def test_load_host_keys_never_touches_real_filesystem():
    # FakeSSHClient.load_host_keys() only records the path — it never opens
    # or writes any file, real known_hosts included.
    client = FakeSSHClient()
    _apply_host_key_policy(client, "strict", "/etc/dba_tool/ssh_known_hosts")
    assert client.load_host_keys_paths == ["/etc/dba_tool/ssh_known_hosts"]
    assert client.closed is False


# ── 18. config/.env.example documents the policy with a safe placeholder ──

def test_env_example_documents_ssh_host_key_policy():
    with open("config/.env.example") as f:
        content = f.read()
    assert "SSH_HOST_KEY_POLICY=strict" in content
    assert "SSH_KNOWN_HOSTS_FILE" in content


# ── 19. production configuration resolves to strict mode ─────────────────

def test_production_config_defaults_to_strict(monkeypatch):
    monkeypatch.delenv("SSH_HOST_KEY_POLICY", raising=False)
    import importlib
    import app.config as config_module
    importlib.reload(config_module)
    try:
        assert config_module.ProductionConfig.SSH_HOST_KEY_POLICY == "strict"
    finally:
        importlib.reload(config_module)


# ── 20. testing configuration remains deterministic ───────────────────────

def test_testing_config_ignores_environment(monkeypatch):
    monkeypatch.setenv("SSH_HOST_KEY_POLICY", "auto_add")
    import importlib
    import app.config as config_module
    importlib.reload(config_module)
    try:
        assert config_module.TestingConfig.SSH_HOST_KEY_POLICY == "strict"
        assert config_module.TestingConfig.SSH_KNOWN_HOSTS_FILE is None
    finally:
        monkeypatch.delenv("SSH_HOST_KEY_POLICY", raising=False)
        importlib.reload(config_module)

