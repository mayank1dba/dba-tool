#!/usr/bin/env python3
"""
Schema Diff — MongoDB snapshot extractor.

Standalone script — no Flask/app import. Captures ONLY collections and
their indexes — deliberately never document schema, sampled documents, or
BSON field structure (Mongo has no fixed schema to diff). Writes:

    <out-dir>/<site>/mongo.json

See docs/schema_diff_snapshots.md for the full JSON shape.

Usage:
    python3 extract_mongo.py --site Production --host db1.prod.internal \\
        --user snapshot_ro --password-file /etc/dba-tool/prod.pass \\
        --out-dir /mnt/shared/snapshots

Requires: pymongo (already in requirements.txt)
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

from pymongo import MongoClient

SYSTEM_DBS = {"admin", "local", "config"}


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=27017)
    p.add_argument("--user", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--password-file", default=None)
    p.add_argument("--databases", default=None,
                   help="Comma-separated list of databases to snapshot (default: all non-system)")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--connect-timeout", type=int, default=10)
    return p.parse_args()


def resolve_password(args):
    if args.password_file:
        with open(args.password_file) as f:
            return f.read().strip()
    return args.password


def connect(args):
    return MongoClient(
        host=args.host, port=args.port,
        username=args.user or None, password=resolve_password(args) or None,
        serverSelectionTimeoutMS=args.connect_timeout * 1000,
        connectTimeoutMS=args.connect_timeout * 1000,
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
    started = datetime.now(timezone.utc)
    client = connect(args)
    try:
        server_version = client.server_info().get("version")
        if args.databases:
            db_names = [d.strip() for d in args.databases.split(",") if d.strip()]
        else:
            db_names = [d for d in client.list_database_names() if d not in SYSTEM_DBS]
        databases = {name: extract_database(client[name]) for name in db_names}
    finally:
        client.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    snapshot = {
        "schema_version": "1.0",
        "engine": "mongodb",
        "site": args.site,
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": args.host, "duration_ms": duration_ms},
        "databases": databases,
    }

    out_dir = os.path.join(args.out_dir, args.site)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "mongo.json")
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".mongo-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} ({len(databases)} database(s), {duration_ms}ms)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_mongo failed: {exc}", file=sys.stderr)
        sys.exit(1)
