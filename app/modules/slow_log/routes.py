"""
Slow Log Analyzer routes.

5-step wizard, each step is a POST AJAX endpoint returning JSON.
The processing step (Step 4) launches a background thread and returns
a job_id immediately; the client polls /api/status/<job_id> every 2s.

SSH credentials are passed in each request (never stored) since the
user fills them in Step 1 and the JS keeps them in memory only.

Step endpoints:
  POST /slow-log/api/test-ssh      - Step 1: verify SSH connectivity
  POST /slow-log/api/detect-log    - Step 2: auto-detect log path + file info
  POST /slow-log/api/estimate      - Step 3: estimate filtered output size
  POST /slow-log/api/process       - Step 4: start background job
  GET  /slow-log/api/status/<id>   - Step 4: poll job progress
  GET  /slow-log/api/results/<id>  - Step 5: get parsed results
  GET  /slow-log/api/export/<id>   - Step 5: download CSV
  POST /slow-log/api/cleanup/<id>  - Step 5: delete local temp file
"""

import csv
import io
import logging
import os
import threading
import uuid
from datetime import datetime

from flask import Blueprint, current_app, jsonify, render_template, request

from app.auth import min_role_required
from app.models.server import Server
from app.models.tool_user import ToolRole

logger = logging.getLogger(__name__)

# Server-side bounds for the wizard's numeric inputs — generous ceilings
# grounded in what the UI actually offers (period-select tops out at 48h,
# min-query-time has an HTML min="0.1" hint), not new arbitrary limits.
# Neither bound is enforced client-side beyond the fixed dropdown, so a
# direct API caller needs a server-side floor/ceiling regardless.
_MIN_HOURS, _MAX_HOURS = 1, 720          # up to 30 days
_MIN_QUERY_TIME_MAX = 3600.0             # 1 hour threshold ceiling


def _parse_bounded_int(value, lo, hi, field_name):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a whole number.")
    if not (lo <= parsed <= hi):
        raise ValueError(f"{field_name} must be between {lo} and {hi}.")
    return parsed


def _parse_bounded_float(value, lo, hi, field_name):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a number.")
    if not (lo <= parsed <= hi):
        raise ValueError(f"{field_name} must be between {lo} and {hi}.")
    return parsed

def _cleanup_old_slices(app) -> int:
    """
    Delete Log Analyzer working files (logs/slow_logs/*) older than
    SLOW_LOG_RETENTION_DAYS. Called before each new analysis run — no
    background scheduler required, and a wizard that is never used never
    touches the disk. Returns number of files removed.
    """
    import time as _time

    retention_days = app.config.get("SLOW_LOG_RETENTION_DAYS", 7)
    cutoff = _time.time() - retention_days * 86400
    local_dir = os.path.join(app.root_path, "..", "logs", "slow_logs")
    removed = 0
    try:
        if os.path.isdir(local_dir):
            for name in os.listdir(local_dir):
                fp = os.path.join(local_dir, name)
                try:
                    if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                        os.remove(fp)
                        removed += 1
                except OSError:
                    continue
        if removed:
            logger.info("Slow-log cleanup: removed %d file(s) older than %d days",
                        removed, retention_days)
    except Exception:  # noqa: BLE001 — cleanup must never break an analysis
        logger.exception("Slow-log cleanup failed (non-fatal)")
    return removed


slow_log_bp = Blueprint("slow_log", __name__, template_folder="../../templates/slow_log")

# In-memory job store. Fine for a single-DBA internal tool.
# Key: job_id (8-char hex), Value: job state dict
_jobs: dict[str, dict] = {}


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

@slow_log_bp.route("/")
@min_role_required(ToolRole.READONLY)
def index():
    from app.models.project import Project
    projects = Project.query.order_by(Project.name.asc()).all()
    servers = Server.query.filter_by(is_active=True).order_by(
        Server.project_id, Server.name
    ).all()
    return render_template("slow_log/index.html", projects=projects, servers=servers)


# --------------------------------------------------------------------------
# Step 1: Test SSH connection
# --------------------------------------------------------------------------

@slow_log_bp.route("/api/test-ssh", methods=["POST"])
@min_role_required(ToolRole.READONLY)
def test_ssh():
    data = request.get_json()
    ssh_host_raw = data.get("ssh_host", "")
    ssh_port_raw = data.get("ssh_port", 22)
    ssh_user = data.get("ssh_user", "").strip()
    ssh_password = data.get("ssh_password", "")

    if not all([ssh_host_raw.strip() if ssh_host_raw else "", ssh_user, ssh_password]):
        return jsonify({"ok": False, "message": "SSH host, username and password are required."})

    from app.modules.slow_log.ssh_service import SSHError, get_client, exec_command, validate_ssh_target
    client = None
    try:
        ssh_host, ssh_port = validate_ssh_target(ssh_host_raw, ssh_port_raw)
        client = get_client(
            ssh_host, ssh_port, ssh_user, ssh_password,
            host_key_policy=current_app.config.get("SSH_HOST_KEY_POLICY", "strict"),
            known_hosts_path=current_app.config.get("SSH_KNOWN_HOSTS_FILE"),
        )
        _, out, _ = exec_command(client, "echo OK && uname -n", timeout=10)
        hostname = out.replace("OK", "").strip()
        return jsonify({"ok": True, "message": f"Connected. Server hostname: {hostname}"})
    except SSHError as exc:
        return jsonify({"ok": False, "message": str(exc)})
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------
# Step 2: Detect log path + check file info
# --------------------------------------------------------------------------

@slow_log_bp.route("/api/detect-log", methods=["POST"])
@min_role_required(ToolRole.READONLY)
def detect_log():
    from app.modules.slow_log.ssh_service import SSHError, validate_ssh_target

    data = request.get_json()
    server_id = data.get("server_id")
    ssh_user = data.get("ssh_user", "").strip()
    ssh_password = data.get("ssh_password", "")

    try:
        ssh_host, ssh_port = validate_ssh_target(data.get("ssh_host", ""), data.get("ssh_port", 22))
    except SSHError as exc:
        return jsonify({"ok": False, "message": str(exc)})

    server = Server.query.get(server_id)
    if not server:
        return jsonify({"ok": False, "message": "Server not found."})

    connect_timeout = current_app.config["REMOTE_CONNECT_TIMEOUT_SECONDS"]
    query_timeout = current_app.config["REMOTE_QUERY_TIMEOUT_SECONDS"]

    from app.modules.slow_log.log_detector import (
        detect_mongodb_log_path,
        detect_mysql_log_path,
    )
    from app.models.server import DatabaseType

    db_result = {}
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        db_result = detect_mysql_log_path(server, connect_timeout, query_timeout)
    elif server.db_type == DatabaseType.MONGODB:
        db_result = detect_mongodb_log_path(server, connect_timeout, query_timeout)
    else:
        return jsonify({"ok": False, "message": f"Log analysis not supported for {server.db_type.value}."})

    if "error" in db_result and not db_result.get("log_path"):
        return jsonify({"ok": False, "message": f"DB detection failed: {db_result['error']}"})

    detected_path = db_result.get("log_path")

    # Now SSH to check if the file exists and get sizes
    from app.modules.slow_log.ssh_service import (
        SSHError, get_client, exec_command, get_file_info,
        get_disk_free_gb, get_local_disk_free_gb,
    )
    client = None
    file_info = None
    server_free_gb = None

    try:
        client = get_client(
            ssh_host, ssh_port, ssh_user, ssh_password,
            host_key_policy=current_app.config.get("SSH_HOST_KEY_POLICY", "strict"),
            known_hosts_path=current_app.config.get("SSH_KNOWN_HOSTS_FILE"),
        )
        if detected_path:
            file_info = get_file_info(client, detected_path)
            server_free_gb = get_disk_free_gb(client, os.path.dirname(detected_path))
    except SSHError as exc:
        return jsonify({"ok": False, "message": f"SSH failed: {exc}"})
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    # Local container free disk
    local_free_gb = get_local_disk_free_gb("/tmp")

    # Determine safety rating
    size_status = "ok"
    size_note = ""
    if file_info:
        gb = file_info["size_gb"]
        if gb > 10:
            size_status = "danger"
            size_note = f"{gb} GB is very large. Filtering will be slow and transfer may be large."
        elif gb > 3:
            size_status = "warning"
            size_note = f"{gb} GB — filtering will take 1-2 minutes."
        else:
            size_note = f"{file_info['size_mb']} MB — safe to proceed."

    return jsonify({
        "ok": True,
        "detected_path": detected_path,
        "log_enabled": db_result.get("log_enabled", True),
        "long_query_time": db_result.get("long_query_time"),
        "file_info": file_info,
        "server_free_gb": server_free_gb,
        "local_free_gb": local_free_gb,
        "size_status": size_status,
        "size_note": size_note,
        "db_config": {k: v for k, v in db_result.items()
                      if k not in ("log_path", "error")},
    })


# --------------------------------------------------------------------------
# Step 3: Estimate filtered output size
# --------------------------------------------------------------------------

@slow_log_bp.route("/api/estimate", methods=["POST"])
@min_role_required(ToolRole.READONLY)
def estimate():
    import shlex

    from app.modules.slow_log.ssh_service import (
        SSHError, get_client, exec_command, validate_db_type,
        validate_remote_path, validate_ssh_target,
    )

    data = request.get_json()
    ssh_user = data.get("ssh_user", "").strip()
    ssh_password = data.get("ssh_password", "")

    try:
        ssh_host, ssh_port = validate_ssh_target(data.get("ssh_host", ""), data.get("ssh_port", 22))
        log_file = validate_remote_path(data.get("log_file", ""), "log_file")
        db_type = validate_db_type(data.get("db_type", "mysql"))
        hours = _parse_bounded_int(data.get("hours", 24), _MIN_HOURS, _MAX_HOURS, "hours")
        min_query_time = _parse_bounded_float(
            data.get("min_query_time", 1.0), 0.0, _MIN_QUERY_TIME_MAX, "min_query_time")
    except (SSHError, ValueError) as exc:
        return jsonify({"ok": False, "message": str(exc)})

    client = None
    try:
        client = get_client(
            ssh_host, ssh_port, ssh_user, ssh_password,
            host_key_policy=current_app.config.get("SSH_HOST_KEY_POLICY", "strict"),
            known_hosts_path=current_app.config.get("SSH_KNOWN_HOSTS_FILE"),
        )

        # Every interpolated argument below is passed through shlex.quote()
        # — never rely on the surrounding manual quotes alone (that was
        # exactly the bug: a log_file/pattern containing a literal `"`
        # could previously break out of the hand-written double quotes and
        # reach the remote shell). db_type/hours/min_query_time are already
        # constrained by the allow-list/bounds checks above, so only
        # log_file and the grep pattern genuinely need quoting here.
        if db_type in ("mysql", "mariadb"):
            # Quick estimate: count # Time: lines matching the date range
            # and Query_time >= threshold
            cutoff_date = _cutoff_date_str(hours)
            pattern = f"# Time: {cutoff_date}"
            estimate_cmd = (
                f"grep -c {shlex.quote(pattern)} {shlex.quote(log_file)} "
                f"2>/dev/null || echo 0"
            )
            _, out, _ = exec_command(client, estimate_cmd, timeout=60)
            try:
                est_queries = int(out.strip())
            except ValueError:
                est_queries = 0

            # Estimate file size: average slow query block is ~500 bytes
            est_size_mb = round(est_queries * 500 / 1024 / 1024, 2)

        else:  # mongodb
            cutoff_date = _cutoff_date_str(hours)
            pattern = f'"{cutoff_date}'
            estimate_cmd = (
                f"grep -c {shlex.quote(pattern)} {shlex.quote(log_file)} "
                f"2>/dev/null || echo 0"
            )
            _, out, _ = exec_command(client, estimate_cmd, timeout=60)
            try:
                est_queries = int(out.strip())
            except ValueError:
                est_queries = 0
            est_size_mb = round(est_queries * 800 / 1024 / 1024, 2)

        # Build the grep preview command for display
        if db_type in ("mysql", "mariadb"):
            from app.modules.slow_log.mysql_parser import build_filter_script
            preview = _build_grep_preview_mysql(log_file, hours, min_query_time)
        else:
            from app.modules.slow_log.mongo_parser import build_filter_script
            preview = _build_grep_preview_mongo(log_file, hours, int(min_query_time * 1000))

        return jsonify({
            "ok": True,
            "estimated_queries": est_queries,
            "estimated_size_mb": est_size_mb,
            "grep_preview": preview,
        })
    except SSHError as exc:
        return jsonify({"ok": False, "message": str(exc)})
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------
# Step 4: Start processing job (background thread)
# --------------------------------------------------------------------------

@slow_log_bp.route("/api/process", methods=["POST"])
@min_role_required(ToolRole.DBA)
def start_process():
    """
    DBA-minimum: this is the one slow_log route that actually mutates a
    customer's production server — it writes a filtered log file into
    /tmp on that server (via the remote filter script) and then deletes
    it (see _run_job below). test-ssh/detect-log/estimate and the rest of
    the wizard's read-only steps are READONLY-minimum (view + run checks,
    per ToolRole's own documented semantics) — VIEWER (dashboard-only)
    must never be able to trigger an SSH connection attempt through this
    module at all, mutating or not.
    """
    from app.modules.slow_log.ssh_service import SSHError, validate_db_type, validate_remote_path, validate_ssh_target

    data = request.get_json() or {}
    # Validated here, synchronously, before any job row exists or thread
    # is spawned — the background thread (_run_job) independently
    # re-validates the same fields as defense in depth, since it runs
    # from its own copy of `data` on a separate thread.
    try:
        validate_ssh_target(data.get("ssh_host", ""), data.get("ssh_port", 22))
        validate_remote_path(data.get("log_file", ""), "log_file")
        validate_db_type(data.get("db_type", "mysql"))
        _parse_bounded_int(data.get("hours", 24), _MIN_HOURS, _MAX_HOURS, "hours")
        _parse_bounded_float(data.get("min_query_time", 1.0), 0.0, _MIN_QUERY_TIME_MAX, "min_query_time")
    except (SSHError, ValueError) as exc:
        return jsonify({"ok": False, "message": str(exc)})

    job_id = uuid.uuid4().hex[:8]
    _jobs[job_id] = {
        "status": "running",
        "steps": [],
        "result": None,
        "error": None,
        "local_file": None,
    }

    thread = threading.Thread(
        target=_run_job,
        args=(job_id, data, current_app._get_current_object()),
        daemon=True,
    )
    thread.start()

    return jsonify({"ok": True, "job_id": job_id})


@slow_log_bp.route("/api/status/<job_id>")
@min_role_required(ToolRole.READONLY)
def job_status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"status": "not_found"})
    return jsonify({
        "status": job["status"],
        "steps": job["steps"],
        "error": job.get("error"),
    })


@slow_log_bp.route("/api/results/<job_id>")
@min_role_required(ToolRole.READONLY)
def job_results(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"ok": False, "message": "Job not found."})
    if job["status"] != "done":
        return jsonify({"ok": False, "message": "Job not complete yet."})
    return jsonify({"ok": True, "result": job["result"]})


# --------------------------------------------------------------------------
# Step 5: Export CSV + cleanup
# --------------------------------------------------------------------------

@slow_log_bp.route("/api/export/<job_id>")
@min_role_required(ToolRole.READONLY)
def export_csv(job_id: str):
    from flask import Response
    job = _jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"ok": False, "message": "Job not found or not complete."})

    patterns = job["result"].get("patterns", [])
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=[
        "query", "exec_count", "total_sec", "avg_sec", "max_sec",
        "rows_examined_total", "rows_sent_total", "no_index_count",
        "db_name", "first_seen", "last_seen",
    ])
    writer.writeheader()
    for p in patterns:
        writer.writerow({k: p.get(k, "") for k in writer.fieldnames})

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=slow_queries_{ts}.csv"},
    )


@slow_log_bp.route("/api/cleanup/<job_id>", methods=["POST"])
@min_role_required(ToolRole.READONLY)
def cleanup_job(job_id: str):
    """
    READONLY minimum, not DBA: this is the normal end-of-wizard step
    (Step 5) that deletes the LOCAL scratch file this tool downloaded to
    its own container after a completed job — it never touches the
    remote/customer server (that deletion already happened inside
    _run_job via delete_remote_file(), gated by /api/process being
    DBA-minimum). Deleting your own already-viewed local temp file is the
    same "view + run checks" tier as the rest of this wizard's read-only
    steps, not a reason to elevate to DBA on its own.
    """
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"ok": False, "message": "Job not found."})

    local_file = job.get("local_file")
    deleted = False
    if local_file and os.path.exists(local_file):
        try:
            os.remove(local_file)
            deleted = True
        except OSError as exc:
            logger.warning("Could not delete local file %s: %s", local_file, exc)

    _jobs.pop(job_id, None)
    return jsonify({"ok": True, "deleted": deleted})


# --------------------------------------------------------------------------
# Background job runner
# --------------------------------------------------------------------------

def _run_job(job_id: str, params: dict, app) -> None:
    import shlex

    from app.modules.slow_log.ssh_service import (
        SSHError, get_client, exec_command, sftp_get, delete_remote_file,
        validate_db_type, validate_remote_path, validate_ssh_target,
    )
    from app.modules.slow_log import mysql_parser, mongo_parser

    def add_step(num, status, message, data=None):
        _jobs[job_id]["steps"].append({
            "step": num, "status": status, "message": message, "data": data or {}
        })

    client = None
    with app.app_context():
        try:
            # Re-validated here even though start_process already validated
            # the same fields synchronously — this function runs on its own
            # thread from its own copy of `params`, so it must not trust
            # that the caller's checks actually ran (defense in depth, same
            # reasoning as every other module hardened in this series).
            ssh_host, ssh_port = validate_ssh_target(params.get("ssh_host", ""), params.get("ssh_port", 22))
            ssh_user = params["ssh_user"]
            ssh_password = params["ssh_password"]
            log_file = validate_remote_path(params.get("log_file", ""), "log_file")
            db_type = validate_db_type(params.get("db_type", "mysql"))
            hours = _parse_bounded_int(params.get("hours", 24), _MIN_HOURS, _MAX_HOURS, "hours")
            min_query_time = _parse_bounded_float(
                params.get("min_query_time", 1.0), 0.0, _MIN_QUERY_TIME_MAX, "min_query_time")

            # Step 1: SSH connect
            add_step(1, "running", "Connecting via SSH...")
            client = get_client(
                ssh_host, ssh_port, ssh_user, ssh_password,
                host_key_policy=app.config.get("SSH_HOST_KEY_POLICY", "strict"),
                known_hosts_path=app.config.get("SSH_KNOWN_HOSTS_FILE"),
            )
            add_step(1, "done", f"Connected to {ssh_host}")

            # Step 2: Run filter script on server
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            # db_type is now allow-list-validated above, so this filename
            # can never contain a shell metacharacter regardless of what
            # quoting is applied where it's used below.
            remote_file = f"/tmp/dba_{db_type}_{ts}_{job_id}.log"

            add_step(2, "running", "Filtering slow queries on server...")
            if db_type in ("mysql", "mariadb"):
                script = mysql_parser.build_filter_script(
                    log_file, remote_file, hours, min_query_time
                )
            else:
                script = mongo_parser.build_filter_script(
                    log_file, remote_file, hours, int(min_query_time * 1000)
                )

            exit_code, out, err = exec_command(client, script, timeout=600)
            if exit_code != 0:
                raise SSHError(f"Filter script failed (exit {exit_code}): {err[:300]}")

            try:
                query_count = int(out.strip().splitlines()[-1])
            except (ValueError, IndexError):
                query_count = 0

            # Get output file size
            _, size_out, _ = exec_command(
                client, f"wc -c < {shlex.quote(remote_file)} 2>/dev/null", timeout=10)
            try:
                file_size_bytes = int(size_out.strip())
            except ValueError:
                file_size_bytes = 0
            file_size_mb = round(file_size_bytes / 1024 / 1024, 2)

            add_step(2, "done",
                     f"Filtered {query_count} slow queries ({file_size_mb} MB)",
                     {"query_count": query_count, "size_mb": file_size_mb,
                      "remote_file": remote_file})

            if query_count == 0:
                add_step(3, "skip", "No file to copy (zero matches)")
                add_step(4, "skip", "Nothing to delete")
                add_step(5, "done", "No slow queries found in the selected period")
                exec_command(client, f"rm -f {shlex.quote(remote_file)}", timeout=10)
                _jobs[job_id].update(status="done", result={
                    "patterns": [], "total_queries": 0, "total_patterns": 0,
                    "no_index_count": 0, "file_size_mb": 0, "db_type": db_type,
                })
                return

            # Step 3: SFTP copy
            add_step(3, "running", f"Copying {file_size_mb} MB to tool container...")
            _cleanup_old_slices(app)
            local_dir = os.path.join(app.root_path, "..", "logs", "slow_logs")
            os.makedirs(local_dir, exist_ok=True)
            local_file = os.path.join(local_dir, f"dba_{db_type}_{ts}_{job_id}.log")

            sftp_get(client, remote_file, local_file)
            local_size_mb = round(os.path.getsize(local_file) / 1024 / 1024, 2)
            add_step(3, "done",
                     f"Copied {local_size_mb} MB to container",
                     {"local_file": local_file})

            # Step 4: Delete from server
            add_step(4, "running", "Deleting temp file from server...")
            delete_remote_file(client, remote_file)
            add_step(4, "done", f"Deleted {remote_file} from server")
            client.close()
            client = None

            # Step 5: Parse
            add_step(5, "running", "Parsing and aggregating queries...")
            if db_type in ("mysql", "mariadb"):
                raw = mysql_parser.parse_file(local_file)
                patterns = mysql_parser.aggregate_patterns(raw)
            else:
                raw = mongo_parser.parse_file(local_file)
                patterns = mongo_parser.aggregate_patterns(raw)

            no_index_count = sum(1 for q in raw if q.get("no_index"))
            add_step(5, "done",
                     f"Parsed {len(raw)} queries into {len(patterns)} patterns",
                     {"total": len(raw), "patterns": len(patterns)})

            _jobs[job_id].update(
                status="done",
                local_file=local_file,
                result={
                    "patterns": patterns[:200],
                    "total_queries": len(raw),
                    "total_patterns": len(patterns),
                    "no_index_count": no_index_count,
                    "file_size_mb": local_size_mb,
                    "db_type": db_type,
                    "hours": hours,
                    "min_query_time": min_query_time,
                    "local_file": local_file,
                },
            )

        except Exception as exc:  # noqa: BLE001
            logger.exception("Slow log job %s failed", job_id)
            _jobs[job_id].update(status="error", error=str(exc))
        finally:
            if client:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _cutoff_date_str(hours: int) -> str:
    """Return a date prefix string for grep matching (YYYY-MM-DD or partial)."""
    from datetime import datetime, timedelta
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    if hours <= 24:
        return cutoff.strftime("%Y-%m-%d")
    return cutoff.strftime("%Y-%m")


def _build_grep_preview_mysql(log_file: str, hours: int, min_qt: float) -> str:
    date_prefix = _cutoff_date_str(hours)
    return (
        f"python3 filter.py '{log_file}' → /tmp/dba_slow_<ts>.log  "
        f"[Time >= {date_prefix}, Query_time >= {min_qt}s]"
    )


def _build_grep_preview_mongo(log_file: str, hours: int, min_ms: int) -> str:
    date_prefix = _cutoff_date_str(hours)
    return (
        f"python3 filter.py '{log_file}' → /tmp/dba_mongo_<ts>.log  "
        f"[t.$date >= {date_prefix}, durationMillis >= {min_ms}ms]"
    )
