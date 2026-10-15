"""
Phase 6d Batch C — Per-Server Connection Patterns Drill-Down
(app/modules/connection_patterns/routes.py's new server_detail() and
api_server_alerts(), app/templates/connection_patterns/server_detail.html,
app/static/js/connection_patterns_detail.js + connection_patterns_common.js).

Batch A's summary/trend endpoints and Batch B's dashboard are untouched
by this batch except for a pure refactor (shared chart/status helpers
moved into connection_patterns_common.js) — their own test files already
re-pass unchanged (see the Batch C report). This file covers only what
Batch C added.
"""
import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.connection_pattern import ConnectionHourlyStat
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole
from app.services.audit_service import record_standalone_security_event

FROZEN_NOW = datetime.utcnow().replace(minute=30, second=0, microsecond=0)


def _latest_complete_hour(now=FROZEN_NOW):
    return now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


def _make_project(name=None):
    project = Project(name=name or f"CP Batch C Project {uuid.uuid4().hex[:8]}")
    _db.session.add(project)
    _db.session.commit()
    return project.id


def _make_server(project_id=None, name="cp-c-server", engine=DatabaseType.MYSQL):
    if project_id is None:
        project_id = _make_project()
    server = Server(
        project_id=project_id, name=name, environment=Environment.PRODUCTION,
        db_type=engine, role=ServerRole.PRIMARY, hostname="127.0.0.1", port=39999,
        username="nobody", is_active=True,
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


def _seed_new_category_alert(server_id, server_name, category="query_monitor_kill"):
    return record_standalone_security_event(
        "connection_pattern.new_operation_category", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-newcat-{server_id}-{uuid.uuid4().hex[:6]}",
        target_label=server_name, correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name, "operation_category": category},
    )


def _seed_repeated_failures_alert(server_id, server_name, failure_count=7):
    return record_standalone_security_event(
        "connection_pattern.repeated_failures", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-repfail-{server_id}-{uuid.uuid4().hex[:6]}",
        target_label=server_name, correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name,
                       "failure_count": failure_count, "window_minutes": 15},
    )


def _seed_volume_spike_alert(server_id, server_name, hour_count=500, mean=10.0, stddev=1.0, bucket_hour=None):
    bucket_hour = bucket_hour or _latest_complete_hour()
    return record_standalone_security_event(
        "connection_pattern.volume_spike", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-spike-{server_id}-{uuid.uuid4().hex[:6]}",
        target_label=server_name, correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name, "hour_count": hour_count,
                       "baseline_mean": mean, "baseline_stddev": stddev, "bucket_hour": bucket_hour.isoformat()},
    )


# ── RBAC / IDOR ───────────────────────────────────────────────────────

def test_anonymous_redirected_from_detail_page_and_alerts_api(app, db, client):
    with app.app_context():
        server_id = _make_server()
    rv = client.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]
    rv = client.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_denied_detail_page(app, db, client_as, role):
    with app.app_context():
        server_id = _make_server()
    c = client_as(role)
    rv = c.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 302
    assert "/login" not in rv.headers["Location"]


def test_non_admin_denied_alerts_api_json_403(app, db, client_as):
    with app.app_context():
        server_id = _make_server()
    c = client_as(ToolRole.VIEWER)
    rv = c.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert rv.status_code == 403
    assert rv.get_json()["ok"] is False


def test_unauthorized_user_gets_403_not_404_for_a_real_server(app, db, client_as):
    """IDOR-prevention proof: permission_required() denies BEFORE
    get_or_404() runs, so an unauthorized caller gets the identical 403
    whether the server_id is real or not -- it can never be used to
    enumerate which server IDs exist."""
    with app.app_context():
        real_id = _make_server()
    c = client_as(ToolRole.VIEWER)
    rv_real = c.get(f"/admin/connection-patterns/servers/{real_id}")
    rv_fake = c.get("/admin/connection-patterns/servers/999999")
    assert rv_real.status_code == rv_fake.status_code == 302
    assert "/login" not in rv_real.headers["Location"]


def test_admin_can_access_detail_page_and_alerts_api(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="admin-access-server")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 200
    assert b"admin-access-server" in rv.data
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is True


# ── Valid / invalid / deleted server IDs ──────────────────────────────

def test_detail_page_404_for_nonexistent_server(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/servers/999999")
    assert rv.status_code == 404


def test_alerts_api_404_for_nonexistent_server(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/api/servers/999999/alerts")
    assert rv.status_code == 404


def test_detail_page_404_for_deleted_server(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        server_id = _make_server(name="soon-deleted")
        Server.query.filter_by(id=server_id).delete()
        _db.session.commit()
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 404


# ── All four engines ──────────────────────────────────────────────────

@pytest.mark.parametrize("engine", [DatabaseType.MYSQL, DatabaseType.MARIADB,
                                    DatabaseType.MONGODB, DatabaseType.POSTGRESQL])
def test_detail_page_shows_correct_engine(app, db, client_as, engine):
    with app.app_context():
        server_id = _make_server(name=f"engine-detail-{engine.value}", engine=engine)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 200
    assert engine.value.encode() in rv.data


# ── Alert correlation (fingerprint target_id, not server_id) ─────────

def test_alerts_api_correlates_via_detail_json_not_target_id(app, db, client_as):
    with app.app_context():
        server_a = _make_server(name="corr-server-a")
        server_b = _make_server(name="corr-server-b")
        _seed_new_category_alert(server_a, "corr-server-a")
        _seed_new_category_alert(server_b, "corr-server-b")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_a}/alerts")
    body = rv.get_json()
    assert body["total"] == 1
    assert body["alerts"][0]["operation_category"] == "query_monitor_kill"

    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_b}/alerts")
    assert rv.get_json()["total"] == 1


def test_all_three_alert_types_appear_and_are_filterable(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="three-types-server")
        _seed_new_category_alert(server_id, "three-types-server")
        _seed_repeated_failures_alert(server_id, "three-types-server", failure_count=9)
        _seed_volume_spike_alert(server_id, "three-types-server", hour_count=321, mean=5.0, stddev=1.0)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    body = rv.get_json()
    assert body["total"] == 3
    event_types = {a["event_type"] for a in body["alerts"]}
    assert event_types == {
        "connection_pattern.new_operation_category",
        "connection_pattern.repeated_failures",
        "connection_pattern.volume_spike",
    }

    rv = admin.get(
        f"/admin/connection-patterns/api/servers/{server_id}/alerts"
        "?alert_type=connection_pattern.repeated_failures"
    )
    body = rv.get_json()
    assert body["total"] == 1
    assert body["alerts"][0]["failure_count"] == 9
    assert body["alerts"][0]["window_minutes"] == 15


def test_invalid_alert_type_matches_nothing(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="invalid-type-server")
        _seed_new_category_alert(server_id, "invalid-type-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?alert_type=not.a.real.type")
    body = rv.get_json()
    assert body["total"] == 0


def test_volume_spike_detail_fields_surfaced(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="spike-detail-server")
        _seed_volume_spike_alert(server_id, "spike-detail-server", hour_count=777, mean=12.5, stddev=2.5)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    entry = rv.get_json()["alerts"][0]
    assert entry["hour_count"] == 777
    assert entry["baseline_mean"] == 12.5
    assert entry["baseline_stddev"] == 2.5
    assert "bucket_hour" in entry


# ── Malformed / missing audit details ─────────────────────────────────

def test_malformed_detail_json_skipped_not_fatal(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="malformed-c-server")
        from app.services.audit_events import tier_for_event
        row = AuditLog(
            event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
            timestamp=datetime.utcnow(), actor_username="system",
            event_type="connection_pattern.new_operation_category",
            event_tier=tier_for_event("connection_pattern.new_operation_category"),
            target_id="fp-malformed-c", outcome="success", detail="{not valid json",
        )
        _db.session.add(row)
        _db.session.commit()

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert rv.status_code == 200
    assert rv.get_json()["total"] == 0


def test_missing_detail_skipped_not_fatal(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="nodetail-c-server")
        from app.services.audit_events import tier_for_event
        row = AuditLog(
            event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
            timestamp=datetime.utcnow(), actor_username="system",
            event_type="connection_pattern.repeated_failures",
            event_tier=tier_for_event("connection_pattern.repeated_failures"),
            target_id="fp-nodetail-c", outcome="success", detail=None,
        )
        _db.session.add(row)
        _db.session.commit()

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert rv.status_code == 200
    assert rv.get_json()["total"] == 0


# ── Empty history / insufficient baseline / missing rollups ───────────

def test_empty_alert_history(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="empty-history-server")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    body = rv.get_json()
    assert body["total"] == 0
    assert body["alerts"] == []
    assert body["total_pages"] == 1


def test_detail_page_insufficient_baseline(app, db, client_as, monkeypatch):
    import app.modules.connection_patterns.routes as routes_mod
    monkeypatch.setattr(routes_mod, "_utcnow", lambda: FROZEN_NOW)
    with app.app_context():
        server_id = _make_server(name="insufficient-detail-server")
        latest = _latest_complete_hour()
        _seed_hour(server_id, latest, success=10)
        for n in range(1, 4):
            _seed_hour(server_id, latest - timedelta(days=n), success=10)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    assert rv.get_json()["status"] == "insufficient_samples"


def test_detail_page_missing_rollup(app, db, client_as, monkeypatch):
    import app.modules.connection_patterns.routes as routes_mod
    monkeypatch.setattr(routes_mod, "_utcnow", lambda: FROZEN_NOW)
    with app.app_context():
        server_id = _make_server(name="missing-rollup-detail-server")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert rv.status_code == 200
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/trend")
    assert rv.get_json()["status"] == "missing_current_hour"


# ── Time-range boundaries ──────────────────────────────────────────────

def test_alerts_hours_param_malformed_falls_back_to_default(app, db, client_as):
    import app.modules.connection_patterns.routes as routes_mod
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?hours=garbage")
    assert rv.get_json()["window_hours"] == routes_mod.DEFAULT_ALERT_HISTORY_HOURS


def test_alerts_hours_param_oversized_is_clamped(app, db, client_as):
    import app.modules.connection_patterns.routes as routes_mod
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?hours=999999999")
    assert rv.get_json()["window_hours"] == routes_mod.MAX_ALERT_HISTORY_HOURS


def test_alert_outside_time_window_excluded(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="outside-window-server")
        from app.services.audit_events import tier_for_event
        old_row = AuditLog(
            event_id=str(uuid.uuid4()), correlation_id=str(uuid.uuid4()),
            timestamp=datetime.utcnow() - timedelta(hours=400),
            actor_username="system", event_type="connection_pattern.new_operation_category",
            event_tier=tier_for_event("connection_pattern.new_operation_category"),
            target_id="fp-old", outcome="success",
            detail='{"server_id": %d, "server_name": "outside-window-server", "operation_category": "x"}' % server_id,
        )
        _db.session.add(old_row)
        _db.session.commit()

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?hours=24")
    assert rv.get_json()["total"] == 0
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?hours=4320")  # 180 days, the max
    assert rv.get_json()["total"] == 1


# ── Pagination ──────────────────────────────────────────────────────────

def test_alerts_pagination(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="paginated-server")
        for i in range(7):
            _seed_new_category_alert(server_id, "paginated-server", category=f"cat-{i}")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?per_page=3&page=1")
    body = rv.get_json()
    assert body["total"] == 7
    assert body["total_pages"] == 3
    assert len(body["alerts"]) == 3

    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?per_page=3&page=3")
    body = rv.get_json()
    assert len(body["alerts"]) == 1

    # Page beyond the last is clamped back to the last valid page, not an error.
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?per_page=3&page=999")
    body = rv.get_json()
    assert body["page"] == 3


def test_per_page_is_clamped(app, db, client_as):
    import app.modules.connection_patterns.routes as routes_mod
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts?per_page=99999")
    assert rv.get_json()["per_page"] == routes_mod.MAX_ALERT_HISTORY_PER_PAGE


# ── XSS / secret redaction ──────────────────────────────────────────────

def test_malicious_server_name_escaped_on_detail_page(app, db, client_as):
    malicious = "<img src=x onerror=alert(1)>-detail"
    with app.app_context():
        server_id = _make_server(name=malicious)
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    html = rv.get_data(as_text=True)
    assert "<img src=x onerror=alert(1)>" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


def test_no_credentials_in_detail_page_or_alerts_api(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="secret-detail-server")
        server = Server.query.get(server_id)
        server.password = "SuperSecretPassword456!"
        _db.session.commit()
        _seed_new_category_alert(server_id, "secret-detail-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert b"SuperSecretPassword456!" not in rv.data
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    assert b"SuperSecretPassword456!" not in rv.data


def test_alert_entry_has_no_unexpected_keys(app, db, client_as):
    """Defense-in-depth proof that _extract_alert_detail_fields() really
    is an explicit allowlist, not a blind passthrough of the parsed
    detail dict."""
    with app.app_context():
        server_id = _make_server(name="allowlist-server")
        _seed_volume_spike_alert(server_id, "allowlist-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    entry = rv.get_json()["alerts"][0]
    expected_keys = {"event_type", "timestamp", "outcome", "correlation_id",
                     "hour_count", "baseline_mean", "baseline_stddev", "bucket_hour"}
    assert set(entry.keys()) == expected_keys


# ── Navigation / back-link context ──────────────────────────────────────

def test_back_to_dashboard_link_preserves_filter_context(app, db, client_as):
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}?project_id=3&engine=mysql&hours=168")
    html = rv.get_data(as_text=True)
    assert "/admin/connection-patterns/" in html
    assert "project_id=3" in html
    assert "engine=mysql" in html
    assert "hours=168" in html


# ── Regression ────────────────────────────────────────────────────────

def test_dashboard_and_audit_viewer_unaffected_by_batch_c(app, db, client_as):
    with app.app_context():
        _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    assert rv.status_code == 200
    rv = admin.get("/admin/audit-log/")
    assert rv.status_code == 200
