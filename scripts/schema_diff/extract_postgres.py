#!/usr/bin/env python3
"""
Schema Diff — PostgreSQL snapshot extractor.

Standalone script — no Flask/app import. Captures schemas, tables
(including partitioned tables), columns, indexes, constraints, views,
materialized views, sequences, triggers, functions/procedures, and
(optionally) extensions. Writes:

    <out-dir>/<site>/postgres.json

See docs/schema_diff_snapshots.md for the full JSON shape.

Usage:
    python3 extract_postgres.py --site Production --host db1.prod.internal \\
        --dbname shop --user snapshot_ro --password-file /etc/dba-tool/prod.pass \\
        --out-dir /mnt/shared/snapshots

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


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=5432)
    p.add_argument("--dbname", required=True, help="Database to introspect (PG schemas live inside one database)")
    p.add_argument("--user", required=True)
    p.add_argument("--password", default=None)
    p.add_argument("--password-file", default=None)
    p.add_argument("--schemas", default=None,
                   help="Comma-separated list of schemas to snapshot (default: all non-system)")
    p.add_argument("--include-extensions", action="store_true", default=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--connect-timeout", type=int, default=10)
    return p.parse_args()


def resolve_password(args):
    if args.password_file:
        with open(args.password_file) as f:
            return f.read().strip()
    return args.password or ""


def connect(args):
    conn = psycopg2.connect(
        host=args.host, port=args.port, dbname=args.dbname, user=args.user,
        password=resolve_password(args), connect_timeout=args.connect_timeout,
    )
    conn.autocommit = True
    return conn


def list_schemas(cur, only):
    if only:
        return [s.strip() for s in only.split(",") if s.strip()]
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
        cur.execute(f'SELECT cache_size FROM pg_sequences WHERE schemaname=%s AND sequencename=%s',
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


def extract_schema(cur, schema):
    return {
        "tables": extract_tables(cur, schema),
        "views": extract_views(cur, schema, materialized=False),
        "materialized_views": extract_views(cur, schema, materialized=True),
        "sequences": extract_sequences(cur, schema),
        "triggers": extract_triggers(cur, schema),
        "functions": extract_routines(cur, schema, "FUNCTION"),
        "procedures": extract_routines(cur, schema, "PROCEDURE"),
    }


def main():
    args = parse_args()
    started = datetime.now(timezone.utc)
    conn = connect(args)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version")
            server_version = cur.fetchone()[0]
            schemas = {s: extract_schema(cur, s) for s in list_schemas(cur, args.schemas)}
            extensions = extract_extensions(cur) if args.include_extensions else {}
    finally:
        conn.close()

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    snapshot = {
        "schema_version": "1.0",
        "engine": "postgresql",
        "site": args.site,
        "generated_at": started.isoformat(),
        "server_version": server_version,
        "generator": {"host": args.host, "duration_ms": duration_ms},
        "schemas": schemas,
        "extensions": extensions,
    }

    out_dir = os.path.join(args.out_dir, args.site)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "postgres.json")
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".postgres-", suffix=".json.tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(snapshot, f, indent=2, default=str)
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path} ({len(schemas)} schema(s), {duration_ms}ms)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"extract_postgres failed: {exc}", file=sys.stderr)
        sys.exit(1)
