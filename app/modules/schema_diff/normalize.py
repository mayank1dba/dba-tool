"""
Schema Diff — normalization layer.

Flattens ONE service's schema body (see docs/schema_diff_snapshots.md and
the "services" list in a snapshot file) into a flat
{object_key: {"type": ..., **detail}} map, one function per engine. This
is the only place that knows the snapshot JSON shape — compare.py works
purely against these flattened dicts, so it never has to branch on "is
this MySQL or Postgres" beyond picking which flattener to call.

Comparison is always scoped to one already-selected Service (see
app/modules/schema_diff/routes.py) — the caller passes just that service's
"schema" body (e.g. {"tables": {...}} for MySQL), not the whole snapshot,
and never the physical database name. That's deliberate: the physical
database name is project-specific implementation detail (the same logical
service can point at a differently-named database in every project — see
docs/schema_diff_snapshots.md), so it must never leak into an object_key
used to align objects across projects, or same-named tables in
differently-named databases would never match up.

object_key convention:
  - MySQL / MongoDB: just "<object_name>" — there is exactly one database
    in scope (the one mapped to the selected service), so no prefix is
    needed to disambiguate.
  - PostgreSQL: "<schema_name>.<object_name>" — a service still maps to
    one database, but Postgres databases can contain multiple internal
    schemas (e.g. "public", "extensions"); that internal schema name is a
    real structural detail worth preserving (and, unlike the database
    name, is typically the same conventional name across projects), so it
    stays part of the key.
"""


def flatten_mysql(schema: dict) -> dict:
    if not schema:
        return {}
    objects = {}
    for table_name, table in (schema.get("tables") or {}).items():
        objects[table_name] = {
            "type": "table",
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


def flatten_mongo(schema: dict) -> dict:
    if not schema:
        return {}
    objects = {}
    for coll_name, coll in (schema.get("collections") or {}).items():
        objects[coll_name] = {
            "type": "collection",
            "name": coll_name,
            "collection_type": coll.get("type"),
            "indexes": coll.get("indexes") or [],
        }
    return objects


def flatten_postgres(schema: dict) -> dict:
    if not schema:
        return {}
    objects = {}
    for schema_name, s in (schema.get("schemas") or {}).items():
        for table_name, table in (s.get("tables") or {}).items():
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
        for view_name, view in (s.get("views") or {}).items():
            key = f"{schema_name}.{view_name}"
            objects[key] = {
                "type": "view", "database": schema_name, "name": view_name,
                "definition": view.get("definition"),
                "dependencies": view.get("dependencies") or [],
            }
        for mv_name, mv in (s.get("materialized_views") or {}).items():
            key = f"{schema_name}.{mv_name}"
            objects[key] = {
                "type": "materialized_view", "database": schema_name, "name": mv_name,
                "definition": mv.get("definition"),
                "dependencies": mv.get("dependencies") or [],
            }
        for seq_name, seq in (s.get("sequences") or {}).items():
            key = f"{schema_name}.{seq_name}"
            objects[key] = {
                "type": "sequence", "database": schema_name, "name": seq_name,
                "start_value": seq.get("start_value"), "increment": seq.get("increment"),
                "min_value": seq.get("min_value"), "max_value": seq.get("max_value"),
                "cache_size": seq.get("cache_size"), "cycle": seq.get("cycle"),
            }
        for trig_name, trig in (s.get("triggers") or {}).items():
            key = f"{schema_name}.{trig_name}"
            objects[key] = {
                "type": "trigger", "database": schema_name, "name": trig_name,
                "table": trig.get("table"), "event": trig.get("event"),
                "timing": trig.get("timing"), "function": trig.get("function"),
            }
        for sig, fn in (s.get("functions") or {}).items():
            key = f"{schema_name}.{sig}"
            objects[key] = {
                "type": "function", "database": schema_name, "name": sig,
                "arguments": fn.get("arguments") or [], "return_type": fn.get("return_type"),
                "language": fn.get("language"), "definition": fn.get("definition"),
                "definition_hash": fn.get("definition_hash"),
            }
        for sig, proc in (s.get("procedures") or {}).items():
            key = f"{schema_name}.{sig}"
            objects[key] = {
                "type": "procedure", "database": schema_name, "name": sig,
                "arguments": proc.get("arguments") or [], "language": proc.get("language"),
                "definition": proc.get("definition"), "definition_hash": proc.get("definition_hash"),
            }
    for ext_name, ext in (schema.get("extensions") or {}).items():
        key = f"extensions.{ext_name}"
        objects[key] = {"type": "extension", "database": "extensions", "name": ext_name,
                         "version": ext.get("version")}
    return objects


FLATTENERS = {
    "mysql": flatten_mysql,
    "mongodb": flatten_mongo,
    "postgresql": flatten_postgres,
}


def flatten(engine: str, schema: dict) -> dict:
    fn = FLATTENERS.get(engine)
    if not fn:
        raise ValueError(f"Unknown engine: {engine}")
    return fn(schema)
