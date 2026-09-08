"""
Regression tests for log_manual's filename handling (Security Change Set
04) — path traversal / arbitrary local file read on POST /api/diagnose,
plus a sibling glob-pattern-injection fix on GET /api/latest/<id>/<file>.

log_manual's `_log_root()` reads a MODULE-LEVEL constant (`LOG_BASE`,
captured once at import time from LOG_STORE_PATH) rather than the
environment fresh on every call the way log_analyzer's does — so test
isolation here monkeypatches the `LOG_BASE` attribute directly rather than
the environment variable. The real repo logs/ directory is never touched;
no test connects to any database.
"""

import gzip
import io
import os

import pytest

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


@pytest.fixture()
def log_root(monkeypatch, tmp_path):
    import app.modules.log_manual.routes as routes_module
    monkeypatch.setattr(routes_module, "LOG_BASE", str(tmp_path))
    return tmp_path


def _make_server(db, name="mysql-prod-01", db_type=DatabaseType.MYSQL):
    project = Project(name=f"Log Manual Test {name}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=name, environment=Environment.PRODUCTION,
        db_type=db_type, role=ServerRole.PRIMARY,
        hostname="127.0.0.1", port=39999, username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _make_log_file(log_root, server_name, filename="2026-01-01.slow.gz",
                   content=b"# Time: 2026-01-01T00:00:00Z\n"):
    server_dir = log_root / server_name
    server_dir.mkdir(parents=True, exist_ok=True)
    dest = server_dir / filename
    if filename.endswith(".gz"):
        dest.write_bytes(gzip.compress(content))
    else:
        dest.write_bytes(content)
    return dest


def _no_op_thread(monkeypatch):
    import app.modules.log_manual.routes as routes_module
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())


def _diagnose(client, server_id, filename):
    return client.post("/log-manual/api/diagnose",
                       json={"server_id": server_id, "filename": filename})


# ── 1/11/19/20 — legitimate use still works ──────────────────────────────

def test_legitimate_filename_accepted(authed_client, db, log_root, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.slow.gz")
    resp = _diagnose(authed_client, server.id, "2026-01-01.slow.gz")
    assert resp.status_code == 200
    assert "job_id" in resp.get_json()


def test_log_extension_accepted(authed_client, db, log_root, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.log")
    resp = _diagnose(authed_client, server.id, "2026-01-01.log")
    assert resp.status_code == 200


def test_authorized_diagnose_reaches_run_diagnosis(authed_client, db, log_root, monkeypatch):
    import app.modules.log_manual.routes as routes_module
    calls = []
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda target, args=(), daemon=None: calls.append((target, args)) or
                        type("F", (), {"start": lambda self: None})())
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.slow.gz")
    resp = _diagnose(authed_client, server.id, "2026-01-01.slow.gz")
    assert resp.status_code == 200
    assert len(calls) == 1  # the background job thread was scheduled


def test_scan_and_list_servers_still_functional(authed_client, db, log_root):
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.slow.gz")

    resp = authed_client.get("/log-manual/api/servers")
    assert resp.status_code == 200
    assert any(s["name"] == server.name and s["has_logs"] for s in resp.get_json())

    resp = authed_client.get(f"/log-manual/api/scan/{server.id}")
    assert resp.status_code == 200
    body = resp.get_json()
    assert any(f["filename"] == "2026-01-01.slow.gz" for f in body["files"])


# ── 2–10 — malicious/malformed filename rejected ─────────────────────────

@pytest.mark.parametrize("bad_filename", [
    "../evil.gz",                    # 2
    "../../etc/passwd",              # 3
    "/etc/passwd",                   # 4
    "sub/dir/evil.gz",               # 5
    "..\\evil.gz",                   # 6
    ".",                             # 7
    "..",                            # 8
    "",                              # 9
    "evil\x00.gz",                   # 10 (NUL byte)
])
def test_malicious_or_malformed_filename_rejected(authed_client, db, log_root, bad_filename):
    server = _make_server(db)
    resp = _diagnose(authed_client, server.id, bad_filename)
    assert resp.status_code == 400


# ── 12 — unsupported extension rejected ──────────────────────────────────

def test_unsupported_extension_rejected(authed_client, db, log_root):
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.txt", content=b"not a log")
    resp = _diagnose(authed_client, server.id, "2026-01-01.txt")
    assert resp.status_code == 400


# ── 13 — malicious path never reaches the diagnosis pipeline ────────────

def test_malicious_filename_never_calls_run_diagnosis(authed_client, db, log_root, monkeypatch):
    import app.modules.log_manual.routes as routes_module
    calls = []
    monkeypatch.setattr(routes_module, "_run_diagnosis", lambda *a, **kw: calls.append(1))
    monkeypatch.setattr(routes_module.threading, "Thread",
                        lambda *a, **kw: type("F", (), {"start": lambda self: None})())
    server = _make_server(db)
    resp = _diagnose(authed_client, server.id, "../../../etc/passwd")
    assert resp.status_code == 400
    assert calls == []


# ── 14 — cannot read outside LOG_STORE_PATH ──────────────────────────────

def test_cannot_read_file_outside_log_root(authed_client, db, log_root, tmp_path_factory):
    outside_dir = tmp_path_factory.mktemp("outside")
    secret = outside_dir / "secret.gz"
    secret.write_bytes(gzip.compress(b"TOP SECRET CONTENT"))

    server = _make_server(db)
    # Relative traversal from this server's own log directory back out to
    # the sibling "outside" directory.
    depth = len(log_root.parts)  # enough ../ to reach filesystem root, then back down
    traversal = "../" * (depth + 2) + str(secret).lstrip("/")
    resp = _diagnose(authed_client, server.id, traversal)
    assert resp.status_code == 400


def test_error_response_never_contains_secret_file_content(authed_client, db, log_root):
    server = _make_server(db)
    resp = _diagnose(authed_client, server.id, "../../../../../../etc/passwd")
    assert resp.status_code == 400
    assert "root:" not in resp.get_data(as_text=True)  # /etc/passwd's telltale first line


# ── 15 — symlink escaping the root is rejected ───────────────────────────

def test_symlink_escaping_root_rejected(authed_client, db, log_root):
    server = _make_server(db)
    server_dir = log_root / server.name
    server_dir.mkdir(parents=True, exist_ok=True)

    outside = log_root.parent / "secret_outside.gz"
    outside.write_bytes(gzip.compress(b"SECRET"))

    link = server_dir / "innocent.gz"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported in this environment")

    resp = _diagnose(authed_client, server.id, "innocent.gz")
    assert resp.status_code == 400


def test_symlink_staying_inside_root_still_works(authed_client, db, log_root, monkeypatch):
    _no_op_thread(monkeypatch)
    server = _make_server(db)
    server_dir = log_root / server.name
    server_dir.mkdir(parents=True, exist_ok=True)
    real_file = server_dir / "2026-01-01.slow.gz"
    real_file.write_bytes(gzip.compress(b"# Time: 2026-01-01T00:00:00Z\n"))

    link = server_dir / "alias.gz"
    try:
        link.symlink_to(real_file)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported in this environment")

    resp = _diagnose(authed_client, server.id, "alias.gz")
    assert resp.status_code == 200


# ── 16 — sibling-prefix directory cannot bypass containment ─────────────

def test_sibling_prefix_directory_cannot_bypass_containment(authed_client, db, log_root):
    server = _make_server(db, name="srv")
    # A directory that shares a string prefix with this server's own
    # directory but is NOT it — must never be reachable via containment
    # logic that (incorrectly) used string startswith().
    sibling = log_root / "srv-evil"
    sibling.mkdir(parents=True, exist_ok=True)
    (sibling / "2026-01-01.slow.gz").write_bytes(gzip.compress(b"other server data"))

    # No legitimate filename value can address the sibling directory from
    # within a single validated path segment — confirm the plain filename
    # for the *real* server directory doesn't accidentally resolve there.
    resp = _diagnose(authed_client, server.id, "2026-01-01.slow.gz")
    assert resp.status_code == 404  # real server dir has no such file yet — not the sibling's


# ── 17 — missing legitimate file handled safely ──────────────────────────

def test_missing_file_handled_safely_without_path_leak(authed_client, db, log_root):
    server = _make_server(db)
    (log_root / server.name).mkdir(parents=True, exist_ok=True)
    resp = _diagnose(authed_client, server.id, "2026-01-01.slow.gz")
    assert resp.status_code == 404
    body = resp.get_json()
    assert str(log_root) not in body["error"]
    assert "/" not in body["error"] or body["error"] == "File not found."


# ── 18 — filesystem exception does not leak traceback/path ──────────────

def test_filesystem_exception_during_path_resolution_handled_safely(authed_client, db, log_root, monkeypatch):
    import app.modules.log_manual.routes as routes_module
    server = _make_server(db)
    _make_log_file(log_root, server.name, "2026-01-01.slow.gz")

    def boom(*a, **kw):
        raise OSError(f"simulated I/O error touching {log_root}/secret")

    # An unexpected failure inside the resolve/containment-check step
    # itself (not a PathValidationError) — the new broad except in
    # start_diagnose must still return a safe, generic response.
    monkeypatch.setattr(routes_module, "resolve_within_root", boom)
    resp = _diagnose(authed_client, server.id, "2026-01-01.slow.gz")
    assert resp.status_code == 500
    body_text = resp.get_data(as_text=True)
    assert "Traceback" not in body_text
    assert "File \"" not in body_text
    assert str(log_root) not in body_text


# ── get_latest_results: glob-pattern-injection sibling fix ──────────────

def test_latest_results_wildcard_date_rejected(authed_client, db, log_root):
    server = _make_server(db)
    resp = authed_client.get(f"/log-manual/api/latest/{server.id}/*.gz")
    assert resp.status_code == 400


def test_latest_results_traversal_date_rejected(authed_client, db, log_root):
    server = _make_server(db)
    resp = authed_client.get(f"/log-manual/api/latest/{server.id}/..%2F..%2Fetc.gz")
    assert resp.status_code in (400, 404)  # 404 if the router itself rejects the encoded slash


def test_latest_results_valid_date_returns_expected_match(authed_client, db, log_root):
    import json as _json
    server = _make_server(db)
    meta_dir = log_root / ".meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    result_file = meta_dir / f"{server.name}_2026-01-01_abc123_results.json"
    result_file.write_text(_json.dumps({"summary": {"total_slow_ops": 5}}))

    resp = authed_client.get(f"/log-manual/api/latest/{server.id}/2026-01-01.slow.gz")
    assert resp.status_code == 200
    assert resp.get_json()["summary"]["total_slow_ops"] == 5


def test_latest_results_wildcard_cannot_cross_dates(authed_client, db, log_root):
    """The concrete exploit this closes: without date validation, a
    caller could submit a filename whose date-portion is "*" and match
    every date this server has results for, not just one they know the
    real date of."""
    import json as _json
    server = _make_server(db)
    meta_dir = log_root / ".meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"{server.name}_2026-01-01_abc_results.json").write_text(
        _json.dumps({"summary": {"total_slow_ops": 1}}))
    (meta_dir / f"{server.name}_2026-06-15_def_results.json").write_text(
        _json.dumps({"summary": {"total_slow_ops": 999}}))

    resp = authed_client.get(f"/log-manual/api/latest/{server.id}/*.gz")
    assert resp.status_code == 400
