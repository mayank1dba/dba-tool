"""
Schema Diff — engine-specific schema comparison of ONE user-selected
database per project, within ONE Service (a whole database
instance/cluster, auto-discovered — see app/models/service.py), across N
projects (2..N), each contributing one snapshot at a per-project-chosen
environment, reading only pre-generated JSON snapshots (see loader.py and
docs/schema_diff_snapshots.md). Never connects to a customer database.

Comparison hierarchy is: Projects -> Database Engine -> Service ->
[per-project Environment + Database] -> Schema. A Service's snapshot can
contain MANY auto-discovered databases (nothing is discarded at
extraction time), but the comparison itself is always scoped to exactly
ONE database per project, explicitly chosen by the user on the Setup
page — never assumed by matching database names across projects.
Different projects routinely use completely different physical database
names for what is conceptually the "same" application database (e.g.
Tata's `t1_DB` vs Info's `t3_DB`), so there is no reliable way to align
databases across projects by name; the user's explicit per-project choice
is the only correct signal. This module never consults Service/Server
connection metadata at compare time — it only ever reads
already-generated snapshot files.

Project-scoped: the Project list always comes from the existing Project
model (app/models/project.py) — the same table every other module uses —
never from scanning the snapshot directory. Environments are NOT a
database concept — they're just subdirectory names discovered under each
project's own snapshot folder (see loader.py's module docstring for the
rationale). Keeping environment resolution isolated in loader.py means a
future move to a DB-backed Environment model would only touch loader.py's
internals, not this module's route contracts or the frontend.

Baseline: an explicit choice if the caller provides one, otherwise the
first submitted project — never silently omitted, always echoed back in
the result (baseline_project_id/baseline_project_name) so the UI can
label it clearly.

Same architecture as Log Insight Manually otherwise: an instant-loading
Setup page, a comparison run that's fast enough to be synchronous (no
background job/polling needed — comparing already-loaded JSON snapshots
takes milliseconds), and results persisted to disk (not memory) so they
survive being reopened later or served by a different gunicorn worker —
same lesson learned from log_manual's job store.

Routes:
  GET  /schema-diff/                                       - Setup page (Page 1)
  GET  /schema-diff/api/services                            - active services for one engine
  GET  /schema-diff/api/environments                         - environments + default, for one project+engine+service
  GET  /schema-diff/api/databases                            - database names for one project+engine+service+environment
  POST /schema-diff/api/compare                               - run an N-way comparison, returns {result_id}
  GET  /schema-diff/api/results/<result_id>                    - full comparison result (Page 2)
  GET  /schema-diff/api/results/<result_id>/object/<key>       - one object's detail rows (Page 3)
  GET  /schema-diff/api/export/<result_id>                     - CSV/JSON export (?format=csv|json)
"""

import csv
import io
import json
import uuid
from datetime import datetime

from flask import Blueprint, Response, jsonify, render_template, request

from app.auth import permission_required
from app.models.project import Project
from app.models.service import Service
from app.modules.schema_diff.compare import DEFAULT_OPTIONS, build_detail_rows, compare_sites
from app.modules.schema_diff.loader import (
    ENGINES,
    default_environment,
    environment_status,
    environments_for_engine,
    list_service_databases,
    load_one_database_schema,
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
@permission_required("schema_diff.view")
def index():
    # Reusing the exact Project query/pattern storage & servers modules
    # already use for their project-filter dropdown — no Schema-Diff-
    # specific project list or config, ever.
    projects = Project.query.filter_by(is_active=True).order_by(Project.name.asc()).all()
    return render_template("schema_diff/index.html", engines=ENGINES, projects=projects)


@schema_diff_bp.route("/api/services")
@permission_required("schema_diff.view")
def api_services():
    """Active services for one engine, in Service Management's display
    order — populates the Setup page's Step 2 once an engine is picked."""
    engine = request.args.get("engine", "")
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400
    services = Service.query.filter_by(engine=engine, is_active=True).order_by(
        Service.display_order.asc(), Service.name.asc()
    ).all()
    return jsonify([{"id": s.id, "name": s.name, "description": s.description} for s in services])


@schema_diff_bp.route("/api/environments")
@permission_required("schema_diff.view")
def api_environments():
    """Every environment within one project that has a snapshot for one
    engine+service (plus a suggested default) — called once per project
    each time it's checked/unchecked on the Setup page, and again if the
    engine or service changes while projects are already checked."""
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    engine = request.args.get("engine", "")
    service_id = request.args.get("service_id", type=int)
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400
    service = Service.query.get(service_id)
    if not service:
        return jsonify({"error": f"Unknown service_id: {service_id}"}), 400

    envs = environments_for_engine(project.name, engine)
    return jsonify({
        "environments": [environment_status(project.name, env, engine, service.name) for env in envs],
        "default": default_environment(project.name, engine, service.name),
    })


@schema_diff_bp.route("/api/databases")
@permission_required("schema_diff.view")
def api_databases():
    """Database names discovered in one project's Service snapshot for one
    environment — populates the Setup page's per-project "Database"
    dropdown (Step 4), shown once that project's Environment is chosen.
    Never assumes any of these names match another project's — the user
    picks explicitly."""
    project = Project.query.get_or_404(request.args.get("project_id", type=int))
    engine = request.args.get("engine", "")
    service_id = request.args.get("service_id", type=int)
    environment = request.args.get("environment", "")
    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400
    service = Service.query.get(service_id)
    if not service:
        return jsonify({"error": f"Unknown service_id: {service_id}"}), 400
    if not environment:
        return jsonify({"error": "environment is required"}), 400

    return jsonify(list_service_databases(project.name, environment, engine, service.name))


# ── comparison run ─────────────────────────────────────────────────────────
@schema_diff_bp.route("/api/compare", methods=["POST"])
@permission_required("schema_diff.run")
def api_compare():
    data = request.get_json() or {}
    engine = data.get("engine")
    service_id = data.get("service_id")
    raw_projects = data.get("projects") or []
    baseline_project_id = data.get("baseline_project_id")
    search_object = (data.get("search_object") or "").strip()
    options = {**DEFAULT_OPTIONS, **(data.get("options") or {})}

    if engine not in ENGINES:
        return jsonify({"error": f"engine must be one of {ENGINES}"}), 400

    service = Service.query.get(service_id)
    if not service:
        return jsonify({"error": f"Unknown service_id: {service_id}"}), 400
    if service.engine.value != engine:
        return jsonify({"error": f"Service '{service.name}' is a {service.engine.value} service, not {engine}"}), 400

    if len(raw_projects) < 2:
        return jsonify({"error": "Select at least 2 projects to compare"}), 400

    seen_ids = set()
    entries = []
    for p in raw_projects:
        pid = p.get("project_id")
        environment = (p.get("environment") or "").strip()
        database = (p.get("database") or "").strip()
        if pid in seen_ids:
            return jsonify({"error": "Each project can only be selected once"}), 400
        seen_ids.add(pid)
        project = Project.query.get(pid)
        if not project:
            return jsonify({"error": f"Unknown project_id: {pid}"}), 400
        if not environment:
            return jsonify({"error": f"An environment is required for project '{project.name}'"}), 400
        if not database:
            return jsonify({"error": f"A database is required for project '{project.name}'"}), 400
        entries.append({
            "project_id": project.id, "project_name": project.name,
            "environment": environment, "database": database,
        })

    # Baseline: explicit if given and valid, otherwise the first submitted
    # project — always echoed back in the result so the UI can label it.
    if baseline_project_id not in seen_ids:
        baseline_project_id = entries[0]["project_id"]
    entries.sort(key=lambda e: 0 if e["project_id"] == baseline_project_id else 1)
    baseline_name = entries[0]["project_name"]

    # Each project contributes exactly the ONE database it chose — never
    # every database the Service's snapshot happens to contain, and never
    # aligned across projects by name (see module docstring).
    flat = {
        e["project_name"]: flatten(engine, load_one_database_schema(
            e["project_name"], e["environment"], engine, service.name, e["database"]
        ))
        for e in entries
    }
    comparison = compare_sites(engine, baseline_name, flat, options, search_object)

    result_id = str(uuid.uuid4())[:8]
    result = {
        "id": result_id,
        "engine": engine,
        "service_id": service.id,
        "service_name": service.name,
        "baseline_project_id": baseline_project_id,
        "baseline_project_name": baseline_name,
        "projects": entries,
        "options": options,
        "search_object": search_object,
        "generated_at": datetime.utcnow().isoformat(),
        "snapshot_status": [
            {**environment_status(e["project_name"], e["environment"], engine, service.name),
             "project_id": e["project_id"], "project_name": e["project_name"],
             "database": e["database"]}
            for e in entries
        ],
        **comparison,
    }
    _save_result(result_id, result)
    return jsonify({"result_id": result_id})


@schema_diff_bp.route("/api/results/<result_id>")
@permission_required("schema_diff.view")
def api_get_result(result_id):
    result = _load_result(result_id)
    if not result:
        return jsonify({"error": "Result not found — it may have expired"}), 404
    return jsonify(result)


@schema_diff_bp.route("/api/results/<result_id>/object/<path:object_key>")
@permission_required("schema_diff.view")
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
    service_name = result["service_name"]
    by_project = {e["project_name"]: e for e in result["projects"]}
    flat = {
        name: flatten(engine, load_one_database_schema(
            name, by_project[name]["environment"], engine, service_name, by_project[name]["database"]
        ))
        for name in all_sites
    }
    sites_objs = {s: flat[s][object_key] for s in all_sites}
    rows = build_detail_rows(obj_summary["type"], sites_objs, result["options"])
    return jsonify({
        "key": object_key, "type": obj_summary["type"], "all_sites": all_sites,
        "projects": result["projects"], "rows": rows,
    })


@schema_diff_bp.route("/api/export/<result_id>")
@permission_required("schema_diff.export")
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
