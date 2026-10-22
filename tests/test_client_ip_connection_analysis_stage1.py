"""
Client IP Connection Analysis — Stage 1 (on-demand snapshot persistence
only; Stage 2 background sampling is not implemented and not under test
here).

Covers: model constraints, self-connection exclusion (pure, per-engine),
persistence never breaking the existing Health -> Connections response,
duplicate-request/aggregation behavior, RBAC for the new connection_ip.view
permission, sparse-sampling/insufficient-samples handling, top-N ranking
vs. disappeared-IP correctness (the core bug this design was built to
avoid), and retention cleanup. No test here opens a real connection to
any database other than this suite's own in-memory SQLite inventory DB.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.extensions import db as _db
from app.models.client_ip_pattern import (
    ClientIpConnectionSample,
    ClientIpHourlyStat,
    ClientIpKnown,
    ClientIpSampleRun,
)
from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole
from app.models.tool_user import ToolRole


def _make_server(db, db_type=DatabaseType.MYSQL, name_suffix="", port=39999):
    project = Project(name=f"CIP {db_type.value}{name_suffix}")
    db.session.add(project)
    db.session.commit()
    server = Server(
        project_id=project.id, name=f"{db_type.value}-cip{name_suffix}",
        environment=Environment.PRODUCTION, db_type=db_type, role=ServerRole.PRIMARY,
        hostname="127.0.0.1", port=port, username="nobody",
    )
    server.password = "irrelevant"
    db.session.add(server)
    db.session.commit()
    return server


def _utcnow():
    from datetime import timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Models: constraints, cascade ────────────────────────────────────────

def test_client_ip_hourly_stat_unique_constraint(app, db):
    with app.app_context():
        server = _make_server(db)
        hour = _utcnow().replace(minute=0, second=0, microsecond=0)
        db.session.add(ClientIpHourlyStat(
            server_id=server.id, hour_start=hour, client_ip="10.0.0.1",
            max_observed_connections=1, total_observed_connections=1, sample_count=1))
        db.session.commit()
        db.session.add(ClientIpHourlyStat(
            server_id=server.id, hour_start=hour, client_ip="10.0.0.1",
            max_observed_connections=2, total_observed_connections=2, sample_count=1))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_client_ip_known_unique_constraint(app, db):
    with app.app_context():
        server = _make_server(db, name_suffix="-known")
        now = _utcnow()
        db.session.add(ClientIpKnown(server_id=server.id, client_ip="10.0.0.5",
                                     first_seen_at=now, last_seen_at=now))
        db.session.commit()
        db.session.add(ClientIpKnown(server_id=server.id, client_ip="10.0.0.5",
                                     first_seen_at=now, last_seen_at=now))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_client_ip_connection_sample_unique_constraint(app, db):
    with app.app_context():
        server = _make_server(db, name_suffix="-sample")
        now = _utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)
        run = ClientIpSampleRun(server_id=server.id, sampled_at=now, hour_start=hour,
                                engine="mysql", status="success_with_ips")
        db.session.add(run)
        db.session.flush()
        db.session.add(ClientIpConnectionSample(
            run_id=run.id, server_id=server.id, sampled_at=now, hour_start=hour,
            client_ip="10.0.0.9", observed_connections=1))
        db.session.commit()
        db.session.add(ClientIpConnectionSample(
            run_id=run.id, server_id=server.id, sampled_at=now, hour_start=hour,
            client_ip="10.0.0.9", observed_connections=3))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_all_four_tables_declare_on_delete_cascade_to_servers():
    """SQLite does not enforce foreign keys at all unless a pragma this
    app never sets (same note as every other FK in this codebase, e.g.
    test_connection_rollup_phase6c_batch1.py's own
    test_server_fk_is_declared_on_delete_cascade) -- a real cascade-on-
    delete is a live-Postgres-only concern. This confirms the DDL itself
    declares CASCADE, at the DDL-compile level, for all four new tables'
    server_id FK."""
    for model in (ClientIpSampleRun, ClientIpConnectionSample, ClientIpHourlyStat, ClientIpKnown):
        fk = next(iter(model.__table__.c.server_id.foreign_keys))
        assert fk.ondelete == "CASCADE", f"{model.__name__}.server_id must be ON DELETE CASCADE"


# ── Self-connection exclusion (pure, no I/O) ───────────────────────────

def test_mysql_self_connection_identified_but_live_result_unchanged():
    """self_ip is captured for the PERSISTENCE layer to exclude later
    (see client_ip_capture.py) -- the live result returned to the
    existing Health -> Connections page is deliberately left completely
    unaffected, exact_ip included, matching this module's own docstring."""
    from app.modules.health.connections import _build_mysql_result
    rows = [
        {"id": 101, "user": "dba_tool_app", "host": "10.9.9.9:55123", "command": "Query", "db": None, "state": None},
        {"id": 202, "user": "appuser", "host": "172.16.0.5:40111", "command": "Sleep", "db": "prod", "state": None},
    ]
    result = _build_mysql_result(rows, my_connection_id=101)
    assert result["self_ip"] == "10.9.9.9"
    ips = [e["ip"] for e in result["exact_ip"]]
    assert "10.9.9.9" in ips  # existing live display is unchanged
    assert "172.16.0.5" in ips
    assert result["total"] == 2
    assert result["external"] == 2


def test_mysql_self_id_unavailable_excludes_nothing():
    from app.modules.health.connections import _build_mysql_result
    rows = [
        {"id": 202, "user": "appuser", "host": "172.16.0.5:40111", "command": "Sleep", "db": "prod", "state": None},
    ]
    result = _build_mysql_result(rows, my_connection_id=None)
    assert result["self_ip"] is None
    assert [e["ip"] for e in result["exact_ip"]] == ["172.16.0.5"]


def test_pg_self_connection_identified_but_live_result_unchanged():
    from app.modules.health.connections import _build_pg_result
    rows = [
        {"pid": 555, "usename": "dba_tool_app", "ip": "10.9.9.9", "state": "active", "app": "dba_tool"},
        {"pid": 777, "usename": "appuser", "ip": "172.16.0.5", "state": "idle", "app": "myapp"},
    ]
    result = _build_pg_result(rows, my_pid=555)
    assert result["self_ip"] == "10.9.9.9"
    ips = [e["ip"] for e in result["exact_ip"]]
    assert "10.9.9.9" in ips
    assert "172.16.0.5" in ips


def test_mongo_self_connection_identified_but_live_result_unchanged():
    from app.modules.health.connections import _build_mongo_result
    ops = [
        {"desc": "conn1", "client": "10.9.9.9:60000", "appName": "dba_tool",
         "effectiveUsers": [{"user": "dba_tool_app"}], "active": True},
        {"desc": "conn2", "client": "172.16.0.5:40111", "appName": "myapp",
         "effectiveUsers": [{"user": "appuser"}], "active": False},
    ]
    result = _build_mongo_result(ops, my_client_addr="10.9.9.9:60000")
    assert result["self_ip"] == "10.9.9.9"
    ips = [e["ip"] for e in result["exact_ip"]]
    assert "10.9.9.9" in ips
    assert "172.16.0.5" in ips


def test_empty_result_shape_includes_self_ip_key():
    from app.modules.health.connections import _empty
    result = _empty("boom")
    assert result["self_ip"] is None
    assert result["ok"] is False


# ── Persistence: never breaks the existing response ────────────────────

def test_connections_api_response_unchanged_on_unreachable_server(app, db, authed_client):
    """Regression: the existing /health/api/connections/<id> contract
    (ok: False for an unreachable server) must be byte-for-byte the same
    set of top-level keys/values as before Stage 1 persistence was added,
    PLUS the new additive self_ip key."""
    server = _make_server(db, name_suffix="-regress")
    rv = authed_client.get(f"/health/api/connections/{server.id}")
    assert rv.status_code == 200
    data = rv.get_json()
    assert data["ok"] is False
    assert data["total"] == 0 and data["internal"] == 0 and data["external"] == 0
    assert data["exact_ip"] == [] and data["by_user"] == [] and data["by_state"] == []
    assert data["self_ip"] is None

    with app.app_context():
        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run is not None
        assert run.status == "failed"
        assert run.error_category == "connection_detail_view_failed"
        # No raw driver/exception text persisted into the new table.
        assert run.ip_count == 0


def test_persistence_failure_never_breaks_the_response(app, db, authed_client, monkeypatch):
    """Simulate the persistence layer itself failing (e.g. a dead
    inventory DB) -- the existing API response must still come back
    completely normally."""
    import app.services.client_ip_capture as capture_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated inventory DB failure")

    monkeypatch.setattr(capture_mod, "get_app_instance_id", _boom)

    server = _make_server(db, name_suffix="-persist-fail")
    rv = authed_client.get(f"/health/api/connections/{server.id}")
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is False  # unchanged existing behavior

    with app.app_context():
        # The failed run attempt must not have left a half-written row
        # behind, since _record()'s exception happens before the run row
        # is even constructed, and record_client_ip_snapshot() rolls back
        # on any failure.
        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 0


def test_record_snapshot_success_with_ips_direct(app, db):
    """Direct unit test of the persistence service against a hand-built
    result dict (mirrors the "test the success path without mocking the
    driver" approach this suite already uses elsewhere) -- creates the
    run, samples, hourly rollup, and known-IP rows, excluding self_ip."""
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, name_suffix="-direct-success")
        result = {
            "ok": True, "message": "ok",
            "total": 3, "internal": 0, "external": 3,
            "exact_ip": [
                {"ip": "172.16.0.5", "count": 5},
                {"ip": "172.16.0.6", "count": 1},
            ],
            "self_ip": "10.9.9.9",
        }
        record_client_ip_snapshot(server, "mysql", result, triggered_by_user_id=None)

        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run.status == "success_with_ips"
        assert run.ip_count == 2
        assert run.total_observed_connections == 6

        samples = ClientIpConnectionSample.query.filter_by(server_id=server.id).all()
        assert {s.client_ip for s in samples} == {"172.16.0.5", "172.16.0.6"}

        hourly = ClientIpHourlyStat.query.filter_by(
            server_id=server.id, client_ip="172.16.0.5").first()
        assert hourly.max_observed_connections == 5
        assert hourly.total_observed_connections == 5
        assert hourly.sample_count == 1

        known = ClientIpKnown.query.filter_by(server_id=server.id, client_ip="172.16.0.5").first()
        assert known is not None
        assert known.first_seen_at == known.last_seen_at


def test_record_snapshot_excludes_self_ip(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, name_suffix="-exclude-self")
        result = {
            "ok": True, "exact_ip": [{"ip": "10.9.9.9", "count": 1}],
            "self_ip": "10.9.9.9",
        }
        record_client_ip_snapshot(server, "mysql", result)

        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run.status == "success_empty"  # every entry was self, so nothing real remains
        assert run.ip_count == 0
        assert ClientIpConnectionSample.query.filter_by(server_id=server.id).count() == 0
        assert ClientIpKnown.query.filter_by(server_id=server.id).count() == 0


def test_record_snapshot_success_empty(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, name_suffix="-empty")
        result = {"ok": True, "exact_ip": [], "self_ip": None}
        record_client_ip_snapshot(server, "postgresql", result)

        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run.status == "success_empty"
        assert run.ip_count == 0


def test_record_snapshot_failed(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, name_suffix="-failed")
        result = {"ok": False, "message": "connection refused: real-driver-text-should-not-persist"}
        record_client_ip_snapshot(server, "mongodb", result)

        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run.status == "failed"
        assert run.error_category == "connection_detail_view_failed"
        assert "real-driver-text-should-not-persist" not in (run.error_category or "")


def test_record_snapshot_mongo_partial_on_serverstatus_disagreement(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, db_type=DatabaseType.MONGODB, name_suffix="-partial")
        result = {
            "ok": True,
            "exact_ip": [{"ip": "172.16.0.5", "count": 2}],
            "self_ip": None,
            "total": 2,
            "server_status_current": 50,  # wildly disagrees with observed total=2
        }
        record_client_ip_snapshot(server, "mongodb", result)
        run = ClientIpSampleRun.query.filter_by(server_id=server.id).first()
        assert run.status == "partial"


# ── Duplicate / concurrent requests, hourly aggregation ────────────────

def test_two_on_demand_samples_in_same_hour_aggregate_correctly(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot

    with app.app_context():
        server = _make_server(db, name_suffix="-agg")
        record_client_ip_snapshot(server, "mysql",
                                  {"ok": True, "exact_ip": [{"ip": "172.16.0.5", "count": 3}], "self_ip": None})
        record_client_ip_snapshot(server, "mysql",
                                  {"ok": True, "exact_ip": [{"ip": "172.16.0.5", "count": 7}], "self_ip": None})

        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 2
        assert ClientIpConnectionSample.query.filter_by(
            server_id=server.id, client_ip="172.16.0.5").count() == 2

        hourly = ClientIpHourlyStat.query.filter_by(
            server_id=server.id, client_ip="172.16.0.5").first()
        assert hourly.sample_count == 2
        assert hourly.max_observed_connections == 7
        assert hourly.total_observed_connections == 10  # 3 + 7, never double-counted

        known = ClientIpKnown.query.filter_by(server_id=server.id, client_ip="172.16.0.5").first()
        assert known.first_seen_at < known.last_seen_at or known.first_seen_at == known.last_seen_at


def test_duplicate_raw_sample_row_never_raised_up_to_caller(app, db, monkeypatch):
    """Forces the exact unique-constraint collision the schema protects
    against and confirms record_client_ip_snapshot() swallows it rather
    than propagating an IntegrityError."""
    from app.services.client_ip_capture import record_client_ip_snapshot
    import app.services.client_ip_capture as capture_mod

    with app.app_context():
        server = _make_server(db, name_suffix="-dup")
        fixed_now = _utcnow()
        monkeypatch.setattr(capture_mod, "_utcnow", lambda: fixed_now)

        result = {"ok": True, "exact_ip": [{"ip": "172.16.0.5", "count": 1}], "self_ip": None}
        record_client_ip_snapshot(server, "mysql", result)
        # Second call with the SAME frozen timestamp hits the exact
        # (server_id, sampled_at, client_ip) unique constraint.
        record_client_ip_snapshot(server, "mysql", result)  # must not raise

        # Exactly one raw sample row survives (the drill-down log is
        # correctly deduplicated on the exact collision) -- but, unlike
        # an earlier draft of this persistence layer, the SECOND call's
        # run-log row and its hourly/known-IP contribution are NOT lost:
        # only that one raw sample row's own SAVEPOINT was rolled back
        # (see _record()'s per-IP nested transaction), not the whole
        # snapshot. Verified in
        # test_hourly_stat_still_increments_when_raw_sample_collides
        # below.
        assert ClientIpConnectionSample.query.filter_by(
            server_id=server.id, client_ip="172.16.0.5").count() == 1
        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 2


def test_hourly_stat_still_increments_when_raw_sample_collides(app, db, monkeypatch):
    """The hourly rollup and known-IP tables are the real source of
    truth, not the raw per-snapshot drill-down log -- they must still be
    updated for an IP even on the rare tick where its raw sample row
    collides on the exact (server_id, sampled_at, client_ip) key."""
    from app.services.client_ip_capture import record_client_ip_snapshot
    import app.services.client_ip_capture as capture_mod

    with app.app_context():
        server = _make_server(db, name_suffix="-dup-hourly")
        fixed_now = _utcnow()
        monkeypatch.setattr(capture_mod, "_utcnow", lambda: fixed_now)

        result = {"ok": True, "exact_ip": [{"ip": "172.16.0.5", "count": 4}], "self_ip": None}
        record_client_ip_snapshot(server, "mysql", result)
        record_client_ip_snapshot(server, "mysql", result)

        hourly = ClientIpHourlyStat.query.filter_by(
            server_id=server.id, client_ip="172.16.0.5").first()
        # Both calls' contributions are reflected despite the second
        # call's raw sample row colliding -- 2 samples, 8 total observed.
        assert hourly.sample_count == 2
        assert hourly.total_observed_connections == 8
        assert hourly.max_observed_connections == 4


# ── RBAC: connection_ip.view ────────────────────────────────────────────

def test_connection_ip_permission_registered_and_not_granted_by_default(app):
    with app.app_context():
        from app.models.rbac import Permission, Role, RolePermission
        perm = Permission.query.filter_by(key="connection_ip.view").first()
        assert perm is not None

        for role_key in ("viewer", "readonly", "dba"):
            role = Role.query.filter_by(key=role_key).first()
            grant = RolePermission.query.filter_by(role_id=role.id, permission_id=perm.id).first()
            assert grant is None, f"connection_ip.view must not be auto-granted to {role_key}"


@pytest.mark.parametrize("role", [ToolRole.VIEWER, ToolRole.READONLY, ToolRole.DBA])
def test_client_ip_api_denied_for_roles_without_the_permission(app, db, client_as, role):
    server = _make_server(db, name_suffix=f"-rbac-{role.value}")
    client = client_as(role)
    rv = client.get(f"/admin/connection-patterns/api/servers/{server.id}/client-ips")
    assert rv.status_code in (302, 403)


def test_client_ip_api_allowed_for_admin(app, db, authed_client):
    server = _make_server(db, name_suffix="-rbac-admin")
    rv = authed_client.get(f"/admin/connection-patterns/api/servers/{server.id}/client-ips")
    assert rv.status_code == 200
    assert rv.get_json()["ok"] is True


def test_existing_health_view_route_unaffected_by_new_permission(app, db, client_as):
    """health.view-gated routes (the pre-existing Health -> Connections
    page/API) must still work exactly as before -- completely independent
    of connection_ip.view."""
    server = _make_server(db, name_suffix="-health-unaffected")
    client = client_as(ToolRole.VIEWER)
    rv = client.get(f"/health/api/connections/{server.id}")
    assert rv.status_code == 200  # viewer has health.view; unrelated to connection_ip.view


# ── Sparse sampling / insufficient samples ─────────────────────────────

def test_client_ips_api_reports_insufficient_samples_when_none_taken(app, db, authed_client):
    server = _make_server(db, name_suffix="-insufficient")
    rv = authed_client.get(f"/admin/connection-patterns/api/servers/{server.id}/client-ips")
    data = rv.get_json()
    assert data["ok"] is True
    assert data["coverage"]["insufficient_samples"] is True
    assert data["top_ips"] is None
    assert data["new_and_disappeared"] is None


def test_sample_coverage_reports_sparse_for_on_demand_only(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot
    from app.services.client_ip_query import get_sample_coverage

    with app.app_context():
        server = _make_server(db, name_suffix="-sparse")
        record_client_ip_snapshot(server, "mysql",
                                  {"ok": True, "exact_ip": [{"ip": "172.16.0.5", "count": 1}], "self_ip": None})
        coverage = get_sample_coverage(server.id, hours=24)
        assert coverage["sparse"] is True
        assert coverage["total_runs"] == 1
        assert coverage["insufficient_samples"] is False


# ── Top-N ranking vs. disappeared-IP correctness ───────────────────────

def test_ip_excluded_by_top_n_is_never_reported_disappeared(app, db):
    """The core correctness guarantee of the whole design: an IP that
    doesn't make the ranked top-N for display must never be reported as
    disappeared, because new/disappeared detection reads ClientIpKnown
    (never capped), not the capped top-N ranking."""
    from app.services.client_ip_query import get_new_and_disappeared_ips, get_top_ips

    with app.app_context():
        server = _make_server(db, name_suffix="-topn")
        now = _utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)

        # 55 distinct IPs this hour, all recently active -- more than the
        # default top_n of 50, so some will be ranked out of the display.
        for i in range(55):
            ip = f"10.1.0.{i}"
            _db.session.add(ClientIpHourlyStat(
                server_id=server.id, hour_start=hour, client_ip=ip,
                max_observed_connections=(i + 1), total_observed_connections=(i + 1),
                sample_count=1))
            _db.session.add(ClientIpKnown(
                server_id=server.id, client_ip=ip, first_seen_at=now - timedelta(days=5),
                last_seen_at=now))
        _db.session.commit()

        top = get_top_ips(server.id, hours=24, top_n=50)
        assert len(top["top_ips"]) == 50
        assert top["other_bucket"]["ip_count"] == 5
        ranked_ips = {e["ip"] for e in top["top_ips"]}
        overflow_ip = "10.1.0.0"  # lowest max_observed_connections => ranked last => in the overflow
        assert overflow_ip not in ranked_ips

        nd = get_new_and_disappeared_ips(server.id, hours=24)
        # Every one of the 55 IPs (including the one excluded from the
        # top-N display) was last_seen_at=now -- none are disappeared,
        # regardless of ranking.
        assert nd["disappeared_ips"] == []


def test_cold_start_reports_initial_baseline_not_new_ips(app, db):
    from app.services.client_ip_capture import record_client_ip_snapshot
    from app.services.client_ip_query import get_new_and_disappeared_ips

    with app.app_context():
        server = _make_server(db, name_suffix="-coldstart")
        record_client_ip_snapshot(server, "mysql", {
            "ok": True,
            "exact_ip": [{"ip": "172.16.0.5", "count": 1}, {"ip": "172.16.0.6", "count": 1}],
            "self_ip": None,
        })
        nd = get_new_and_disappeared_ips(server.id, hours=24)
        assert nd["is_cold_start"] is True
        assert nd["new_ips"] == []
        assert {e["ip"] for e in nd["initial_baseline_ips"]} == {"172.16.0.5", "172.16.0.6"}


def test_disappeared_ip_requires_prolonged_inactivity_not_a_single_gap(app, db):
    from app.services.client_ip_query import get_new_and_disappeared_ips

    with app.app_context():
        server = _make_server(db, name_suffix="-disappear")
        now = _utcnow()
        # Known for a while, but last seen only slightly before the
        # window -- must NOT be reported disappeared (dampens flapping
        # from a single missed on-demand check).
        _db.session.add(ClientIpKnown(
            server_id=server.id, client_ip="172.16.0.9",
            first_seen_at=now - timedelta(days=10), last_seen_at=now - timedelta(hours=30)))
        # Known for a while, genuinely silent far longer than the
        # disappeared-inactivity threshold (2x a 24h window = 48h).
        _db.session.add(ClientIpKnown(
            server_id=server.id, client_ip="172.16.0.10",
            first_seen_at=now - timedelta(days=10), last_seen_at=now - timedelta(days=10)))
        _db.session.commit()

        nd = get_new_and_disappeared_ips(server.id, hours=24)
        disappeared_ips = {e["ip"] for e in nd["disappeared_ips"]}
        assert "172.16.0.9" not in disappeared_ips
        assert "172.16.0.10" in disappeared_ips


def test_zero_baseline_never_produces_a_percentage(app, db):
    from app.services.client_ip_query import get_top_ips

    with app.app_context():
        server = _make_server(db, name_suffix="-zerobaseline")
        now = _utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)
        # Only a current-period row -- no prior-period row at all.
        _db.session.add(ClientIpHourlyStat(
            server_id=server.id, hour_start=hour, client_ip="172.16.0.5",
            max_observed_connections=4, total_observed_connections=4, sample_count=1))
        _db.session.commit()

        top = get_top_ips(server.id, hours=24)
        entry = top["top_ips"][0]
        assert entry["comparable"] is False
        assert entry["percent_change"] is None


# ── Retention cleanup ────────────────────────────────────────────────

def test_retention_cleanup_deletes_old_samples_and_rollups_but_not_known(app, db):
    from app.services.client_ip_retention import run_client_ip_retention_cleanup

    with app.app_context():
        server = _make_server(db, name_suffix="-retention")
        old = _utcnow() - timedelta(days=30)
        old_hour = old.replace(minute=0, second=0, microsecond=0)

        run = ClientIpSampleRun(server_id=server.id, sampled_at=old, hour_start=old_hour,
                                engine="mysql", status="success_with_ips")
        _db.session.add(run)
        _db.session.flush()
        _db.session.add(ClientIpConnectionSample(
            run_id=run.id, server_id=server.id, sampled_at=old, hour_start=old_hour,
            client_ip="172.16.0.5", observed_connections=1))
        _db.session.add(ClientIpHourlyStat(
            server_id=server.id, hour_start=old_hour, client_ip="172.16.0.5",
            max_observed_connections=1, total_observed_connections=1, sample_count=1))
        _db.session.add(ClientIpKnown(
            server_id=server.id, client_ip="172.16.0.5",
            first_seen_at=old, last_seen_at=old))
        _db.session.commit()

        result = run_client_ip_retention_cleanup(app, dry_run=False)
        assert result["ok"] is True

        assert ClientIpConnectionSample.query.filter_by(server_id=server.id).count() == 0
        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 0
        # Hourly rollup retention (45 days default) has NOT yet expired a
        # 30-day-old row -- only the 7-day sample retention has.
        assert ClientIpHourlyStat.query.filter_by(server_id=server.id).count() == 1
        # client_ip_known is never touched by this job, regardless of age.
        assert ClientIpKnown.query.filter_by(server_id=server.id).count() == 1


def test_retention_cleanup_dry_run_deletes_nothing(app, db):
    from app.services.client_ip_retention import run_client_ip_retention_cleanup

    with app.app_context():
        server = _make_server(db, name_suffix="-dryrun")
        old = _utcnow() - timedelta(days=30)
        old_hour = old.replace(minute=0, second=0, microsecond=0)
        run = ClientIpSampleRun(server_id=server.id, sampled_at=old, hour_start=old_hour,
                                engine="mysql", status="success_with_ips")
        _db.session.add(run)
        _db.session.commit()

        result = run_client_ip_retention_cleanup(app, dry_run=True)
        assert result["dry_run"] is True
        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 1


def test_retention_cleanup_invalid_config_aborts_without_deleting(app, db, monkeypatch):
    from app.services.client_ip_retention import run_client_ip_retention_cleanup

    with app.app_context():
        server = _make_server(db, name_suffix="-badconfig")
        old = _utcnow() - timedelta(days=30)
        old_hour = old.replace(minute=0, second=0, microsecond=0)
        run = ClientIpSampleRun(server_id=server.id, sampled_at=old, hour_start=old_hour,
                                engine="mysql", status="success_with_ips")
        _db.session.add(run)
        _db.session.commit()

        monkeypatch.setenv("CLIENT_IP_SAMPLE_RETENTION_DAYS", "not-a-number")
        result = run_client_ip_retention_cleanup(app, dry_run=False)
        assert result["ok"] is False
        assert ClientIpSampleRun.query.filter_by(server_id=server.id).count() == 1
