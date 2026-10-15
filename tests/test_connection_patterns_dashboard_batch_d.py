"""
Phase 6d Batch D — Dashboard Polish, Operational Reliability, Security
Hardening (app/modules/connection_patterns/routes.py's new
scanned_back_to field; app/templates/connection_patterns/index.html and
server_detail.html's accessibility/searchable-select additions).

Pure-JS behavior added/changed in this batch (gap-aware trend chart data,
explicit-UTC chart labels, the cross-page stale-response guard) is
verified separately via a Node-based unit script and a jsdom DOM
integration run — see the Batch D report for that evidence; this file
covers only what pytest can exercise directly: the backend API addition
and the server-rendered HTML.
"""
import uuid
from datetime import datetime, timedelta

from app.extensions import db as _db
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole
from app.services.audit_service import record_standalone_security_event


def _make_project(name=None):
    project = Project(name=name or f"CP Batch D Project {uuid.uuid4().hex[:8]}")
    _db.session.add(project)
    _db.session.commit()
    return project.id


def _make_server(project_id=None, name="cp-d-server", engine=DatabaseType.MYSQL):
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


def _seed_new_category_alert(server_id, server_name, when=None):
    row = record_standalone_security_event(
        "connection_pattern.new_operation_category", "success",
        actor_user_id=None, actor_username="system:test",
        target_type="Server", target_id=f"fp-{uuid.uuid4().hex[:8]}", target_label=server_name,
        correlation_id="test-correlation",
        detail_fields={"server_id": server_id, "server_name": server_name, "operation_category": "x"},
    )
    if when is not None and row is not None:
        row.timestamp = when
        _db.session.commit()
    return row


# ── scanned_back_to / truncation honesty (Task 4) ──────────────────────

def test_scanned_back_to_absent_when_not_truncated(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="no-truncation-server")
        _seed_new_category_alert(server_id, "no-truncation-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    body = rv.get_json()
    assert body["scan_truncated"] is False
    assert body["scanned_back_to"] is None


def test_scanned_back_to_set_when_truncated(app, db, client_as, monkeypatch):
    """Forces truncation with a tiny cap (monkeypatched) rather than
    seeding 20,000+ real rows -- exercises the exact same code path."""
    import app.modules.connection_patterns.routes as routes_mod
    monkeypatch.setattr(routes_mod, "ALERT_HISTORY_SCAN_ROW_LIMIT", 2)

    with app.app_context():
        server_id = _make_server(name="truncated-server")
        now = datetime.utcnow()
        _seed_new_category_alert(server_id, "truncated-server", when=now)
        _seed_new_category_alert(server_id, "truncated-server", when=now - timedelta(minutes=1))
        oldest = now - timedelta(minutes=2)
        _seed_new_category_alert(server_id, "truncated-server", when=oldest)

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    body = rv.get_json()
    assert body["scan_truncated"] is True
    assert body["scanned_back_to"] is not None
    # The oldest of the kept (post-cap) rows is the 2nd-newest seeded row,
    # NOT the 3rd (oldest) one -- that one was cut off by the cap, which
    # is exactly the scenario this field exists to make visible.
    scanned_back_to = datetime.fromisoformat(body["scanned_back_to"])
    assert scanned_back_to > oldest


def test_truncation_never_silently_claims_a_complete_total(app, db, client_as, monkeypatch):
    import app.modules.connection_patterns.routes as routes_mod
    monkeypatch.setattr(routes_mod, "ALERT_HISTORY_SCAN_ROW_LIMIT", 1)
    with app.app_context():
        server_id = _make_server(name="honesty-server")
        _seed_new_category_alert(server_id, "honesty-server")
        _seed_new_category_alert(server_id, "honesty-server")

    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts")
    body = rv.get_json()
    # total reflects only what was actually scanned (1), and the
    # truncation flag is set -- the API never claims "2 total, nothing
    # missing" when it only looked at 1 row.
    assert body["total"] == 1
    assert body["scan_truncated"] is True


# ── Accessibility (Task 2) ──────────────────────────────────────────────

def test_banners_have_role_alert(app, db, client_as):
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)

    rv = admin.get("/admin/connection-patterns/")
    html = rv.get_data(as_text=True)
    assert 'id="cp-monitoring-banner" class="dba-pmm-banner" style="display:none" role="alert"' in html
    assert 'id="cp-error-banner"' in html and 'role="alert"' in html

    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    html = rv.get_data(as_text=True)
    assert 'id="cpd-monitoring-banner" class="dba-pmm-banner" style="display:none" role="alert"' in html
    assert 'id="cpd-error-banner"' in html and 'role="alert"' in html


def test_alert_type_filter_has_aria_label(app, db, client_as):
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert b'aria-label="Filter alert history by detector type"' in rv.data


def test_detail_page_has_last_updated_element(app, db, client_as):
    with app.app_context():
        server_id = _make_server()
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get(f"/admin/connection-patterns/servers/{server_id}")
    assert b'id="cpd-last-updated"' in rv.data


# ── Searchable server select, conditional on fleet size (Task 2) ───────

def test_server_search_box_absent_for_small_fleet(app, db, client_as):
    with app.app_context():
        for i in range(5):
            _make_server(name=f"small-fleet-{i}")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    assert b'id="cp-server-search"' not in rv.data


def test_server_search_box_present_for_large_fleet(app, db, client_as):
    with app.app_context():
        for i in range(25):
            _make_server(name=f"large-fleet-{i}")
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/connection-patterns/")
    assert b'id="cp-server-search"' in rv.data
    assert b"Search 25 servers" in rv.data


# ── Regression ───────────────────────────────────────────────────────

def test_full_dashboard_detail_and_audit_viewer_still_work(app, db, client_as):
    with app.app_context():
        server_id = _make_server(name="batch-d-regression-server")
    admin = client_as(ToolRole.ADMIN)
    assert admin.get("/admin/connection-patterns/").status_code == 200
    assert admin.get(f"/admin/connection-patterns/servers/{server_id}").status_code == 200
    assert admin.get(f"/admin/connection-patterns/api/servers/{server_id}/alerts").status_code == 200
    assert admin.get("/admin/audit-log/").status_code == 200
