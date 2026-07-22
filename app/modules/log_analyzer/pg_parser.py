"""
PostgreSQL slow query log parser.

Parses lines like:
  2026-07-21 14:32:11 UTC [12345] app_user@mydb LOG:  duration: 8412.341 ms
      statement: SELECT * FROM orders WHERE status = 'pending';

Requires log_min_duration_statement to be set in postgresql.conf.
"""

import re
import logging
import gzip
from collections import defaultdict

logger = logging.getLogger(__name__)

_RE_DURATION = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?LOG:\s+duration:\s+([0-9.]+)\s+ms\s+(?:statement|execute[^:]*):(.+)",
    re.IGNORECASE,
)
_RE_LITERAL  = re.compile(r"'[^']*'|\b\d+\b")
_RE_IN_LIST  = re.compile(r"\((\s*\d+\s*,\s*){2,}")
_RE_COLS     = re.compile(r"WHERE\s+(.+?)(?:ORDER|GROUP|LIMIT|$)", re.IGNORECASE)


def parse_file(filepath: str) -> list[dict]:
    queries  = []
    opener   = gzip.open if filepath.endswith(".gz") else open
    current_ts = None
    current_ms = None
    current_sql_lines = []

    def flush():
        if current_ms is not None and current_sql_lines:
            sql = " ".join(current_sql_lines).strip()
            queries.append({
                "timestamp":   current_ts,
                "duration_ms": current_ms,
                "query":       sql,
                "plan_summary": "",
                "index_used":  "",
                "namespace":   _extract_table(sql),
                "op":          _extract_op(sql),
                "where_fields": _extract_where_fields(sql),
            })

    try:
        with opener(filepath, "rt", errors="replace") as f:
            for line in f:
                line = line.rstrip()
                m = _RE_DURATION.search(line)
                if m:
                    flush()
                    current_ts  = m.group(1)
                    current_ms  = round(float(m.group(2)))
                    current_sql_lines = [m.group(3).strip()]
                elif current_ms is not None and (line.startswith("\t") or line.startswith("  ")):
                    current_sql_lines.append(line.strip())
                else:
                    if current_ms is not None:
                        flush()
                        current_ts = None
                        current_ms = None
                        current_sql_lines = []
        flush()
    except Exception as exc:
        logger.warning("PG parse error: %s", exc)

    return queries


def _extract_table(sql: str) -> str:
    m = re.search(r"(?:FROM|JOIN|INTO|UPDATE)\s+([a-zA-Z_][a-zA-Z0-9_.]*)", sql, re.IGNORECASE)
    return m.group(1) if m else "unknown"


def _extract_op(sql: str) -> str:
    s = sql.strip().upper()
    for op in ("SELECT","INSERT","UPDATE","DELETE","WITH"):
        if s.startswith(op):
            return op.lower()
    return "other"


def _extract_where_fields(sql: str) -> list:
    m = _RE_COLS.search(sql)
    if not m:
        return []
    clause = m.group(1)
    return re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|LIKE|IN|>|<)", clause, re.IGNORECASE)[:4]


def _fingerprint(sql: str) -> str:
    fp = _RE_LITERAL.sub("?", sql)
    fp = _RE_IN_LIST.sub("(?, …", fp)
    fp = re.sub(r"\s+", " ", fp).strip()
    return fp[:200]


def aggregate_patterns(queries: list) -> list:
    groups = defaultdict(lambda: {
        "count":0, "total_ms":0, "durations":[],
        "op":"", "namespace":"", "pattern":"",
        "where_fields": [], "index_used": "",
    })
    for q in queries:
        fp  = _fingerprint(q.get("query",""))
        ns  = q.get("namespace","")
        key = f"{ns}::{fp[:80]}"
        g   = groups[key]
        g["count"]        += 1
        g["total_ms"]     += q.get("duration_ms",0)
        g["durations"].append(q.get("duration_ms",0))
        g["pattern"]       = fp
        g["op"]            = q.get("op","")
        g["namespace"]     = ns
        g["where_fields"]  = q.get("where_fields",[])

    result = []
    for g in groups.values():
        d  = sorted(g["durations"])
        n  = len(d)
        g["avg_ms"] = round(g["total_ms"] / n) if n else 0
        g["p99_ms"] = d[int(n*0.99)] if n > 1 else d[-1] if d else 0
        g["min_ms"] = d[0] if d else 0
        g["max_ms"] = d[-1] if d else 0
        del g["durations"]
        result.append(g)

    return sorted(result, key=lambda x: x["total_ms"], reverse=True)
