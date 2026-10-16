#!/usr/bin/env python3
"""
Schema Diff — MySQL/MariaDB snapshot extractor.

Standalone script — no Flask/app/SQLAlchemy import, runs wherever it has
network access to the target database (the site itself, a jump host, a
customer server, CI/CD, a scheduled task — anywhere), using a READ-ONLY
credential. A Service represents one whole MySQL instance — this script
auto-discovers EVERY application database on it (excluding system
schemas), it never requires naming individual databases up front. Writes
one JSON file per environment, MERGING this run's Service entry into it
rather than overwriting the whole file (a file can hold several Services,
each independently extracted, possibly from different physical servers):

    <out-dir>/<environment>/mysql.json

Usage:
    python3 extract_mysql.py --config tata-production-main-mysql.json

Generate that config from the app's Servers module ("Download extraction
config", shown once a Server is tagged with a Service), or hand-write one
— see docs/schema_diff_snapshots.md for the exact shape. Config shape:

    {
      "project": "Tata", "environment": "Production", "engine": "mysql",
      "service": "Main MySQL",
      "connection": {"host": "...", "port": 3306, "user": "...",
                     "password": "..." | "password_file": "...", "connect_timeout": 10},
      "out_dir": "/mnt/shared/snapshots/Tata"
    }

Config loading is isolated in load_config() below — the only seam this
script has to a configuration source. Today that's a local JSON file;
adding a REST API, an agent, or plain CLI flags as alternative sources
later only means adding another load_config_from_*() function and a
dispatch in load_config(), never touching the extraction functions below
it, which only ever see a plain config dict.

Requires: pymysql (already in requirements.txt)
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import pymysql

ENGINE = "mysql"
SYSTEM_SCHEMAS = {"information_schema", "mysql", "performance_schema", "sys"}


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
    `python3 extract_mysql.py --config ...` from any directory must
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


def resolve_password(connection: dict) -> str:
    """Preserves the exact prior behavior for a valid config: password_file
    wins when set, its content is stripped, otherwise connection["password"]
    (or "" if absent) is used unchanged. What's new is that a password_file
    which can't actually be used now raises a clear PasswordFileError
    instead of letting a raw OSError subtype (and its default message,
    which can include things like the OS's own interpretation of the path)
    propagate -- the exact exception type is never load-bearing for callers
    here, so normalizing it to one clearly-worded, content-free error type
    is a safe, backward-compatible hardening, not a behavior change for
    any already-working configuration."""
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
            # silently connecting with an empty password and producing a
            # confusing, unrelated authentication error downstream.
            raise PasswordFileError(f"password_file is empty: {password_file}")
        return content
    return connection.get("password") or ""


def connect(connection: dict):
    return pymysql.connect(
        host=connection["host"], port=int(connection.get("port") or 3306),
        user=connection["user"], password=resolve_password(connection),
        connect_timeout=int(connection.get("connect_timeout") or 10), read_timeout=60,
        cursorclass=pymysql.cursors.DictCursor,
    )


def list_databases(cur):
    """Every application database on this instance — system schemas are
    never customer schema, always excluded; no other filtering."""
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
    """Schema body for exactly one application database."""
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
    conn = connect(config["connection"])
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION() AS v")
            server_version = cur.fetchone()["v"]
            databases = {db: extract_database(cur, db) for db in list_databases(cur)}
    finally:
        conn.close()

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
    out_path = os.path.join(out_dir, "mysql.json")
    snapshot = merge_service_entry(out_path, service_entry, config["project"], config["environment"])

    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".mysql-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} — service '{service_name}': {len(databases)} database(s), {duration_ms}ms")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_mysql failed: {exc}", file=sys.stderr)
        sys.exit(1)
