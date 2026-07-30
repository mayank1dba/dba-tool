#!/usr/bin/env python3
"""
Schema Diff — PostgreSQL snapshot extractor.

Standalone script — no Flask/app/SQLAlchemy import. Captures schemas,
tables (including partitioned tables), columns, indexes, constraints,
views, materialized views, sequences, triggers, functions/procedures, and
extensions. A Service represents one whole Postgres server/cluster — this
script auto-discovers EVERY non-template, non-system application database
on it (excluding "postgres" itself), connecting to each separately (a
Postgres requirement, unlike MySQL/Mongo) since a connection is scoped to
one database. Writes one JSON file per environment, MERGING this run's
Service entry into it rather than overwriting the whole file (a file can
hold several Services, each independently extracted, possibly from
different physical servers):

    <out-dir>/<environment>/postgres.json

Usage:
    python3 extract_postgres.py --config tata-production-voicebot-postgres.json

Generate that config from the app's Servers module ("Download extraction
config", shown once a Server is tagged with a Service), or hand-write one
— see docs/schema_diff_snapshots.md for the exact shape.

Config loading is isolated in load_config() below — the only seam this
script has to a configuration source; see extract_mysql.py's module
docstring for why that's structured this way.

Requires: psycopg2-binary (already in requirements.txt)
"""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import psycopg2

SYSTEM_SCHEMAS = {"pg_catalog", "information_schema", "pg_toast"}
SYSTEM_DATABASES = {"postgres"}
ENGINE = "postgresql"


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
    `python3 extract_postgres.py --config ...` from any directory must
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
    if connection.get("password_file"):
        with open(connection["password_file"]) as f:
            return f.read().strip()
    return connection.get("password") or ""


def connect(connection: dict, dbname: str):
    conn = psycopg2.connect(
        host=connection["host"], port=int(connection.get("port") or 5432), dbname=dbname,
        user=connection["user"], password=resolve_password(connection),
        connect_timeout=int(connection.get("connect_timeout") or 10),
    )
    conn.autocommit = True
    return conn


def list_databases(conn):
    """Every non-template, non-system application database on this
    server — connects via whichever database the config points at
    (commonly "postgres"), then discovers the rest via pg_database."""
    with conn.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database WHERE NOT datistemplate")
        return [r[0] for r in cur.fetchall() if r[0] not in SYSTEM_DATABASES]


def list_schemas(cur):
    cur.execute("SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name NOT IN %s AND schema_name NOT LIKE 'pg_temp%%'",
                (tuple(SYSTEM_SCHEMAS),))
    return [r[0] for r in cur.fetchall()]


def extract_columns(cur, schema, table):
    cur.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default,
               is_identity, identity_generation, collation_name
        FROM information_schema.columns
        WHERE table_schema=%s AND table_name=%s
        ORDER BY ordinal_position
        """,
        (schema, table),
    )
    return [
        {
            "name": r[0], "data_type": r[1], "nullable": r[2] == "YES",
            "default": r[3],
            "identity": r[5] if r[4] == "YES" else None,   # 'ALWAYS' / 'BY DEFAULT'
            "collation": r[6],
        }
        for r in cur.fetchall()
    ]


def extract_indexes(cur, schema, table):
    cur.execute(
        """
        SELECT
            i.relname AS index_name,
            ix.indisunique AS is_unique,
            am.amname AS method,
            pg_get_expr(ix.indpred, ix.indrelid) AS predicate,
            array_agg(a.attname ORDER BY k.ordinality) FILTER (WHERE k.ordinality <= ix.indnkeyatts) AS key_columns,
            array_agg(a.attname ORDER BY k.ordinality) FILTER (WHERE k.ordinality > ix.indnkeyatts) AS included_columns
        FROM pg_index ix
        JOIN pg_class t ON t.oid = ix.indrelid
        JOIN pg_class i ON i.oid = ix.indexrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_am am ON am.oid = i.relam
        JOIN LATERAL unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ordinality) ON true
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
        WHERE n.nspname = %s AND t.relname = %s
        GROUP BY i.relname, ix.indisunique, am.amname, ix.indpred, ix.indrelid
        ORDER BY i.relname
        """,
        (schema, table),
    )
    return [
        {
            "name": r[0], "unique": r[1], "method": r[2], "predicate": r[3],
            "columns": list(r[4] or []), "included_columns": list(r[5] or []),
        }
        for r in cur.fetchall()
    ]


def extract_constraints(cur, schema, table):
    cur.execute(
        """
        SELECT con.conname, con.contype,
               array_agg(a.attname ORDER BY x.ordinality) AS columns,
               con.confrelid::regclass::text AS ref_table,
               con.confdeltype, con.confupdtype,
               pg_get_constraintdef(con.oid) AS definition
        FROM pg_constraint con
        JOIN pg_class t ON t.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS x(attnum, ordinality) ON true
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = x.attnum
        WHERE n.nspname = %s AND t.relname = %s
        GROUP BY con.oid
        """,
        (schema, table),
    )
    result = {"primary_key": None, "foreign_keys": [], "unique": [], "check": [], "exclusion": []}
    rule_map = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
    for name, contype, columns, ref_table, del_rule, upd_rule, definition in cur.fetchall():
        cols = list(columns or [])
        if contype == "p":
            result["primary_key"] = {"name": name, "columns": cols}
        elif contype == "f":
            result["foreign_keys"].append({
                "name": name, "columns": cols, "ref_table": ref_table,
                "on_delete": rule_map.get(del_rule, del_rule),
                "on_update": rule_map.get(upd_rule, upd_rule),
            })
        elif contype == "u":
            result["unique"].append({"name": name, "columns": cols})
        elif contype == "c":
            result["check"].append({"name": name, "definition": definition})
        elif contype == "x":
            result["exclusion"].append({"name": name, "definition": definition})
    return result


def extract_partition_info(cur, schema, table):
    cur.execute(
        """
        SELECT pt.partstrat,
               pg_get_expr(pt.partexprs, pt.partrelid) AS partexprs,
               array_agg(a.attname ORDER BY k.ordinality) AS key_columns
        FROM pg_partitioned_table pt
        JOIN pg_class c ON c.oid = pt.partrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN LATERAL unnest(pt.partattrs) WITH ORDINALITY AS k(attnum, ordinality) ON true
        LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
        WHERE n.nspname = %s AND c.relname = %s
        GROUP BY pt.partstrat, pt.partexprs, pt.partrelid
        """,
        (schema, table),
    )
    row = cur.fetchone()
    if not row:
        return False, None, None
    strat_map = {"r": "range", "l": "list", "h": "hash"}
    cols = [c for c in (row[2] or []) if c]
    return True, strat_map.get(row[0], row[0]), (cols or None)


def extract_tables(cur, schema):
    cur.execute(
        """
        SELECT table_name FROM information_schema.tables
        WHERE table_schema=%s AND table_type='BASE TABLE'
        ORDER BY table_name
        """,
        (schema,),
    )
    tables = {}
    for (table,) in cur.fetchall():
        is_part, strategy, key_cols = extract_partition_info(cur, schema, table)
        tables[table] = {
            "is_partitioned": is_part,
            "partition_strategy": strategy,
            "partition_key": key_cols,
            "columns": extract_columns(cur, schema, table),
            "indexes": extract_indexes(cur, schema, table),
            "constraints": extract_constraints(cur, schema, table),
        }
    return tables


def extract_views(cur, schema, materialized=False):
    table_name = "pg_matviews" if materialized else "pg_views"
    name_col = "matviewname" if materialized else "viewname"
    def_col = "definition"
    cur.execute(f"SELECT {name_col}, {def_col} FROM {table_name} WHERE schemaname=%s", (schema,))
    views = {}
    for name, definition in cur.fetchall():
        cur.execute(
            """
            SELECT DISTINCT dn.nspname || '.' || dc.relname
            FROM pg_depend d
            JOIN pg_rewrite r ON r.oid = d.objid
            JOIN pg_class dc ON dc.oid = d.refobjid
            JOIN pg_namespace dn ON dn.oid = dc.relnamespace
            JOIN pg_class vc ON vc.oid = r.ev_class
            JOIN pg_namespace vn ON vn.oid = vc.relnamespace
            WHERE vn.nspname=%s AND vc.relname=%s AND dc.relkind IN ('r','p','v','m')
              AND dc.relname != %s
            """,
            (schema, name, name),
        )
        deps = sorted({r[0] for r in cur.fetchall()})
        views[name] = {"definition": definition, "dependencies": deps}
    return views


def extract_sequences(cur, schema):
    cur.execute(
        """
        SELECT sequence_name, start_value, increment, minimum_value, maximum_value,
               cycle_option
        FROM information_schema.sequences
        WHERE sequence_schema=%s
        """,
        (schema,),
    )
    sequences = {}
    for name, start, incr, mn, mx, cyc in cur.fetchall():
        cur.execute('SELECT cache_size FROM pg_sequences WHERE schemaname=%s AND sequencename=%s',
                    (schema, name))
        cache_row = cur.fetchone()
        sequences[name] = {
            "start_value": int(start), "increment": int(incr),
            "min_value": int(mn), "max_value": int(mx),
            "cache_size": int(cache_row[0]) if cache_row else None,
            "cycle": cyc == "YES",
        }
    return sequences


def extract_triggers(cur, schema):
    cur.execute(
        """
        SELECT trigger_name, event_object_table, event_manipulation,
               action_timing, action_statement
        FROM information_schema.triggers
        WHERE trigger_schema=%s
        """,
        (schema,),
    )
    triggers = {}
    for name, table, event, timing, action in cur.fetchall():
        triggers[name] = {"table": table, "event": event, "timing": timing, "function": action}
    return triggers


def _definition_hash(definition):
    if not definition:
        return None
    normalized = " ".join(definition.split())
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_routines(cur, schema, kind):
    # kind: 'FUNCTION' or 'PROCEDURE'
    cur.execute(
        """
        SELECT p.proname,
               pg_get_function_identity_arguments(p.oid) AS args,
               pg_get_function_result(p.oid) AS return_type,
               l.lanname AS language,
               p.prosrc AS definition,
               p.prokind
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_language l ON l.oid = p.prolang
        WHERE n.nspname = %s AND p.prokind = %s
        """,
        (schema, "f" if kind == "FUNCTION" else "p"),
    )
    routines = {}
    for name, args, return_type, language, definition, _ in cur.fetchall():
        signature = f"{name}({args})"
        routines[signature] = {
            "arguments": [a.strip() for a in args.split(",") if a.strip()],
            "return_type": return_type,
            "language": language,
            "definition": definition,
            "definition_hash": _definition_hash(definition),
        }
    return routines


def extract_extensions(cur):
    cur.execute("SELECT extname, extversion FROM pg_extension")
    return {name: {"version": version} for name, version in cur.fetchall()}


def extract_database(conn):
    """Schema body for exactly one application database (the connection
    is already scoped to it)."""
    with conn.cursor() as cur:
        schemas = {s: {
            "tables": extract_tables(cur, s),
            "views": extract_views(cur, s, materialized=False),
            "materialized_views": extract_views(cur, s, materialized=True),
            "sequences": extract_sequences(cur, s),
            "triggers": extract_triggers(cur, s),
            "functions": extract_routines(cur, s, "FUNCTION"),
            "procedures": extract_routines(cur, s, "PROCEDURE"),
        } for s in list_schemas(cur)}
        extensions = extract_extensions(cur)
    return {"schemas": schemas, "extensions": extensions}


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
    connection = config["connection"]

    # Connect once to whatever database the config points at (a common
    # convention is "postgres") purely to discover the real application
    # databases on this server, then open one connection per database.
    discovery_conn = connect(connection, connection.get("discovery_dbname") or "postgres")
    try:
        with discovery_conn.cursor() as cur:
            cur.execute("SHOW server_version")
            server_version = cur.fetchone()[0]
        db_names = list_databases(discovery_conn)
    finally:
        discovery_conn.close()

    databases = {}
    for db_name in db_names:
        conn = connect(connection, db_name)
        try:
            databases[db_name] = extract_database(conn)
        finally:
            conn.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    service_entry = {
        "service_name": service_name,
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": connection["host"], "duration_ms": duration_ms},
        "databases": databases,
    }

    out_dir = os.path.join(config["out_dir"], config["environment"])
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "postgres.json")
    snapshot = merge_service_entry(out_path, service_entry, config["project"], config["environment"])

    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".postgres-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} — service '{service_name}': {len(databases)} database(s), {duration_ms}ms")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_postgres failed: {exc}", file=sys.stderr)
        sys.exit(1)
