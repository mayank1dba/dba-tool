"""
Schema Diff — normalization layer.

Flattens ONE service's {database_name: schema_body} map (see
docs/schema_diff_snapshots.md and loader.load_service_databases()) into a
flat {object_key: {"type": ..., **detail}} map, one function per engine.
This is the only place that knows the snapshot JSON shape — compare.py
works purely against these flattened dicts, so it never has to branch on
"is this MySQL or Postgres" beyond picking which flattener to call.

Comparison is always scoped to one already-selected Service (see
app/modules/schema_diff/routes.py) — a Service represents a whole database
instance/cluster, which can (and usually does) host multiple application
databases; the extraction scripts auto-discover all of them. Because of
that, the physical database name IS part of the comparison key here —
unlike an earlier revision of this module that scoped a Service to
exactly one database and deliberately dropped the name to avoid leaking
project-specific naming. Now a database's very presence/absence is a
first-class signal ("missing database" is meaningful — e.g. Tata's "Main
MySQL" instance having a `kamailio` database that another project's "Main
MySQL" instance lacks is exactly the kind of difference this should
surface, not hide).

object_key convention:
  - MySQL / MongoDB: "<database_name>.<object_name>".
  - PostgreSQL: "<database_name>.<schema_name>.<object_name>" — a Service
    can span multiple databases, and each Postgres database can itself
    contain multiple internal schemas (e.g. "public", "reports"); both
    levels are real structural detail worth preserving.
"""


def flatten_mysql(databases: dict) -> dict:
    if not databases:
        return {}
    objects = {}
    for db_name, db in databases.items():
        for table_name, table in (db.get("tables") or {}).items():
            key = f"{db_name}.{table_name}"
            objects[key] = {
                "type": "table",
                "database": db_name,
                "name": table_name,
                "engine": table.get("engine"),
                "charset": table.get("charset"),
                "collation": table.get("collation"),
                "auto_increment": table.get("auto_increment"),
                "columns": table.get("columns") or [],
                "indexes": table.get("indexes") or [],
                "constraints": table.get("constraints") or {},
            }
    return objects


def flatten_mongo(databases: dict) -> dict:
    if not databases:
        return {}
    objects = {}
    for db_name, db in databases.items():
        for coll_name, coll in (db.get("collections") or {}).items():
            key = f"{db_name}.{coll_name}"
            objects[key] = {
                "type": "collection",
                "database": db_name,
                "name": coll_name,
                "collection_type": coll.get("type"),
                "indexes": coll.get("indexes") or [],
            }
    return objects


def flatten_postgres(databases: dict) -> dict:
    if not databases:
        return {}
    objects = {}
    for db_name, db in databases.items():
        for schema_name, s in (db.get("schemas") or {}).items():
            prefix = f"{db_name}.{schema_name}"
            for table_name, table in (s.get("tables") or {}).items():
                key = f"{prefix}.{table_name}"
                objects[key] = {
                    "type": "table",
                    "database": prefix,
                    "name": table_name,
                    "is_partitioned": table.get("is_partitioned"),
                    "partition_strategy": table.get("partition_strategy"),
                    "partition_key": table.get("partition_key"),
                    "columns": table.get("columns") or [],
                    "indexes": table.get("indexes") or [],
                    "constraints": table.get("constraints") or {},
                }
            for view_name, view in (s.get("views") or {}).items():
                key = f"{prefix}.{view_name}"
                objects[key] = {
                    "type": "view", "database": prefix, "name": view_name,
                    "definition": view.get("definition"),
                    "dependencies": view.get("dependencies") or [],
                }
            for mv_name, mv in (s.get("materialized_views") or {}).items():
                key = f"{prefix}.{mv_name}"
                objects[key] = {
                    "type": "materialized_view", "database": prefix, "name": mv_name,
                    "definition": mv.get("definition"),
                    "dependencies": mv.get("dependencies") or [],
                }
            for seq_name, seq in (s.get("sequences") or {}).items():
                key = f"{prefix}.{seq_name}"
                objects[key] = {
                    "type": "sequence", "database": prefix, "name": seq_name,
                    "start_value": seq.get("start_value"), "increment": seq.get("increment"),
                    "min_value": seq.get("min_value"), "max_value": seq.get("max_value"),
                    "cache_size": seq.get("cache_size"), "cycle": seq.get("cycle"),
                }
            for trig_name, trig in (s.get("triggers") or {}).items():
                key = f"{prefix}.{trig_name}"
                objects[key] = {
                    "type": "trigger", "database": prefix, "name": trig_name,
                    "table": trig.get("table"), "event": trig.get("event"),
                    "timing": trig.get("timing"), "function": trig.get("function"),
                }
            for sig, fn in (s.get("functions") or {}).items():
                key = f"{prefix}.{sig}"
                objects[key] = {
                    "type": "function", "database": prefix, "name": sig,
                    "arguments": fn.get("arguments") or [], "return_type": fn.get("return_type"),
                    "language": fn.get("language"), "definition": fn.get("definition"),
                    "definition_hash": fn.get("definition_hash"),
                }
            for sig, proc in (s.get("procedures") or {}).items():
                key = f"{prefix}.{sig}"
                objects[key] = {
                    "type": "procedure", "database": prefix, "name": sig,
                    "arguments": proc.get("arguments") or [], "language": proc.get("language"),
                    "definition": proc.get("definition"), "definition_hash": proc.get("definition_hash"),
                }
        for ext_name, ext in (db.get("extensions") or {}).items():
            key = f"{db_name}.extensions.{ext_name}"
            objects[key] = {"type": "extension", "database": f"{db_name}.extensions", "name": ext_name,
                             "version": ext.get("version")}
    return objects


FLATTENERS = {
    "mysql": flatten_mysql,
    "mongodb": flatten_mongo,
    "postgresql": flatten_postgres,
}


def flatten(engine: str, databases: dict) -> dict:
    fn = FLATTENERS.get(engine)
    if not fn:
        raise ValueError(f"Unknown engine: {engine}")
    return fn(databases)
