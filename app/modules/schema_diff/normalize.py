"""
Schema Diff — normalization layer.

Flattens a raw per-site snapshot (see docs/schema_diff_snapshots.md) into a
flat {object_key: {"type": ..., **detail}} map, one function per engine.
This is the only place that knows the snapshot JSON shape — compare.py
works purely against these flattened dicts, so it never has to branch on
"is this MySQL or Postgres" beyond picking which flattener to call.

object_key convention: "<database_or_schema>.<object_name>" — stable,
human-readable, and what Page 2's "Object Name" column shows directly.
"""


def flatten_mysql(snapshot: dict) -> dict:
    if not snapshot:
        return {}
    objects = {}
    for db_name, db in (snapshot.get("databases") or {}).items():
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


def flatten_mongo(snapshot: dict) -> dict:
    if not snapshot:
        return {}
    objects = {}
    for db_name, db in (snapshot.get("databases") or {}).items():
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


def flatten_postgres(snapshot: dict) -> dict:
    if not snapshot:
        return {}
    objects = {}
    for schema_name, schema in (snapshot.get("schemas") or {}).items():
        for table_name, table in (schema.get("tables") or {}).items():
            key = f"{schema_name}.{table_name}"
            objects[key] = {
                "type": "table",
                "database": schema_name,
                "name": table_name,
                "is_partitioned": table.get("is_partitioned"),
                "partition_strategy": table.get("partition_strategy"),
                "partition_key": table.get("partition_key"),
                "columns": table.get("columns") or [],
                "indexes": table.get("indexes") or [],
                "constraints": table.get("constraints") or {},
            }
        for view_name, view in (schema.get("views") or {}).items():
            key = f"{schema_name}.{view_name}"
            objects[key] = {
                "type": "view", "database": schema_name, "name": view_name,
                "definition": view.get("definition"),
                "dependencies": view.get("dependencies") or [],
            }
        for mv_name, mv in (schema.get("materialized_views") or {}).items():
            key = f"{schema_name}.{mv_name}"
            objects[key] = {
                "type": "materialized_view", "database": schema_name, "name": mv_name,
                "definition": mv.get("definition"),
                "dependencies": mv.get("dependencies") or [],
            }
        for seq_name, seq in (schema.get("sequences") or {}).items():
            key = f"{schema_name}.{seq_name}"
            objects[key] = {
                "type": "sequence", "database": schema_name, "name": seq_name,
                "start_value": seq.get("start_value"), "increment": seq.get("increment"),
                "min_value": seq.get("min_value"), "max_value": seq.get("max_value"),
                "cache_size": seq.get("cache_size"), "cycle": seq.get("cycle"),
            }
        for trig_name, trig in (schema.get("triggers") or {}).items():
            key = f"{schema_name}.{trig_name}"
            objects[key] = {
                "type": "trigger", "database": schema_name, "name": trig_name,
                "table": trig.get("table"), "event": trig.get("event"),
                "timing": trig.get("timing"), "function": trig.get("function"),
            }
        for sig, fn in (schema.get("functions") or {}).items():
            key = f"{schema_name}.{sig}"
            objects[key] = {
                "type": "function", "database": schema_name, "name": sig,
                "arguments": fn.get("arguments") or [], "return_type": fn.get("return_type"),
                "language": fn.get("language"), "definition": fn.get("definition"),
                "definition_hash": fn.get("definition_hash"),
            }
        for sig, proc in (schema.get("procedures") or {}).items():
            key = f"{schema_name}.{sig}"
            objects[key] = {
                "type": "procedure", "database": schema_name, "name": sig,
                "arguments": proc.get("arguments") or [], "language": proc.get("language"),
                "definition": proc.get("definition"), "definition_hash": proc.get("definition_hash"),
            }
    for ext_name, ext in (snapshot.get("extensions") or {}).items():
        key = f"extensions.{ext_name}"
        objects[key] = {"type": "extension", "database": "extensions", "name": ext_name,
                         "version": ext.get("version")}
    return objects


FLATTENERS = {
    "mysql": flatten_mysql,
    "mongodb": flatten_mongo,
    "postgresql": flatten_postgres,
}


def flatten(engine: str, snapshot: dict) -> dict:
    fn = FLATTENERS.get(engine)
    if not fn:
        raise ValueError(f"Unknown engine: {engine}")
    return fn(snapshot)
