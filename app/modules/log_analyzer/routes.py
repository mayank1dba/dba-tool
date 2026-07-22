"""
Log Analyzer — push-based centralized log analysis.

DB servers push compressed log files nightly via:
  POST /log-analyzer/api/push  (curl from cron on DB server)

The DBA tool stores, parses, and presents analysis.

Routes:
  GET  /log-analyzer/                    - main UI
  POST /log-analyzer/api/push            - receive log file from DB server
  GET  /log-analyzer/api/servers         - list servers with logs
  GET  /log-analyzer/api/files/<srv>     - list log files for a server
  POST /log-analyzer/api/parse           - trigger parse for a file
  GET  /log-analyzer/api/status/<job_id> - poll parse job progress
  GET  /log-analyzer/api/results/<srv>/<date> - get parsed results
  GET  /log-analyzer/api/export/<srv>/<date>  - download CSV
  POST /log-analyzer/api/cleanup         - manual cleanup old files
"""

import gzip
import hashlib
import json
import logging
import os
import shutil
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import login_required

logger = logging.getLogger(__name__)

log_analyzer_bp = Blueprint("slow_log_insights", __name__)

PUSH_TOKEN_ENV = "LOG_PUSH_TOKEN"
LOG_RETENTION_DAYS = 7

def _log_root() -> Path:
    base = os.environ.get("LOG_STORE_PATH",
           os.path.join(os.path.dirname(__file__), "..", "..", "..", "logs"))
    p = Path(base).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p

def _meta_path(server_name: str) -> Path:
    m = _log_root() / ".meta"
    m.mkdir(exist_ok=True)
    return m / f"{server_name}.json"

def _read_meta(server_name: str) -> dict:
    p = _meta_path(server_name)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {}

def _write_meta(server_name: str, data: dict):
    _meta_path(server_name).write_text(json.dumps(data, indent=2, default=str))

# in-memory job store
_jobs: dict[str, dict] = {}


# ── push endpoint (called from DB servers via curl) ───────────────────────
@log_analyzer_bp.route("/api/push", methods=["POST"])
def receive_log():
    """Receive a log file pushed from a DB server."""
    token = request.headers.get("X-Token") or request.form.get("token")
    expected = os.environ.get(PUSH_TOKEN_ENV, "")
    if not expected:
        return jsonify({"error": "Push token not configured on server"}), 500
    if token != expected:
        return jsonify({"error": "Invalid token"}), 401

    server  = request.form.get("server", "").strip()
    engine  = request.form.get("engine", "").strip().lower()
    date    = request.form.get("date", datetime.utcnow().strftime("%Y-%m-%d")).strip()

    if not server or not engine:
        return jsonify({"error": "server and engine are required"}), 400
    if engine not in ("mongodb", "mysql", "mariadb", "postgresql"):
        return jsonify({"error": f"Unsupported engine: {engine}"}), 400

    f = request.files.get("file")
    if not f:
        return jsonify({"error": "No file uploaded"}), 400

    # Save to disk
    server_dir = _log_root() / server
    server_dir.mkdir(parents=True, exist_ok=True)
    ext      = "slow.gz" if engine in ("mysql", "mariadb") else "log.gz"
    filename = f"{date}.{ext}"
    dest     = server_dir / filename

    try:
        f.save(str(dest))
        size_mb = round(dest.stat().st_size / 1048576, 1)
        logger.info("Log received: server=%s engine=%s date=%s size=%.1fMB",
                    server, engine, date, size_mb)
    except Exception as exc:
        return jsonify({"error": f"Save failed: {exc}"}), 500

    # Update meta
    meta = _read_meta(server)
    meta.update({
        "server": server, "engine": engine,
        "last_push": datetime.utcnow().isoformat(),
        "last_size_mb": size_mb,
        "status": "received",
    })
    _write_meta(server, meta)

    # Auto-trigger parse in background
    job_id = _start_parse_job(server, engine, date, str(dest), current_app._get_current_object())

    return jsonify({
        "saved": True, "size_mb": size_mb,
        "filename": filename, "job_id": job_id,
        "message": f"File received. Parsing started (job {job_id})"
    }), 200


# ── UI ────────────────────────────────────────────────────────────────────
@log_analyzer_bp.route("/")
@login_required
def index():
    return render_template("slow_log_insights/index.html")


# ── list servers that have logs ───────────────────────────────────────────
@log_analyzer_bp.route("/api/servers")
@login_required
def list_servers():
    root = _log_root()
    servers = []
    for d in sorted(root.iterdir()):
        if d.is_dir() and d.name != ".meta":
            meta  = _read_meta(d.name)
            files = sorted([f.name for f in d.glob("*.gz")], reverse=True)
            servers.append({
                "name":       d.name,
                "engine":     meta.get("engine", "unknown"),
                "last_push":  meta.get("last_push"),
                "last_size_mb": meta.get("last_size_mb"),
                "status":     meta.get("status", "unknown"),
                "slow_ops":   meta.get("slow_ops_found", 0),
                "files":      files[:7],
            })
    return jsonify(servers)


# ── list files for a server ───────────────────────────────────────────────
@log_analyzer_bp.route("/api/files/<server_name>")
@login_required
def list_files(server_name: str):
    d = _log_root() / server_name
    if not d.exists():
        return jsonify([])
    files = []
    for f in sorted(d.glob("*.gz"), reverse=True)[:30]:
        meta = _read_meta(server_name)
        files.append({
            "filename": f.name,
            "date":     f.stem.split(".")[0],
            "size_mb":  round(f.stat().st_size / 1048576, 1),
            "parsed":   meta.get("status") == "parsed",
            "slow_ops": meta.get("slow_ops_found", 0),
        })
    return jsonify(files)


# ── trigger parse ─────────────────────────────────────────────────────────
@log_analyzer_bp.route("/api/parse", methods=["POST"])
@login_required
def trigger_parse():
    data   = request.get_json() or {}
    server = data.get("server", "").strip()
    date   = data.get("date", "").strip()
    meta   = _read_meta(server)
    engine = meta.get("engine", data.get("engine", ""))

    d = _log_root() / server
    # Find the file
    candidates = list(d.glob(f"{date}.*gz")) if d.exists() else []
    if not candidates:
        return jsonify({"error": "File not found"}), 404

    filepath = str(candidates[0])
    job_id   = _start_parse_job(server, engine, date, filepath,
                                current_app._get_current_object())
    return jsonify({"job_id": job_id})


# ── poll job status ───────────────────────────────────────────────────────
@log_analyzer_bp.route("/api/status/<job_id>")
@login_required
def job_status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


# ── get results ───────────────────────────────────────────────────────────
@log_analyzer_bp.route("/api/results/<server_name>/<date>")
@login_required
def get_results(server_name: str, date: str):
    result_file = _log_root() / ".meta" / f"{server_name}_{date}_results.json"
    if not result_file.exists():
        return jsonify({"error": "Not parsed yet"}), 404
    try:
        return jsonify(json.loads(result_file.read_text()))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── export CSV ────────────────────────────────────────────────────────────
@log_analyzer_bp.route("/api/export/<server_name>/<date>")
@login_required
def export_csv(server_name: str, date: str):
    import csv, io
    from flask import Response
    result_file = _log_root() / ".meta" / f"{server_name}_{date}_results.json"
    if not result_file.exists():
        return jsonify({"error": "Not parsed yet"}), 404
    data = json.loads(result_file.read_text())
    queries = data.get("top_queries", [])
    buf = io.StringIO()
    w   = csv.writer(buf)
    w.writerow(["rank","pattern","collection","operation","count",
                "avg_ms","p99_ms","total_time_s","docs_examined","index_used"])
    for i, q in enumerate(queries, 1):
        w.writerow([i, q.get("pattern",""), q.get("namespace",""),
                    q.get("op",""), q.get("count",0),
                    q.get("avg_ms",0), q.get("p99_ms",0),
                    round(q.get("total_ms",0)/1000,1),
                    q.get("docs_examined",0), q.get("index_used","")])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = \
        f'attachment; filename="{server_name}_{date}_slow_queries.csv"'
    return resp


# ── manual cleanup ────────────────────────────────────────────────────────
@log_analyzer_bp.route("/api/cleanup", methods=["POST"])
@login_required
def manual_cleanup():
    freed, count = _do_cleanup()
    return jsonify({"freed_mb": freed, "files_deleted": count})


# ── background parse ──────────────────────────────────────────────────────
def _start_parse_job(server: str, engine: str, date: str,
                     filepath: str, app) -> str:
    job_id = str(uuid.uuid4())[:8]
    _jobs[job_id] = {
        "id": job_id, "server": server, "engine": engine,
        "date": date, "status": "running", "progress": 0,
        "message": "Starting parse…", "started": datetime.utcnow().isoformat(),
    }

    def run():
        try:
            with app.app_context():
                _parse_log(job_id, server, engine, date, filepath)
        except Exception as exc:
            _jobs[job_id].update({"status": "error", "message": str(exc)})

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return job_id


def _parse_log(job_id: str, server: str, engine: str, date: str, filepath: str):
    job = _jobs[job_id]

    def upd(pct, msg):
        job.update({"progress": pct, "message": msg})

    upd(5, "Opening log file…")

    try:
        opener = gzip.open if filepath.endswith(".gz") else open
        mode   = "rt"

        if engine == "mongodb":
            from app.modules.slow_log.mongo_parser import parse_file, aggregate_patterns
            upd(10, "Parsing MongoDB log…")
            queries = parse_file(filepath)
        elif engine in ("mysql", "mariadb"):
            from app.modules.slow_log.mysql_parser import parse_file, aggregate_patterns
            upd(10, "Parsing MySQL/MariaDB slow log…")
            queries = parse_file(filepath)
        elif engine == "postgresql":
            from app.modules.log_analyzer.pg_parser import parse_file, aggregate_patterns
            upd(10, "Parsing PostgreSQL log…")
            queries = parse_file(filepath)
        else:
            raise ValueError(f"Unsupported engine: {engine}")

        upd(60, f"Parsed {len(queries)} slow entries. Aggregating patterns…")
        patterns = aggregate_patterns(queries)

        upd(80, "Computing statistics…")
        result = _build_result(server, engine, date, queries, patterns)

        upd(90, "Saving results…")
        result_file = _log_root() / ".meta" / f"{server}_{date}_results.json"
        result_file.write_text(json.dumps(result, indent=2, default=str))

        meta = _read_meta(server)
        meta.update({
            "status":        "parsed",
            "last_parsed":   datetime.utcnow().isoformat(),
            "slow_ops_found": len(queries),
        })
        _write_meta(server, meta)

        upd(100, f"Done — {len(queries)} slow ops found")
        job["status"] = "done"
        job["slow_ops"] = len(queries)

    except Exception as exc:
        logger.exception("Parse failed job=%s", job_id)
        job.update({"status": "error", "message": str(exc), "progress": 0})


def _build_result(server: str, engine: str, date: str,
                  queries: list, patterns: list) -> dict:
    import statistics
    durations = [q.get("duration_ms", 0) for q in queries if q.get("duration_ms")]
    if durations:
        durations_sorted = sorted(durations)
        n   = len(durations_sorted)
        p95 = durations_sorted[int(n * 0.95)] if n > 1 else durations_sorted[-1]
        p99 = durations_sorted[int(n * 0.99)] if n > 1 else durations_sorted[-1]
        avg = round(sum(durations) / n)
    else:
        p95 = p99 = avg = 0

    # Timeline — count by hour
    timeline = {}
    for q in queries:
        ts = q.get("timestamp")
        if ts:
            try:
                hour = str(ts)[:13]
                d    = q.get("duration_ms", 0)
                if d >= 5000:
                    timeline.setdefault(hour, {"gte5s":0,"1to5s":0,"lt1s":0})["gte5s"] += 1
                elif d >= 1000:
                    timeline.setdefault(hour, {"gte5s":0,"1to5s":0,"lt1s":0})["1to5s"] += 1
                else:
                    timeline.setdefault(hour, {"gte5s":0,"1to5s":0,"lt1s":0})["lt1s"] += 1
            except Exception:
                pass

    # COLLSCAN count
    collscans = sum(1 for q in queries if "COLLSCAN" in str(q.get("plan_summary",""))
                    or "COLLSCAN" in str(q.get("index_used","")))
    no_limit  = sum(1 for q in queries if q.get("no_limit"))

    # Build insights
    insights = _generate_insights(engine, queries, patterns, collscans, no_limit, p99)

    # Top queries — sort by total time
    top = sorted(patterns, key=lambda x: x.get("total_ms",0), reverse=True)[:50]

    # Index suggestions
    suggestions = _suggest_indexes(engine, top)

    return {
        "server": server, "engine": engine, "date": date,
        "generated_at": datetime.utcnow().isoformat(),
        "summary": {
            "total_slow_ops": len(queries),
            "avg_ms": avg, "p95_ms": p95, "p99_ms": p99,
            "collscans": collscans, "no_limit": no_limit,
            "unique_patterns": len(patterns),
        },
        "timeline": timeline,
        "top_queries": top,
        "insights": insights,
        "index_suggestions": suggestions,
    }


def _generate_insights(engine, queries, patterns, collscans, no_limit, p99):
    insights = []

    if collscans > 0:
        top_collscan = next((p for p in sorted(patterns,
                             key=lambda x: x.get("count",0), reverse=True)
                             if "COLLSCAN" in str(p.get("index_used",""))), None)
        ns = top_collscan.get("namespace","") if top_collscan else ""
        insights.append({
            "level": "critical",
            "title": f"{collscans:,} queries with no index (COLLSCAN)",
            "body": (f"These queries scan the entire collection every time. "
                     f"Worst offender: {ns}. "
                     f"Creating the right index could reduce latency by 99%+."),
        })

    if p99 > 5000:
        insights.append({
            "level": "critical",
            "title": f"P99 latency is {p99/1000:.1f}s — very high",
            "body": ("1 in 100 queries takes over 5 seconds. "
                     "This directly impacts end-user experience. "
                     "Focus on the top queries in the table below."),
        })

    if no_limit > 0:
        insights.append({
            "level": "warning",
            "title": f"{no_limit:,} queries have no limit() clause",
            "body": ("Unbounded queries can return millions of documents "
                     "and consume all available memory. "
                     "Add .limit() to all application queries."),
        })

    if not insights:
        insights.append({
            "level": "ok",
            "title": "No critical issues found",
            "body": "All slow queries appear to be using indexes. "
                    "Review the top queries table for further optimisation.",
        })

    return insights


def _suggest_indexes(engine: str, top_patterns: list) -> list:
    suggestions = []
    seen = set()
    for p in top_patterns:
        if "COLLSCAN" not in str(p.get("index_used","")) and \
           "COLLSCAN" not in str(p.get("plan_summary","")):
            continue
        ns      = p.get("namespace","")
        pattern = p.get("pattern","")
        key     = f"{ns}:{pattern[:40]}"
        if key in seen:
            continue
        seen.add(key)
        # Simple field extraction from pattern
        collection = ns.split(".")[-1] if "." in ns else ns
        cmd = _build_index_cmd(engine, collection, pattern, p)
        if cmd:
            suggestions.append({
                "impact": "high" if p.get("count",0) > 100 else "medium",
                "count":  p.get("count",0),
                "namespace": ns,
                "cmd": cmd,
                "note": f"Fixes {p.get('count',0):,} COLLSCAN queries · "
                        f"avg {p.get('avg_ms',0)}ms",
            })
        if len(suggestions) >= 5:
            break
    return suggestions


def _build_index_cmd(engine: str, collection: str, pattern: str, p: dict) -> str:
    if engine == "mongodb":
        fields = p.get("filter_fields", [])
        if not fields:
            return ""
        idx = ", ".join(f'"{f}": 1' for f in fields[:3])
        return (f'db.{collection}.createIndex(\n'
                f'  {{ {idx} }},\n'
                f'  {{ background: true }}\n'
                f')')
    elif engine in ("mysql", "mariadb"):
        fields = p.get("where_fields", [])
        if not fields:
            return ""
        cols = ", ".join(fields[:3])
        return (f'ALTER TABLE {collection}\n'
                f'  ADD INDEX idx_{collection}_{fields[0]} ({cols});')
    elif engine == "postgresql":
        fields = p.get("where_fields", [])
        if not fields:
            return ""
        cols = ", ".join(fields[:3])
        return (f'CREATE INDEX CONCURRENTLY idx_{collection}_{fields[0]}\n'
                f'  ON {collection} ({cols});')
    return ""


# ── cleanup ───────────────────────────────────────────────────────────────
def _do_cleanup(days: int = LOG_RETENTION_DAYS) -> tuple[float, int]:
    cutoff    = datetime.utcnow() - timedelta(days=days)
    freed_mb  = 0.0
    count     = 0
    root      = _log_root()
    for server_dir in root.iterdir():
        if not server_dir.is_dir() or server_dir.name == ".meta":
            continue
        for f in server_dir.glob("*.gz"):
            try:
                mtime = datetime.fromtimestamp(f.stat().st_mtime)
                if mtime < cutoff:
                    freed_mb += f.stat().st_size / 1048576
                    f.unlink()
                    count += 1
            except Exception:
                pass
    # Also clean result files
    meta_dir = root / ".meta"
    for f in meta_dir.glob("*_results.json"):
        try:
            mtime = datetime.fromtimestamp(f.stat().st_mtime)
            if mtime < cutoff:
                f.unlink()
        except Exception:
            pass
    logger.info("Cleanup: deleted %d files, freed %.1f MB", count, freed_mb)
    return round(freed_mb, 1), count


def run_nightly_cleanup(app):
    """Called by APScheduler nightly."""
    with app.app_context():
        freed, count = _do_cleanup()
        logger.info("Nightly log cleanup: %d files, %.1f MB freed", count, freed)
