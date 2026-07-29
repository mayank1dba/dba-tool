"""
Schema Diff — snapshot loader.

The ONLY place in this module that touches the filesystem for snapshot
data. Schema Diff never connects to a customer database directly — every
environment's schema comes from a JSON file already sitting in
SNAPSHOT_STORE_PATH, written ahead of time by the extraction scripts under
scripts/schema_diff/ (see docs/schema_diff_snapshots.md).

Snapshots are scoped by Project (the existing app/models/project.py
Project, not a Schema-Diff-specific concept):

    SNAPSHOT_STORE_PATH/<project.name>/<environment>/<engine>.json

The Project list itself is never read from this directory — it always
comes from the Project table (see routes.py's /api/projects, which just
queries Project directly, same as every other module already does). This
loader only ever lists *environments* (folders) within one already-chosen
project's own subdirectory.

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
    loading the full body — used for the Setup page's environment pickers
    and the Summary dashboard's "snapshot status per environment" panel.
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


def load_many(project_name: str, environments: list, engine: str) -> dict:
    """{environment: snapshot_or_None} for every requested environment, for a comparison run."""
    return {env: load_snapshot(project_name, env, engine) for env in environments}
