"""
MongoDB log parser.

MongoDB 8 writes structured JSON log lines (one per line):
  {"t":{"$date":"2026-07-01T06:38:42.123+00:00"},"s":"I","c":"COMMAND",
   "id":51803,"ctx":"conn123","msg":"Slow query","attr":{
     "type":"command","ns":"servetelDB.contacts",
     "command":{"find":"contacts","filter":{"status":"pending"}},
     "planSummary":"COLLSCAN","keysExamined":0,"docsExamined":1000000,
     "nreturned":50,"durationMillis":8234}}

Only entries with "durationMillis" are slow queries. The `c` (component)
field identifies the source: COMMAND, QUERY, WRITE, INDEX, etc.

The fingerprinting here normalizes the command document to a pattern
string (e.g. "find contacts {status:?}") rather than raw SQL, since
MongoDB operations are documents not SQL strings.
"""

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


def parse_file(filepath: str) -> list[dict]:
    """
    Parse a MongoDB log file and return a list of slow operation dicts.
    Each dict has: timestamp, db_name, collection, operation, query,
    query_time, keys_examined, docs_examined, rows_sent, plan, no_index.
    """
    import gzip as _gzip
    queries = []
    try:
        opener = _gzip.open if filepath.endswith(".gz") else open
        mode   = "rt"
        with opener(filepath, mode, errors="replace") as f:
            for line_num, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    doc = json.loads(line)
                    entry = _parse_entry(doc)
                    if entry:
                        queries.append(entry)
                except json.JSONDecodeError:
                    # Pre-4.4 text format - skip silently, we only support JSON
                    pass
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Skipped log line %d: %s", line_num, exc)
    except OSError as exc:
        logger.error("Cannot read MongoDB log file %s: %s", filepath, exc)

    logger.info("Parsed %d slow operations from %s", len(queries), filepath)
    return queries


def _parse_entry(doc: dict) -> dict | None:
    """Parse a single MongoDB JSON log line into a structured dict."""
    attr = doc.get("attr", {})
    duration_ms = attr.get("durationMillis")
    if duration_ms is None:
        return None

    ns = attr.get("ns", "")
    db_name, _, collection = ns.partition(".")
    if not collection:
        collection = ns

    command = attr.get("command") or {}
    op_type = attr.get("type", "")
    if not op_type and command:
        op_type = next(iter(command), "unknown")

    t = doc.get("t", {})
    timestamp_str = t.get("$date", "")

    keys_examined = attr.get("keysExamined", 0) or 0
    docs_examined = attr.get("docsExamined", 0) or 0
    n_returned = attr.get("nreturned", 0) or 0
    plan = attr.get("planSummary", "")

    # Build a readable query summary from the command document
    query_summary = _build_query_summary(op_type, collection, command, attr)
    query_full    = _build_query_display(op_type, collection, command, attr)
    filter_fields = _extract_filter_fields(op_type, command)

    return {
        "timestamp": timestamp_str,
        "db_name": db_name,
        "collection": collection,
        "operation": op_type,
        "query": query_summary,
        "query_full": query_full,
        "filter_fields": filter_fields,
        "query_time": round(duration_ms / 1000, 3),
        "keys_examined": keys_examined,
        "docs_examined": docs_examined,
        "rows_sent": n_returned,
        "rows_examined": docs_examined,
        "plan": plan,
        "no_index": keys_examined == 0 and docs_examined > 0 and "COLLSCAN" in plan,
        "user": None,  # Not in standard log lines
    }


def _extract_filter_fields(op_type: str, command: dict) -> list:
    """
    Extract the top-level field names used to filter/match documents, for
    the "ready-to-run createIndex" suggestions — e.g. ["status", "campaign_id"]
    for {status: 'pending', campaign_id: 42}.
    """
    try:
        if op_type in ("find", "getMore"):
            doc = command.get("filter", command.get("query", {}))
        elif op_type in ("update", "findAndModify"):
            updates = command.get("updates", [{}])
            doc = updates[0].get("q", {}) if updates else {}
        elif op_type in ("insert", "delete"):
            docs = command.get("documents", command.get("deletes", [{}]))
            doc = docs[0].get("q", {}) if docs else {}
        elif op_type == "count":
            doc = command.get("query", {})
        elif op_type == "aggregate":
            pipeline = command.get("pipeline", [])
            match_stage = next((s.get("$match") for s in pipeline if "$match" in s), None)
            doc = match_stage or {}
        else:
            return []
        return list(doc.keys())[:6] if isinstance(doc, dict) else []
    except Exception:  # noqa: BLE001
        return []


def _build_query_summary(op_type: str, collection: str, command: dict, attr: dict) -> str:
    """
    Build a short, readable summary of the operation for display.
    E.g.: find contacts {status: ?, campaign_id: ?}
    """
    try:
        if op_type in ("find", "getMore"):
            filter_doc = command.get("filter", command.get("query", {}))
            return f"{op_type} {collection} {_normalize_doc(filter_doc)}"

        elif op_type in ("update", "findAndModify"):
            updates = command.get("updates", [{}])
            q = updates[0].get("q", {}) if updates else {}
            return f"{op_type} {collection} {_normalize_doc(q)}"

        elif op_type in ("insert", "delete"):
            docs = command.get("documents", command.get("deletes", [{}]))
            q = docs[0].get("q", {}) if docs else {}
            return f"{op_type} {collection} {_normalize_doc(q)}"

        elif op_type == "aggregate":
            pipeline = command.get("pipeline", [])
            stages = [f"${list(s.keys())[0]}" for s in pipeline[:3] if s]
            return f"aggregate {collection} [{', '.join(stages)}]"

        elif op_type == "count":
            q = command.get("query", {})
            return f"count {collection} {_normalize_doc(q)}"

        else:
            return f"{op_type} {collection}"
    except Exception:  # noqa: BLE001
        return f"{op_type} {collection}"


def _build_query_display(op_type: str, collection: str, command: dict, attr: dict) -> str:
    """
    Like _build_query_summary, but keeps real filter values instead of
    masking them with `?` — used to show the actual query that ran for a
    specific slow execution (see log_manual's "Top 100 Slow Queries" tab),
    as opposed to the masked fingerprint used for pattern grouping.
    """
    try:
        if op_type in ("find", "getMore"):
            filter_doc = command.get("filter", command.get("query", {}))
            return f"{op_type} {collection} {_stringify_doc(filter_doc)}"

        elif op_type in ("update", "findAndModify"):
            updates = command.get("updates", [{}])
            q = updates[0].get("q", {}) if updates else {}
            return f"{op_type} {collection} {_stringify_doc(q)}"

        elif op_type in ("insert", "delete"):
            docs = command.get("documents", command.get("deletes", [{}]))
            q = docs[0].get("q", {}) if docs else {}
            return f"{op_type} {collection} {_stringify_doc(q)}"

        elif op_type == "aggregate":
            pipeline = command.get("pipeline", [])
            return f"aggregate {collection} {_stringify_doc({'pipeline': pipeline[:5]})}"

        elif op_type == "count":
            q = command.get("query", {})
            return f"count {collection} {_stringify_doc(q)}"

        else:
            return f"{op_type} {collection}"
    except Exception:  # noqa: BLE001
        return f"{op_type} {collection}"


def _stringify_doc(doc) -> str:
    """
    Render a MongoDB document with its REAL values (not masked) for
    display. Capped generously — a safety net against a pathologically
    large embedded document/array, not a privacy measure.
    """
    if not isinstance(doc, dict):
        return "{}"
    try:
        s = json.dumps(doc, default=str, separators=(", ", ": "))
    except Exception:  # noqa: BLE001
        s = str(doc)
    return s[:2000]


def _normalize_doc(doc) -> str:
    """
    Produce a normalized fingerprint of a MongoDB filter document by
    replacing all values with `?`, keeping only the field names.
    E.g.: {"status": "pending", "id": 123} -> {status: ?, id: ?}
    """
    if not isinstance(doc, dict):
        return "{}"
    fields = []
    for k, v in list(doc.items())[:6]:  # cap at 6 fields for readability
        if isinstance(v, dict) and v:
            inner_key = next(iter(v))
            if inner_key.startswith("$"):
                fields.append(f"{k}: {{'{inner_key}': ?}}")
            else:
                fields.append(f"{k}: ?")
        else:
            fields.append(f"{k}: ?")
    result = "{" + ", ".join(fields) + ("..." if len(doc) > 6 else "") + "}"
    return result


def normalize_query(query: str) -> str:
    """Normalize a query summary for fingerprinting/grouping."""
    normalized = re.sub(r"ObjectId\('[a-f0-9]+'\)", "ObjectId(?)", query)
    normalized = re.sub(r"ISODate\('[^']+'\)", "ISODate(?)", normalized)
    normalized = re.sub(r":\s*[0-9.]+", ": ?", normalized)
    normalized = re.sub(r":\s*'[^']*'", ": ?", normalized)
    normalized = re.sub(r'\s+', " ", normalized).strip()
    return normalized[:400]


def aggregate_patterns(queries: list[dict]) -> list[dict]:
    """
    Group MongoDB operations by normalized query fingerprint, sort by
    total wall-clock time descending.
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    for q in queries:
        fp = normalize_query(q["query"])
        groups[fp].append(q)

    patterns = []
    for fingerprint, qs in groups.items():
        times = [q["query_time"] for q in qs]
        timestamps = [q["timestamp"] for q in qs if q.get("timestamp")]
        dbs = list({f"{q['db_name']}.{q['collection']}" for q in qs})

        patterns.append(
            {
                "query": fingerprint,
                "exec_count": len(qs),
                "total_sec": round(sum(times), 2),
                "avg_sec": round(sum(times) / len(times), 3),
                "max_sec": round(max(times), 3),
                "min_sec": round(min(times), 3),
                "rows_examined_total": sum(q["docs_examined"] for q in qs),
                "rows_sent_total": sum(q["rows_sent"] for q in qs),
                "no_index_count": sum(1 for q in qs if q.get("no_index")),
                "db_name": dbs[0] if len(dbs) == 1 else ", ".join(dbs[:2]),
                "users": [],
                "first_seen": min(timestamps) if timestamps else None,
                "last_seen": max(timestamps) if timestamps else None,
                "filter_fields": qs[0].get("filter_fields", []),
            }
        )

    patterns.sort(key=lambda p: p["total_sec"], reverse=True)
    return patterns


def build_filter_script(log_file: str, output_file: str,
                        hours: int, min_ms: int = 100) -> str:
    """
    Build a Python3 script to run on the MongoDB server via SSH.
    Filters the JSON log to slow operations from the last `hours` hours
    with durationMillis >= min_ms.
    """
    script = f"""python3 - << 'PYEOF'
import json, sys
from datetime import datetime, timedelta, timezone

log_file = {repr(log_file)}
output_file = {repr(output_file)}
cutoff = datetime.now(timezone.utc) - timedelta(hours={hours})
min_ms = {min_ms}
count = 0

with open(log_file, 'r', errors='replace') as fin, open(output_file, 'w') as fout:
    for line in fin:
        line = line.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
            attr = doc.get('attr', {{}})
            dur = attr.get('durationMillis')
            if dur is None or dur < min_ms:
                continue
            t = doc.get('t', {{}})
            ts_str = t.get('\\$date', '')
            if ts_str:
                try:
                    ts = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
                    if ts < cutoff:
                        continue
                except Exception:
                    pass
            fout.write(line + '\\n')
            count += 1
        except json.JSONDecodeError:
            continue

print(count)
PYEOF"""
    return script
