"""
Schema Diff — engine-specific schema comparison across N projects (2..N),
each contributing one snapshot at a per-project-chosen environment, reading
only pre-generated JSON snapshots (see loader.py and
docs/schema_diff_snapshots.md). Never connects to a customer database.

Project-scoped: the Project list always comes from the existing Project
model (app/models/project.py) — the same table every other module uses —
never from scanning the snapshot directory. Environments are NOT a
database concept — they're just subdirectory names discovered under each
project's own snapshot folder (see loader.py's module docstring for the
rationale). Keeping environment resolution isolated in loader.py means a
future move to a DB-backed Environment model would only touch loader.py's
internals, not this module's route contracts or the frontend.

Same architecture as Log Insight Manually otherwise: an instant-loading
Setup page, a comparison run that's fast enough to be synchronous (no
background job/polling needed — comparing already-loaded JSON snapshots
takes milliseconds), and results persisted to disk (not memory) so they
survive being reopened later or served by a different gunicorn worker —
same lesson learned from log_manual's job store.

Routes:
  GET  /schema-diff/                                       - Setup page (Page 1)
  GET  /schema-diff/api/environments                       - environments + default, for one project+engine
  POST /schema-diff/api/compare                             - run an N-way comparison, returns {result_id}
  GET  /schema-diff/api/results/<result_id>                  - full comparison result (Page 2)
  GET  /schema-diff/api/results/<result_id>/object/<key>     - one object's detail rows (Page 3)
  GET  /schema-diff/api/export/<result_id>                   - CSV/JSON export (?format=csv|json)
"""

import csv
import io
import json
import uuid
from datetime import datetime

from flask import Blueprint, Response, jsonify, render_template, request
from flask_login import login_required

from app.models.project import Project
from app.modules.schema_diff.compare import DEFAULT_OPTIONS, build_detail_rows, compare_sites
from app.modules.schema_diff.loader import (
    ENGINES,
    default_environment,
    environment_status,
    environments_for_engine,
    load_many,
    snapshot_root,
)
from app.modules.schema_diff.normalize import flatten

schema_diff_bp = Blueprint("schema_diff", __name__)


# ── result persistence ────────────────────────────────────────────────────
# Mirrors log_manual's job-file pattern: a JSON file per result under
# SNAPSHOT_STORE_PATH/.results/, not an in-memory dict, so a result survives
# being reopened later and works correctly behind multiple gunicorn workers.

def _results_dir():
    d = snapshot_root() / ".results"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_result(result_id: str, data: dict) -> None:
    path = _results_dir() / f"{result_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, default=str))
    tmp.replace(path)


def _load_result(result_id: str):
    path = _results_dir() / f"{result_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return None


@schema_diff_bp.route("/")
@login_required
def index():
    # Reusing the exact Project query/pattern storage & servers modules
    # already use for their project-filter dropdown — no Schema-Diff-
    # specific project list or config, ever.
    projects = Project.query.filter_by(is_active=True).order_by(Project.name.asc()).all()
    return render_template("schema_diff/index.html", engines=ENGINES, projects=projects)


@schema_diff_bp.route("/api/environments")
@login_required
def api_environments():
    """Every environment within one project that has a snapshot for one
    engine (plus a suggested default) — called once per project each time
    it's checked/unchecked on the Setup page, and again if the engine
    changes while projects are already checked."""
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    engine = request.args.get("engine", "")
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400

    envs = environments_for_engine(project.name, engine)
    return jsonify({
        "environments": [environment_status(project.name, env, engine) for env in envs],
        "default": default_environment(project.name, engine),
    })


# ── comparison run ─────────────────────────────────────────────────────────
@schema_diff_bp.route("/api/compare", methods=["POST"])
@login_required
def api_compare():
    data = request.get_json() or {}
    engine = data.get("engine")
    raw_projects = data.get("projects") or []
    baseline_project_id = data.get("baseline_project_id")
    search_object = (data.get("search_object") or "").strip()
    options = {**DEFAULT_OPTIONS, **(data.get("options") or {})}

    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400
    if len(raw_projects) < 2:
        return jsonify({"error": "Select at least 2 projects to compare"}), 400

    seen_ids = set()
    entries = []
    for p in raw_projects:
        pid = p.get("project_id")
        environment = (p.get("environment") or "").strip()
        if pid in seen_ids:
            return jsonify({"error": "Each project can only be selected once"}), 400
        seen_ids.add(pid)
        project = Project.query.get(pid)
        if not project:
            return jsonify({"error": f"Unknown project_id: {pid}"}), 400
        if not environment:
            return jsonify({"error": f"An environment is required for project '{project.name}'"}), 400
        entries.append({"project_id": project.id, "project_name": project.name, "environment": environment})

    if baseline_project_id not in seen_ids:
        return jsonify({"error": "baseline_project_id must be one of the selected projects"}), 400

    # Baseline first, then the rest in the order they were submitted.
    entries.sort(key=lambda e: 0 if e["project_id"] == baseline_project_id else 1)
    baseline_name = entries[0]["project_name"]

    selections = [(e["project_name"], e["environment"]) for e in entries]
    snaps = load_many(selections, engine)
    flat = {name: flatten(engine, snap) for name, snap in snaps.items()}
    comparison = compare_sites(engine, baseline_name, flat, options, search_object)

    result_id = str(uuid.uuid4())[:8]
    result = {
        "id": result_id,
        "engine": engine,
        "baseline_project_id": baseline_project_id,
        "baseline_project_name": baseline_name,
        "projects": entries,
        "options": options,
        "search_object": search_object,
        "generated_at": datetime.utcnow().isoformat(),
        "snapshot_status": [
            {**environment_status(e["project_name"], e["environment"], engine),
             "project_id": e["project_id"], "project_name": e["project_name"]}
            for e in entries
        ],
        **comparison,
    }
    _save_result(result_id, result)
    return jsonify({"result_id": result_id})


@schema_diff_bp.route("/api/results/<result_id>")
@login_required
def api_get_result(result_id):
    result = _load_result(result_id)
    if not result:
        return jsonify({"error": "Result not found — it may have expired"}), 404
    return jsonify(result)


@schema_diff_bp.route("/api/results/<result_id>/object/<path:object_key>")
@login_required
def api_get_object_detail(result_id, object_key):
    result = _load_result(result_id)
    if not result:
        return jsonify({"error": "Result not found — it may have expired"}), 404

    obj_summary = next((o for o in result["objects"] if o["key"] == object_key), None)
    if not obj_summary:
        return jsonify({"error": "Object not found in this result"}), 404

    all_sites = result["all_sites"]
    if obj_summary["status"] == "missing":
        return jsonify({
            "key": object_key, "type": obj_summary["type"], "all_sites": all_sites,
            "projects": result["projects"],
            "sites_present": obj_summary["sites_present"], "rows": [],
            "missing_note": f"Present in {', '.join(obj_summary['sites_present'])} only.",
        })

    engine = result["engine"]
    by_name = {e["project_name"]: e["environment"] for e in result["projects"]}
    selections = [(name, by_name[name]) for name in all_sites]
    snaps = load_many(selections, engine)
    flat = {name: flatten(engine, snap) for name, snap in snaps.items()}
    sites_objs = {s: flat[s][object_key] for s in all_sites}
    rows = build_detail_rows(obj_summary["type"], sites_objs, result["options"])
    return jsonify({
        "key": object_key, "type": obj_summary["type"], "all_sites": all_sites,
        "projects": result["projects"], "rows": rows,
    })


@schema_diff_bp.route("/api/export/<result_id>")
@login_required
def api_export(result_id):
    result = _load_result(result_id)
    if not result:
        return jsonify({"error": "Result not found — it may have expired"}), 404

    if request.args.get("format") == "json":
        resp = Response(json.dumps(result, indent=2, default=str), mimetype="application/json")
        resp.headers["Content-Disposition"] = f'attachment; filename="schema_diff_{result_id}.json"'
        return resp

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["object", "type", "status", "projects_present", "hard_diffs", "soft_diffs"])
    for o in result["objects"]:
        w.writerow([
            o["key"], o["type"], o["status"], "; ".join(o["sites_present"]),
            o["diff_count_by_severity"]["hard"], o["diff_count_by_severity"]["soft"],
        ])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="schema_diff_{result_id}.csv"'
    return resp
