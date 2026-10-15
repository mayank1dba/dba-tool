"""
Phase 6d Batch A — Connection Patterns Dashboard, read-only API
(app/modules/connection_patterns/routes.py).

Backend JSON APIs only, no UI — these tests go through the real HTTP
routes with a real logged-in client, exactly like
tests/test_audit_logging_phase4.py does for the Audit History Viewer.
Hourly-rollup and alert rows are seeded directly into
connection_hourly_stats / audit_logs (the same approach Batch 1-4's own
test files already use) rather than running the background jobs, since
those jobs are covered by their own dedicated test files.
"""

import time
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.connection_pattern import ConnectionHourlyStat
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole
from app.modules.connection_patterns import routes as cp_routes
from app.services.audit_service import record_standalone_security_event

# Computed relative to the real wall clock (not a fixed historical/future
# date): record_standalone_security_event() always stamps a NEW audit row
# with the real datetime.utcnow() (it has no timestamp override param), so
# freezing routes._utcnow() to an unrelated date would push every alert
# row seeded via that function outside the summary/trend window's cutoff.
# Minute/second are still zeroed for clean, deterministic hour-rollup math.
FROZEN_NOW = datetime.utcnow().replace(minute=30, second=0, microsecond=0)


def _latest_complete_hour(now=FROZEN_NOW):
    return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


def _freeze(monkeypatch, now=FROZEN_NOW):
    monkeypatch.setattr(cp_routes, "_utcnow", lambda: now)


def _make_project(name="CP Dashboard Project"):
    project = Project(name=name)
    _db.session.add(project)
    _db.session.commit()
    return project.id


def _make_server(project_id=None, name="cp-server", engine=DatabaseType.MYSQL, is_active=True):
    if project_id is None:
        project_id = _make_project(f"CP Project for {name}")
    server = Server(
        project_id=project_id, name=name, environment=Environment.PRODUCTION,
        db_type=engine, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody", is_active=is_active,
    )
    server.password = "irrelevant"
    _db.session.add(server)
    _db.session.commit()
    return server.id


def _seed_hour(server_id, hour_start, success=10, failure=0):
    row = ConnectionHourlyStat(
        server_id=server_id, hour_start=hour_start,
        success_count=success, failure_count=failure, rolled_up_at=datetime.utcnow(),
    )
    _db.session.add(row)
    _db.session.commit()
    return row


def _seed_baseline(server_id, latest_complete_hour=None, days=20, per_hour=10):
    """20 days of identical same-hour-of-day history plus the current
    hour itself -- comfortably above the default
    CONNECTION_SPIKE_MIN_BASELINE_SAMPLES (14), so the server reads as
    'normal' rather than 'insufficient_samples'."""
    latest_complete_hour = latest_complete_hour or _latest_complete_hour()
    for n in range(1, days + 1):
        _seed_hour(server_id, latest_complete_hour - timedelta(days=n), success=per_hour, failure=0)
    _seed_hour(server_id, latest_complete_hour, success=per_hour, failure=0)


def _seed_new_category_alert(server_id, server_name, category="query_monitor_kill"):
    return record_standalone_security_event(
        "connection_pattern.new_operation_category", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-{server_id}-{category}", target_label=server_name,
        correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name, "operation_category": category},
    )


def _seed_repeated_failures_alert(server_id, server_name, failure_count=7):
    return record_standalone_security_event(
        "connection_pattern.repeated_failures", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-repfail-{server_id}", target_label=server_name,
        correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name,
                       "failure_count": failure_count, "window_minutes": 15},
    )


def _seed_volume_spike_alert(server_id, server_name, hour_count=500, mean=10.0, stddev=1.0,
                             bucket_hour=None):
    bucket_hour = bucket_hour or _latest_complete_hour()
    return record_standalone_security_event(
        "connection_pattern.volume_spike", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-spike-{server_id}-{bucket_hour.isoformat()}",
        target_label=server_name, correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name, "hour_count": hour_count,
                       "baseline_mean": mean, "baseline_stddev": stddev,
                       "bucket_hour": bucket_hour.isoformat()},
    )


# ── RBAC / authorization ─────────────────────────────────────────────────

def test_anonymous_denied_summary_and_trend(app, db, client):
    """login_required (wrapped by permission_required) redirects an
    unauthenticated browser-style request to /login regardless of the
    "/api/" path -- only the AUTHENTICATED-but-not-permitted case below
    uses the JSON 403 path (see app/auth.py::_wants_json_response /
    _deny_unauthorized)."""
    rv = client.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]

    with app.app_context():
        server_id = _make_server()
    rv = client.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_roles_denied(app, db, client_as, role):
    """These are "/api/" routes, so an authenticated-but-unpermitted
    request gets a JSON 403 (app/auth.py::_wants_json_response /
    _deny_unauthorized), not the HTML redirect the server-rendered Audit
    Viewer uses -- this is the app's own existing, deliberate convention
    for every AJAX/fetch endpoint, not something new introduced here."""
    c = client_as(role)
    rv = c.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 403
    assert rv.get_json()["ok"] is False


def test_admin_can_access_both_endpoints(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        server_id = _make_server(name="rbac-ok-server")
    rv = admin.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 200
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    assert rv.status_code == 200


# ── Empty datasets ────────────────────────────────────────────────────────

def test_summary_with_zero_servers(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 200
    body = rv.get_json()
    assert body["ok"] is True
    assert body["servers"]["total"] == 0
    assert body["connection_volume"]["success_count"] == 0
    assert body["connection_volume"]["failure_count"] == 0
    assert body["rollup"]["last_rolled_up_at"] is None
    assert body["alerts"] == {"new_operation_category": 0, "repeated_failures": 0, "volume_spike": 0}


# ── Disabled / enabled monitoring flags ────────────────────────────────────

def test_summary_reports_flags_disabled_by_default(app, db, client_as, monkeypatch):
    monkeypatch.delenv("CONNECTION_ROLLUP_ENABLED", raising=False)
    monkeypatch.delenv("CONNECTION_PATTERN_DETECTION_ENABLED", raising=False)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    body = rv.get_json()
    assert body["rollup"]["enabled"] is False
    assert body["detection"]["enabled"] is False


def test_summary_reports_flags_enabled_when_set(app, db, client_as, monkeypatch):
    monkeypatch.setenv("CONNECTION_ROLLUP_ENABLED", "true")
    monkeypatch.setenv("CONNECTION_PATTERN_DETECTION_ENABLED", "true")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    body = rv.get_json()
    assert body["rollup"]["enabled"] is True
    assert body["detection"]["enabled"] is True


# ── Missing rollups / insufficient baseline samples ────────────────────────

def test_missing_current_hour_never_reported_as_zero(app, db, client_as, monkeypatch):
    """A server with NO rollup row for the latest complete hour must show
    up as missing_current_hour, never silently counted as zero
    connections -- the explicit, verbatim Batch A requirement."""
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name="no-rollup-server")
        # Only older history -- nothing for the latest complete hour.
        _seed_hour(server_id, _latest_complete_hour() - timedelta(days=1), success=5)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    body = rv.get_json()
    assert body["server_status_counts"].get("missing_current_hour") == 1
    names = {s["server_name"] for s in body["servers_needing_attention"]}
    assert "no-rollup-server" in names

    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    trend = rv.get_json()
    assert trend["status"] == "missing_current_hour"
    assert trend["insufficient_data"] is True
    assert trend["baseline"] is None


def test_insufficient_baseline_samples(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name="thin-history-server")
        # Latest hour present, but only 3 days of history -- below the
        # default CONNECTION_SPIKE_MIN_BASELINE_SAMPLES (14).
        _seed_baseline(server_id, days=3)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    body = rv.get_json()
    assert body["status"] == "insufficient_samples"
    assert body["insufficient_data"] is True
    assert body["sample_count"] == 3
    assert body["baseline"] is None

    rv = admin.get("/admin/connection-patterns/api/summary")
    summary = rv.get_json()
    assert summary["server_status_counts"].get("insufficient_samples") == 1


def test_normal_status_returns_baseline_mean_and_stddev(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name="healthy-server")
        _seed_baseline(server_id, days=20, per_hour=10)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    body = rv.get_json()
    assert body["status"] == "normal"
    assert body["baseline"]["mean"] == pytest.approx(10.0)
    assert body["baseline"]["stddev"] == pytest.approx(0.0)
    assert body["insufficient_data"] is False


# ── Volume spike alert reflected in the trend series ───────────────────────

def test_recorded_volume_spike_marks_the_right_hour_and_returns_its_baseline(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    latest = _latest_complete_hour()
    with app.app_context():
        server_id = _make_server(name="spiking-server")
        _seed_baseline(server_id, latest_complete_hour=latest, days=20, per_hour=10)
        # Overwrite the current hour with a genuine spike and record the
        # alert exactly as the real detector would have.
        ConnectionHourlyStat.query.filter_by(server_id=server_id, hour_start=latest).delete()
        _db.session.commit()
        _seed_hour(server_id, latest, success=500, failure=0)
        _seed_volume_spike_alert(server_id, "spiking-server", hour_count=500, mean=10.0, stddev=0.0,
                                 bucket_hour=latest)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    body = rv.get_json()
    assert body["status"] == "spike_detected"
    spiking_points = [p for p in body["hourly_series"] if p["is_alert"]]
    assert len(spiking_points) == 1
    assert spiking_points[0]["hour_start"] == latest.isoformat()
    assert body["baseline"]["mean"] == pytest.approx(10.0)

    rv = admin.get("/admin/connection-patterns/api/summary")
    summary = rv.get_json()
    assert summary["alerts"]["volume_spike"] == 1


# ── Filters: project / engine / server, and server/project narrowing ──────

def test_project_filter_narrows_to_that_project_only(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        project_a = _make_project("Project A")
        project_b = _make_project("Project B")
        server_a = _make_server(project_id=project_a, name="server-a")
        _make_server(project_id=project_b, name="server-b")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/summary?project_id={project_a}")
    body = rv.get_json()
    assert body["servers"]["total"] == 1


def test_engine_filter_narrows_by_engine(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        _make_server(name="mysql-1", engine=DatabaseType.MYSQL)
        _make_server(name="pg-1", engine=DatabaseType.POSTGRESQL)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary?engine=postgresql")
    body = rv.get_json()
    assert body["servers"]["total"] == 1
    assert body["servers"]["by_engine"] == {"postgresql": 1}


def test_invalid_engine_filter_matches_nothing_not_the_whole_fleet(app, db, client_as, monkeypatch):
    """An unrecognized engine value must never be silently ignored and
    fall back to the unfiltered fleet -- that would be misleading for a
    caller who made a typo."""
    _freeze(monkeypatch)
    with app.app_context():
        _make_server(name="mysql-1", engine=DatabaseType.MYSQL)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary?engine=oracle")
    body = rv.get_json()
    assert body["servers"]["total"] == 0


def test_server_id_filter_matches_exactly_one(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name="only-this-one")
        _make_server(name="not-this-one")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/summary?server_id={server_id}")
    body = rv.get_json()
    assert body["servers"]["total"] == 1


def test_alert_counts_respect_server_filter_via_detail_json(app, db, client_as, monkeypatch):
    """connection_pattern.* alert rows have no indexed server_id column --
    only a fingerprint target_id -- so filtering by server must fall back
    to parsing the allowlisted detail JSON. Confirm that actually narrows
    the alert counts, not just the server list."""
    _freeze(monkeypatch)
    with app.app_context():
        server_a = _make_server(name="alerting-server-a")
        server_b = _make_server(name="alerting-server-b")
        _seed_new_category_alert(server_a, "alerting-server-a")
        _seed_new_category_alert(server_b, "alerting-server-b")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/summary?server_id={server_a}")
    body = rv.get_json()
    assert body["alerts"]["new_operation_category"] == 1

    rv = admin.get("/admin/connection-patterns/api/summary")
    body = rv.get_json()
    assert body["alerts"]["new_operation_category"] == 2


# ── Engines coverage ────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", [DatabaseType.MYSQL, DatabaseType.MARIADB,
                                    DatabaseType.MONGODB, DatabaseType.POSTGRESQL])
def test_each_engine_shows_up_in_trend_and_summary(app, db, client_as, monkeypatch, engine):
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name=f"engine-{engine.value}", engine=engine)
        _seed_hour(server_id, _latest_complete_hour(), success=1)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    body = rv.get_json()
    assert body["server"]["engine"] == engine.value

    rv = admin.get(f"/admin/connection-patterns/api/summary?engine={engine.value}")
    assert rv.get_json()["servers"]["total"] == 1


# ── Time range validation / bounding ───────────────────────────────────────

def test_malformed_hours_param_falls_back_to_default(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary?hours=not-a-number")
    assert rv.status_code == 200
    assert rv.get_json()["window_hours"] == cp_routes.DEFAULT_SUMMARY_WINDOW_HOURS


def test_oversized_hours_param_is_clamped(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary?hours=999999")
    assert rv.get_json()["window_hours"] == cp_routes.MAX_SUMMARY_WINDOW_HOURS

    with app.app_context():
        server_id = _make_server()
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend?hours=999999")
    assert rv.get_json()["time_range"]["hours"] == cp_routes.MAX_TREND_HOURS


def test_negative_and_zero_hours_fall_back_to_default(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    admin = client_as(ToolRole.ADMIN)
    for value in ("-5", "0"):
        rv = admin.get(f"/admin/connection-patterns/api/summary?hours={value}")
        assert rv.get_json()["window_hours"] == cp_routes.DEFAULT_SUMMARY_WINDOW_HOURS


def test_trend_for_nonexistent_server_is_404(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/servers/999999/trend")
    assert rv.status_code == 404


# ── Malformed / missing audit detail ────────────────────────────────────

def test_malformed_detail_json_is_skipped_not_fatal(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    from app.models.audit_log import AuditLog
    from app.services.audit_events import tier_for_event
    import uuid

    with app.app_context():
        server_id = _make_server(name="malformed-detail-server")
        bad_row = AuditLog(
            event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
            timestamp=datetime.utcnow(), actor_username="system",
            event_type="connection_pattern.new_operation_category",
            event_tier=tier_for_event("connection_pattern.new_operation_category"),
            target_id="fp-malformed", outcome="success", detail="{not valid json",
        )
        _db.session.add(bad_row)
        _db.session.commit()

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    assert rv.status_code == 200
    body = rv.get_json()
    # Unfiltered count still includes the row (counted by event_type
    # alone); filtered-by-server count must not crash trying to parse it.
    assert body["alerts"]["new_operation_category"] == 1

    rv = admin.get(f"/admin/connection-patterns/api/summary?server_id={server_id}")
    assert rv.status_code == 200
    assert rv.get_json()["alerts"]["new_operation_category"] == 0


# ── Secret redaction ─────────────────────────────────────────────────────

def test_response_never_contains_server_credentials(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        server_id = _make_server(name="secret-bearing-server")
        server = Server.query.get(server_id)
        server.password = "SuperSecretPassword123!"
        _db.session.commit()

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/summary")
    assert b"SuperSecretPassword123!" not in rv.data

    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    assert b"SuperSecretPassword123!" not in rv.data
    body = rv.get_json()
    assert set(body["server"].keys()) == {"id", "name", "engine"}


# ── Response-size bounding ───────────────────────────────────────────────

def test_servers_needing_attention_is_bounded(app, db, client_as, monkeypatch):
    _freeze(monkeypatch)
    with app.app_context():
        for i in range(cp_routes.MAX_SERVERS_NEEDING_ATTENTION + 10):
            # No rollup rows at all -> every one is missing_current_hour.
            _make_server(name=f"bulk-missing-{i}")

    admin = client_as(ToolRole.ADMIN)
    start = time.monotonic()
    rv = admin.get("/admin/connection-patterns/api/summary")
    elapsed = time.monotonic() - start
    body = rv.get_json()
    assert len(body["servers_needing_attention"]) == cp_routes.MAX_SERVERS_NEEDING_ATTENTION
    assert body["servers_needing_attention_truncated"] is True
    assert body["servers"]["total"] == cp_routes.MAX_SERVERS_NEEDING_ATTENTION + 10
    # Loose, environment-tolerant upper bound -- this is a batched-query
    # design (no N+1), so a few hundred servers should stay well under a
    # couple of seconds even on a slow CI box.
    assert elapsed < 5.0


# ── Regression: existing Audit History Viewer untouched ───────────────────

def test_audit_viewer_still_works_unchanged(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/audit-log/")
    assert rv.status_code == 200
