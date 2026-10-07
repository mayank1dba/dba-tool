"""
Log Insight Manually — manual log diagnosis module.

User selects a server, the module scans the configured log directory
on the centralized server for log files matching that server,
then parses and presents full slow query analysis.

Routes:
  GET  /log-manual/                              - main UI
  GET  /log-manual/api/servers                   - list all servers (from DB)
  GET  /log-manual/api/scan/<server_id>          - scan log dir for files
  POST /log-manual/api/diagnose                  - start diagnosis job
  GET  /log-manual/api/status/<job_id>           - poll job progress
  GET  /log-manual/api/results/<job_id>          - get parsed results (patterns + summary)
  GET  /log-manual/api/latest/<server_id>/<file> - most recent results for a server+file
  GET  /log-manual/api/history/<server_id>       - past reports for a server (last 7 days)
  GET  /log-manual/api/individual/<job_id>       - paginated individual (raw) slow queries
  GET  /log-manual/api/export/<job_id>           - download CSV (?type=patterns|individual|suggestions)
  GET  /log-manual/api/jobs/recent               - this user's unacknowledged done/error jobs
  POST /log-manual/api/jobs/<job_id>/ack         - dismiss a completion notification
"""

import gzip
import json
import logging
import os
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, current_app, jsonify, render_template, request, Response
from flask_login import current_user

from app.auth import permission_required
from app.models.server import Server
from app.modules.log_analyzer.path_safety import (
    PathValidationError, resolve_within_root, validate_date_component,
    validate_path_segment,
)

# The only two file shapes this module ever reads (see scan_files(), which
# globs exactly these two extensions when listing what's diagnosable).
_ALLOWED_LOG_EXTENSIONS = (".gz", ".log")

logger = logging.getLogger(__name__)

log_manual_bp = Blueprint("log_manual", __name__)

LOG_BASE = os.environ.get(
    "LOG_STORE_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "logs")
)


def _log_root() -> Path:
    p = Path(LOG_BASE).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


# Job store — a JSON file per job under LOG_STORE_PATH/.jobs, so that any
# gunicorn worker process can read a job created by another worker (an
# in-memory dict would only be visible to the worker that created it).
def _jobs_dir() -> Path:
    d = _log_root() / ".jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _job_path(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def _save_job(job_id: str, data: dict) -> None:
    path = _job_path(job_id)
    tmp  = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, default=str))
    tmp.replace(path)  # atomic on POSIX — readers never see a partial write


def _load_job(job_id: str):
    path = _job_path(job_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def _update_job(job_id: str, **fields) -> dict:
    job = _load_job(job_id) or {}
    job.update(fields)
    _save_job(job_id, job)
    return job


# ── UI ────────────────────────────────────────────────────────────────────
@log_manual_bp.route("/")
@permission_required("log_manual.view")
def index():
    return render_template("log_manual/index.html")


# ── list all servers from inventory DB ───────────────────────────────────
@log_manual_bp.route("/api/servers")
@permission_required("log_manual.view")
def list_servers():
    servers = Server.query.filter_by(is_active=True).order_by(
        Server.db_type, Server.name
    ).all()
    result = []
    for s in servers:
        # Check if log directory exists for this server
        log_dir = _log_root() / s.name
        has_logs = log_dir.exists() and any(log_dir.glob("*.gz"))
        result.append({
            "id":       s.id,
            "name":     s.name,
            "engine":   s.db_type.value,
            "role":     s.role.value,
            "project":  s.project.name if s.project else "—",
            "has_logs": has_logs,
        })
    return jsonify(result)


# ── scan log directory for files ─────────────────────────────────────────
@log_manual_bp.route("/api/scan/<int:server_id>")
@permission_required("log_manual.view")
def scan_files(server_id: int):
    server  = Server.query.get_or_404(server_id)
    log_dir = _log_root() / server.name

    if not log_dir.exists():
        return jsonify({
            "server":  server.name,
            "engine":  server.db_type.value,
            "files":   [],
            "log_dir": str(log_dir),
            "hint":    f"No log directory found. Run the push script on {server.name} "
                       f"or place log files manually in: {log_dir}",
        })

    files = []
    for f in sorted(log_dir.glob("*.gz"), reverse=True):
        stat = f.stat()
        # Check if already diagnosed
        result_file = _log_root() / ".meta" / f"{server.name}_{f.stem.split('.')[0]}_results.json"
        files.append({
            "filename":  f.name,
            "date":      f.stem.split(".")[0],
            "size_mb":   round(stat.st_size / 1048576, 1),
            "modified":  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "diagnosed": result_file.exists(),
        })

    # Also check for uncompressed logs
    for f in sorted(log_dir.glob("*.log"), reverse=True):
        stat = f.stat()
        files.append({
            "filename": f.name,
            "date":     f.stem.split(".")[0],
            "size_mb":  round(stat.st_size / 1048576, 1),
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "diagnosed": False,
            "compressed": False,
        })

    return jsonify({
        "server":  server.name,
        "engine":  server.db_type.value,
        "log_dir": str(log_dir),
        "files":   files,
    })


# ── start diagnosis ───────────────────────────────────────────────────────
@log_manual_bp.route("/api/diagnose", methods=["POST"])
@permission_required("log_manual.view")
def start_diagnose():
    data         = request.get_json() or {}
    server_id    = data.get("server_id")
    filename_raw = data.get("filename", "")
    threshold    = int(data.get("threshold_ms", 100))

    if not server_id or not (filename_raw or "").strip():
        return jsonify({"error": "server_id and filename required"}), 400

    server = Server.query.get_or_404(server_id)

    # `filename` arrives as a free-text JSON body field — never a value
    # checked against anything on disk yet, so it is validated here before
    # any filesystem access: a single safe path segment (no "..", no "/"
    # or "\", no absolute-path markers, no control characters — see
    # path_safety.py, reused as-is from Security Change Set 02) with one
    # of the two extensions this module ever actually writes/reads.
    # Component validation + the resolved-containment check below are two
    # independent layers — neither alone is treated as sufficient.
    try:
        filename = validate_path_segment(filename_raw, "filename")
    except PathValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    if not filename.endswith(_ALLOWED_LOG_EXTENSIONS):
        return jsonify({"error": "filename must end in .gz or .log"}), 400

    server_dir = _log_root() / server.name
    try:
        filepath = resolve_within_root(server_dir, filename)
        # Never echo the resolved absolute path back to the caller.
        file_ok = filepath.exists() and filepath.is_file()
    except PathValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        # Any unexpected filesystem-level failure (permissions, a broken
        # mount, etc.) resolving/stat-ing the path — never let this leak a
        # traceback or a filesystem path to the caller, same "never raise"
        # contract the rest of this app's checks.py modules follow.
        logger.exception("Path resolution failed for diagnose request (server=%s)", server.name)
        return jsonify({"error": "Could not access the requested file."}), 500
    if not file_ok:
        return jsonify({"error": "File not found."}), 404

    engine = server.db_type.value.lower()
    job_id = str(uuid.uuid4())[:8]
    _save_job(job_id, {
        "id": job_id, "server": server.name, "engine": engine,
        "filename": filename, "status": "running", "progress": 0,
        "message": "Starting…", "started": datetime.utcnow().isoformat(),
        "started_by": current_user.username, "acknowledged": False,
    })

    app = current_app._get_current_object()

    def run():
        try:
            with app.app_context():
                _run_diagnosis(job_id, server.name, engine,
                               str(filepath), threshold)
        except Exception as exc:
            logger.exception("Diagnosis failed job=%s", job_id)
            _update_job(job_id, status="error", message=str(exc))

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"job_id": job_id})


# ── poll status ───────────────────────────────────────────────────────────
@log_manual_bp.route("/api/status/<job_id>")
@permission_required("log_manual.view")
def job_status(job_id: str):
    job = _load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


# ── recent completed jobs, for the cross-page completion toast ───────────
# Polled from base.html (every page, not just this module) so a long parse
# started here still notifies you wherever you've navigated to. Scoped to
# the current user and capped at 48h old as a sanity bound — an
# unacknowledged toast otherwise persists indefinitely until dismissed.
@log_manual_bp.route("/api/jobs/recent")
@permission_required("log_manual.view")
def get_recent_jobs():
    jobs_dir = _jobs_dir()
    cutoff = datetime.utcnow() - timedelta(hours=48)
    recent = []
    for f in jobs_dir.glob("*.json"):
        try:
            job = json.loads(f.read_text())
        except Exception:
            continue
        if job.get("started_by") != current_user.username:
            continue
        if job.get("status") not in ("done", "error"):
            continue
        if job.get("acknowledged"):
            continue
        started = job.get("started")
        try:
            started_dt = datetime.fromisoformat(started) if started else None
        except ValueError:
            started_dt = None
        if started_dt is not None and started_dt < cutoff:
            continue
        recent.append(job)
    recent.sort(key=lambda j: j.get("started") or "", reverse=True)
    return jsonify(recent)


@log_manual_bp.route("/api/jobs/<job_id>/ack", methods=["POST"])
@permission_required("log_manual.view")
def ack_job(job_id: str):
    job = _load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job.get("started_by") != current_user.username:
        return jsonify({"error": "Not your job"}), 403
    _update_job(job_id, acknowledged=True)
    return jsonify({"ok": True})


# ── get results ───────────────────────────────────────────────────────────
@log_manual_bp.route("/api/results/<job_id>")
@permission_required("log_manual.view")
def get_results(job_id: str):
    job = _load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    result_file = Path(job.get("result_file", ""))
    if not result_file.exists():
        return jsonify({"error": "Results not ready"}), 404
    return jsonify(json.loads(result_file.read_text()))


# ── get latest results for a server (no job_id needed) ──────────────────
@log_manual_bp.route("/api/latest/<int:server_id>/<string:filename>")
@permission_required("log_manual.view")
def get_latest_results(server_id: int, filename: str):
    """Get most recent diagnosis results for a server+file combo.

    Sibling risk to start_diagnose's filename handling (Security Change
    Set 04): `date` below is embedded directly into a Path.glob() pattern,
    which — unlike a plain path join — treats "*"/"?"/"[...]" as wildcard
    metacharacters. An unvalidated date containing "*" would broaden the
    pattern to match every date this server has ever had results for
    (same-server cross-date disclosure), not just the one requested. Using
    the same validate_date_component() from path_safety.py (Security
    Change Set 02) closes this naturally: none of glob's metacharacters
    can ever survive as a valid YYYY-MM-DD date. The route's own
    `<path:filename>` -> `<string:filename>` change above additionally
    stops a "/"-containing value from ever reaching this function at all
    (defense in depth; the frontend already URL-encodes this value and
    never sends a literal "/" here in practice).
    """
    server = Server.query.get_or_404(server_id)
    try:
        date = validate_date_component(filename.split(".")[0])
    except PathValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    meta_dir = _log_root() / ".meta"
    # Find most recent results file matching server+date
    pattern = f"{server.name}_{date}_*_results.json"
    matches = list(meta_dir.glob(pattern))
    if not matches:
        return jsonify({"error": "No results found — run diagnosis first"}), 404
    # Pick the result file with actual data (highest total_slow_ops)
    best = None
    best_ops = -1
    for f in matches:
        try:
            data = json.loads(f.read_text())
            ops = data.get("summary", {}).get("total_slow_ops", 0)
            if ops > best_ops:
                best_ops = ops
                best = data
        except Exception:
            pass
    if best is None:
        return jsonify({"error": "All result files are empty"}), 404
    try:
        return jsonify(best)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── recent diagnostic history for a server ───────────────────────────────
@log_manual_bp.route("/api/history/<int:server_id>")
@permission_required("log_manual.view")
def get_history(server_id: int):
    """
    Every diagnosis run for this server in the last HISTORY_DAYS, newest
    first — so a DBA can pick a specific past run to reopen (not just
    whichever /api/latest guesses is "best"), across every file diagnosed
    for this server, not just one filename.
    """
    HISTORY_DAYS = 7
    server   = Server.query.get_or_404(server_id)
    meta_dir = _log_root() / ".meta"
    cutoff   = datetime.utcnow() - timedelta(days=HISTORY_DAYS)

    reports = []
    if meta_dir.exists():
        for f in meta_dir.glob(f"{server.name}_*_results.json"):
            try:
                data = json.loads(f.read_text())
            except Exception:
                continue
            gen_at = data.get("generated_at")
            try:
                gen_dt = datetime.fromisoformat(gen_at) if gen_at else None
            except ValueError:
                gen_dt = None
            if gen_dt is not None and gen_dt < cutoff:
                continue
            job_id = f.stem[: -len("_results")].rsplit("_", 1)[-1]
            summary = data.get("summary", {})
            reports.append({
                "job_id":         job_id,
                "filename":       data.get("filename"),
                "generated_at":   gen_at,
                "threshold_ms":   data.get("threshold_ms"),
                "total_slow_ops": summary.get("total_slow_ops"),
                "collscans":      summary.get("collscans"),
                "p99_ms":         summary.get("p99_ms"),
            })

    reports.sort(key=lambda r: r.get("generated_at") or "", reverse=True)
    return jsonify(reports)


# ── paginated individual (raw) slow queries ──────────────────────────────
_SORT_FIELDS = {
    "duration_desc":  ("duration_ms", True),
    "duration_asc":   ("duration_ms", False),
    "timestamp_desc": ("timestamp", True),
    "timestamp_asc":  ("timestamp", False),
    "docs_desc":      ("docs_examined", True),
}


@log_manual_bp.route("/api/individual/<job_id>")
@permission_required("log_manual.view")
def get_individual(job_id: str):
    job = _load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    ind_file = Path(job.get("individual_file", ""))
    if not ind_file.exists():
        return jsonify({"error": "Individual query data not available"}), 404

    with gzip.open(ind_file, "rt") as f:
        rows = json.load(f)

    op_filter  = (request.args.get("op") or "").strip()
    ns_filter  = (request.args.get("ns") or "").strip()
    idx_filter = (request.args.get("idx") or "").strip()  # '', collscan, indexed, noplan
    dur_min    = request.args.get("dur_min", type=int) or 0
    search     = (request.args.get("search") or "").strip().lower()
    sort       = request.args.get("sort", "duration_desc")
    page       = max(1, request.args.get("page", type=int) or 1)
    page_size  = request.args.get("page_size", type=int) or 25
    if page_size not in (25, 50, 100):
        page_size = 25

    if op_filter:
        rows = [r for r in rows if (r.get("op") or "").lower() == op_filter.lower()]
    if ns_filter:
        rows = [r for r in rows if r.get("namespace") == ns_filter]
    if idx_filter == "collscan":
        rows = [r for r in rows if "COLLSCAN" in str(r.get("plan_summary") or "")]
    elif idx_filter == "indexed":
        rows = [r for r in rows if r.get("plan_summary") and "COLLSCAN" not in str(r.get("plan_summary"))]
    elif idx_filter == "noplan":
        rows = [r for r in rows if not r.get("plan_summary")]
    if dur_min:
        rows = [r for r in rows if (r.get("duration_ms") or 0) >= dur_min]
    if search:
        rows = [r for r in rows if search in (r.get("pattern") or "").lower()]

    key, rev = _SORT_FIELDS.get(sort, _SORT_FIELDS["duration_desc"])
    rows.sort(key=lambda r: r.get(key) or (0 if key != "timestamp" else ""), reverse=rev)

    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start:start + page_size]

    return jsonify({
        "total": total,
        "page": page,
        "page_size": page_size,
        "rows": page_rows,
    })


# ── export CSV ────────────────────────────────────────────────────────────
@log_manual_bp.route("/api/export/<job_id>")
@permission_required("log_manual.view")
def export_csv(job_id: str):
    import csv, io
    job = _load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    export_type = request.args.get("type", "patterns")
    server = job.get("server", "server")
    date   = job.get("filename", "").split(".")[0]
    buf    = io.StringIO()
    w      = csv.writer(buf)

    if export_type == "individual":
        ind_file = Path(job.get("individual_file", ""))
        if not ind_file.exists():
            return jsonify({"error": "No individual query data"}), 404
        with gzip.open(ind_file, "rt") as f:
            rows = json.load(f)
        w.writerow(["#", "timestamp", "namespace", "operation", "duration_ms",
                    "docs_examined", "docs_returned", "plan_summary", "query"])
        for i, q in enumerate(rows, 1):
            w.writerow([
                i, q.get("timestamp",""), q.get("namespace",""), q.get("op",""),
                q.get("duration_ms",0), q.get("docs_examined",0), q.get("docs_returned",0),
                q.get("plan_summary",""), q.get("pattern",""),
            ])
        suffix = "individual_queries"

    elif export_type == "suggestions":
        result_file = Path(job.get("result_file", ""))
        if not result_file.exists():
            return jsonify({"error": "No results"}), 404
        data = json.loads(result_file.read_text())
        w.writerow(["impact", "namespace", "count", "note", "command"])
        for s in data.get("index_suggestions", []):
            w.writerow([s.get("impact",""), s.get("namespace",""), s.get("count",0),
                        s.get("note",""), s.get("cmd","")])
        suffix = "index_suggestions"

    else:
        result_file = Path(job.get("result_file", ""))
        if not result_file.exists():
            return jsonify({"error": "No results"}), 404
        data    = json.loads(result_file.read_text())
        queries = data.get("top_queries", [])
        w.writerow(["rank", "pattern", "namespace", "operation", "count",
                    "avg_ms", "p99_ms", "total_time_s", "docs_examined",
                    "docs_returned", "index_used"])
        for i, q in enumerate(queries, 1):
            w.writerow([
                i, q.get("pattern",""), q.get("namespace",""),
                q.get("op",""), q.get("count",0),
                q.get("avg_ms",0), q.get("p99_ms",0),
                round(q.get("total_ms",0)/1000, 1),
                q.get("docs_examined",0), q.get("docs_returned",0),
                q.get("index_used",""),
            ])
        suffix = "diagnosis"

    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = \
        f'attachment; filename="{server}_{date}_{suffix}.csv"'
    return resp


# ── streaming parse with progress updates ────────────────────────────────
def _parse_with_progress(filepath: str, engine: str, upd_fn) -> tuple:
    """Parse log file line by line with progress callbacks every 50k lines."""
    import gzip as _gz, json as _json

    # Count total lines first for progress %
    upd_fn(16, "Counting lines in log file…")
    total_lines = 0
    opener = _gz.open if filepath.endswith(".gz") else open
    try:
        with opener(filepath, "rt", errors="replace") as f:
            for _ in f:
                total_lines += 1
    except Exception:
        total_lines = 0

    upd_fn(18, f"File has {total_lines:,} lines. Starting parse…")

    queries   = []
    line_num  = 0
    report_every = max(10000, total_lines // 30)  # ~30 progress updates

    if engine == "mongodb":
        from app.modules.slow_log.mongo_parser import _parse_entry
        with opener(filepath, "rt", errors="replace") as f:
            for line in f:
                line_num += 1
                line = line.strip()
                if not line:
                    continue
                try:
                    e = _parse_entry(_json.loads(line))
                    if e:
                        e["_raw_line"] = line
                        queries.append(e)
                except Exception:
                    pass
                if line_num % report_every == 0:
                    if total_lines:
                        pct = 18 + round((line_num / total_lines) * 35)
                        upd_fn(pct, f"Parsing… {line_num:,}/{total_lines:,} lines · {len(queries):,} slow ops found")
                    else:
                        upd_fn(18, f"Parsing… {line_num:,} lines processed · {len(queries):,} slow ops found")

    elif engine in ("mysql", "mariadb"):
        from app.modules.slow_log.mysql_parser import parse_file
        # MySQL parser reads full file — run and then update
        upd_fn(20, "Parsing MySQL slow log (streaming)…")
        queries = parse_file(filepath)
        upd_fn(50, f"Parsed {len(queries):,} slow queries")

    elif engine == "postgresql":
        from app.modules.log_analyzer.pg_parser import parse_file
        upd_fn(20, "Parsing PostgreSQL log…")
        queries = parse_file(filepath)
        upd_fn(50, f"Parsed {len(queries):,} slow entries")

    return queries, total_lines


# ── core diagnosis runner ─────────────────────────────────────────────────
def _run_diagnosis(job_id: str, server: str, engine: str,
                   filepath: str, threshold_ms: int):
    def upd(pct, msg):
        _update_job(job_id, progress=pct, message=msg)

    upd(5, "Opening log file…")

    try:
        if engine == "mongodb":
            from app.modules.slow_log.mongo_parser import aggregate_patterns
            upd(15, "Parsing MongoDB log — counting lines…")
            queries, total_lines = _parse_with_progress(filepath, "mongodb", upd)

        elif engine in ("mysql", "mariadb"):
            from app.modules.slow_log.mysql_parser import aggregate_patterns
            upd(15, "Parsing MySQL/MariaDB slow log…")
            queries, total_lines = _parse_with_progress(filepath, engine, upd)

        elif engine == "postgresql":
            from app.modules.log_analyzer.pg_parser import aggregate_patterns
            upd(15, "Parsing PostgreSQL log…")
            queries, total_lines = _parse_with_progress(filepath, "postgresql", upd)

        else:
            raise ValueError(f"Unsupported engine: {engine}")

        upd(55, f"Found {len(queries):,} slow entries. Filtering threshold >{threshold_ms}ms…")

        # Apply threshold filter — handle both duration_ms and query_time (seconds)
        def _get_dur(q):
            d = q.get("duration_ms") or q.get("durationMillis")
            if d is None and q.get("query_time") is not None:
                d = float(q["query_time"]) * 1000
            return d or 0
        queries = [q for q in queries if _get_dur(q) >= threshold_ms]

        upd(65, f"{len(queries):,} entries above threshold. Aggregating patterns…")
        # For mongo/mysql parsers, aggregate_patterns expects original format
        # We aggregate first then normalise in _build_result
        patterns = aggregate_patterns(queries)

        upd(80, f"{len(patterns):,} unique patterns found. Building analysis…")
        result, all_individual = _build_result(
            server, engine, filepath, queries, patterns, threshold_ms, total_lines)
        result["job_id"] = job_id

        upd(90, "Saving results…")
        meta_dir = _log_root() / ".meta"
        meta_dir.mkdir(exist_ok=True)
        date            = Path(filepath).stem.split(".")[0]
        result_file     = meta_dir / f"{server}_{date}_{job_id}_results.json"
        individual_file = meta_dir / f"{server}_{date}_{job_id}_individual.json.gz"
        result_file.write_text(json.dumps(result, indent=2, default=str))

        upd(96, f"Saving {len(all_individual):,} individual query records…")
        with gzip.open(individual_file, "wt") as f:
            json.dump(all_individual, f, default=str)

        _update_job(job_id,
            status=          "done",
            progress=        100,
            message=         f"Done — {len(queries):,} slow ops, {len(patterns):,} patterns",
            slow_ops=        len(queries),
            patterns=        len(patterns),
            result_file=     str(result_file),
            individual_file= str(individual_file),
        )

    except Exception as exc:
        logger.exception("Diagnosis failed for %s", filepath)
        _update_job(job_id, status="error", message=str(exc), progress=0)


def _normalise_query(q: dict) -> dict:
    """Normalise field names across mongo/mysql parsers to a common schema."""
    # Duration
    dur_ms = q.get("duration_ms") or q.get("durationMillis")
    if dur_ms is None and q.get("query_time") is not None:
        dur_ms = round(float(q["query_time"]) * 1000)
    # Namespace
    ns = q.get("namespace") or q.get("ns") or ""
    if not ns:
        db   = q.get("db_name") or q.get("db","")
        coll = q.get("collection","")
        ns   = f"{db}.{coll}" if db and coll else coll or db
    # Plan / index
    plan = q.get("plan_summary") or q.get("plan") or q.get("index_used","")
    # Op
    op = q.get("op") or q.get("operation") or q.get("command","")
    # Docs
    docs_ex  = q.get("docs_examined") or q.get("rows_examined") or 0
    docs_ret = q.get("docs_returned") or q.get("rows_sent") or 0
    return {
        "timestamp":     q.get("timestamp"),
        "duration_ms":   dur_ms or 0,
        "namespace":     ns,
        "op":            op,
        "pattern":       q.get("query_full") or q.get("query") or q.get("query_shape",""),
        "plan_summary":  plan,
        "index_used":    plan,
        "docs_examined": docs_ex,
        "docs_returned": docs_ret,
        "no_limit":      q.get("no_limit", False),
    }


def _normalise_pattern(p: dict) -> dict:
    """Normalise pattern/aggregate output across parsers."""
    # Duration fields
    total_ms = p.get("total_ms")
    if total_ms is None:
        total_ms = round(p.get("total_sec", 0) * 1000)
    avg_ms = p.get("avg_ms")
    if avg_ms is None:
        avg_ms = round(p.get("avg_sec", 0) * 1000)
    p99_ms = p.get("p99_ms")
    if p99_ms is None:
        p99_ms = round(p.get("max_sec", 0) * 1000)
    min_ms = p.get("min_ms")
    if min_ms is None:
        min_ms = round(p.get("min_sec", 0) * 1000)
    # Count
    count = p.get("count") or p.get("exec_count") or 0
    # Namespace
    ns = p.get("namespace") or p.get("db_name","")
    # Pattern
    pattern = p.get("pattern") or p.get("query") or p.get("query_shape","")
    # Plan
    plan = p.get("plan_summary") or p.get("plan") or p.get("index_used","")
    # no_index
    no_idx_count = p.get("no_index_count", 0)
    if not plan and no_idx_count:
        plan = "COLLSCAN"
    # Docs
    docs_ex = p.get("docs_examined") or p.get("rows_examined_total") or 0
    docs_ret = p.get("docs_returned") or p.get("rows_sent_total") or 0
    # Filter fields
    ff = p.get("filter_fields") or p.get("where_fields") or []
    return {
        "pattern":       pattern,
        "namespace":     ns,
        "op":            p.get("op") or p.get("operation",""),
        "count":         count,
        "total_ms":      total_ms,
        "avg_ms":        avg_ms,
        "p99_ms":        p99_ms,
        "min_ms":        min_ms,
        "docs_examined": docs_ex,
        "docs_returned": docs_ret,
        "plan_summary":  plan,
        "index_used":    plan,
        "no_index":      bool(no_idx_count) or plan == "COLLSCAN",
        "filter_fields": ff,
        "where_fields":  ff,
        "first_seen":    p.get("first_seen"),
        "last_seen":     p.get("last_seen"),
    }


def _fingerprint_fn(engine):
    """Return the per-engine function that maps a raw query string to the
    same masked fingerprint aggregate_patterns() grouped it by, so
    individual raw records can be correlated back to their pattern."""
    if engine == "mongodb":
        from app.modules.slow_log.mongo_parser import normalize_query
        return normalize_query
    if engine in ("mysql", "mariadb"):
        from app.modules.slow_log.mysql_parser import normalize_query
        return normalize_query
    if engine == "postgresql":
        from app.modules.log_analyzer.pg_parser import _fingerprint
        return _fingerprint
    return lambda s: s


def _build_result(server, engine, filepath, queries, patterns, threshold_ms, total_lines=0):
    # Normalise patterns to common schema
    patterns = [_normalise_pattern(p) for p in patterns]

    # Normalise individual queries, attaching a fingerprint (to correlate
    # each raw record back to its pattern) and a raw-log-line field (the
    # actual JSON line for Mongo, or the raw query text for SQL engines).
    fp_fn = _fingerprint_fn(engine)
    norm_queries = []
    for q in queries:
        nq = _normalise_query(q)
        nq["fingerprint"] = fp_fn(q.get("query") or "")
        nq["raw_line"]    = q.get("_raw_line") or q.get("query") or ""
        norm_queries.append(nq)
    queries = norm_queries

    durations = [q["duration_ms"] for q in queries if q.get("duration_ms")]
    durations_sorted = sorted(durations)
    n   = len(durations_sorted)
    p95 = durations_sorted[int(n * 0.95)] if n > 1 else (durations_sorted[-1] if durations_sorted else 0)
    p99 = durations_sorted[int(n * 0.99)] if n > 1 else (durations_sorted[-1] if durations_sorted else 0)
    avg = round(sum(durations) / n) if n else 0

    collscans = sum(1 for q in queries
                    if "COLLSCAN" in str(q.get("plan_summary",""))
                    or "COLLSCAN" in str(q.get("index_used","")))
    no_limit  = sum(1 for q in queries if q.get("no_limit"))
    namespaces = sorted({q.get("namespace") for q in queries if q.get("namespace")})

    # Timeline by hour
    timeline = {}
    for q in queries:
        ts = q.get("timestamp")
        if not ts:
            continue
        hour = str(ts)[:13]
        d    = q.get("duration_ms", 0)
        bucket = "gte5s" if d >= 5000 else ("1to5s" if d >= 1000 else "lt1s")
        if hour not in timeline:
            timeline[hour] = {"gte5s": 0, "1to5s": 0, "lt1s": 0}
        timeline[hour][bucket] += 1

    # Group individual queries by fingerprint so each pattern can carry its
    # own worst-case examples and a duration-bucket histogram.
    by_fingerprint = defaultdict(list)
    for q in queries:
        by_fingerprint[q.get("fingerprint", "")].append(q)

    def _pctile(sorted_asc, pct):
        if not sorted_asc:
            return 0
        idx = min(len(sorted_asc) - 1, int(len(sorted_asc) * pct))
        return sorted_asc[idx]

    for p in patterns:
        grp = by_fingerprint.get(p.get("pattern", ""), [])
        grp_sorted = sorted(grp, key=lambda q: q.get("duration_ms", 0), reverse=True)
        p["worst_cases"] = [
            {
                "timestamp":     g.get("timestamp"),
                "duration_ms":   g.get("duration_ms"),
                "docs_examined": g.get("docs_examined"),
                "docs_returned": g.get("docs_returned"),
            }
            for g in grp_sorted[:5]
        ]
        buckets = {"lt1s": 0, "s1to5": 0, "s5to30": 0, "gt30s": 0}
        for g in grp:
            d = g.get("duration_ms", 0)
            if d < 1000:
                buckets["lt1s"] += 1
            elif d < 5000:
                buckets["s1to5"] += 1
            elif d < 30000:
                buckets["s5to30"] += 1
            else:
                buckets["gt30s"] += 1
        p["duration_buckets"] = buckets

        durs_asc = sorted(g.get("duration_ms", 0) for g in grp)
        p["percentiles"] = {
            "p50": _pctile(durs_asc, 0.50),
            "p75": _pctile(durs_asc, 0.75),
            "p90": _pctile(durs_asc, 0.90),
            "p95": _pctile(durs_asc, 0.95),
            "p99": _pctile(durs_asc, 0.99),
        }

    top             = sorted(patterns, key=lambda x: x.get("total_ms", 0), reverse=True)[:100]
    top_individual  = sorted(queries, key=lambda q: q.get("duration_ms", 0), reverse=True)[:100]
    insights        = _generate_insights(engine, queries, patterns, collscans, no_limit, p99)
    suggestions     = _suggest_indexes(engine, top)

    result = {
        "server":    server,
        "engine":    engine,
        "filename":  Path(filepath).name,
        "threshold_ms": threshold_ms,
        "generated_at": datetime.utcnow().isoformat(),
        "summary": {
            "total_slow_ops":   len(queries),
            "avg_ms":           avg,
            "p95_ms":           p95,
            "p99_ms":           p99,
            "collscans":        collscans,
            "no_limit":         no_limit,
            "unique_patterns":  len(patterns),
            "log_lines_scanned": total_lines,
        },
        "namespaces":        namespaces,
        "timeline":          timeline,
        "top_queries":       top,
        "top_individual_queries": top_individual,
        "insights":          insights,
        "index_suggestions": suggestions,
    }
    return result, queries


def _generate_insights(engine, queries, patterns, collscans, no_limit, p99):
    insights = []
    if collscans > 0:
        ns = ""
        for p in sorted(patterns, key=lambda x: x.get("count", 0), reverse=True):
            if "COLLSCAN" in str(p.get("index_used", "")) or \
               "COLLSCAN" in str(p.get("plan_summary", "")):
                ns = p.get("namespace", "")
                break
        insights.append({
            "level": "critical",
            "title": f"{collscans:,} queries with no index (COLLSCAN)",
            "body": (f"These queries scan the entire collection on every execution. "
                     f"Worst offender: {ns}. Creating a targeted index can reduce "
                     f"latency by 99%+ for these queries."),
        })
    if p99 > 5000:
        insights.append({
            "level": "critical",
            "title": f"P99 latency is {p99/1000:.1f}s",
            "body": ("1 in 100 queries is taking over 5 seconds. "
                     "This directly impacts end users. Fix the top queries first."),
        })
    if no_limit > 0:
        insights.append({
            "level": "warning",
            "title": f"{no_limit:,} queries with no limit() clause",
            "body": ("Unbounded queries can return millions of documents. "
                     "Add .limit() to all application queries on these collections."),
        })
    if not insights:
        insights.append({
            "level": "ok",
            "title": "No critical issues detected",
            "body": "All slow queries appear to be using indexes. "
                    "Review the top queries table for further optimisation opportunities.",
        })
    return insights


def _suggest_indexes(engine, top_patterns):
    suggestions = []
    seen = set()
    for p in top_patterns:
        idx_used = str(p.get("index_used","")) + str(p.get("plan_summary",""))
        if "COLLSCAN" not in idx_used:
            continue
        ns  = p.get("namespace","")
        key = ns
        if key in seen:
            continue
        seen.add(key)
        collection = ns.split(".")[-1] if "." in ns else ns
        fields     = p.get("filter_fields") or p.get("where_fields") or []
        if not fields:
            continue
        if engine == "mongodb":
            idx = ", ".join(f'"{f}": 1' for f in fields[:3])
            cmd = (f'db.{collection}.createIndex(\n'
                   f'  {{ {idx} }},\n'
                   f'  {{ name: "{collection}_idx", background: true }}\n'
                   f')')
        elif engine in ("mysql", "mariadb"):
            cols = ", ".join(fields[:3])
            cmd  = (f'ALTER TABLE {collection}\n'
                    f'  ADD INDEX idx_{collection}_{fields[0]} ({cols});')
        else:
            cols = ", ".join(fields[:3])
            cmd  = (f'CREATE INDEX CONCURRENTLY idx_{collection}_{fields[0]}\n'
                    f'  ON {collection} ({cols});')
        suggestions.append({
            "impact":    "high" if p.get("count", 0) > 50 else "medium",
            "count":     p.get("count", 0),
            "namespace": ns,
            "cmd":       cmd,
            "note":      f"Fixes {p.get('count',0):,} COLLSCAN queries · avg {p.get('avg_ms',0)}ms",
        })
        if len(suggestions) >= 5:
            break
    return suggestions
