"""
Regression tests for /slow-log-insights/api/push — path-traversal / arbitrary-
file-write hardening (Security Change Set 02).

Every test points LOG_STORE_PATH at a pytest tmp_path directory via
monkeypatch.setenv — the real repo logs/ directory is never touched, and
no test connects to any database. `_log_root()` (app/modules/log_analyzer/
routes.py) reads LOG_STORE_PATH from the environment fresh on every call,
so per-test monkeypatching is sufficient isolation without reloading the
module.
"""

import gzip
import io
import os
from pathlib import Path

import pytest


TOKEN = "test-push-token"


@pytest.fixture()
def push_env(monkeypatch, tmp_path):
    """Isolate LOG_STORE_PATH to a fresh tmp_path and set a known token."""
    monkeypatch.setenv("LOG_STORE_PATH", str(tmp_path))
    monkeypatch.setenv("LOG_PUSH_TOKEN", TOKEN)
    return tmp_path


def _gz_bytes(text: str = "# Time: 2026-01-01T00:00:00Z\n") -> bytes:
    return gzip.compress(text.encode())


def _post_push(client, *, token=TOKEN, server="mysql-prod-01", engine="mysql",
               date="2026-01-01", filename="whatever.slow.gz",
               file_bytes=None, include_file=True, headers=None):
    data = {"server": server, "engine": engine, "date": date}
    if include_file:
        data["file"] = (io.BytesIO(file_bytes if file_bytes is not None else _gz_bytes()),
                        filename)
    hdrs = dict(headers or {})
    if token is not None:
        hdrs["X-Token"] = token
    return client.post("/slow-log-insights/api/push", data=data,
                       content_type="multipart/form-data", headers=hdrs)


# ── AUTH ─────────────────────────────────────────────────────────────────

def test_missing_token_rejected(client, push_env):
    resp = _post_push(client, token=None)
    assert resp.status_code == 401


def test_wrong_token_rejected(client, push_env):
    resp = _post_push(client, token="not-the-token")
    assert resp.status_code == 401


def test_correct_token_accepted(client, push_env):
    resp = _post_push(client, token=TOKEN)
    assert resp.status_code == 200
    assert resp.get_json()["saved"] is True


def test_unset_server_side_token_fails_closed(client, push_env, monkeypatch):
    monkeypatch.delenv("LOG_PUSH_TOKEN", raising=False)
    resp = _post_push(client, token=TOKEN)  # even a "plausible" token
    assert resp.status_code == 500
    assert "error" in resp.get_json()
    assert not (push_env / "mysql-prod-01").exists()


def test_empty_server_side_token_fails_closed(client, push_env, monkeypatch):
    monkeypatch.setenv("LOG_PUSH_TOKEN", "")
    resp = _post_push(client, token="")
    assert resp.status_code == 500
    assert not (push_env / "mysql-prod-01").exists()


# ── SERVER FIELD ─────────────────────────────────────────────────────────

def test_normal_server_accepted(client, push_env):
    resp = _post_push(client, server="mongo-main-prod-04-TTLSF-MNMGD4")
    assert resp.status_code == 200
    assert (push_env / "mongo-main-prod-04-TTLSF-MNMGD4" / "2026-01-01.slow.gz").exists()


@pytest.mark.parametrize("bad_server", [
    "../x", "../../etc", "/tmp/x", "a/b", "..\\x", "a\\b", ".", "..",
])
def test_traversal_server_values_rejected(client, push_env, bad_server):
    resp = _post_push(client, server=bad_server)
    assert resp.status_code == 400


def test_empty_server_rejected(client, push_env):
    resp = _post_push(client, server="")
    assert resp.status_code == 400


# ── DATE FIELD ───────────────────────────────────────────────────────────

def test_valid_date_accepted(client, push_env):
    resp = _post_push(client, date="2026-03-15")
    assert resp.status_code == 200


def test_traversal_date_rejected(client, push_env):
    resp = _post_push(client, date="../../etc")
    assert resp.status_code == 400


def test_invalid_calendar_date_rejected(client, push_env):
    resp = _post_push(client, date="2026-02-30")
    assert resp.status_code == 400


def test_noncanonical_date_rejected(client, push_env):
    resp = _post_push(client, date="2026-1-1")
    assert resp.status_code == 400


def test_empty_date_rejected(client, push_env):
    resp = _post_push(client, date="")
    assert resp.status_code == 400


# ── FILESYSTEM CONTAINMENT ──────────────────────────────────────────────

def test_successful_push_stays_under_configured_root(client, push_env):
    resp = _post_push(client)
    assert resp.status_code == 200
    dest = push_env / "mysql-prod-01" / "2026-01-01.slow.gz"
    assert dest.exists()
    # Every file created lives under push_env, nothing else was touched.
    created = list(push_env.rglob("*"))
    assert all(str(p).startswith(str(push_env)) for p in created)


def test_malicious_server_creates_no_outside_file(client, push_env):
    resp = _post_push(client, server="../escaped")
    assert resp.status_code == 400
    # "../escaped" would, if unsafely joined, land one directory above the
    # configured root — confirm that never happened.
    assert not (push_env.parent / "escaped").exists()
    assert list(push_env.iterdir()) == []


def test_invalid_request_creates_no_destination(client, push_env):
    resp = _post_push(client, server="../x")
    assert resp.status_code == 400
    # No new directory was created under the storage root as a side effect
    # of the rejected request.
    assert list(push_env.iterdir()) == []


def test_client_supplied_filename_cannot_escape_root(client, push_env):
    resp = _post_push(client, filename="../../../evil.gz")
    assert resp.status_code == 200
    # The upload landed only at the server-generated path...
    assert (push_env / "mysql-prod-01" / "2026-01-01.slow.gz").exists()
    # ...and nowhere derived from the client-supplied filename.
    assert not (push_env / "evil.gz").exists()
    assert not (push_env.parent / "evil.gz").exists()


def test_successful_upload_produces_expected_destination_file(client, push_env):
    payload = _gz_bytes("# Time: 2026-05-01T00:00:00Z\n")
    resp = _post_push(client, file_bytes=payload)
    assert resp.status_code == 200
    dest = push_env / "mysql-prod-01" / "2026-01-01.slow.gz"
    assert dest.read_bytes() == payload


def test_failed_write_leaves_no_partial_destination_file(client, push_env, monkeypatch):
    import app.modules.log_analyzer.routes as routes_module

    def boom(*a, **kw):
        raise OSError("simulated interrupted rename")

    monkeypatch.setattr(routes_module.os, "replace", boom)

    resp = _post_push(client)
    assert resp.status_code == 500

    dest = push_env / "mysql-prod-01" / "2026-01-01.slow.gz"
    assert not dest.exists()
    # No leftover temp file either.
    leftovers = list((push_env / "mysql-prod-01").glob(".upload-*")) \
        if (push_env / "mysql-prod-01").exists() else []
    assert leftovers == []


# ── TOKEN HANDLING ───────────────────────────────────────────────────────

def test_token_comparison_rejects_wrong_length_token(client, push_env):
    # A wrong-length token must fail the same way a wrong-but-same-length
    # token does — no early return that could hint at length.
    resp = _post_push(client, token="short")
    assert resp.status_code == 401


def test_error_json_never_contains_the_configured_or_supplied_token(client, push_env):
    resp = _post_push(client, token="definitely-wrong-value")
    assert resp.status_code == 401
    body = resp.get_data(as_text=True)
    assert TOKEN not in body
    assert "definitely-wrong-value" not in body


# ── CONTENT / SIZE ───────────────────────────────────────────────────────

def test_empty_upload_rejected(client, push_env):
    resp = _post_push(client, include_file=False)
    assert resp.status_code == 400


def test_malformed_request_missing_engine_rejected(client, push_env):
    resp = client.post(
        "/slow-log-insights/api/push",
        data={"server": "mysql-prod-01", "date": "2026-01-01",
              "file": (io.BytesIO(_gz_bytes()), "x.gz")},
        content_type="multipart/form-data",
        headers={"X-Token": TOKEN},
    )
    assert resp.status_code == 400


def test_valid_gzip_accepted(client, push_env):
    resp = _post_push(client, file_bytes=_gz_bytes())
    assert resp.status_code == 200


def test_malformed_gzip_handled_safely_by_parser(app, push_env):
    """
    The push endpoint itself does not sniff file content at upload time
    (documented decision — see routes.py: a .gz slow log is treated as one
    opaque compressed stream, never archive-extracted). A malformed/non-
    gzip upload is therefore accepted by /api/push and only fails later,
    asynchronously, in the parse job — which must fail safely (status
    "error", no crash) rather than raising out of the background thread.
    Exercised here by calling the parse step directly and synchronously
    for a deterministic assertion, instead of racing the background
    thread /api/push starts.
    """
    import app.modules.log_analyzer.routes as routes_module

    bad_path = push_env / "not-actually-gzip.slow.gz"
    bad_path.write_bytes(b"this is not a gzip stream at all")

    job_id = "test-malformed"
    routes_module._jobs[job_id] = {
        "id": job_id, "server": "mysql-prod-01", "engine": "mysql",
        "date": "2026-01-01", "status": "running", "progress": 0,
        "message": "", "started": "now",
    }

    with app.app_context():
        routes_module._parse_log(job_id, "mysql-prod-01", "mysql",
                                 "2026-01-01", str(bad_path))

    assert routes_module._jobs[job_id]["status"] == "error"
    assert "Traceback" not in routes_module._jobs[job_id]["message"]


def test_upload_size_limit_rejects_oversized_declared_length(client, push_env, monkeypatch):
    monkeypatch.setenv("LOG_PUSH_MAX_MB", "1")
    # Content-Length is set by the test client from the actual body size,
    # so build a body genuinely over the 1MB limit configured above.
    big_payload = b"0" * (2 * 1024 * 1024)
    resp = _post_push(client, file_bytes=big_payload)
    assert resp.status_code == 413
    assert not (push_env / "mysql-prod-01").exists()
