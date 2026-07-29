"""
Schema Diff — engine-specific schema comparison across environments within
a Project, reading only pre-generated JSON snapshots (see loader.py and
docs/schema_diff_snapshots.md). Never connects to a customer database.

Project-scoped: the Project list always comes from the existing Project
model (app/models/project.py) — the same table every other module uses —
never from scanning the snapshot directory. Once a Project is chosen,
snapshots are looked up under SNAPSHOT_STORE_PATH/<project.name>/, so two
projects can each have an environment named e.g. "prod" without colliding.

Same architecture as Log Insight Manually otherwise: an instant-loading
Setup page, a comparison run that's fast enough to be synchronous (no
background job/polling needed — comparing already-loaded JSON snapshots
takes milliseconds), and results persisted to disk (not memory) so they
survive being reopened later or served by a different gunicorn worker —
same lesson learned from log_manual's job store.

Routes:
  GET  /schema-diff/                                       - Setup page (Page 1)
  GET  /schema-diff/api/environments                       - environments + snapshot status, for one project+engine
  POST /schema-diff/api/compare                             - run a comparison, returns {result_id}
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
    environment_status,
    environments_for_engine,
    list_environments,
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
    """Every environment within one project that could have a snapshot for
    one engine, including environments with NO snapshot for it yet — used
    for the Setup page's reference/compare pickers and the "snapshot
    status" panel (Setup page now, Summary dashboard later)."""
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    engine = request.args.get("engine", "")
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400

    environments = list_environments(project.name)
    return jsonify([environment_status(project.name, env, engine) for env in environments])


# ── comparison run ─────────────────────────────────────────────────────────
@schema_diff_bp.route("/api/compare", methods=["POST"])
@login_required
def api_compare():
    data = request.get_json() or {}
    project_id = data.get("project_id")
    engine = data.get("engine")
    reference_environment = data.get("reference_environment")
    compare_environments = data.get("compare_environments") or []
    search_object = (data.get("search_object") or "").strip()
    options = {**DEFAULT_OPTIONS, **(data.get("options") or {})}

    project = Project.query.get(project_id) if project_id else None
    if not project:
        return jsonify({"error": "A valid project_id is required"}), 400
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400
    if not reference_environment or not compare_environments:
        return jsonify({"error": "reference_environment and at least one compare environment are required"}), 400

    all_envs = [reference_environment] + [e for e in compare_environments if e != reference_environment]
    snaps = load_many(project.name, all_envs, engine)
    flat = {env: flatten(engine, snap) for env, snap in snaps.items()}
    comparison = compare_sites(engine, reference_environment, flat, options, search_object)

    result_id = str(uuid.uuid4())[:8]
    result = {
        "id": result_id,
        "project_id": project.id,
        "project_name": project.name,
        "engine": engine,
        "reference_environment": reference_environment,
        "compare_environments": compare_environments,
        "options": options,
        "search_object": search_object,
        "generated_at": datetime.utcnow().isoformat(),
        "snapshot_status": [environment_status(project.name, e, engine) for e in comparison["all_sites"]],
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

    all_envs = result["all_sites"]
    if obj_summary["status"] == "missing":
        return jsonify({
            "key": object_key, "type": obj_summary["type"], "all_sites": all_envs,
            "sites_present": obj_summary["sites_present"], "rows": [],
            "missing_note": f"Present in {', '.join(obj_summary['sites_present'])} only.",
        })

    engine = result["engine"]
    snaps = load_many(result["project_name"], all_envs, engine)
    flat = {env: flatten(engine, snap) for env, snap in snaps.items()}
    sites_objs = {e: flat[e][object_key] for e in all_envs}
    rows = build_detail_rows(obj_summary["type"], sites_objs, result["options"])
    return jsonify({"key": object_key, "type": obj_summary["type"], "all_sites": all_envs, "rows": rows})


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
    w.writerow(["object", "type", "status", "environments_present", "hard_diffs", "soft_diffs"])
    for o in result["objects"]:
        w.writerow([
            o["key"], o["type"], o["status"], "; ".join(o["sites_present"]),
            o["diff_count_by_severity"]["hard"], o["diff_count_by_severity"]["soft"],
        ])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="schema_diff_{result_id}.csv"'
    return resp
