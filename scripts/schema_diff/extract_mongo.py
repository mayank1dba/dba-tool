#!/usr/bin/env python3
"""
Schema Diff — MongoDB snapshot extractor.

Standalone script — no Flask/app/SQLAlchemy import. Captures ONLY
collections and their indexes — deliberately never document schema,
sampled documents, or BSON field structure (Mongo has no fixed schema to
diff). A Service represents one whole MongoDB instance/cluster — this
script auto-discovers EVERY application database on it (excluding system
databases), it never requires naming individual databases up front.
Writes one JSON file per environment, MERGING this run's Service entry
into it rather than overwriting the whole file (a file can hold several
Services, each independently extracted, possibly from different physical
clusters):

    <out-dir>/<environment>/mongo.json

Usage:
    python3 extract_mongo.py --config tata-production-main-mongo.json

Generate that config from the app's Servers module ("Download extraction
config", shown once a Server is tagged with a Service), or hand-write one
— see docs/schema_diff_snapshots.md for the exact shape.

Config loading is isolated in load_config() below — the only seam this
script has to a configuration source; see extract_mysql.py's module
docstring for why that's structured this way.

Requires: pymongo (already in requirements.txt)
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

from pymongo import MongoClient

ENGINE = "mongodb"
SYSTEM_DBS = {"admin", "local", "config"}


class PasswordFileError(RuntimeError):
    """Raised by resolve_password() when connection.password_file can't be
    used. The message is built only from the path and the kind of problem
    (not found / not a file / not readable / empty) -- it never includes
    the file's contents, so it's always safe to print to stderr or let
    propagate into the script's own top-level exception handler."""


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True, help="Path to the extraction config JSON")
    p.add_argument("--out-dir", default=None, help="Override the config's out_dir")
    return p.parse_args()


def load_config_from_file(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def resolve_out_dir(out_dir: str) -> str:
    """
    A relative out_dir is resolved against this script's own repository
    root (two directories up from scripts/schema_diff/) — NEVER the
    process's current working directory. Running
    `python3 extract_mongo.py --config ...` from any directory must
    write to the same place; an out_dir that's relative to "wherever you
    happened to invoke this from" is exactly the bug this fixes. Absolute
    paths are used as-is (still fully supported — nothing here is
    hardcoded, just anchored to a stable reference point instead of an
    unstable one).
    """
    if os.path.isabs(out_dir):
        return out_dir
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(repo_root, out_dir)


def load_config(args) -> dict:
    """The one seam to a configuration source — see module docstring."""
    config = load_config_from_file(args.config)
    if args.out_dir:
        config["out_dir"] = args.out_dir
    config["out_dir"] = resolve_out_dir(config["out_dir"])
    return config


def resolve_password(connection: dict):
    """Preserves the exact prior behavior for a valid config: password_file
    wins when set, its content is stripped, otherwise connection["password"]
    (or None if absent -- deliberately NOT "", since connect() below turns
    a falsy password into `None` to support anonymous/no-auth Mongo
    connections, which is a real, valid, existing use case this must not
    break) is used unchanged. What's new is that a password_file which
    can't actually be used now raises a clear PasswordFileError instead of
    letting a raw OSError subtype and its default message propagate."""
    password_file = connection.get("password_file")
    if password_file:
        if not os.path.exists(password_file):
            raise PasswordFileError(f"password_file not found: {password_file}")
        if os.path.isdir(password_file):
            raise PasswordFileError(f"password_file is a directory, not a file: {password_file}")
        try:
            with open(password_file) as f:
                content = f.read().strip()
        except PermissionError:
            raise PasswordFileError(f"password_file is not readable (permission denied): {password_file}") from None
        except OSError as exc:
            raise PasswordFileError(
                f"password_file could not be read ({exc.__class__.__name__}): {password_file}"
            ) from None
        if not content:
            # An empty credential file is always a misconfiguration, never
            # a legitimate empty password -- failing clearly here beats
            # silently attempting an anonymous/no-auth connection the
            # config never actually asked for.
            raise PasswordFileError(f"password_file is empty: {password_file}")
        return content
    return connection.get("password")


def connect(connection: dict):
    return MongoClient(
        host=connection["host"], port=int(connection.get("port") or 27017),
        username=connection.get("user") or None, password=resolve_password(connection) or None,
        serverSelectionTimeoutMS=int(connection.get("connect_timeout") or 10) * 1000,
        connectTimeoutMS=int(connection.get("connect_timeout") or 10) * 1000,
        directConnection=True,
    )


def list_databases(client):
    """Every application database on this instance — system databases are
    never customer schema, always excluded; no other filtering."""
    return [d for d in client.list_database_names() if d not in SYSTEM_DBS]


def extract_indexes(coll):
    out = []
    for name, spec in coll.index_information().items():
        keys = [[k, v] for k, v in spec.get("key", [])]
        out.append({
            "name": name,
            "keys": keys,
            "unique": bool(spec.get("unique", False)),
            "sparse": bool(spec.get("sparse", False)),
            "ttl_seconds": spec.get("expireAfterSeconds"),
        })
    return out


def extract_database(db):
    """Schema body for exactly one application database."""
    collections = {}
    for info in db.list_collections():
        name = info["name"]
        if name.startswith("system."):
            continue
        # Views have no storage of their own and can't hold indexes —
        # listIndexes on one raises CommandNotSupportedOnView.
        coll_type = info.get("type", "collection")
        collections[name] = {
            "type": coll_type,
            "indexes": extract_indexes(db[name]) if coll_type != "view" else [],
        }
    return {"collections": collections}


def merge_service_entry(out_path: str, service_entry: dict, project: str, environment: str):
    """Load the existing file (if any) and replace/insert this run's
    service entry, leaving every other Service's entry in the file
    untouched — a file can hold several independently-extracted Services."""
    existing = {"schema_version": "3.0", "engine": ENGINE, "project": project,
                "environment": environment, "services": []}
    if os.path.exists(out_path):
        try:
            with open(out_path) as f:
                existing = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    services = [s for s in existing.get("services", []) if s.get("service_name") != service_entry["service_name"]]
    services.append(service_entry)
    existing["services"] = services
    existing["schema_version"] = "3.0"
    existing["engine"] = ENGINE
    existing["project"] = project
    existing["environment"] = environment
    return existing


def main():
    args = parse_args()
    config = load_config(args)

    if config.get("engine") != ENGINE:
        raise ValueError(f"Config engine is '{config.get('engine')}', expected '{ENGINE}'")
    service_name = config.get("service")
    if not service_name:
        raise ValueError("Config is missing 'service'")

    started = datetime.now(timezone.utc)
    client = connect(config["connection"])
    try:
        server_version = client.server_info().get("version")
        databases = {name: extract_database(client[name]) for name in list_databases(client)}
    finally:
        client.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    service_entry = {
        "service_name": service_name,
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": config["connection"]["host"], "duration_ms": duration_ms},
        "databases": databases,
    }

    out_dir = os.path.join(config["out_dir"], config["environment"])
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "mongo.json")
    snapshot = merge_service_entry(out_path, service_entry, config["project"], config["environment"])

    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".mongo-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} — service '{service_name}': {len(databases)} database(s), {duration_ms}ms")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_mongo failed: {exc}", file=sys.stderr)
        sys.exit(1)
