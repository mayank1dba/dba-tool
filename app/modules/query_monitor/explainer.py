"""
Query Explain service.

Runs EXPLAIN (MySQL/PostgreSQL) or explain() (MongoDB) for a query
currently visible in the runtime query list, and returns a structured
result the UI renders as:
  - Cost summary bar (access type, rows, optimizer cost)
  - Raw output (monospace)
  - Index recommendation (ready-to-copy CREATE INDEX / createIndex)
  - Plain-English analysis paragraph

EXPLAIN ANALYZE (MySQL 8.0.18+ / PostgreSQL) actually executes the query
and returns real timings rather than estimates. The route layer ensures the
caller explicitly opts in so the UI can show the appropriate warning.

MongoDB: reconstructs the live operation from the command document
stored in currentOp, then calls explain("executionStats") on it.
"""

import json
import logging
import re

from app.modules.query_monitor.sql_guard import (
    SqlValidationError, validate_single_readonly_statement,
)

logger = logging.getLogger(__name__)


def run_explain(server, query: str, db_name: str, explain_mode: str,
                command_doc: dict | None, connect_timeout: int,
                query_timeout: int) -> dict:
    """Dispatch to the correct engine explainer.

    For SQL engines (MySQL/MariaDB/PostgreSQL), `query` is validated once
    here — single statement, SELECT/WITH only — before any connection is
    opened, so every engine gets the same shared defense-in-depth check
    against stacked-statement injection and non-read-only statement
    types (see sql_guard.py). MongoDB is unaffected: it never takes raw
    query text, only a structured command_doc.
    """
    from app.models.server import DatabaseType

    try:
        if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB, DatabaseType.POSTGRESQL):
            try:
                query = validate_single_readonly_statement(query)
            except SqlValidationError as exc:
                return _err(str(exc))

        if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
            return explain_mysql(server, query, db_name, explain_mode,
                                 connect_timeout, query_timeout)
        elif server.db_type == DatabaseType.POSTGRESQL:
            return explain_postgresql(server, query, db_name, explain_mode,
                                      connect_timeout, query_timeout)
        elif server.db_type == DatabaseType.MONGODB:
            return explain_mongodb(server, command_doc or {}, db_name,
                                   connect_timeout, query_timeout)
        else:
            return _err(f"Explain not supported for {server.db_type}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Explain failed for server id=%s: %s", server.id, exc)
        return _err(str(exc))


def _err(msg: str) -> dict:
    return {"ok": False, "message": msg, "raw": "", "summary": {},
            "warnings": [], "index_recommendation": "", "index_command": "", "analysis": ""}


# -----------------------------------------------------------------------
# MySQL / MariaDB
# -----------------------------------------------------------------------

def explain_mysql(server, query: str, db_name: str, explain_mode: str,
                  connect_timeout: int, query_timeout: int) -> dict:
    import pymysql

    result = {"ok": False, "message": "", "raw": "", "summary": {},
              "warnings": [], "index_recommendation": "",
              "index_command": "", "analysis": ""}
    from app.services.db_connection_audit import audited_connection

    conn = None
    try:
        with audited_connection(server, server.db_type.value, "explain"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                connect_timeout=connect_timeout,
                read_timeout=query_timeout * 3,
                write_timeout=query_timeout * 3,
                cursorclass=pymysql.cursors.DictCursor,
            )

        # `query` arrives here already validated by run_explain() via
        # sql_guard: a single SELECT/WITH statement, so no further
        # statement-type gate is needed before EXPLAIN or EXPLAIN ANALYZE.
        with conn.cursor() as cur:
            if db_name:
                try:
                    cur.execute(f"USE `{db_name}`")
                except Exception:  # noqa: BLE001
                    pass

            if explain_mode == "explain_analyze":
                cur.execute(f"EXPLAIN ANALYZE {query}")
                rows = cur.fetchall()
                # EXPLAIN ANALYZE in MySQL 8 returns a single row with
                # a 'EXPLAIN' column containing the tree-format output
                if rows and isinstance(rows[0], dict):
                    first_val = list(rows[0].values())[0]
                    raw_output = str(first_val)
                else:
                    raw_output = str(rows)
                result["raw"] = raw_output
                result["summary"] = _parse_explain_analyze_mysql(raw_output)
            else:
                cur.execute(f"EXPLAIN {query}")
                rows = cur.fetchall()
                raw_output = _format_explain_table_mysql(rows)
                result["raw"] = raw_output
                parsed = _parse_explain_rows_mysql(rows)
                result["summary"] = parsed["summary"]
                result["warnings"] = parsed["warnings"]
                # Index recommendation from parsed rows + original query
                tables = parsed.get("tables_full_scan", [])
                if tables:
                    idx_rec, idx_cmd = _suggest_mysql_index(query, db_name, tables[0])
                    result["index_recommendation"] = idx_rec
                    result["index_command"] = idx_cmd
                result["analysis"] = _generate_mysql_analysis(parsed)

        result["ok"] = True
        result["message"] = "ok"
    except Exception as exc:  # noqa: BLE001
        result["message"] = str(exc)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return result


def _format_explain_table_mysql(rows: list) -> str:
    """Format EXPLAIN rows as a readable ASCII table."""
    if not rows:
        return "(no rows returned)"
    keys = ["id", "select_type", "table", "type", "possible_keys",
            "key", "key_len", "ref", "rows", "filtered", "Extra"]
    lines = []
    widths = {k: len(k) for k in keys}
    for row in rows:
        for k in keys:
            v = str(row.get(k) or "NULL")
            widths[k] = max(widths[k], len(v))
    sep = "+-" + "-+-".join("-" * widths[k] for k in keys) + "-+"
    hdr = "| " + " | ".join(k.ljust(widths[k]) for k in keys) + " |"
    lines = [sep, hdr, sep]
    for row in rows:
        line = "| " + " | ".join(str(row.get(k) or "NULL").ljust(widths[k]) for k in keys) + " |"
        lines.append(line)
    lines.append(sep)
    return "\n".join(lines)


def _parse_explain_rows_mysql(rows: list) -> dict:
    issues = []
    warnings = []
    access_types = []
    tables_full_scan = []
    rows_estimate_total = 0
    possible_keys_first = None
    key_used_first = None
    optimizer_cost = None

    for row in rows:
        table = str(row.get("table") or row.get("TABLE_NAME") or "")
        atype = str(row.get("type") or row.get("TYPE") or "").upper()
        possible_keys = row.get("possible_keys") or row.get("POSSIBLE_KEYS")
        key_used = row.get("key") or row.get("KEY")
        rows_est = int(row.get("rows") or row.get("ROWS") or 0)
        extra = str(row.get("Extra") or row.get("EXTRA") or "")

        rows_estimate_total += rows_est
        access_types.append(atype)
        if possible_keys_first is None:
            possible_keys_first = str(possible_keys) if possible_keys else None
        if key_used_first is None:
            key_used_first = str(key_used) if key_used else None

        if atype in ("ALL",):
            tables_full_scan.append(table)
            warnings.append(f"Full table scan on `{table}` (~{rows_est:,} rows examined)")

        if atype == "INDEX":
            warnings.append(f"Full index scan on `{table}` — may still be slow on large tables")

        if possible_keys is None and atype == "ALL":
            warnings.append(f"No usable index exists for `{table}` filter columns")

        if "filesort" in extra.lower():
            warnings.append(f"Using filesort on `{table}` — ORDER BY not covered by current index")

        if "temporary" in extra.lower():
            warnings.append(f"Using temporary table on `{table}` — consider index for GROUP BY / DISTINCT")

    return {
        "summary": {
            "access_type": access_types[0] if access_types else "—",
            "rows_estimate": rows_estimate_total,
            "possible_keys": possible_keys_first,
            "key_used": key_used_first,
            "optimizer_cost": optimizer_cost,
        },
        "warnings": warnings,
        "tables_full_scan": tables_full_scan,
    }


def _parse_explain_analyze_mysql(raw: str) -> dict:
    """Extract key metrics from EXPLAIN ANALYZE tree output."""
    actual_rows = re.findall(r"actual rows=(\d+)", raw)
    actual_time = re.findall(r"actual time=[\d.]+\.\.([\d.]+)", raw)
    return {
        "access_type": "ANALYZE",
        "actual_rows": int(actual_rows[0]) if actual_rows else None,
        "actual_time_ms": float(actual_time[-1]) if actual_time else None,
    }


def _generate_mysql_analysis(parsed: dict) -> str:
    parts = []
    w = parsed.get("warnings", [])
    s = parsed.get("summary", {})
    rows = s.get("rows_estimate", 0)
    atype = s.get("access_type", "")

    if atype == "ALL" and rows > 0:
        parts.append(
            f"Full table scan detected (~{rows:,} rows estimated). "
            f"The query optimizer found no usable index."
        )
    if parsed.get("tables_full_scan"):
        tables = ", ".join(f"`{t}`" for t in parsed["tables_full_scan"])
        parts.append(f"Affected table(s): {tables}.")
    if any("filesort" in x for x in w):
        parts.append("Filesort required — ORDER BY columns are not part of any index.")
    if not parts:
        parts.append("Query plan looks reasonable. No full table scans detected.")
    return " ".join(parts)


def _suggest_mysql_index(query: str, db_name: str, table_name: str) -> tuple[str, str]:
    """
    Generate a CREATE INDEX suggestion by extracting WHERE and ORDER BY
    column names from the query text.
    """
    where_cols = []
    order_cols = []

    where_m = re.search(r"\bWHERE\b(.+?)(?:\bORDER\b|\bGROUP\b|\bHAVING\b|\bLIMIT\b|$)",
                        query, re.I | re.S)
    if where_m:
        where_text = where_m.group(1)
        found = re.findall(
            r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|IN\s*\(|LIKE|<|>|BETWEEN|<=>)",
            where_text, re.I,
        )
        stop = {"select", "where", "and", "or", "not", "null", "true", "false", "is"}
        where_cols = [c.lower() for c in found if c.lower() not in stop][:4]

    order_m = re.search(r"\bORDER\s+BY\b(.+?)(?:\bLIMIT\b|$)", query, re.I | re.S)
    if order_m:
        order_text = order_m.group(1)
        found = re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b", order_text)
        stop2 = {"asc", "desc", "nulls", "first", "last"}
        order_cols = [c.lower() for c in found if c.lower() not in stop2][:2]

    all_cols = list(dict.fromkeys(where_cols + order_cols))
    if not all_cols:
        return "", ""

    idx_name = "idx_" + table_name.split(".")[-1] + "_" + "_".join(all_cols[:3])
    col_list = ", ".join(f"`{c}`" for c in all_cols)
    prefix = f"`{db_name}`." if db_name else ""
    command = f"CREATE INDEX {idx_name} ON {prefix}`{table_name}` ({col_list});"
    rec = f"Add a composite index on ({', '.join(all_cols)}) to eliminate the full scan"
    return rec, command


# -----------------------------------------------------------------------
# PostgreSQL
# -----------------------------------------------------------------------

def explain_postgresql(server, query: str, db_name: str, explain_mode: str,
                        connect_timeout: int, query_timeout: int) -> dict:
    import psycopg2

    result = {"ok": False, "message": "", "raw": "", "summary": {},
              "warnings": [], "index_recommendation": "",
              "index_command": "", "analysis": ""}
    from app.services.db_connection_audit import audited_connection

    conn = None
    try:
        with audited_connection(server, "postgresql", "explain"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                dbname=db_name or "postgres",
                connect_timeout=connect_timeout,
                options=f"-c statement_timeout={query_timeout * 3000}",
            )
        # Defense in depth on top of sql_guard's single-statement/SELECT-only
        # validation (run_explain already validated `query` before this
        # function was called): force the session itself read-only, so even
        # a validation bypass or a future code path calling this function
        # directly cannot execute a data-modifying statement here.
        conn.set_session(readonly=True, autocommit=True)

        with conn.cursor() as cur:
            if explain_mode == "explain_analyze":
                # EXPLAIN ANALYZE actually EXECUTES `query` (it is not a
                # planning-only operation) — that is the whole point of
                # ANALYZE, but it also means every control above this line
                # is load-bearing, not optional: the route is gated at
                # min_role_required(ToolRole.DBA) (routes.py), the query was
                # already restricted to a single SELECT/WITH statement by
                # sql_guard, the session was just forced READ ONLY, and a
                # statement_timeout was set on this connection above (see
                # the `options=` kwarg to psycopg2.connect) so a runaway
                # ANALYZE can't hang indefinitely. None of these
                # controls alone is sufficient; together they are the
                # defense-in-depth for "this branch executes caller-supplied
                # SQL against a production database."
                cur.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {query}")
            else:
                cur.execute(f"EXPLAIN (FORMAT TEXT) {query}")

            rows = cur.fetchall()
            raw_output = "\n".join(r[0] for r in rows)
            result["raw"] = raw_output

            parsed = _parse_explain_postgresql(raw_output)
            result["summary"] = parsed["summary"]
            result["warnings"] = parsed["warnings"]
            result["analysis"] = parsed["analysis"]

            if parsed.get("has_seqscan"):
                idx_rec, idx_cmd = _suggest_pg_index(query, db_name)
                result["index_recommendation"] = idx_rec
                result["index_command"] = idx_cmd

        result["ok"] = True
        result["message"] = "ok"
    except Exception as exc:  # noqa: BLE001
        result["message"] = str(exc)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return result


def _parse_explain_postgresql(raw: str) -> dict:
    warnings = []
    has_seqscan = "Seq Scan" in raw
    has_sort = "Sort " in raw
    has_hash = "Hash Join" in raw or "Nested Loop" in raw

    # Extract cost from first line: "Seq Scan on table  (cost=0.00..198421.00 rows=982141 width=...)"
    cost_m = re.search(r"cost=[\d.]+\.\.([\d.]+)", raw)
    rows_m = re.search(r"rows=(\d+)", raw)
    actual_time_m = re.search(r"actual time=[\d.]+\.\.([\d.]+)", raw)

    total_cost = float(cost_m.group(1)) if cost_m else None
    rows_est = int(rows_m.group(1)) if rows_m else None
    actual_ms = float(actual_time_m.group(1)) if actual_time_m else None

    table_m = re.search(r"Seq Scan on (\w+)", raw)
    table_name = table_m.group(1) if table_m else "table"

    if has_seqscan:
        warnings.append(f"Sequential scan on `{table_name}` — no index used")
    if has_sort:
        warnings.append("Sort step required — ORDER BY not covered by index")

    analysis = ""
    if has_seqscan and rows_est:
        analysis = (
            f"Sequential scan on `{table_name}` (~{rows_est:,} rows estimated, "
            f"cost {total_cost:,.0f}). "
            f"Adding an index on the WHERE clause columns will switch this to an index scan."
        )
    elif not has_seqscan:
        analysis = "Index scan detected — plan looks efficient."

    return {
        "summary": {
            "access_type": "Seq Scan" if has_seqscan else "Index Scan",
            "rows_estimate": rows_est,
            "optimizer_cost": total_cost,
            "actual_time_ms": actual_ms,
        },
        "warnings": warnings,
        "has_seqscan": has_seqscan,
        "analysis": analysis,
    }


def _suggest_pg_index(query: str, db_name: str) -> tuple[str, str]:
    table_m = re.search(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_.]*)", query, re.I)
    table_name = table_m.group(1) if table_m else "table"

    where_m = re.search(r"\bWHERE\b(.+?)(?:\bORDER\b|\bGROUP\b|\bLIMIT\b|$)",
                        query, re.I | re.S)
    cols = []
    if where_m:
        found = re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|IN|LIKE|<|>)", where_m.group(1), re.I)
        stop = {"where", "and", "or", "not", "null", "true", "false"}
        cols = [c.lower() for c in found if c.lower() not in stop][:4]

    if not cols:
        return "", ""

    idx_name = f"idx_{table_name.replace('.', '_')}_{'_'.join(cols[:3])}"
    col_list = ", ".join(cols)
    command = f"CREATE INDEX {idx_name} ON {table_name} ({col_list});"
    rec = f"Add an index on ({col_list}) to replace the sequential scan"
    return rec, command


# -----------------------------------------------------------------------
# MongoDB
# -----------------------------------------------------------------------

def explain_mongodb(server, command_doc: dict, db_name: str,
                    connect_timeout: int, query_timeout: int) -> dict:
    from pymongo import MongoClient, ASCENDING, DESCENDING

    result = {"ok": False, "message": "", "raw": "", "summary": {},
              "warnings": [], "index_recommendation": "",
              "index_command": "", "analysis": ""}
    from app.services.db_connection_audit import audited_connection

    client = None
    try:
        with audited_connection(server, "mongodb", "explain"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=connect_timeout * 1000,
                connectTimeoutMS=connect_timeout * 1000,
                socketTimeoutMS=query_timeout * 3000,
                directConnection=True,
            )
            db = client[db_name] if db_name else client.get_default_database()
            explain_result = _run_mongo_explain(db, command_doc)

        # Reorder for DBA readability:
        #   1. executionStats — what actually happened (stage, docs, time)
        #   2. queryPlanner without parsedQuery — the plan, not the filter repr
        #   3. everything else
        # parsedQuery is MongoDB's internal rewrite of the filter doc.
        # It's enormous for complex $match stages and adds zero DBA value
        # since the DBA already has the original command_doc.
        ordered = {}
        if "executionStats" in explain_result:
            ordered["executionStats"] = explain_result["executionStats"]
        if "queryPlanner" in explain_result:
            qp = dict(explain_result["queryPlanner"])
            qp.pop("parsedQuery", None)   # remove noise
            ordered["queryPlanner"] = qp
        if "stages" in explain_result:
            # For aggregates: strip parsedQuery from each $cursor stage too
            cleaned_stages = []
            for stage in explain_result["stages"]:
                if "$cursor" in stage:
                    cursor = dict(stage["$cursor"])
                    if "queryPlanner" in cursor:
                        cqp = dict(cursor["queryPlanner"])
                        cqp.pop("parsedQuery", None)
                        cursor["queryPlanner"] = cqp
                    cleaned_stages.append({"$cursor": cursor})
                else:
                    cleaned_stages.append(stage)
            ordered["stages"] = cleaned_stages
        for k, v in explain_result.items():
            if k not in ordered and k not in ("queryPlanner", "stages"):
                ordered[k] = v

        raw_output = json.dumps(ordered, indent=2, default=str)  # no truncation
        result["raw"] = raw_output

        parsed = _parse_mongo_explain(explain_result, command_doc)
        result["summary"] = parsed["summary"]
        result["warnings"] = parsed["warnings"]
        result["analysis"] = parsed["analysis"]

        if parsed.get("has_collscan"):
            idx_rec, idx_cmd = _suggest_mongo_index(command_doc, db_name)
            result["index_recommendation"] = idx_rec
            result["index_command"] = idx_cmd

        result["ok"] = True
        result["message"] = "ok"
    except Exception as exc:  # noqa: BLE001
        result["message"] = str(exc)
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    return result


def _run_mongo_explain(db, command_doc: dict) -> dict:
    """Reconstruct the live operation from command_doc and run explain()."""
    if not command_doc:
        raise ValueError(
            "No command document available. The operation may have finished "
            "or the command could not be captured from currentOp."
        )

    if "find" in command_doc:
        coll_name = command_doc["find"]
        filt = command_doc.get("filter", {})
        sort = command_doc.get("sort")
        projection = command_doc.get("projection")
        limit = command_doc.get("limit")

        cursor = db[coll_name].find(filt, projection or None)
        if sort:
            cursor = cursor.sort(list(sort.items()))
        if limit:
            cursor = cursor.limit(limit)
        return cursor.explain("executionStats")

    elif "aggregate" in command_doc:
        coll_name = command_doc["aggregate"]
        pipeline = command_doc.get("pipeline", [])
        # Use the explain command directly for aggregates — more reliable
        # than the cursor approach for complex pipelines
        return db.command(
            "explain",
            {
                "aggregate": coll_name,
                "pipeline": pipeline,
                "cursor": {},
            },
            verbosity="executionStats",
        )

    elif "update" in command_doc:
        coll_name = command_doc["update"]
        updates = command_doc.get("updates", [{}])
        filt = updates[0].get("q", {}) if updates else {}
        return db[coll_name].find(filt).explain("executionStats")

    elif "delete" in command_doc:
        coll_name = command_doc["delete"]
        deletes = command_doc.get("deletes", [{}])
        filt = deletes[0].get("q", {}) if deletes else {}
        return db[coll_name].find(filt).explain("executionStats")

    elif "count" in command_doc:
        coll_name = command_doc["count"]
        filt = command_doc.get("query", {})
        return db[coll_name].find(filt).explain("executionStats")

    elif "getMore" in command_doc:
        raise ValueError(
            "Cannot explain a getMore operation. "
            "The cursor is streaming results — explain the original find/aggregate instead."
        )

    else:
        # Last resort: try passing the whole command to explain
        op_name = next(iter(command_doc), "")
        raise ValueError(
            f"Explain not supported for op type '{op_name}'. "
            f"Supported: find, aggregate, update, delete, count."
        )


def _parse_mongo_explain(explain_result: dict, command_doc: dict) -> dict:
    warnings = []
    exec_stats = explain_result.get("executionStats", {})

    # --- Locate the winning plan ---
    # Three possible structures in MongoDB 8:
    # 1. Classic find:  queryPlanner.winningPlan.stage
    # 2. MongoDB 8 SBE: queryPlanner.winningPlan.queryPlan.stage
    # 3. Aggregate:     stages[0].$cursor.queryPlanner.winningPlan.stage
    #                   OR executionStats.executionStages.stage

    winning_plan = {}
    if "stages" in explain_result:
        # Aggregate pipeline format — find the $cursor stage
        for agg_stage in explain_result["stages"]:
            cursor_part = agg_stage.get("$cursor", {})
            if cursor_part and "queryPlanner" in cursor_part:
                winning_plan = cursor_part["queryPlanner"].get("winningPlan", {})
                # Also merge executionStats from the cursor stage
                if "executionStats" in cursor_part and not exec_stats:
                    exec_stats = cursor_part["executionStats"]
                break
    elif "queryPlanner" in explain_result:
        winning_plan = explain_result["queryPlanner"].get("winningPlan", {})

    stage = _get_stage(winning_plan)

    # Fallback: try executionStats.executionStages (always present in executionStats verbosity)
    if stage == "UNKNOWN" and exec_stats.get("executionStages"):
        stage = _get_stage(exec_stats["executionStages"])

    n_returned         = exec_stats.get("nReturned", 0)
    total_docs         = exec_stats.get("totalDocsExamined", 0)
    total_keys         = exec_stats.get("totalKeysExamined", 0)
    exec_time_ms       = exec_stats.get("executionTimeMillis", 0)
    has_collscan       = stage in ("COLLSCAN",) or "COLLSCAN" in str(winning_plan)

    if has_collscan:
        warnings.append(f"COLLSCAN — no index used ({total_docs:,} docs examined)")
    if total_keys == 0 and total_docs > 0:
        warnings.append("Zero index keys examined — full collection scan confirmed")
    if n_returned > 0 and total_docs > 0:
        ratio = total_docs / max(n_returned, 1)
        if ratio > 100:
            warnings.append(f"Examine-to-return ratio {ratio:,.0f}:1 — extremely inefficient")

    coll_name = (command_doc.get("find")
                 or command_doc.get("aggregate")
                 or command_doc.get("update")
                 or "collection")

    analysis = ""
    if has_collscan:
        analysis = (
            f"COLLSCAN on `{coll_name}`. "
            f"{total_docs:,} documents examined to return {n_returned:,} "
            f"({exec_time_ms:,}ms). Zero index keys used."
        )
    elif stage != "UNKNOWN":
        analysis = f"{stage} on `{coll_name}`. {n_returned:,} document(s) returned in {exec_time_ms}ms."
    else:
        analysis = f"{n_returned:,} document(s) returned in {exec_time_ms}ms."

    return {
        "summary": {
            "access_type": stage,
            "docs_examined": total_docs,
            "keys_examined": total_keys,
            "n_returned": n_returned,
            "actual_time_ms": exec_time_ms,
        },
        "warnings": warnings,
        "has_collscan": has_collscan,
        "analysis": analysis,
    }


def _get_stage(plan: dict, depth: int = 0) -> str:
    """
    Recursively find the primary execution stage name from a MongoDB plan dict.

    Handles all known MongoDB plan formats:
      - Classic: winningPlan.stage
      - MongoDB 8 SBE: winningPlan.queryPlan.stage
      - Nested: inputStage / inputStages chains
    """
    if depth > 15 or not isinstance(plan, dict):
        return "UNKNOWN"
    # Direct stage field (classic format)
    stage = plan.get("stage", "")
    if stage:
        return stage
    # MongoDB 8 SBE wraps actual plan in queryPlan
    if "queryPlan" in plan:
        return _get_stage(plan["queryPlan"], depth + 1)
    # Nested inputStage chain
    if "inputStage" in plan:
        return _get_stage(plan["inputStage"], depth + 1)
    if "inputStages" in plan:
        stages = plan["inputStages"]
        if stages and isinstance(stages, list):
            return _get_stage(stages[0], depth + 1)
    return "UNKNOWN"


def _suggest_mongo_index(command_doc: dict, db_name: str) -> tuple[str, str]:
    filt = {}
    sort = {}
    coll = ""

    if "find" in command_doc:
        coll = command_doc["find"]
        filt = command_doc.get("filter", {})
        sort = command_doc.get("sort", {})
    elif "aggregate" in command_doc:
        coll = command_doc["aggregate"]
    elif "update" in command_doc:
        coll = command_doc["update"]
        updates = command_doc.get("updates", [{}])
        filt = updates[0].get("q", {}) if updates else {}

    filter_fields = {k: 1 for k in list(filt.keys())[:4] if not k.startswith("$")}
    sort_fields = {k: v for k, v in list((sort or {}).items())[:2]}

    index_spec = {**filter_fields, **sort_fields}
    if not index_spec:
        return "", ""

    spec_str = json.dumps(index_spec)
    idx_name = "_".join(list(index_spec.keys())[:3]) + "_1"
    db_prefix = f"{db_name}." if db_name else ""
    command = f"db.{db_prefix}{coll}.createIndex({spec_str})"
    rec = f"Create compound index on ({', '.join(index_spec.keys())}) to replace COLLSCAN"
    return rec, command
