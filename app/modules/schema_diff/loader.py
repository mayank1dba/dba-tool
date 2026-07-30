"""
Schema Diff — snapshot loader.

The ONLY place in this module that touches the filesystem for snapshot
data. Schema Diff never connects to a customer database directly — every
project+environment's schema comes from a JSON file already sitting in
SNAPSHOT_STORE_PATH, written ahead of time by the extraction scripts under
scripts/schema_diff/ (see docs/schema_diff_snapshots.md).

Hierarchy: Project -> Environment -> Engine -> Snapshot.

    SNAPSHOT_STORE_PATH/<project.name>/<environment>/<engine>.json

The Project list itself always comes from the existing Project table (see
routes.py's index(), which just queries Project directly, same as every
other module already does) — never from scanning this directory. Within a
chosen project, *environments* are just subdirectory names discovered on
disk (deliberately not a DB-backed concept — see module docstring in
routes.py for why): "Production", "DR", "UAT", whatever a given project
happens to have. Two different projects can each have an environment
literally named "Production" without colliding, since the project name is
always the outer directory.

Every function here is keyed by (project_name, environment, engine) or a
subset of those — this module has no notion of "the current comparison"
or which environment is "the" one for a project; that choice is made by
the caller (routes.py) per request, defaulting via default_environment().

Mirrors log_manual's philosophy: never raise on missing/bad data, always
return something the route can render as an empty/error state.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

ENGINES = ("mysql", "mongodb", "postgresql")

# The extraction scripts write one of these per environment.
_ENGINE_FILENAMES = {
    "mysql": "mysql.json",
    "mongodb": "mongo.json",
    "postgresql": "postgres.json",
}

# Preferred default environment name when a project has one, case-insensitive.
_PREFERRED_DEFAULT_ENV = "production"


def snapshot_root() -> Path:
    base = os.environ.get(
        "SNAPSHOT_STORE_PATH",
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "snapshots"),
    )
    p = Path(base).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def project_dir(project_name: str) -> Path:
    return snapshot_root() / project_name


def list_environments(project_name: str) -> list:
    """Every immediate subdirectory of this project's snapshot folder,
    alphabetical — empty list (not an error) if the project has no
    snapshots yet."""
    root = project_dir(project_name)
    if not root.is_dir():
        return []
    return sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def _snapshot_path(project_name: str, environment: str, engine: str) -> Path:
    filename = _ENGINE_FILENAMES.get(engine)
    if not filename:
        raise ValueError(f"Unknown engine: {engine}")
    return project_dir(project_name) / environment / filename


def environments_for_engine(project_name: str, engine: str) -> list:
    """Environments (within this project) that have a snapshot for this engine."""
    return [e for e in list_environments(project_name) if _snapshot_path(project_name, e, engine).exists()]


def environment_status(project_name: str, environment: str, engine: str) -> dict:
    """
    Freshness/availability info for one project+environment+engine, without
    loading the full body — used for the Setup page's per-project
    environment picker and the Summary dashboard's "snapshot status" panel.
    """
    path = _snapshot_path(project_name, environment, engine)
    if not path.exists():
        return {"environment": environment, "engine": engine, "available": False, "generated_at": None,
                "age_hours": None, "server_version": None, "error": "No snapshot file found"}
    try:
        data = json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return {"environment": environment, "engine": engine, "available": False, "generated_at": None,
                "age_hours": None, "server_version": None, "error": f"Could not parse snapshot: {exc}"}

    generated_at = data.get("generated_at")
    age_hours = None
    if generated_at:
        try:
            gen_dt = datetime.fromisoformat(generated_at)
            if gen_dt.tzinfo is None:
                gen_dt = gen_dt.replace(tzinfo=timezone.utc)
            age_hours = round((datetime.now(timezone.utc) - gen_dt).total_seconds() / 3600, 1)
        except ValueError:
            pass

    return {
        "environment": environment, "engine": engine, "available": True,
        "generated_at": generated_at, "age_hours": age_hours,
        "server_version": data.get("server_version"), "error": None,
    }


def default_environment(project_name: str, engine: str):
    """
    The environment the per-project picker should preselect: "Production"
    (case-insensitive) if this project has a snapshot for it under this
    engine, otherwise whichever available environment has the most recent
    snapshot. Returns None if the project has no snapshot for this engine
    at all — callers must handle that (e.g. disable Run / flag the project
    row) rather than assume a default always exists.
    """
    envs = environments_for_engine(project_name, engine)
    if not envs:
        return None
    for env in envs:
        if env.strip().lower() == _PREFERRED_DEFAULT_ENV:
            return env

    best_env, best_key = None, None
    for env in envs:
        path = _snapshot_path(project_name, env, engine)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        status = environment_status(project_name, env, engine)
        key = (status.get("generated_at") or "", mtime)
        if best_key is None or key > best_key:
            best_key, best_env = key, env
    return best_env


def load_snapshot(project_name: str, environment: str, engine: str):
    """
    Full parsed snapshot body for one project+environment+engine, or None
    if missing/unreadable — callers must handle None (never raises).
    """
    path = _snapshot_path(project_name, environment, engine)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return None


def load_many(selections: list, engine: str) -> dict:
    """
    selections: [(project_name, environment), ...] — one entry per project
    being compared, each with its own chosen environment. Returns
    {project_name: snapshot_or_None}, keyed by project name (project names
    are unique — enforced by the Projects module), for a comparison run.
    """
    return {project_name: load_snapshot(project_name, environment, engine)
            for project_name, environment in selections}


def load_service_schema(project_name: str, environment: str, engine: str, service_name: str):
    """
    Comparison is always scoped to one already-selected Service (see
    app/modules/schema_diff/routes.py) — never a whole snapshot. Returns
    (database_name, schema_body) for the entry in this snapshot's
    "services" list whose service_name matches, or (None, {}) if the
    snapshot is missing/unreadable or simply doesn't include this service
    (e.g. this project hasn't been extracted with that service mapped
    yet) — never raises; callers treat that exactly like "this project
    has none of this service's objects", which the comparison engine
    already renders as every object being "missing" from this project.
    """
    snapshot = load_snapshot(project_name, environment, engine)
    if not snapshot:
        return None, {}
    for entry in snapshot.get("services") or []:
        if entry.get("service_name") == service_name:
            return entry.get("database_name"), (entry.get("schema") or {})
    return None, {}


def load_many_service_schemas(selections: list, engine: str, service_name: str) -> dict:
    """
    selections: [(project_name, environment), ...]. Returns
    {project_name: (database_name, schema_body)} for a comparison run
    scoped to one service.
    """
    return {
        project_name: load_service_schema(project_name, environment, engine, service_name)
        for project_name, environment in selections
    }
