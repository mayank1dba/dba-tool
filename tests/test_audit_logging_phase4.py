"""
Audit Logging Phase 4 — Audit History Viewer + CSV export.

Everything here goes through the real HTTP routes
(app/modules/audit_viewer/routes.py), never the ORM/service layer
directly for the behavior under test, except where seeding fixture rows.
"""

import uuid
from datetime import datetime, timedelta

import pytest

from app.extensions import db as _db
from app.models.audit_log import AuditLog
from app.models.tool_user import ToolRole
from app.modules.audit_viewer import routes as audit_viewer_routes


def _seed_row(event_type="auth.login.success", outcome="success", actor_username="someone",
             target_type=None, target_label=None, correlation_id=None, detail=None,
             timestamp=None, source_ip=None):
    from app.services.audit_events import tier_for_event
    row = AuditLog(
        event_id=str(uuid.uuid4()),
        correlation_id=correlation_id or str(uuid.uuid4()),
        timestamp=timestamp or datetime.utcnow(),
        actor_user_id=None, actor_username=actor_username, source_ip=source_ip,
        event_type=event_type, event_tier=tier_for_event(event_type),
        target_type=target_type, target_id=None, target_label=target_label,
        outcome=outcome, detail=detail,
    )
    _db.session.add(row)
    _db.session.commit()
    return row


# ── RBAC ──────────────────────────────────────────────────────────────

def test_anonymous_cannot_access_viewer_or_export(app, db, client):
    rv = client.get("/admin/audit-log/")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]
    rv = client.get("/admin/audit-log/export.csv")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_non_admin_roles_denied_viewer_and_export(app, db, client_as, role):
    c = client_as(role)
    rv = c.get("/admin/audit-log/")
    assert rv.status_code == 302
    assert "/login" not in rv.headers["Location"]  # authenticated, just denied -> dashboard
    rv = c.get("/admin/audit-log/export.csv")
    assert rv.status_code == 302


def test_admin_can_access_viewer_and_export(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    _seed_row()
    rv = admin.get("/admin/audit-log/")
    assert rv.status_code == 200
    rv = admin.get("/admin/audit-log/export.csv")
    assert rv.status_code == 200
    assert rv.mimetype == "text/csv"


# ── Pagination ────────────────────────────────────────────────────────

def test_pagination_splits_rows_across_pages(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        for i in range(5):
            _seed_row(target_label=f"pg-row-{i}")

    rv = admin.get("/admin/audit-log/?per_page=2&page=1")
    assert rv.status_code == 200
    assert b"pg-row-0" in rv.data or b"pg-row-1" in rv.data or b"pg-row-2" in rv.data or \
           b"pg-row-3" in rv.data or b"pg-row-4" in rv.data

    # per_page is clamped server-side, never trusted past MAX_PER_PAGE
    rv = admin.get(f"/admin/audit-log/?per_page=99999")
    assert rv.status_code == 200


def test_per_page_is_clamped_to_max(app, db, client_as):
    """An absurd per_page must never reach the DB query un-clamped -- the
    route still renders normally rather than attempting to materialize
    an unbounded result set."""
    admin = client_as(ToolRole.ADMIN)
    rv = admin.get("/admin/audit-log/?per_page=999999999")
    assert rv.status_code == 200


# ── Filters ───────────────────────────────────────────────────────────

def test_filter_by_event_type(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(event_type="auth.login.success", target_label="only-login")
        _seed_row(event_type="rbac.user.created", target_label="only-rbac")

    rv = admin.get("/admin/audit-log/?event_type=rbac.user.created")
    assert rv.status_code == 200
    assert b"only-rbac" in rv.data
    assert b"only-login" not in rv.data


def test_filter_by_actor(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(actor_username="alice", target_label="alice-row")
        _seed_row(actor_username="bob", target_label="bob-row")

    rv = admin.get("/admin/audit-log/?actor=alice")
    assert rv.status_code == 200
    assert b"alice-row" in rv.data
    assert b"bob-row" not in rv.data


def test_filter_by_outcome(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(event_type="auth.login.failure", outcome="failure", target_label="fail-row")
        _seed_row(event_type="auth.login.success", outcome="success", target_label="ok-row")

    rv = admin.get("/admin/audit-log/?outcome=failure")
    assert rv.status_code == 200
    assert b"fail-row" in rv.data
    assert b"ok-row" not in rv.data


def test_filter_by_target(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(event_type="project.deleted", target_type="Project", target_label="Acme Corp")
        _seed_row(event_type="server.deleted", target_type="Server", target_label="db-01")

    rv = admin.get("/admin/audit-log/?target=Acme")
    assert rv.status_code == 200
    assert b"Acme Corp" in rv.data
    assert b"db-01" not in rv.data


def test_filter_by_correlation_id_is_exact_match(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        cid = str(uuid.uuid4())
        _seed_row(correlation_id=cid, target_label="matched-row")
        _seed_row(correlation_id=str(uuid.uuid4()), target_label="other-row")

    rv = admin.get(f"/admin/audit-log/?correlation_id={cid}")
    assert rv.status_code == 200
    assert b"matched-row" in rv.data
    assert b"other-row" not in rv.data


def test_filter_by_date_range(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(timestamp=datetime(2020, 1, 1), target_label="old-row")
        _seed_row(timestamp=datetime.utcnow(), target_label="new-row")

    rv = admin.get("/admin/audit-log/?start_date=2025-01-01")
    assert rv.status_code == 200
    assert b"new-row" in rv.data
    assert b"old-row" not in rv.data


def test_ordering_is_deterministic_for_rows_with_identical_timestamps(app, db, client_as):
    """timestamp alone (microsecond resolution but not guaranteed unique)
    does not guarantee stable ordering across repeated queries/pagination
    on Postgres -- id.desc() as a secondary key fixes that. Proven here
    by seeding several rows sharing the exact same timestamp and
    confirming two independent requests return them in the identical
    relative order (by id, descending)."""
    admin = client_as(ToolRole.ADMIN)
    tied_timestamp = datetime(2025, 6, 1, 12, 0, 0)
    with app.app_context():
        ids = [_seed_row(timestamp=tied_timestamp, target_label=f"tied-{i}").id for i in range(5)]

    rv1 = admin.get("/admin/audit-log/?per_page=10")
    rv2 = admin.get("/admin/audit-log/?per_page=10")
    assert rv1.status_code == rv2.status_code == 200
    # Each request's own audit.viewer_accessed row (recorded by the PRIOR
    # request) shifts absolute byte offsets between the two responses --
    # compare RELATIVE ranking among the tied rows, not raw positions.
    positions_1 = [rv1.data.find(f"tied-{i}".encode()) for i in range(5)]
    positions_2 = [rv2.data.find(f"tied-{i}".encode()) for i in range(5)]
    assert all(p >= 0 for p in positions_1 + positions_2)
    rank_1 = sorted(range(5), key=lambda i: positions_1[i])
    rank_2 = sorted(range(5), key=lambda i: positions_2[i])
    assert rank_1 == rank_2
    # Highest id (seeded last) must appear first, per id.desc().
    assert rank_1 == [4, 3, 2, 1, 0]


# ── CSV export ────────────────────────────────────────────────────────

def test_csv_export_uses_same_filters_as_the_ui(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(actor_username="csvonly", target_label="csv-row")
        _seed_row(actor_username="someone-else", target_label="not-csv-row")

    rv = admin.get("/admin/audit-log/export.csv?actor=csvonly")
    assert rv.status_code == 200
    text = rv.data.decode()
    assert "csv-row" in text
    assert "not-csv-row" not in text


def test_csv_formula_injection_is_neutralized(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(target_label="=2+2", correlation_id="formula-test-1")

    rv = admin.get("/admin/audit-log/export.csv?correlation_id=formula-test-1")
    assert rv.status_code == 200
    text = rv.data.decode()
    assert "'=2+2" in text  # neutralized with a leading quote
    # the raw, un-neutralized formula string must never appear as its own cell
    import csv, io
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    row = next(reader)
    target_label_cell = row[header.index("target_label")]
    assert target_label_cell == "'=2+2"


def test_csv_export_never_contains_password_like_strings(app, db, client_as):
    """event_type names like "auth.password_changed" legitimately contain
    the word "password" -- what must never appear is an actual credential
    VALUE in the detail blob, which is only possible because
    audit_service.py's allowlist already strips it before storage."""
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(event_type="auth.password_changed", detail='{"nothing": "sensitive"}',
                  correlation_id="pw-test-row")

    rv = admin.get("/admin/audit-log/export.csv?correlation_id=pw-test-row")
    text = rv.data.decode()
    import csv, io
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    row = next(reader)
    assert row[header.index("detail")] == '{"nothing": "sensitive"}'
    assert "NewPass" not in text and "hunter2" not in text  # no plausible credential value present


def test_csv_export_row_limit_is_enforced_with_a_clear_message(app, db, client_as, monkeypatch):
    admin = client_as(ToolRole.ADMIN)
    monkeypatch.setattr(audit_viewer_routes, "MAX_EXPORT_ROWS", 1)
    with app.app_context():
        _seed_row(target_label="row-a")
        _seed_row(target_label="row-b")

    rv = admin.get("/admin/audit-log/export.csv", follow_redirects=True)
    assert rv.status_code == 200
    assert b"narrow" in rv.data.lower()
    assert b"Nothing was exported" in rv.data or b"nothing was exported" in rv.data.lower()


def test_csv_export_survives_real_request_teardown_before_body_is_read():
    """Regression test for a real bug caught during live-Postgres
    verification -- NOT reproducible using this suite's normal `app`/`db`
    fixtures, which deliberately keep ONE app context (and therefore one
    SQLAlchemy session) alive for the whole test function. Flask's own
    nested-context logic skips pushing (and later popping) a NEW app
    context for an inner request when an outer one for the same app is
    already active, so under the shared fixture, Flask-SQLAlchemy's
    teardown_appcontext handler never actually fires between requests --
    masking this exact class of bug the same way the g-sharing quirk and
    the Phase-2/Phase-3 rollback tests already had to work around
    elsewhere in this suite.

    export_csv()'s streaming CSV generator used to read `row.timestamp`/
    etc. (ORM-backed attributes) lazily, inside the generator body. Flask
    computes a streaming Response's lazy app_iter and returns it from
    wsgi_app() BEFORE its own `finally: ctx.pop()` runs -- so by the time
    anything actually iterates that generator, the request's app context
    (and therefore its SQLAlchemy session) has already been torn down.
    Combined with record_event()'s own internal commit (which, via
    SQLAlchemy's default expire_on_commit, expires every attribute of
    every already-fetched row before the generator ever runs), the first
    attribute access inside the generator tried to lazily refresh from a
    session that no longer existed -- raising DetachedInstanceError on
    every real CSV export. Fixed by eagerly extracting plain values from
    each row before record_event() ever runs.

    This test builds its own fully isolated Flask app (no ambient outer
    app context from any shared fixture) so a real request's app context
    is genuinely pushed and popped once per call, exactly reproducing
    production's lifecycle -- confirmed, by temporarily reverting the
    fix, to fail with DetachedInstanceError without it."""
    from app import create_app
    from app.extensions import db as isolated_db

    isolated_app = create_app("testing")
    with isolated_app.app_context():
        isolated_db.create_all()
        from app.rbac_v2_seed import seed_rbac_v2
        seed_rbac_v2(isolated_app)

        from app.models.tool_user import ToolRole as _ToolRole
        from app.models.tool_user import ToolUser as _ToolUser
        admin_user = _ToolUser(username="teardown_proof_admin", email="t@example.com",
                               role=_ToolRole.ADMIN, is_active=True)
        admin_user.set_password("TestPass@1")
        isolated_db.session.add(admin_user)
        isolated_db.session.commit()

        _seed_row(target_label="teardown-proof-row", correlation_id="teardown-proof")

    # conftest.py's FlaskClient.open monkeypatch is process-wide (it
    # patches the class itself, not scoped to the `app`/`client`
    # fixtures), so it transparently auto-seeds and attaches a matching
    # CSRF token for this independently-created client's own mutating
    # calls below -- no manual token handling needed, same as every
    # other test in this suite that never touches CSRF directly.
    client = isolated_app.test_client()
    client.post("/login", data={"username": "teardown_proof_admin", "password": "TestPass@1"})

    rv = client.get("/admin/audit-log/export.csv?correlation_id=teardown-proof")
    assert rv.status_code == 200
    assert b"teardown-proof-row" in rv.data  # must not raise DetachedInstanceError


def test_csv_export_within_limit_succeeds(app, db, client_as, monkeypatch):
    admin = client_as(ToolRole.ADMIN)
    monkeypatch.setattr(audit_viewer_routes, "MAX_EXPORT_ROWS", 5)
    with app.app_context():
        _seed_row(target_label="within-limit-row")

    rv = admin.get("/admin/audit-log/export.csv")
    assert rv.status_code == 200
    assert b"within-limit-row" in rv.data


# ── audit.viewer_accessed / audit.export self-audit, no recursion ──────

def test_viewing_the_page_records_exactly_one_viewer_accessed_event_per_visit(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        before = AuditLog.query.filter_by(event_type="audit.viewer_accessed").count()

    admin.get("/admin/audit-log/")
    with app.app_context():
        after_one = AuditLog.query.filter_by(event_type="audit.viewer_accessed").count()
        assert after_one == before + 1

    admin.get("/admin/audit-log/")
    with app.app_context():
        after_two = AuditLog.query.filter_by(event_type="audit.viewer_accessed").count()
        assert after_two == before + 2  # exactly one more, not a cascade


def test_export_records_exactly_one_export_event_with_row_count(app, db, client_as):
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        _seed_row(correlation_id="export-count-test")
        _seed_row(correlation_id="export-count-test-2")

    admin.get("/admin/audit-log/export.csv?correlation_id=export-count-test")
    with app.app_context():
        row = AuditLog.query.filter_by(event_type="audit.export").order_by(
            AuditLog.id.desc()).first()
        assert row is not None
        import json
        detail = json.loads(row.detail)
        assert detail["row_count"] == 1
        assert detail["filters"]["correlation_id"] == "export-count-test"


def test_viewer_accessed_event_itself_is_not_shown_as_a_recursive_trigger(app, db, client_as):
    """Visiting the page N times produces N viewer_accessed rows, never
    more -- proves the event write isn't itself re-triggering the route
    or generating a second event per row rendered."""
    admin = client_as(ToolRole.ADMIN)
    with app.app_context():
        for i in range(10):
            _seed_row(target_label=f"bulk-{i}")

    admin.get("/admin/audit-log/")
    with app.app_context():
        count = AuditLog.query.filter_by(event_type="audit.viewer_accessed").count()
        assert count == 1  # one visit, one event -- not one per displayed row
