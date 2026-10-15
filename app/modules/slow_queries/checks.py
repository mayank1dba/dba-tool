"""
Slow Queries check service.

Answers two distinct DBA questions per server:

  1. "What are the worst-performing query patterns overall?"
     (aggregated by digest/fingerprint, useful for optimization planning)

  2. "What is running RIGHT NOW that is slow?"
     (point-in-time snapshot of active queries over a threshold, useful
     during active incidents)

Engine notes:
  MySQL/MariaDB - uses performance_schema (no log parsing, no agent needed).
    events_statements_summary_by_digest gives top patterns.
    information_schema.processlist gives currently running.
    Falls back gracefully if performance_schema is disabled.

  PostgreSQL - uses pg_stat_statements for top patterns,
    pg_stat_activity for currently running. Surfaces a clear
    actionable message if pg_stat_statements is not installed.

  MongoDB - reads system.profile collection. Checks profiling
    status first and returns a clear "enable profiling" message
    if level is 0, rather than silently returning nothing.

Same rules as every other check module: short-lived read-only
connections, always returns a result dict (never raises), short
configurable timeouts.
"""

import logging
import time

logger = logging.getLogger(__name__)

# Default thresholds - what counts as "slow" for the currently-running query
# check. The top-patterns section uses avg_sec > 1 hardcoded since that is a
# universally accepted DBA definition of "worth investigating".
DEFAULT_RUNNING_THRESHOLD_SECONDS = 5


def _base_result() -> dict:
    return {
        "status": "unknown",
        "connected": False,
        "message": "",
        "response_ms": None,
        "config": {},          # relevant server config (slow_query_log, long_query_time, etc.)
        "top_patterns": [],    # [{query, exec_count, total_sec, avg_sec, max_sec, db_name, rows_examined, rows_sent}]
        "running_now": [],     # [{id/pid, user, db, duration_sec, state, query}]
        "profiling_enabled": None,  # MongoDB only - None means n/a
    }


# ----------------------------------------------------------------------
# MySQL / MariaDB
# ----------------------------------------------------------------------

def check_mysql_slow_queries(server, connect_timeout: int, query_timeout: int,
                              running_threshold_sec: int = DEFAULT_RUNNING_THRESHOLD_SECONDS) -> dict:
    import pymysql

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "slow_query_check"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                connect_timeout=connect_timeout,
                read_timeout=query_timeout,
                write_timeout=query_timeout,
                cursorclass=pymysql.cursors.DictCursor,
            )

        with conn.cursor() as cur:
            # --- Server config relevant to slow queries ---
            cur.execute(
                "SELECT variable_name AS name, variable_value AS value "
                "FROM performance_schema.global_variables "
                "WHERE variable_name IN ("
                "  'slow_query_log','long_query_time',"
                "  'slow_query_log_file','log_queries_not_using_indexes'"
                ")"
            )
            result["config"] = {r["name"]: r["value"] for r in cur.fetchall()}

            # --- Top slow query patterns via performance_schema ---
            # Sorted by total wall-clock time (SUM_TIMER_WAIT) so the
            # query that is costing the most cumulative server time comes first.
            try:
                # Total server time across ALL digests — denominator for the
                # "% of load" column, the single best prioritisation signal:
                # a query at 40% of load matters more than one 10x slower
                # that runs once a day.
                total_load_sec = 0.0
                try:
                    cur.execute(
                        "SELECT ROUND(SUM(SUM_TIMER_WAIT)/1000000000000, 2) AS s "
                        "FROM performance_schema.events_statements_summary_by_digest"
                    )
                    row0 = cur.fetchone()
                    total_load_sec = float(row0["s"] or 0) if row0 else 0.0
                except Exception:  # noqa: BLE001
                    pass

                cur.execute(
                    """
                    SELECT
                        IFNULL(SCHEMA_NAME, '(all)') AS db_name,
                        DIGEST_TEXT                  AS query_pattern,
                        COUNT_STAR                   AS exec_count,
                        ROUND(SUM_TIMER_WAIT   / 1000000000000, 2) AS total_sec,
                        ROUND(AVG_TIMER_WAIT   / 1000000000000, 3) AS avg_sec,
                        ROUND(MAX_TIMER_WAIT   / 1000000000000, 3) AS max_sec,
                        SUM_ROWS_EXAMINED            AS rows_examined,
                        SUM_ROWS_SENT                AS rows_sent,
                        SUM_NO_INDEX_USED            AS no_index_count
                    FROM performance_schema.events_statements_summary_by_digest
                    WHERE DIGEST_TEXT IS NOT NULL
                      AND AVG_TIMER_WAIT > 1000000000
                    ORDER BY SUM_TIMER_WAIT DESC
                    LIMIT 20
                    """
                )
                patterns = []
                for r in cur.fetchall():
                    total_sec = float(r["total_sec"] or 0)
                    examined = int(r["rows_examined"] or 0)
                    sent = int(r["rows_sent"] or 0)
                    ratio = round(examined / sent) if sent > 0 and examined > sent * 2 else None
                    patterns.append({
                        "db_name": r["db_name"],
                        "query": _truncate(r["query_pattern"], 500),
                        "exec_count": r["exec_count"],
                        "total_sec": total_sec,
                        "avg_sec": float(r["avg_sec"] or 0),
                        "max_sec": float(r["max_sec"] or 0),
                        "rows_examined": examined,
                        "rows_sent": sent,
                        "examine_ratio": ratio,
                        "no_index_count": int(r["no_index_count"] or 0),
                        "pct_of_load": round(total_sec / total_load_sec * 100, 1)
                                       if total_load_sec > 0 else None,
                    })
                result["top_patterns"] = patterns
            except Exception as exc:  # noqa: BLE001
                logger.debug("performance_schema not available for server id=%s: %s", server.id, exc)
                result["message"] = "performance_schema unavailable - slow query patterns not available."

            # --- Currently running slow queries ---
            cur.execute(
                """
                SELECT id       AS query_id,
                       user     AS user_name,
                       host     AS host_name,
                       db       AS db_name,
                       command  AS command_type,
                       time     AS duration_sec,
                       state    AS query_state,
                       info     AS query_text
                FROM information_schema.processlist
                WHERE command != 'Sleep'
                  AND time > %s
                ORDER BY time DESC
                """,
                (running_threshold_sec,),
            )
            result["running_now"] = [
                {
                    "query_id": r["query_id"],
                    "user": r["user_name"],
                    "db": r["db_name"] or "(none)",
                    "duration_sec": r["duration_sec"],
                    "state": r["query_state"],
                    "query": _truncate(r["query_text"] or "", 300),
                }
                for r in cur.fetchall()
            ]

        result["connected"] = True
        result["status"] = _slow_query_status(result["running_now"], result["top_patterns"])
        if not result["message"]:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("MySQL slow query check failed for server id=%s: %s", server.id, exc)
        result["status"] = "critical"
        result["message"] = f"Connection failed: {exc}"
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    return result


# ----------------------------------------------------------------------
# PostgreSQL
# ----------------------------------------------------------------------

def check_postgresql_slow_queries(server, connect_timeout: int, query_timeout: int,
                                   running_threshold_sec: int = DEFAULT_RUNNING_THRESHOLD_SECONDS) -> dict:
    import psycopg2
    import psycopg2.extras

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "slow_query_check"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                dbname="postgres",
                connect_timeout=connect_timeout,
                options=f"-c statement_timeout={query_timeout * 1000}",
            )
        conn.autocommit = True

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # --- Config ---
            cur.execute(
                "SELECT name, setting FROM pg_settings "
                "WHERE name IN ('log_min_duration_statement','track_activity_query_size')"
            )
            result["config"] = {r["name"]: r["setting"] for r in cur.fetchall()}

            # --- Top slow patterns via pg_stat_statements ---
            cur.execute(
                "SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements') AS has_ext"
            )
            has_ext = cur.fetchone()["has_ext"]

            if has_ext:
                cur.execute(
                    """
                    SELECT LEFT(query, 300)          AS query_pattern,
                           calls                     AS exec_count,
                           ROUND((total_exec_time / 1000)::numeric, 2) AS total_sec,
                           ROUND((mean_exec_time  / 1000)::numeric, 3) AS avg_sec,
                           ROUND((max_exec_time   / 1000)::numeric, 3) AS max_sec,
                           rows                      AS rows_sent,
                           dbid::text                AS db_name
                    FROM pg_stat_statements
                    WHERE mean_exec_time > 1000
                    ORDER BY total_exec_time DESC
                    LIMIT 20
                    """
                )
                result["top_patterns"] = [
                    {
                        "db_name": r["db_name"],
                        "query": r["query_pattern"],
                        "exec_count": r["exec_count"],
                        "total_sec": float(r["total_sec"] or 0),
                        "avg_sec": float(r["avg_sec"] or 0),
                        "max_sec": float(r["max_sec"] or 0),
                        "rows_examined": None,
                        "rows_sent": r["rows_sent"],
                        "no_index_count": None,
                    }
                    for r in cur.fetchall()
                ]
            else:
                result["message"] = (
                    "pg_stat_statements extension is not installed. "
                    "Enable it with: CREATE EXTENSION pg_stat_statements; "
                    "and add it to shared_preload_libraries in postgresql.conf."
                )

            # --- Currently running slow queries ---
            cur.execute(
                """
                SELECT pid                                         AS query_id,
                       usename                                     AS user_name,
                       datname                                     AS db_name,
                       EXTRACT(EPOCH FROM (now() - query_start))::int AS duration_sec,
                       state                                       AS query_state,
                       LEFT(query, 300)                           AS query_text,
                       application_name                            AS app_name,
                       wait_event_type                             AS wait_type,
                       wait_event                                  AS wait_event
                FROM pg_stat_activity
                WHERE state = 'active'
                  AND query NOT ILIKE '%%pg_stat_activity%%'
                  AND query_start < now() - interval '%s seconds'
                ORDER BY duration_sec DESC
                """,
                (running_threshold_sec,),
            )
            result["running_now"] = [
                {
                    "query_id": r["query_id"],
                    "user": r["user_name"],
                    "db": r["db_name"] or "(none)",
                    "duration_sec": r["duration_sec"],
                    "state": f"{r['query_state']}"
                             + (f" / waiting on {r['wait_event']}" if r["wait_event"] else ""),
                    "query": r["query_text"] or "",
                }
                for r in cur.fetchall()
            ]

        result["connected"] = True
        result["status"] = _slow_query_status(result["running_now"], result["top_patterns"])
        if not result["message"]:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("PostgreSQL slow query check failed for server id=%s: %s", server.id, exc)
        result["status"] = "critical"
        result["message"] = f"Connection failed: {exc}"
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    return result


# ----------------------------------------------------------------------
# MongoDB
# ----------------------------------------------------------------------

def check_mongodb_slow_queries(server, connect_timeout: int, query_timeout: int,
                                running_threshold_sec: int = DEFAULT_RUNNING_THRESHOLD_SECONDS) -> dict:
    from pymongo import MongoClient, DESCENDING

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    client = None
    try:
        with audited_connection(server, "mongodb", "slow_query_check"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=connect_timeout * 1000,
                connectTimeoutMS=connect_timeout * 1000,
                socketTimeoutMS=query_timeout * 1000,
                directConnection=True,
            )
            admin_db = client.admin
            profiling_status = admin_db.command("profile", -1)
        profiling_level = profiling_status.get("was", 0)
        slow_ms = profiling_status.get("slowms", 100)

        result["profiling_enabled"] = profiling_level > 0
        result["config"] = {
            "profiling_level": profiling_level,
            "slowms": slow_ms,
        }

        if profiling_level == 0:
            result["connected"] = True
            result["status"] = "warning"
            result["message"] = (
                f"Profiling is OFF (level 0). "
                f"To enable slow query capture run in mongo shell: "
                f"db.setProfilingLevel(1, {{slowms: 100}})"
            )
        else:
            # Read from system.profile - look at the last hour across all DBs
            # the monitoring user has access to. system.profile is per-database
            # so we check the admin db's profile + the largest accessible db.
            from datetime import datetime, timedelta, timezone

            cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
            accessible_dbs = []
            try:
                accessible_dbs = [
                    d for d in client.list_database_names()
                    if d not in ("admin", "local", "config")
                ]
            except Exception:  # noqa: BLE001
                pass

            all_ops = []
            for db_name in (accessible_dbs or ["admin"])[:5]:  # cap at 5 to stay fast
                try:
                    profile_coll = client[db_name].system.profile
                    ops = list(
                        profile_coll.find(
                            {"ts": {"$gte": cutoff}},
                            {
                                "op": 1, "ns": 1, "millis": 1, "ts": 1,
                                "command": 1, "query": 1, "keysExamined": 1,
                                "docsExamined": 1, "nreturned": 1, "user": 1,
                            },
                        ).sort("millis", DESCENDING).limit(50)
                    )
                    for op in ops:
                        op["_db"] = db_name
                    all_ops.extend(ops)
                except Exception:  # noqa: BLE001
                    continue

            all_ops.sort(key=lambda o: o.get("millis", 0), reverse=True)

            result["running_now"] = []  # MongoDB has no processlist equivalent
            result["top_patterns"] = [
                {
                    "db_name": op.get("_db", ""),
                    "query": _truncate(_mongo_op_summary(op), 300),
                    "exec_count": 1,
                    "total_sec": round(op.get("millis", 0) / 1000, 3),
                    "avg_sec": round(op.get("millis", 0) / 1000, 3),
                    "max_sec": round(op.get("millis", 0) / 1000, 3),
                    "rows_examined": op.get("docsExamined"),
                    "rows_sent": op.get("nreturned"),
                    "no_index_count": 1 if op.get("keysExamined", 0) == 0 else 0,
                }
                for op in all_ops[:20]
            ]

            result["connected"] = True
            result["status"] = _slow_query_status([], result["top_patterns"])
            result["message"] = (
                f"Profiling level {profiling_level}, slowms={slow_ms}ms. "
                f"Showing last 1h from {len(accessible_dbs)} database(s)."
            )

    except Exception as exc:  # noqa: BLE001
        logger.warning("MongoDB slow query check failed for server id=%s: %s", server.id, exc)
        result["status"] = "critical"
        result["message"] = f"Connection failed: {exc}"
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    return result


def _mongo_op_summary(op: dict) -> str:
    """Build a short readable summary of a MongoDB profiler operation."""
    ns = op.get("ns", "")
    op_type = op.get("op", "")
    cmd = op.get("command") or op.get("query") or {}
    if isinstance(cmd, dict):
        # Show the command name and collection as the fingerprint
        first_key = next(iter(cmd), "")
        return f"{op_type} {ns} [{first_key}]"
    return f"{op_type} {ns}"


# ----------------------------------------------------------------------
# Shared helpers
# ----------------------------------------------------------------------

def _slow_query_status(running_now: list, top_patterns: list) -> str:
    """
    Escalate to warning if slow queries exist. Running queries over threshold
    during an active check warrant a warning badge immediately - they represent
    live server load. Top patterns alone get warning if they exist.
    """
    if running_now:
        return "warning"
    if top_patterns:
        return "warning"
    return "ok"


def _truncate(text: str, max_len: int) -> str:
    if not text:
        return ""
    text = text.replace("\n", " ").replace("\r", "")
    return text[:max_len] + ("..." if len(text) > max_len else "")


# ----------------------------------------------------------------------
# Dispatch
# ----------------------------------------------------------------------

def run_slow_query_check(server, connect_timeout: int, query_timeout: int,
                          running_threshold_sec: int = DEFAULT_RUNNING_THRESHOLD_SECONDS) -> dict:
    from app.models.server import DatabaseType

    checkers = {
        DatabaseType.MYSQL: check_mysql_slow_queries,
        DatabaseType.MARIADB: check_mysql_slow_queries,
        DatabaseType.POSTGRESQL: check_postgresql_slow_queries,
        DatabaseType.MONGODB: check_mongodb_slow_queries,
    }

    checker = checkers.get(server.db_type)
    if not checker:
        result = _base_result()
        result["status"] = "critical"
        result["message"] = f"No slow query checker implemented for {server.db_type}"
        return result

    return checker(server, connect_timeout, query_timeout, running_threshold_sec)
