"""
Schema Diff — snapshot loader.

The ONLY place in this module that touches the filesystem for snapshot
data. Schema Diff never connects to a customer database directly — every
project+environment's schema comes from a JSON file already sitting in
SNAPSHOT_STORE_PATH, written ahead of time by the extraction scripts under
scripts/schema_diff/ (see docs/schema_diff_snapshots.md).

Hierarchy: Project -> Environment -> Engine -> Service -> Databases -> Schema.

    SNAPSHOT_STORE_PATH/<project.name>/<environment>/<engine>.json

One file per project+environment+engine, but it can (and usually does)
hold MULTIPLE services — each entry in its top-level "services" list is
one Service (one database instance/cluster), extracted independently
(possibly at different times, from different physical servers), each
carrying its own generated_at/server_version/generator alongside the
multiple application databases discovered on that instance. Extraction
scripts merge their own service's entry into the file rather than
overwriting it, so re-extracting "Session DB" never clobbers "Main
MySQL"'s already-extracted entry in the same file.

The Project list itself always comes from the existing Project table (see
routes.py's index(), which just queries Project directly, same as every
other module already does) — never from scanning this directory. Within a
chosen project, *environments* are just subdirectory names discovered on
disk (deliberately not a DB-backed concept — see module docstring in
routes.py for why): "Production", "DR", "UAT", whatever a given project
happens to have. Two different projects can each have an environment
literally named "Production" without colliding, since the project name is
always the outer directory.

Every function here is keyed by (project_name, environment, engine,
service_name) or a subset of those — this module has no notion of "the
current comparison"; that choice is made by the caller (routes.py) per
request, defaulting via default_environment().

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
    """Environments (within this project) that have *a* snapshot file for
    this engine — doesn't check which services are inside it; see
    environment_status() for that."""
    return [e for e in list_environments(project_name) if _snapshot_path(project_name, e, engine).exists()]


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


def _find_service_entry(snapshot: dict, service_name: str):
    if not snapshot:
        return None
    for entry in snapshot.get("services") or []:
        if entry.get("service_name") == service_name:
            return entry
    return None


def environment_status(project_name: str, environment: str, engine: str, service_name: str) -> dict:
    """
    Freshness/availability info for one project+environment+engine+SERVICE
    (each service in a file carries its own generated_at/server_version,
    since services in the same file can come from entirely different
    physical instances extracted at different times) — used for the Setup
    page's per-project environment picker and the Summary dashboard's
    "snapshot status" panel.
    """
    snapshot = load_snapshot(project_name, environment, engine)
    if snapshot is None:
        return {"environment": environment, "engine": engine, "available": False, "generated_at": None,
                "age_hours": None, "server_version": None, "database_count": None,
                "error": "No snapshot file found"}

    entry = _find_service_entry(snapshot, service_name)
    if entry is None:
        return {"environment": environment, "engine": engine, "available": False, "generated_at": None,
                "age_hours": None, "server_version": None, "database_count": None,
                "error": f"Service '{service_name}' not found in this snapshot"}

    generated_at = entry.get("generated_at")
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
        "server_version": entry.get("server_version"),
        "database_count": len(entry.get("databases") or {}),
        "error": None,
    }


def default_environment(project_name: str, engine: str, service_name: str):
    """
    The environment the per-project picker should preselect: "Production"
    (case-insensitive) if this project has this Service extracted there,
    otherwise whichever available environment has the most recent
    extraction of this Service. Returns None if no environment has this
    service at all — callers must handle that (e.g. disable Run / flag
    the project row) rather than assume a default always exists.
    """
    envs = environments_for_engine(project_name, engine)
    available = [e for e in envs if environment_status(project_name, e, engine, service_name)["available"]]
    if not available:
        return None
    for env in available:
        if env.strip().lower() == _PREFERRED_DEFAULT_ENV:
            return env

    best_env, best_key = None, None
    for env in available:
        status = environment_status(project_name, env, engine, service_name)
        path = _snapshot_path(project_name, env, engine)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        key = (status.get("generated_at") or "", mtime)
        if best_key is None or key > best_key:
            best_key, best_env = key, env
    return best_env


def load_service_databases(project_name: str, environment: str, engine: str, service_name: str) -> dict:
    """
    Comparison is always scoped to one already-selected Service (see
    app/modules/schema_diff/routes.py) — never a whole file. Returns the
    {"databases": {db_name: schema_body, ...}} dict for the entry in this
    snapshot's "services" list whose service_name matches, or {} if the
    snapshot is missing/unreadable or simply doesn't include this service
    (e.g. this project hasn't extracted it yet) — never raises; callers
    treat that exactly like "this project has none of this service's
    objects", which the comparison engine already renders as every object
    being "missing" from this project.
    """
    snapshot = load_snapshot(project_name, environment, engine)
    entry = _find_service_entry(snapshot, service_name) if snapshot else None
    if entry is None:
        return {}
    return entry.get("databases") or {}


def list_service_databases(project_name: str, environment: str, engine: str, service_name: str) -> list:
    """
    Every database name this project's Service snapshot discovered — used
    to populate the Setup page's per-project "Database" dropdown (Step 4).
    Database names are never assumed to match across projects (the same
    logical application can live in a differently-named database in every
    project) — the user picks explicitly which one participates in a
    comparison; see load_one_database_schema().
    """
    return sorted(load_service_databases(project_name, environment, engine, service_name).keys())


def load_one_database_schema(project_name: str, environment: str, engine: str, service_name: str, database_name: str) -> dict:
    """
    The schema body for exactly ONE user-selected database within one
    project's Service snapshot, or {} if it's missing (never raises) —
    callers treat that like "this project has none of this database's
    objects", which the comparison engine already renders as every object
    being "missing" from this project.
    """
    databases = load_service_databases(project_name, environment, engine, service_name)
    return databases.get(database_name) or {}
