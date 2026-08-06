"""
Index Impact Tester — routes.

Orchestrates the full lifecycle of one Index Impact Test: Setup ->
POST /api/start spawns ONE background thread that runs run_phase('before')
-> create_index() -> run_phase('after') -> calculate_verdict() -> persists
the final verdict, in that order, updating LoadTestRun as it goes.

Multi-worker correctness: nothing about a run's live state lives only in
this process's memory — the same lesson log_manual and schema_diff already
learned the hard way (see their own module docstrings) applies here too.
A status poll or an abort request can land on a different gunicorn worker
than the one actually running the background thread, so both directions
go through the database, never in-process state:

  - Progress: before_results/after_results do double duty — while a
    phase is still running, they hold a transient
    {"_progress": {...}, "timeline": [...]} marker (written by
    LoadRunner._persist_progress every 5s); once that phase finishes,
    the field is overwritten with the FINAL PhaseResult.to_dict() (no
    "_progress" key). _phase_snapshot() below tells the two apart.
  - Abort: aborting just flips LoadTestRun.status to 'aborted' in the
    DB. The background thread — wherever it's actually running — notices
    via its own periodic re-query (see _AbortWatcher), never via any
    in-process signal.

Routes:
  GET    /index-tester/                             - Setup/Results page (all 6 UI pages are client-side)
  GET    /index-tester/api/servers                  - list load test servers
  POST   /index-tester/api/servers                  - add a load test server
  DELETE /index-tester/api/servers/<id>              - delete a load test server
  POST   /index-tester/api/servers/<id>/test-conn    - test a server's connection
  GET    /index-tester/api/schema/<server_id>        - read a table/collection's columns (?database=&table=)
  POST   /index-tester/api/start                     - start a test run, returns {run_id}
  GET    /index-tester/api/status/<run_id>           - poll run status + live metrics
  PATCH  /index-tester/api/runs/<run_id>/abort        - request an abort
  GET    /index-tester/api/runs                      - list all past runs
  GET    /index-tester/api/runs/<run_id>             - full results for a run
  GET    /index-tester/api/runs/<run_id>/export      - download Excel report (report_builder.py — step 6)
  POST   /index-tester/api/runs/<run_id>/email       - email a report (report_builder.py — step 6)
"""

import json
import logging
import threading
import time
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, render_template, request
from flask_login import login_required

from app.extensions import db
from app.models import LoadTestRun, LoadTestServer
from app.modules.index_tester.load_runner import OP_TYPES, LoadRunner
from app.modules.index_tester.schema_reader import SchemaReader

index_tester_bp = Blueprint("index_tester", __name__)
logger = logging.getLogger(__name__)

ABORT_POLL_INTERVAL_SECONDS = 2


@index_tester_bp.route("/")
@login_required
def index():
    return render_template("index_tester/index.html")


# ── load test servers ───────────────────────────────────────────────────

@index_tester_bp.route("/api/servers")
@login_required
def api_list_servers():
    servers = LoadTestServer.query.filter_by(is_active=True).order_by(LoadTestServer.name.asc()).all()
    return jsonify([{
        "id": s.id, "name": s.name, "engine": s.engine, "hostname": s.hostname, "port": s.port,
        "database_name": s.database_name, "max_connections": s.max_connections,
        "environment": s.environment, "notes": s.notes,
    } for s in servers])


@index_tester_bp.route("/api/servers", methods=["POST"])
@login_required
def api_create_server():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    engine = (data.get("engine") or "").strip()
    hostname = (data.get("hostname") or "").strip()
    port = data.get("port")
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    errors = []
    if not name:
        errors.append("Server name is required.")
    if engine not in ("mysql", "mariadb", "mongodb", "postgresql"):
        errors.append("A valid engine is required.")
    if not hostname:
        errors.append("Hostname is required.")
    if not port:
        errors.append("Port is required.")
    if not username:
        errors.append("Username is required.")
    if name and LoadTestServer.query.filter_by(name=name).first():
        errors.append(f"A load test server named '{name}' already exists.")
    if errors:
        return jsonify({"error": " ".join(errors)}), 400

    try:
        server = LoadTestServer(
            name=name, engine=engine, hostname=hostname, port=int(port), username=username,
            database_name=(data.get("database_name") or "").strip() or None,
            max_connections=int(data.get("max_connections") or 1000),
            environment=(data.get("environment") or "staging").strip(),
            notes=(data.get("notes") or "").strip() or None,
        )
        server.password = password
        db.session.add(server)
        db.session.commit()
        return jsonify({"id": server.id}), 201
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Failed to create load test server '%s'", name)
        return jsonify({"error": f"Could not create server: {exc}"}), 500


@index_tester_bp.route("/api/servers/<int:server_id>", methods=["DELETE"])
@login_required
def api_delete_server(server_id):
    server = LoadTestServer.query.get_or_404(server_id)
    try:
        db.session.delete(server)
        db.session.commit()
        return jsonify({"deleted": True})
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Failed to delete load test server %s", server_id)
        return jsonify({"error": f"Could not delete server: {exc}"}), 500


@index_tester_bp.route("/api/servers/<int:server_id>/test-conn", methods=["POST"])
@login_required
def api_test_connection(server_id):
    server = LoadTestServer.query.get_or_404(server_id)
    database = request.get_json(silent=True) and request.get_json(silent=True).get("database")
    success, message = LoadRunner().test_connection(server, database=database)
    return jsonify({"success": success, "message": message})


# ── schema ───────────────────────────────────────────────────────────────

@index_tester_bp.route("/api/schema/<int:server_id>")
@login_required
def api_read_schema(server_id):
    server = LoadTestServer.query.get_or_404(server_id)
    database = request.args.get("database", "")
    table = request.args.get("table", "")
    if not database or not table:
        return jsonify({"error": "database and table query params are required"}), 400

    reader = SchemaReader()
    try:
        if server.engine in ("mysql", "mariadb"):
            columns = reader.read_mysql(server, database, table)
        elif server.engine == "postgresql":
            columns = reader.read_postgresql(server, database, table)
        elif server.engine == "mongodb":
            columns = reader.read_mongodb(server, database, table)
        else:
            return jsonify({"error": f"Unsupported engine: {server.engine}"}), 400
    except Exception as exc:  # noqa: BLE001
        logger.exception("Schema read failed for server %s %s.%s", server_id, database, table)
        return jsonify({"error": f"Could not read schema: {exc}"}), 502

    return jsonify({"columns": [c.to_dict() for c in columns]})


# ── run lifecycle ────────────────────────────────────────────────────────

class _AbortWatcher:
    """Polls LoadTestRun.status from the DB (never in-process state — see
    module docstring) and sets abort_event once it sees 'aborted', so the
    request that triggered the abort can land on any gunicorn worker."""

    def __init__(self, run_id: int, abort_event: threading.Event):
        self.run_id = run_id
        self.abort_event = abort_event
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _watch(self):
        while not self._stop.is_set():
            time.sleep(ABORT_POLL_INTERVAL_SECONDS)
            try:
                status = db.session.query(LoadTestRun.status).filter_by(id=self.run_id).scalar()
            except Exception:  # noqa: BLE001
                continue
            if status == "aborted":
                self.abort_event.set()
                return


def _validate_start_payload(data: dict):
    server = LoadTestServer.query.get(data.get("server_id"))
    if not server or not server.is_active:
        return None, "Unknown or inactive load test server."

    required = ["database_name", "table_name"]
    missing = [f for f in required if not (data.get(f) or "").strip()]
    if missing:
        return None, f"Missing required field(s): {', '.join(missing)}"

    connections = int(data.get("connections") or 0)
    if connections <= 0:
        return None, "connections must be a positive number."
    if server.max_connections and connections > server.max_connections:
        return None, (f"Requested {connections} connections exceeds this server's "
                       f"max_connections ({server.max_connections}).")

    for op in OP_TYPES:
        mode = data.get(f"{op}_mode", "disabled")
        if mode not in ("random", "custom", "disabled"):
            return None, f"{op}_mode must be one of random/custom/disabled."

    return server, None


@index_tester_bp.route("/api/start", methods=["POST"])
@login_required
def api_start():
    data = request.get_json() or {}
    server, error = _validate_start_payload(data)
    if error:
        return jsonify({"error": error}), 400

    try:
        run = LoadTestRun(
            server_id=server.id,
            test_name=(data.get("test_name") or "").strip() or None,
            database_name=data["database_name"].strip(),
            table_name=data["table_name"].strip(),
            engine=server.engine,
            index_ddl=data.get("index_ddl") or "",
            benchmark_query=data.get("benchmark_query") or "",
            insert_mode=data.get("insert_mode", "disabled"), insert_query=data.get("insert_query"),
            update_mode=data.get("update_mode", "disabled"), update_query=data.get("update_query"),
            delete_mode=data.get("delete_mode", "disabled"), delete_query=data.get("delete_query"),
            select_mode=data.get("select_mode", "disabled"), select_query=data.get("select_query"),
            insert_pct=int(data.get("insert_pct") or 0), update_pct=int(data.get("update_pct") or 0),
            delete_pct=int(data.get("delete_pct") or 0), select_pct=int(data.get("select_pct") or 0),
            load_tool=data.get("load_tool", "python"),
            duration_seconds=int(data.get("duration_seconds") or 900),
            connections=int(data.get("connections") or 1),
            warmup_seconds=int(data.get("warmup_seconds") or 0),
            rampup_seconds=int(data.get("rampup_seconds") or 0),
            email_recipients=(data.get("email_recipients") or "").strip() or None,
            status="pending",
        )
        db.session.add(run)
        db.session.commit()
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Failed to create run")
        return jsonify({"error": f"Could not create run: {exc}"}), 500

    app_obj = current_app._get_current_object()
    threading.Thread(target=_execute_run, args=(app_obj, run.id), daemon=True).start()
    return jsonify({"run_id": run.id}), 201


def _execute_run(app, run_id: int) -> None:
    with app.app_context():
        run = LoadTestRun.query.get(run_id)
        if not run:
            logger.error("_execute_run: run %s not found", run_id)
            return

        runner = LoadRunner()
        abort_event = threading.Event()
        watcher = _AbortWatcher(run_id, abort_event)
        watcher.start()

        try:
            run.status = "running"
            db.session.commit()

            before = runner.run_phase(run, "before", abort_event=abort_event)
            _attach_explain(runner, run, before)
            run.before_results = json.dumps(before.to_dict(), default=str)
            db.session.commit()
            if abort_event.is_set() or before.aborted:
                _finish(run, "aborted")
                return

            run.after_results = json.dumps({"_progress": {"phase": "creating_index", "elapsed_seconds": 0}})
            db.session.commit()
            success, build_seconds, size_mb, index_error = runner.create_index(run)
            run.index_build_seconds = build_seconds
            run.index_size_mb = size_mb
            if not success:
                run.after_results = json.dumps({"error": index_error})
                _finish(run, "error")
                return
            db.session.commit()
            if abort_event.is_set():
                _finish(run, "aborted")
                return

            after = runner.run_phase(run, "after", abort_event=abort_event)
            _attach_explain(runner, run, after)
            run.after_results = json.dumps(after.to_dict(), default=str)
            if abort_event.is_set() or after.aborted:
                _finish(run, "aborted")
                return

            run.verdict = runner.calculate_verdict(before, after)
            _finish(run, "done")
        except Exception:  # noqa: BLE001
            logger.exception("Run %s failed", run_id)
            try:
                _finish(run, "error")
            except Exception:  # noqa: BLE001
                db.session.rollback()
        finally:
            watcher.stop()


def _attach_explain(runner: LoadRunner, run: LoadTestRun, phase_result) -> None:
    """Mutates phase_result.benchmark in place to add explain_plan and
    rows_examined — a single one-shot EXPLAIN after the phase's load
    finishes, not repeated per benchmark-query execution during the load
    itself (that would just add unwanted extra load)."""
    if not phase_result.benchmark or not run.benchmark_query:
        return
    server = run.server
    explain_text = runner.get_explain(
        server, run.benchmark_query, database=run.database_name,
        collection=run.table_name if server.engine == "mongodb" else None,
    )
    phase_result.benchmark["explain_plan"] = explain_text
    phase_result.benchmark["rows_examined"] = runner.extract_rows_examined(server.engine, explain_text)


def _finish(run: LoadTestRun, status: str) -> None:
    run.status = status
    run.completed_at = datetime.utcnow()
    db.session.commit()


@index_tester_bp.route("/api/runs/<int:run_id>/abort", methods=["PATCH"])
@login_required
def api_abort_run(run_id):
    run = LoadTestRun.query.get_or_404(run_id)
    if run.status not in ("pending", "running"):
        return jsonify({"error": f"Run is already {run.status} — nothing to abort."}), 400
    run.status = "aborted"
    db.session.commit()
    return jsonify({"aborted": True})


# ── status polling ───────────────────────────────────────────────────────

def _load_json(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _phase_snapshot(results_text):
    """Returns (is_final, data). `data` is either the transient
    {"_progress": ..., "timeline": [...]} marker or the finalized
    PhaseResult dict — see module docstring."""
    parsed = _load_json(results_text)
    if parsed is None:
        return False, None
    return ("_progress" not in parsed), parsed


@index_tester_bp.route("/api/status/<int:run_id>")
@login_required
def api_status(run_id):
    run = LoadTestRun.query.get_or_404(run_id)

    before_final, before_data = _phase_snapshot(run.before_results)
    after_final, after_data = _phase_snapshot(run.after_results)

    if run.status in ("done", "error", "aborted"):
        current_phase = "done"
        phase_progress_pct = 100
        phase_elapsed_seconds = None
        phase_total_seconds = None
        timeline_last = None
    elif after_data is not None and not after_final:
        progress = after_data.get("_progress", {})
        current_phase = progress.get("phase", "after")
        phase_progress_pct = progress.get("progress_pct")
        phase_elapsed_seconds = progress.get("elapsed_seconds")
        phase_total_seconds = progress.get("total_seconds")
        timeline = after_data.get("timeline") or []
        timeline_last = timeline[-1] if timeline else None
    elif before_data is not None and not before_final:
        progress = before_data.get("_progress", {})
        current_phase = "before"
        phase_progress_pct = progress.get("progress_pct")
        phase_elapsed_seconds = progress.get("elapsed_seconds")
        phase_total_seconds = progress.get("total_seconds")
        timeline = before_data.get("timeline") or []
        timeline_last = timeline[-1] if timeline else None
    else:
        current_phase = "before" if run.status == "running" else "pending"
        phase_progress_pct = 0
        phase_elapsed_seconds = 0
        phase_total_seconds = run.duration_seconds
        timeline_last = None

    live_metrics = None
    if timeline_last:
        live_metrics = {f"{op}_ops_s": timeline_last.get(f"{op}_ops") for op in OP_TYPES}
        for op in OP_TYPES:
            live_metrics[f"{op}_avg_ms"] = timeline_last.get(f"{op}_avg_ms")
        live_metrics["total_tps"] = timeline_last.get("total_tps")

    partial_comparison = None
    if before_final and before_data:
        partial_comparison = {}
        active_data = after_data if after_data is not None else None
        for op in OP_TYPES:
            b = before_data.get(op)
            if not b:
                partial_comparison[op] = None
                continue
            a_avg = None
            if after_final and after_data:
                a_avg = (after_data.get(op) or {}).get("avg_ms")
            elif active_data and timeline_last:
                a_avg = timeline_last.get(f"{op}_cumulative_avg_ms")
            if a_avg is None:
                partial_comparison[op] = None
                continue
            change_pct = round(((a_avg - b["avg_ms"]) / b["avg_ms"]) * 100, 1) if b["avg_ms"] else None
            partial_comparison[op] = {"before_avg": b["avg_ms"], "after_avg": a_avg, "change_pct": change_pct}

        b_bench = before_data.get("benchmark")
        if b_bench:
            a_bench_avg = None
            if after_final and after_data:
                a_bench_avg = (after_data.get("benchmark") or {}).get("avg_ms")
            elif active_data and timeline_last:
                a_bench_avg = timeline_last.get("benchmark_cumulative_avg_ms")
            if a_bench_avg is not None:
                change_pct = round(((a_bench_avg - b_bench["avg_ms"]) / b_bench["avg_ms"]) * 100, 1) \
                    if b_bench["avg_ms"] else None
                partial_comparison["benchmark"] = {
                    "before_avg": b_bench["avg_ms"], "after_avg": a_bench_avg, "change_pct": change_pct,
                }
            else:
                partial_comparison["benchmark"] = None

    return jsonify({
        "run_id": run.id,
        "status": run.status,
        "current_phase": current_phase,
        "phase_progress_pct": phase_progress_pct,
        "phase_elapsed_seconds": phase_elapsed_seconds,
        "phase_total_seconds": phase_total_seconds,
        "index_build_seconds": run.index_build_seconds,
        "live_metrics": live_metrics,
        "partial_comparison": partial_comparison,
        "verdict": run.verdict,
        "error": (after_data or {}).get("error") if isinstance(after_data, dict) else None,
    })


# ── history / results ────────────────────────────────────────────────────

@index_tester_bp.route("/api/runs")
@login_required
def api_list_runs():
    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 25, type=int), 100)
    query = LoadTestRun.query.order_by(LoadTestRun.created_at.desc())
    total = query.count()
    runs = query.offset((page - 1) * page_size).limit(page_size).all()

    return jsonify({
        "total": total, "page": page, "page_size": page_size,
        "runs": [{
            "id": r.id, "test_name": r.test_name, "server_id": r.server_id,
            "server_name": r.server.name if r.server else None,
            "database_name": r.database_name, "table_name": r.table_name, "engine": r.engine,
            "duration_seconds": r.duration_seconds, "connections": r.connections,
            "status": r.status, "verdict": r.verdict,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        } for r in runs],
    })


@index_tester_bp.route("/api/runs/<int:run_id>")
@login_required
def api_get_run(run_id):
    run = LoadTestRun.query.get_or_404(run_id)
    return jsonify({
        "id": run.id, "test_name": run.test_name, "server_id": run.server_id,
        "server_name": run.server.name if run.server else None,
        "database_name": run.database_name, "table_name": run.table_name, "engine": run.engine,
        "index_ddl": run.index_ddl, "benchmark_query": run.benchmark_query,
        "insert_mode": run.insert_mode, "update_mode": run.update_mode,
        "delete_mode": run.delete_mode, "select_mode": run.select_mode,
        "insert_pct": run.insert_pct, "update_pct": run.update_pct,
        "delete_pct": run.delete_pct, "select_pct": run.select_pct,
        "load_tool": run.load_tool, "duration_seconds": run.duration_seconds,
        "connections": run.connections, "warmup_seconds": run.warmup_seconds,
        "rampup_seconds": run.rampup_seconds, "status": run.status,
        "before_results": _load_json(run.before_results),
        "after_results": _load_json(run.after_results),
        "index_build_seconds": run.index_build_seconds, "index_size_mb": run.index_size_mb,
        "verdict": run.verdict, "email_recipients": run.email_recipients,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    })


# ── export / email (report_builder.py lands in the next implementation
#    step — imported lazily so this module still loads cleanly until then) ──

@index_tester_bp.route("/api/runs/<int:run_id>/export")
@login_required
def api_export_run(run_id):
    run = LoadTestRun.query.get_or_404(run_id)
    try:
        from app.modules.index_tester.report_builder import ReportBuilder
    except ImportError:
        return jsonify({"error": "Report builder is not available yet."}), 501

    content, mimetype, filename = ReportBuilder().build_excel(run)
    resp = Response(content, mimetype=mimetype)
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


@index_tester_bp.route("/api/runs/<int:run_id>/email", methods=["POST"])
@login_required
def api_email_run(run_id):
    run = LoadTestRun.query.get_or_404(run_id)
    data = request.get_json() or {}
    recipients = [r.strip() for r in (data.get("recipients") or "").split(",") if r.strip()]
    if not recipients:
        return jsonify({"error": "At least one recipient email is required."}), 400

    try:
        from app.modules.index_tester.report_builder import ReportBuilder
    except ImportError:
        return jsonify({"error": "Report builder is not available yet."}), 501

    try:
        ReportBuilder().send_email(run, recipients)
        run.email_recipients = ", ".join(recipients)
        db.session.commit()
        return jsonify({"sent": True})
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to email report for run %s", run_id)
        return jsonify({"error": f"Could not send email: {exc}"}), 500
