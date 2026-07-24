"""
MySQL slow query log parser.

Parses the standard MySQL/MariaDB slow query log format:

  # Time: 2026-07-01T06:38:42.123456Z
  # User@Host: app_user[app_user] @ hostname [10.0.0.1]  Id: 12345
  # Query_time: 8.234  Lock_time: 0.001  Rows_sent: 100  Rows_examined: 2847291
  USE servetelDB;
  SET timestamp=1751354322;
  SELECT * FROM contacts WHERE status = 'pending';

Each block is identified by a `# Time:` header. Blocks without a
`# Time:` (e.g. server startup lines) are skipped.

After parsing individual queries, `aggregate_patterns()` groups them by
normalized SQL fingerprint - replacing literals with `?` - so you see
"SELECT * FROM contacts WHERE status = ?" with 1,204 calls rather than
1,204 identical rows.
"""

import re
import logging
from collections import defaultdict

logger = logging.getLogger(__name__)

# Regex patterns compiled once at module load
_RE_QUERY_TIME = re.compile(r"Query_time:\s+([0-9.]+)")
_RE_LOCK_TIME = re.compile(r"Lock_time:\s+([0-9.]+)")
_RE_ROWS_SENT = re.compile(r"Rows_sent:\s+(\d+)")
_RE_ROWS_EXAMINED = re.compile(r"Rows_examined:\s+(\d+)")
_RE_USER = re.compile(r"# User@Host:\s+(\S+)\[")
_RE_HOST = re.compile(r"@\s+\S+\s+\[([^\]]*)\]")
_RE_DB_ID = re.compile(r"Id:\s+(\d+)")
_RE_TIME = re.compile(r"# Time:\s+(.+)")
_RE_STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.)*'")
_RE_NUMBER = re.compile(r"\b\d+\b")
_RE_WHITESPACE = re.compile(r"\s+")
_RE_IN_LIST = re.compile(r"IN\s*\(\s*(?:\?,\s*)+\?")
_RE_WHERE_CLAUSE = re.compile(r"WHERE\s+(.+?)(?:ORDER|GROUP|LIMIT|$)", re.IGNORECASE)


def parse_file(filepath: str) -> list[dict]:
    """
    Parse a MySQL slow query log file and return a list of query dicts.
    Each dict has: timestamp, user, host, db, query_time, lock_time,
    rows_sent, rows_examined, query, no_index.
    """
    queries = []

    try:
        import gzip as _gzip
        opener = _gzip.open if filepath.endswith(".gz") else open
        with opener(filepath, "rt", errors="replace") as f:
            content = f.read()
    except OSError as exc:
        logger.error("Cannot read slow log file %s: %s", filepath, exc)
        return []

    # Split on # Time: markers to get one block per query execution
    blocks = re.split(r"(?=^# Time:)", content, flags=re.MULTILINE)

    for block in blocks:
        if not block.strip() or not block.startswith("# Time:"):
            continue
        query = _parse_block(block)
        if query:
            queries.append(query)

    logger.info("Parsed %d queries from %s", len(queries), filepath)
    return queries


def _parse_block(block: str) -> dict | None:
    """Parse a single slow query log block."""
    lines = block.strip().split("\n")
    result = {
        "timestamp": None,
        "user": None,
        "host": None,
        "db": None,
        "query_time": 0.0,
        "lock_time": 0.0,
        "rows_sent": 0,
        "rows_examined": 0,
        "query": "",
        "no_index": False,
    }
    sql_lines = []

    for line in lines:
        line_stripped = line.strip()

        if line.startswith("# Time:"):
            m = _RE_TIME.match(line)
            if m:
                result["timestamp"] = m.group(1).strip()

        elif line.startswith("# User@Host:"):
            m = _RE_USER.search(line)
            if m:
                result["user"] = m.group(1)
            m = _RE_HOST.search(line)
            if m:
                result["host"] = m.group(1)

        elif line.startswith("# Query_time:"):
            m = _RE_QUERY_TIME.search(line)
            if m:
                result["query_time"] = float(m.group(1))
            m = _RE_LOCK_TIME.search(line)
            if m:
                result["lock_time"] = float(m.group(1))
            m = _RE_ROWS_SENT.search(line)
            if m:
                result["rows_sent"] = int(m.group(1))
            m = _RE_ROWS_EXAMINED.search(line)
            if m:
                result["rows_examined"] = int(m.group(1))
            # No_index_used flag (present when log_queries_not_using_indexes=ON)
            if "No_index_used" in line:
                result["no_index"] = True

        elif line_stripped.lower().startswith("use "):
            result["db"] = line_stripped[4:].rstrip(";").strip()

        elif line_stripped.startswith("SET timestamp"):
            pass  # skip - not useful query text

        elif not line.startswith("#") and line_stripped:
            sql_lines.append(line_stripped)

    if not sql_lines:
        return None

    result["query"] = " ".join(sql_lines)[:600]
    result["where_fields"] = _extract_where_fields(result["query"])

    # Heuristic no-index detection: rows_examined >> rows_sent
    # Only applies if we have both values and rows_examined is meaningful
    if not result["no_index"] and result["rows_examined"] > 0 and result["rows_sent"] >= 0:
        if result["rows_examined"] > max(1000, result["rows_sent"] * 100):
            result["no_index"] = True

    return result


def _extract_where_fields(sql: str) -> list:
    """Extract column names compared in the WHERE clause, for ready-to-run
    ADD INDEX suggestions — e.g. ["status", "campaign_id"]. Word-boundary
    anchors on the keyword operators (LIKE/IN) so they can't match a
    substring of a string literal's contents, e.g. "in" inside 'pending'."""
    m = _RE_WHERE_CLAUSE.search(sql)
    if not m:
        return []
    clause = _RE_STRING_LITERAL.sub("''", m.group(1))
    return re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|<>|<=|>=|<|>|\bLIKE\b|\bIN\b)",
                       clause, re.IGNORECASE)[:4]


def normalize_query(sql: str) -> str:
    """
    Produce a normalized fingerprint of a SQL query for grouping.
    Replaces string literals and numbers with ?, collapses whitespace.
    """
    # Replace string literals first (before numbers, to avoid replacing
    # numbers inside string literals)
    normalized = _RE_STRING_LITERAL.sub("?", sql)
    normalized = _RE_NUMBER.sub("?", normalized)
    # Collapse IN (?, ?, ?) to IN (?)
    normalized = _RE_IN_LIST.sub("IN (?)", normalized)
    normalized = _RE_WHITESPACE.sub(" ", normalized).strip()
    return normalized[:400]


def aggregate_patterns(queries: list[dict]) -> list[dict]:
    """
    Group queries by normalized fingerprint and return aggregated patterns,
    sorted by total_sec descending (highest total wall-clock cost first).
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    for q in queries:
        fp = normalize_query(q["query"])
        groups[fp].append(q)

    patterns = []
    for fingerprint, qs in groups.items():
        times = [q["query_time"] for q in qs]
        examined = [q["rows_examined"] for q in qs]
        users = list({q["user"] for q in qs if q.get("user")})
        dbs = list({q["db"] for q in qs if q.get("db")})
        timestamps = [q["timestamp"] for q in qs if q.get("timestamp")]

        patterns.append(
            {
                "query": fingerprint,
                "exec_count": len(qs),
                "total_sec": round(sum(times), 2),
                "avg_sec": round(sum(times) / len(times), 3),
                "max_sec": round(max(times), 3),
                "min_sec": round(min(times), 3),
                "rows_examined_total": sum(examined),
                "rows_sent_total": sum(q["rows_sent"] for q in qs),
                "no_index_count": sum(1 for q in qs if q.get("no_index")),
                "db_name": dbs[0] if len(dbs) == 1 else (", ".join(dbs[:3]) if dbs else ""),
                "users": users[:3],
                "first_seen": min(timestamps) if timestamps else None,
                "last_seen": max(timestamps) if timestamps else None,
                "where_fields": qs[0].get("where_fields", []),
            }
        )

    patterns.sort(key=lambda p: p["total_sec"], reverse=True)
    return patterns


def build_filter_script(log_file: str, output_file: str,
                        hours: int, min_query_time: float) -> str:
    """
    Build a Python3 one-liner to run on the server via SSH.
    Filters the slow query log to only include blocks from the last
    `hours` hours with Query_time >= min_query_time.

    Returns the full script as a string to pass to exec_command().
    No file is left behind on the server other than the output file.
    """
    script = f"""python3 - << 'PYEOF'
import re, sys
from datetime import datetime, timedelta, timezone

log_file = {repr(log_file)}
output_file = {repr(output_file)}
cutoff = datetime.now(timezone.utc) - timedelta(hours={hours})
min_qt = {min_query_time}
count = 0
RE_QT = re.compile(r'Query_time:\\\\s+([0-9.]+)')
RE_TS = re.compile(r'# Time:\\\\s+(.+)')

with open(log_file, 'r', errors='replace') as fin, open(output_file, 'w') as fout:
    block = []
    block_time = None
    block_qt = 0.0

    for line in fin:
        if line.startswith('# Time:'):
            if block and block_qt >= min_qt:
                if block_time is None or block_time >= cutoff:
                    fout.writelines(block)
                    fout.write('\\n')
                    count += 1
            block = [line]
            block_time = None
            block_qt = 0.0
            m = RE_TS.match(line)
            if m:
                ts = m.group(1).strip()[:19]
                for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S'):
                    try:
                        block_time = datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)
                        break
                    except ValueError:
                        pass
        elif block:
            if line.startswith('# Query_time:'):
                m = RE_QT.search(line)
                if m:
                    block_qt = float(m.group(1))
            block.append(line)

    if block and block_qt >= min_qt and (block_time is None or block_time >= cutoff):
        fout.writelines(block)
        count += 1

print(count)
PYEOF"""
    return script
