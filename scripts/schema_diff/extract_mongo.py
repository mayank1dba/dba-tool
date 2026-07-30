#!/usr/bin/env python3
"""
Schema Diff — MongoDB snapshot extractor.

Standalone script — no Flask/app/SQLAlchemy import. Captures ONLY
collections and their indexes — deliberately never document schema,
sampled documents, or BSON field structure (Mongo has no fixed schema to
diff). Fully configuration-driven: it never lists "every database on the
server" — it only ever connects to the databases explicitly named in its
config, one per logical Service (see app/models/service.py and
docs/schema_diff_snapshots.md). Writes:

    <out-dir>/<environment>/mongo.json

Usage:
    python3 extract_mongo.py --config tata-production-mongo.json

Generate that config from the app's Service Management > Project Database
Mapping page ("Export Extraction Configuration"), or hand-write one — see
docs/schema_diff_snapshots.md for the exact shape.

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


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True, help="Path to the extraction config JSON")
    p.add_argument("--out-dir", default=None, help="Override the config's out_dir")
    return p.parse_args()


def load_config_from_file(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def load_config(args) -> dict:
    """The one seam to a configuration source — see module docstring."""
    config = load_config_from_file(args.config)
    if args.out_dir:
        config["out_dir"] = args.out_dir
    return config


def resolve_password(connection: dict):
    if connection.get("password_file"):
        with open(connection["password_file"]) as f:
            return f.read().strip()
    return connection.get("password")


def connect(connection: dict):
    return MongoClient(
        host=connection["host"], port=int(connection.get("port") or 27017),
        username=connection.get("user") or None, password=resolve_password(connection) or None,
        serverSelectionTimeoutMS=int(connection.get("connect_timeout") or 10) * 1000,
        connectTimeoutMS=int(connection.get("connect_timeout") or 10) * 1000,
        directConnection=True,
    )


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
    """Schema body for exactly one database — one logical Service maps to
    exactly one of these (see module docstring); this function has no
    idea what a "Service" is, it just extracts whatever database it's
    given a handle to."""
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


def main():
    args = parse_args()
    config = load_config(args)

    if config.get("engine") != ENGINE:
        raise ValueError(f"Config engine is '{config.get('engine')}', expected '{ENGINE}'")
    services = config.get("services") or []
    if not services:
        raise ValueError("Config has no services — nothing to extract")

    started = datetime.now(timezone.utc)
    client = connect(config["connection"])
    try:
        server_version = client.server_info().get("version")
        service_snapshots = []
        for entry in services:
            service_name, database_name = entry["service"], entry["database"]
            schema = extract_database(client[database_name])
            service_snapshots.append({
                "service_name": service_name, "database_name": database_name, "schema": schema,
            })
    finally:
        client.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    snapshot = {
        "schema_version": "2.0",
        "engine": ENGINE,
        "project": config["project"],
        "environment": config["environment"],
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": config["connection"]["host"], "duration_ms": duration_ms},
        "services": service_snapshots,
    }

    out_dir = os.path.join(config["out_dir"], config["environment"])
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "mongo.json")
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".mongo-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} ({len(service_snapshots)} service(s), {duration_ms}ms)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_mongo failed: {exc}", file=sys.stderr)
        sys.exit(1)
