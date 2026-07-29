#!/usr/bin/env python3
"""
Schema Diff — MySQL/MariaDB snapshot extractor.

Standalone script — no Flask/app import, runs wherever it has network
access to the target database (the site itself, a jump host, etc.), using
a READ-ONLY credential. Writes one JSON file per run:

    <out-dir>/<site>/mysql.json

See docs/schema_diff_snapshots.md for the full JSON shape and for
scheduling this via cron/systemd.

Usage:
    python3 extract_mysql.py --site Production --host db1.prod.internal \\
        --user snapshot_ro --password-file /etc/dba-tool/prod.pass \\
        --out-dir /mnt/shared/snapshots

Requires: pymysql (already in requirements.txt)
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import pymysql

# Schemas that are never customer schema — always excluded.
SYSTEM_SCHEMAS = {"information_schema", "mysql", "performance_schema", "sys"}


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site", required=True, help="Site name — becomes the snapshot subdirectory")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=3306)
    p.add_argument("--user", required=True)
    p.add_argument("--password", default=None, help="Plaintext password (prefer --password-file)")
    p.add_argument("--password-file", default=None, help="File containing just the password")
    p.add_argument("--databases", default=None,
                   help="Comma-separated list of databases to snapshot (default: all non-system)")
    p.add_argument("--out-dir", required=True, help="Snapshot root directory (SNAPSHOT_STORE_PATH)")
    p.add_argument("--connect-timeout", type=int, default=10)
    return p.parse_args()


def resolve_password(args):
    if args.password_file:
        with open(args.password_file) as f:
            return f.read().strip()
    return args.password or ""


def connect(args):
    return pymysql.connect(
        host=args.host, port=args.port, user=args.user, password=resolve_password(args),
        connect_timeout=args.connect_timeout, read_timeout=60,
        cursorclass=pymysql.cursors.DictCursor,
    )


def list_databases(cur, only):
    if only:
        return [d.strip() for d in only.split(",") if d.strip()]
    cur.execute("SHOW DATABASES")
    return [r["Database"] for r in cur.fetchall() if r["Database"] not in SYSTEM_SCHEMAS]


def extract_columns(cur, db, table):
    # Every column explicitly aliased — some MySQL servers report
    # information_schema column names back in uppercase (e.g. TABLE_NAME)
    # regardless of how the query is written; an explicit alias forces a
    # fixed dict key either way. Same fix already applied in
    # app/modules/storage/checks.py after a real production incident.
    cur.execute(
        """
        SELECT column_name AS column_name, column_type AS column_type,
               is_nullable AS is_nullable, column_default AS column_default,
               collation_name AS collation_name, extra AS extra
        FROM information_schema.columns
        WHERE table_schema=%s AND table_name=%s
        ORDER BY ordinal_position
        """,
        (db, table),
    )
    return [
        {
            "name": r["column_name"],
            "type": r["column_type"],
            "nullable": r["is_nullable"] == "YES",
            "default": r["column_default"],
            "collation": r["collation_name"],
            "auto_increment": "auto_increment" in (r["extra"] or ""),
        }
        for r in cur.fetchall()
    ]


def extract_indexes(cur, db, table):
    cur.execute(f"SHOW INDEX FROM `{db}`.`{table}`")
    rows = cur.fetchall()
    indexes = {}
    for r in rows:
        name = r["Key_name"]
        idx = indexes.setdefault(name, {
            "name": name, "columns": [], "order": [],
            "unique": r["Non_unique"] == 0, "type": r["Index_type"],
        })
        idx["columns"].append(r["Column_name"])
        idx["order"].append("DESC" if r.get("Collation") == "D" else "ASC")
    return list(indexes.values())


def extract_constraints(cur, db, table, indexes):
    pk = next((i for i in indexes if i["name"] == "PRIMARY"), None)
    primary_key = {"name": "PRIMARY", "columns": pk["columns"]} if pk else None

    cur.execute(
        """
        SELECT k.constraint_name AS constraint_name, k.column_name AS column_name,
               k.referenced_table_name AS referenced_table_name,
               k.referenced_column_name AS referenced_column_name,
               r.delete_rule AS delete_rule, r.update_rule AS update_rule
        FROM information_schema.key_column_usage k
        JOIN information_schema.referential_constraints r
          ON r.constraint_name = k.constraint_name AND r.constraint_schema = k.constraint_schema
        WHERE k.table_schema=%s AND k.table_name=%s AND k.referenced_table_name IS NOT NULL
        ORDER BY k.constraint_name, k.ordinal_position
        """,
        (db, table),
    )
    fks = {}
    for r in cur.fetchall():
        fk = fks.setdefault(r["constraint_name"], {
            "name": r["constraint_name"], "columns": [], "ref_table": r["referenced_table_name"],
            "ref_columns": [], "on_delete": r["delete_rule"], "on_update": r["update_rule"],
        })
        fk["columns"].append(r["column_name"])
        fk["ref_columns"].append(r["referenced_column_name"])

    unique = [
        {"name": i["name"], "columns": i["columns"]}
        for i in indexes if i["unique"] and i["name"] != "PRIMARY"
    ]

    return {"primary_key": primary_key, "foreign_keys": list(fks.values()), "unique": unique}


def extract_table(cur, db, table_row):
    table = table_row["table_name"]
    columns = extract_columns(cur, db, table)
    indexes = extract_indexes(cur, db, table)
    constraints = extract_constraints(cur, db, table, indexes)
    return {
        "engine": table_row.get("engine"),
        "charset": table_row.get("charset"),
        "collation": table_row.get("table_collation"),
        "auto_increment": table_row.get("auto_increment"),
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
    }


def extract_database(cur, db):
    cur.execute(
        """
        SELECT t.table_name AS table_name, t.engine AS engine,
               t.table_collation AS table_collation, t.auto_increment AS auto_increment,
               ccsa.character_set_name AS charset
        FROM information_schema.tables t
        LEFT JOIN information_schema.collation_character_set_applicability ccsa
          ON ccsa.collation_name = t.table_collation
        WHERE t.table_schema=%s AND t.table_type='BASE TABLE'
        ORDER BY t.table_name
        """,
        (db,),
    )
    tables = {}
    for row in cur.fetchall():
        tables[row["table_name"]] = extract_table(cur, db, row)
    return {"tables": tables}


def main():
    args = parse_args()
    started = datetime.now(timezone.utc)
    conn = connect(args)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION() AS v")
            server_version = cur.fetchone()["v"]
            databases = {db: extract_database(cur, db) for db in list_databases(cur, args.databases)}
    finally:
        conn.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    snapshot = {
        "schema_version": "1.0",
        "engine": "mysql",
        "site": args.site,
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": args.host, "duration_ms": duration_ms},
        "databases": databases,
    }

    out_dir = os.path.join(args.out_dir, args.site)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "mysql.json")
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".mysql-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} ({len(databases)} database(s), {duration_ms}ms)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_mysql failed: {exc}", file=sys.stderr)
        sys.exit(1)
