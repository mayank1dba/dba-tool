"""
Schema Diff — comparison engine.

Takes flattened per-site object maps (see normalize.py) plus a reference
site and a set of "ignore" options, and produces:
  - an object-level summary (Page 2: one row per object, match/differences/missing)
  - full field-by-field detail rows for any one object (Page 3: side-by-side)

Severity model, matching the spec's 🔴/🟠/⚪ legend:
  match — identical across every site being compared (after normalization)
  soft  — differs, but in a field that's cosmetic/non-functional
          (engine, charset, collation, storage params, tablespace,
          auto_increment/identity current value)
  hard  — everything else that differs: missing object, differing column
          type/nullable/default, differing index columns/uniqueness,
          differing constraints, differing view/function definitions, etc.
"""

import json

DEFAULT_OPTIONS = {
    "ignore_autoincrement": True,
    "ignore_engine": True,
    "ignore_charset": True,
    "ignore_collation": True,
    "ignore_storage_params": True,
    "ignore_tablespace": True,
}


def _norm(v):
    """Stable representation for equality checks (order-independent for lists)."""
    if isinstance(v, list):
        try:
            return json.dumps(sorted(v, key=lambda x: json.dumps(x, sort_keys=True, default=str)), default=str)
        except TypeError:
            return json.dumps(v, default=str)
    return json.dumps(v, sort_keys=True, default=str)


def _values_differ(values: dict) -> bool:
    distinct = {_norm(v) for v in values.values()}
    return len(distinct) > 1


def _row(field, section, values, severity="hard"):
    return {
        "field": field, "section": section,
        "severity": "match" if not _values_differ(values) else severity,
        "values": values,
    }


def _align_by_name(sites_items: dict) -> list:
    """sites_items: {site: [{"name": ..., ...}, ...]} -> ordered list of unique names."""
    seen, names = set(), []
    for items in sites_items.values():
        for it in items:
            n = it.get("name")
            if n not in seen:
                seen.add(n)
                names.append(n)
    return names


def _presence_row(field, section, per_site_item: dict) -> dict:
    values = {s: ("present" if it is not None else "missing") for s, it in per_site_item.items()}
    return _row(field, section, values, severity="hard")


# ── MySQL / PostgreSQL shared table diffing ──────────────────────────────

def _columns_rows(sites_columns: dict, options: dict) -> list:
    rows = []
    for name in _align_by_name(sites_columns):
        per_site = {s: next((c for c in cols if c.get("name") == name), None)
                    for s, cols in sites_columns.items()}
        if any(c is None for c in per_site.values()):
            rows.append(_presence_row(f"column: {name}", "columns", per_site))
            continue
        rows.append(_row(f"column: {name} → type", "columns",
                          {s: c.get("type") or c.get("data_type") for s, c in per_site.items()}))
        rows.append(_row(f"column: {name} → nullable", "columns",
                          {s: c.get("nullable") for s, c in per_site.items()}))
        rows.append(_row(f"column: {name} → default", "columns",
                          {s: c.get("default") for s, c in per_site.items()}))
        if "identity" in next(iter(per_site.values())):
            rows.append(_row(f"column: {name} → identity", "columns",
                              {s: c.get("identity") for s, c in per_site.items()}))
        if not options.get("ignore_collation"):
            rows.append(_row(f"column: {name} → collation", "columns",
                              {s: c.get("collation") for s, c in per_site.items()}, severity="soft"))
    return rows


def _indexes_rows(sites_indexes: dict, options: dict) -> list:
    rows = []
    for name in _align_by_name(sites_indexes):
        per_site = {s: next((i for i in idxs if i.get("name") == name), None)
                    for s, idxs in sites_indexes.items()}
        if any(i is None for i in per_site.values()):
            rows.append(_presence_row(f"index: {name}", "indexes", per_site))
            continue
        rows.append(_row(f"index: {name} → columns", "indexes",
                          {s: i.get("columns") for s, i in per_site.items()}))
        rows.append(_row(f"index: {name} → unique", "indexes",
                          {s: i.get("unique") for s, i in per_site.items()}))
        sample = next(iter(per_site.values()))
        if "order" in sample:
            rows.append(_row(f"index: {name} → order", "indexes",
                              {s: i.get("order") for s, i in per_site.items()}))
        if "type" in sample:
            rows.append(_row(f"index: {name} → type", "indexes",
                              {s: i.get("type") for s, i in per_site.items()},
                              severity="soft" if options.get("ignore_storage_params") else "hard"))
        if "method" in sample:
            rows.append(_row(f"index: {name} → method", "indexes",
                              {s: i.get("method") for s, i in per_site.items()}))
        if "included_columns" in sample:
            rows.append(_row(f"index: {name} → included columns", "indexes",
                              {s: i.get("included_columns") for s, i in per_site.items()}))
        if "predicate" in sample:
            rows.append(_row(f"index: {name} → partial predicate", "indexes",
                              {s: i.get("predicate") for s, i in per_site.items()}))
        if "sparse" in sample:
            rows.append(_row(f"index: {name} → sparse", "indexes",
                              {s: i.get("sparse") for s, i in per_site.items()}))
        if "ttl_seconds" in sample:
            rows.append(_row(f"index: {name} → TTL (seconds)", "indexes",
                              {s: i.get("ttl_seconds") for s, i in per_site.items()}))
    return rows


def _constraints_rows(sites_constraints: dict) -> list:
    rows = []
    samples = [c for c in sites_constraints.values() if c]
    if not samples:
        return rows

    # Primary key (single object per table)
    pk_present = {s: c.get("primary_key") for s, c in sites_constraints.items()}
    if any(v is not None for v in pk_present.values()):
        rows.append(_row("primary key → columns", "constraints",
                          {s: (v or {}).get("columns") for s, v in pk_present.items()}))

    for kind, label in [("foreign_keys", "foreign key"), ("unique", "unique constraint"),
                        ("check", "check constraint"), ("exclusion", "exclusion constraint")]:
        by_name = {s: {c.get("name"): c for c in (constraints.get(kind) or [])}
                   for s, constraints in sites_constraints.items()}
        names = _align_by_name({s: (constraints.get(kind) or []) for s, constraints in sites_constraints.items()})
        for name in names:
            per_site = {s: d.get(name) for s, d in by_name.items()}
            if any(v is None for v in per_site.values()):
                rows.append(_presence_row(f"{label}: {name}", "constraints", per_site))
                continue
            if kind == "foreign_keys":
                rows.append(_row(f"{label}: {name} → columns", "constraints",
                                  {s: v.get("columns") for s, v in per_site.items()}))
                rows.append(_row(f"{label}: {name} → references", "constraints",
                                  {s: v.get("ref_table") for s, v in per_site.items()}))
                rows.append(_row(f"{label}: {name} → on delete", "constraints",
                                  {s: v.get("on_delete") for s, v in per_site.items()}))
                rows.append(_row(f"{label}: {name} → on update", "constraints",
                                  {s: v.get("on_update") for s, v in per_site.items()}))
            elif kind == "unique":
                rows.append(_row(f"{label}: {name} → columns", "constraints",
                                  {s: v.get("columns") for s, v in per_site.items()}))
            else:
                rows.append(_row(f"{label}: {name} → definition", "constraints",
                                  {s: v.get("definition") for s, v in per_site.items()}))
    return rows


def _table_rows(sites_objs: dict, options: dict) -> list:
    rows = []
    sample = next(iter(sites_objs.values()))
    if not options.get("ignore_engine") and "engine" in sample:
        rows.append(_row("engine", "table", {s: o.get("engine") for s, o in sites_objs.items()}, severity="soft"))
    if not options.get("ignore_charset") and "charset" in sample:
        rows.append(_row("charset", "table", {s: o.get("charset") for s, o in sites_objs.items()}, severity="soft"))
    if not options.get("ignore_collation") and "collation" in sample:
        rows.append(_row("collation", "table", {s: o.get("collation") for s, o in sites_objs.items()}, severity="soft"))
    if not options.get("ignore_autoincrement") and "auto_increment" in sample:
        rows.append(_row("auto_increment (current value)", "table",
                          {s: o.get("auto_increment") for s, o in sites_objs.items()}, severity="soft"))
    if "is_partitioned" in sample:
        rows.append(_row("partitioned", "table", {s: o.get("is_partitioned") for s, o in sites_objs.items()}))
        rows.append(_row("partition strategy", "table", {s: o.get("partition_strategy") for s, o in sites_objs.items()}))
        rows.append(_row("partition key", "table", {s: o.get("partition_key") for s, o in sites_objs.items()}))

    rows += _columns_rows({s: o.get("columns") or [] for s, o in sites_objs.items()}, options)
    rows += _indexes_rows({s: o.get("indexes") or [] for s, o in sites_objs.items()}, options)
    rows += _constraints_rows({s: o.get("constraints") or {} for s, o in sites_objs.items()})
    return rows


def _collection_rows(sites_objs: dict, options: dict) -> list:
    rows = [_row("collection type", "collection",
                 {s: o.get("collection_type") for s, o in sites_objs.items()})]
    rows += _indexes_rows({s: o.get("indexes") or [] for s, o in sites_objs.items()}, options)
    return rows


def _view_rows(sites_objs: dict, options: dict) -> list:
    return [
        _row("definition", "view", {s: o.get("definition") for s, o in sites_objs.items()}),
        _row("dependencies", "view", {s: o.get("dependencies") for s, o in sites_objs.items()}),
    ]


def _sequence_rows(sites_objs: dict, options: dict) -> list:
    fields = ["start_value", "increment", "min_value", "max_value", "cache_size", "cycle"]
    return [_row(f, "sequence", {s: o.get(f) for s, o in sites_objs.items()}) for f in fields]


def _trigger_rows(sites_objs: dict, options: dict) -> list:
    fields = ["table", "event", "timing", "function"]
    return [_row(f, "trigger", {s: o.get(f) for s, o in sites_objs.items()}) for f in fields]


def _routine_rows(sites_objs: dict, options: dict) -> list:
    rows = [
        _row("arguments", "routine", {s: o.get("arguments") for s, o in sites_objs.items()}),
        _row("language", "routine", {s: o.get("language") for s, o in sites_objs.items()}),
    ]
    sample = next(iter(sites_objs.values()))
    if "return_type" in sample:
        rows.append(_row("return type", "routine", {s: o.get("return_type") for s, o in sites_objs.items()}))
    rows.append(_row("definition (hash)", "routine",
                      {s: o.get("definition_hash") for s, o in sites_objs.items()}))
    return rows


def _extension_rows(sites_objs: dict, options: dict) -> list:
    return [_row("version", "extension", {s: o.get("version") for s, o in sites_objs.items()}, severity="soft")]


_ROW_BUILDERS = {
    "table": _table_rows,
    "collection": _collection_rows,
    "view": _view_rows,
    "materialized_view": _view_rows,
    "sequence": _sequence_rows,
    "trigger": _trigger_rows,
    "function": _routine_rows,
    "procedure": _routine_rows,
    "extension": _extension_rows,
}


def build_detail_rows(obj_type: str, sites_objs: dict, options: dict) -> list:
    """sites_objs: {site: object_dict} for sites that HAVE this object (already
    filtered by the caller — missing-everywhere-else sites are handled at the
    object-summary level, not here)."""
    builder = _ROW_BUILDERS.get(obj_type)
    if not builder:
        return []
    return builder(sites_objs, options)


def compare_sites(engine: str, reference_site: str, sites_flat: dict, options: dict,
                   search_object: str = "") -> dict:
    """
    sites_flat: {site: flattened_object_map} for reference_site + every
    compare site (from normalize.flatten() per site's snapshot — a site
    with no/unreadable snapshot should pass an empty dict, not be omitted,
    so it still shows up as "missing every object").

    Returns the Page 2 object-level summary. Detail rows for one object are
    computed on demand via build_detail_rows() (called from routes.py),
    not precomputed here, to keep this fast even with many objects.
    """
    all_sites = [reference_site] + [s for s in sites_flat if s != reference_site]
    all_keys = []
    seen = set()
    for site in all_sites:
        for key in sites_flat.get(site, {}):
            if key not in seen:
                seen.add(key)
                all_keys.append(key)

    if search_object:
        needle = search_object.lower()
        all_keys = [k for k in all_keys if needle in k.lower()]

    objects = []
    for key in all_keys:
        sites_present = [s for s in all_sites if key in sites_flat.get(s, {})]
        obj_type = next(sites_flat[s][key]["type"] for s in sites_present)

        if len(sites_present) < len(all_sites):
            objects.append({
                "key": key, "type": obj_type,
                "sites_present": sites_present,
                "status": "missing",
                "difference_count": 0,
                "diff_count_by_severity": {"hard": 0, "soft": 0},
            })
            continue

        sites_objs = {s: sites_flat[s][key] for s in all_sites}
        rows = build_detail_rows(obj_type, sites_objs, options)
        hard = sum(1 for r in rows if r["severity"] == "hard")
        soft = sum(1 for r in rows if r["severity"] == "soft")
        objects.append({
            "key": key, "type": obj_type,
            "sites_present": sites_present,
            "status": "match" if (hard + soft) == 0 else "differences",
            "difference_count": hard + soft,
            "diff_count_by_severity": {"hard": hard, "soft": soft},
        })

    summary = {
        "total_objects": len(objects),
        "matching": sum(1 for o in objects if o["status"] == "match"),
        "with_differences": sum(1 for o in objects if o["status"] == "differences"),
        "missing": sum(1 for o in objects if o["status"] == "missing"),
        "sites_compared": len(all_sites),
    }
    return {"summary": summary, "objects": objects, "all_sites": all_sites}
