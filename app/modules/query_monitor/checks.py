"""
Runtime query checks — enhanced with per-query stats.

Each query row now carries:
  rows_examined, rows_sent, examine_ratio  — index efficiency signal
  lock_wait_sec                            — time spent waiting vs executing
  memory_mb                               — sort buffer / temp table usage
  command_doc                             — MongoDB full command document

MySQL/MariaDB uses performance_schema.events_statements_current for
the extra fields, with a graceful fallback when performance_schema
is unavailable or the user lacks SELECT privilege on it.

All check functions accept user_filter and db_filter/collection_filter
so the DBA can scope a check to a specific user or database.
"""

import logging
import time

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD = 5


def _base_result() -> dict:
    return {
        "status": "ok",
        "connected": False,
        "message": "",
        "response_ms": None,
        "db_type": None,
        "long_running": [],
        "blocking": [],
        "locking": [],
        "summary": {
            "long_running_count": 0,
            "blocking_count": 0,
            "locking_count": 0,
        },
    }


def _compute_status(result: dict) -> str:
    if result["summary"]["blocking_count"] > 0:
        return "critical"
    if result["summary"]["long_running_count"] > 0:
        return "warning"
    return "ok"


def _ratio(examined: int, sent: int) -> str | None:
    if not examined or sent is None:
        return None
    if sent == 0:
        return f"{examined:,}:0"
    r = examined / sent
    if r < 2:
        return None
    return f"{r:,.0f}:1"


# -----------------------------------------------------------------------
# MySQL / MariaDB
# -----------------------------------------------------------------------

def check_mysql(server, connect_timeout: int, query_timeout: int,
                threshold_sec: int = DEFAULT_THRESHOLD,
                user_filter: str = "", db_filter: str = "") -> dict:
    import pymysql

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "mysql"
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "query_monitor_list"):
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
            # --- Lock wait times from InnoDB ---
            lock_waits: dict[int, int] = {}
            try:
                cur.execute(
                    """
                    SELECT trx_mysql_thread_id,
                           TIMESTAMPDIFF(SECOND, trx_wait_started, NOW()) AS lock_wait_sec
                    FROM information_schema.innodb_trx
                    WHERE trx_wait_started IS NOT NULL
                    """
                )
                lock_waits = {r["trx_mysql_thread_id"]: (r["lock_wait_sec"] or 0)
                              for r in cur.fetchall()}
            except Exception:  # noqa: BLE001
                pass

            # --- Long running queries with perf_schema stats ---
            try:
                sql = """
                    SELECT p.id   AS thread_id, p.user, p.host, p.db,
                           p.command, p.time AS duration_sec,
                           p.state, p.info AS query,
                           COALESCE(s.ROWS_EXAMINED, 0)   AS rows_examined,
                           COALESCE(s.ROWS_SENT, 0)       AS rows_sent,
                           COALESCE(ROUND(s.CURRENT_MEMORY_USED / 1048576, 2), 0) AS memory_mb
                    FROM information_schema.processlist p
                    LEFT JOIN (
                        SELECT t.PROCESSLIST_ID,
                               ec.ROWS_EXAMINED,
                               ec.ROWS_SENT,
                               ec.CURRENT_MEMORY_USED
                        FROM performance_schema.events_statements_current ec
                        JOIN performance_schema.threads t
                            ON t.THREAD_ID = ec.THREAD_ID
                    ) s ON s.PROCESSLIST_ID = p.id
                    WHERE p.command != 'Sleep'
                      AND p.time > %s
                      AND p.id != CONNECTION_ID()
                """
                params = [threshold_sec]
                if user_filter:
                    sql += " AND p.user = %s"
                    params.append(user_filter)
                if db_filter:
                    sql += " AND p.db = %s"
                    params.append(db_filter)
                sql += " ORDER BY p.time DESC LIMIT 50"
                cur.execute(sql, params)
            except Exception:  # noqa: BLE001
                # Fallback: processlist only, no perf_schema stats
                sql = """
                    SELECT id AS thread_id, user, host, db,
                           command, time AS duration_sec,
                           state, info AS query,
                           0 AS rows_examined, 0 AS rows_sent, 0 AS memory_mb
                    FROM information_schema.processlist
                    WHERE command != 'Sleep' AND time > %s AND id != CONNECTION_ID()
                """
                params = [threshold_sec]
                if user_filter:
                    sql += " AND user = %s"
                    params.append(user_filter)
                if db_filter:
                    sql += " AND db = %s"
                    params.append(db_filter)
                sql += " ORDER BY time DESC LIMIT 50"
                cur.execute(sql, params)

            rows = cur.fetchall()
            result["long_running"] = []
            for r in rows:
                tid = r["thread_id"]
                examined = int(r.get("rows_examined") or 0)
                sent = int(r.get("rows_sent") or 0)
                lock_wait = lock_waits.get(tid, 0)
                result["long_running"].append({
                    "id": tid,
                    "user": r["user"],
                    "host": (r["host"] or "").split(":")[0],
                    "db": r["db"] or "",
                    "duration_sec": r["duration_sec"],
                    "state": r["state"] or "",
                    "query": (r["query"] or "")[:600],
                    "command": r["command"],
                    "rows_examined": examined,
                    "rows_sent": sent,
                    "examine_ratio": _ratio(examined, sent),
                    "lock_wait_sec": lock_wait,
                    "memory_mb": float(r.get("memory_mb") or 0),
                    "command_doc": None,
                })

            # --- Blocking ---
            try:
                cur.execute("""
                    SELECT b.trx_mysql_thread_id AS blocking_id,
                           b.trx_query           AS blocking_query,
                           TIMESTAMPDIFF(SECOND, b.trx_started, NOW()) AS blocking_sec,
                           r.trx_mysql_thread_id AS waiting_id,
                           r.trx_query           AS waiting_query,
                           COUNT(*)              AS waiting_count,
                           MAX(b.trx_rows_locked) AS rows_locked
                    FROM performance_schema.data_lock_waits dlw
                    JOIN information_schema.innodb_trx r
                        ON r.trx_id = dlw.REQUESTING_ENGINE_TRANSACTION_ID
                    JOIN information_schema.innodb_trx b
                        ON b.trx_id = dlw.BLOCKING_ENGINE_TRANSACTION_ID
                    GROUP BY blocking_id, blocking_query, blocking_sec,
                             waiting_id, waiting_query
                    ORDER BY blocking_sec DESC LIMIT 20
                """)
                result["blocking"] = [
                    {
                        "blocking_id": r["blocking_id"],
                        "blocking_query": (r["blocking_query"] or "")[:400],
                        "blocking_sec": r["blocking_sec"],
                        "waiting_id": r["waiting_id"],
                        "waiting_query": (r["waiting_query"] or "")[:300],
                        "waiting_count": r["waiting_count"],
                        "rows_locked": r["rows_locked"] or 0,
                    }
                    for r in cur.fetchall()
                ]
            except Exception:  # noqa: BLE001
                try:
                    cur.execute("""
                        SELECT b.trx_mysql_thread_id AS blocking_id,
                               b.trx_query AS blocking_query,
                               TIMESTAMPDIFF(SECOND, b.trx_started, NOW()) AS blocking_sec,
                               r.trx_mysql_thread_id AS waiting_id,
                               r.trx_query AS waiting_query,
                               1 AS waiting_count, 0 AS rows_locked
                        FROM information_schema.INNODB_LOCK_WAITS w
                        JOIN information_schema.innodb_trx r ON r.trx_id = w.requesting_trx_id
                        JOIN information_schema.innodb_trx b ON b.trx_id = w.blocking_trx_id
                        ORDER BY blocking_sec DESC LIMIT 20
                    """)
                    result["blocking"] = [dict(r) for r in cur.fetchall()]
                except Exception:  # noqa: BLE001
                    pass

            # --- Locking ---
            try:
                cur.execute("""
                    SELECT dl.OBJECT_SCHEMA AS db_name, dl.OBJECT_NAME AS table_name,
                           dl.LOCK_TYPE AS lock_type, dl.LOCK_MODE AS lock_mode,
                           dl.LOCK_STATUS AS lock_status,
                           t.PROCESSLIST_ID AS thread_id,
                           t2.PROCESSLIST_INFO AS query
                    FROM performance_schema.data_locks dl
                    JOIN information_schema.innodb_trx tr
                        ON tr.trx_id = dl.ENGINE_TRANSACTION_ID
                    JOIN performance_schema.threads t
                        ON t.THREAD_ID = dl.THREAD_ID
                    LEFT JOIN performance_schema.threads t2
                        ON t2.THREAD_ID = dl.THREAD_ID
                    WHERE dl.LOCK_STATUS = 'WAITING'
                    LIMIT 30
                """)
                result["locking"] = [
                    {
                        "thread_id": r["thread_id"],
                        "db": r["db_name"] or "",
                        "table": r["table_name"] or "",
                        "lock_type": r["lock_type"] or "",
                        "lock_mode": r["lock_mode"] or "",
                        "lock_status": r["lock_status"] or "",
                        "query": (r["query"] or "")[:300],
                    }
                    for r in cur.fetchall()
                ]
            except Exception:  # noqa: BLE001
                pass

        result["connected"] = True
        result["summary"] = {
            "long_running_count": len(result["long_running"]),
            "blocking_count": len(result["blocking"]),
            "locking_count": len(result["locking"]),
        }
        result["status"] = _compute_status(result)
        result["message"] = "Reachable"

    except Exception as exc:  # noqa: BLE001
        logger.warning("MySQL runtime check failed for server id=%s: %s", server.id, exc)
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


# -----------------------------------------------------------------------
# PostgreSQL
# -----------------------------------------------------------------------

def check_postgresql(server, connect_timeout: int, query_timeout: int,
                     threshold_sec: int = DEFAULT_THRESHOLD,
                     user_filter: str = "", db_filter: str = "") -> dict:
    import psycopg2
    import psycopg2.extras

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "postgresql"
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "query_monitor_list"):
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
            sql = """
                SELECT pid AS thread_id, usename AS user,
                       client_addr::text AS host, datname AS db,
                       EXTRACT(EPOCH FROM (now()-query_start))::int AS duration_sec,
                       state, LEFT(query,600) AS query,
                       wait_event_type, wait_event, application_name
                FROM pg_stat_activity
                WHERE state = 'active'
                  AND query NOT ILIKE '%%pg_stat_activity%%'
                  AND query_start < now() - interval '%s seconds'
            """
            params = [threshold_sec]
            if user_filter:
                sql += " AND usename = %s"
                params.append(user_filter)
            if db_filter:
                sql += " AND datname = %s"
                params.append(db_filter)
            sql += " ORDER BY duration_sec DESC LIMIT 50"
            cur.execute(sql, params)

            result["long_running"] = [
                {
                    "id": r["thread_id"],
                    "user": r["user"] or "",
                    "host": r["host"] or "",
                    "db": r["db"] or "",
                    "duration_sec": r["duration_sec"] or 0,
                    "state": (r["state"] or "")
                             + (f" / {r['wait_event']}" if r["wait_event"] else ""),
                    "query": r["query"] or "",
                    "command": r["application_name"] or "query",
                    "rows_examined": None,
                    "rows_sent": None,
                    "examine_ratio": None,
                    "lock_wait_sec": None,
                    "memory_mb": None,
                    "command_doc": None,
                }
                for r in cur.fetchall()
            ]

            # Blocking
            cur.execute("""
                SELECT bl.pid AS blocking_id, ba.usename AS blocking_user,
                       LEFT(ba.query,300) AS blocking_query,
                       EXTRACT(EPOCH FROM (now()-ba.query_start))::int AS blocking_sec,
                       kl.pid AS waiting_id, ka.usename AS waiting_user,
                       LEFT(ka.query,300) AS waiting_query
                FROM pg_catalog.pg_locks bl
                JOIN pg_catalog.pg_stat_activity ba ON ba.pid = bl.pid
                JOIN pg_catalog.pg_locks kl
                    ON kl.transactionid = bl.transactionid AND kl.pid != bl.pid
                JOIN pg_catalog.pg_stat_activity ka ON ka.pid = kl.pid
                WHERE NOT kl.granted AND bl.granted
                ORDER BY blocking_sec DESC LIMIT 20
            """)
            result["blocking"] = [
                {
                    "blocking_id": r["blocking_id"],
                    "blocking_query": r["blocking_query"] or "",
                    "blocking_sec": r["blocking_sec"] or 0,
                    "waiting_id": r["waiting_id"],
                    "waiting_query": r["waiting_query"] or "",
                    "waiting_count": 1,
                    "rows_locked": 0,
                }
                for r in cur.fetchall()
            ]

            # Locking
            cur.execute("""
                SELECT l.pid AS thread_id, a.usename AS user,
                       l.locktype AS lock_type, l.mode AS lock_mode,
                       COALESCE(c.relname,'') AS table_name,
                       LEFT(a.query,300) AS query
                FROM pg_locks l
                LEFT JOIN pg_stat_activity a ON a.pid = l.pid
                LEFT JOIN pg_class c ON c.oid = l.relation
                WHERE NOT l.granted LIMIT 30
            """)
            result["locking"] = [
                {
                    "thread_id": r["thread_id"],
                    "db": "",
                    "table": r["table_name"] or "",
                    "lock_type": r["lock_type"] or "",
                    "lock_mode": r["lock_mode"] or "",
                    "lock_status": "WAITING",
                    "query": r["query"] or "",
                }
                for r in cur.fetchall()
            ]

        result["connected"] = True
        result["summary"] = {
            "long_running_count": len(result["long_running"]),
            "blocking_count": len(result["blocking"]),
            "locking_count": len(result["locking"]),
        }
        result["status"] = _compute_status(result)
        result["message"] = "Reachable"

    except Exception as exc:  # noqa: BLE001
        logger.warning("PostgreSQL runtime check failed for server id=%s: %s", server.id, exc)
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


# -----------------------------------------------------------------------
# MongoDB
# -----------------------------------------------------------------------

def check_mongodb(server, connect_timeout: int, query_timeout: int,
                  threshold_sec: int = DEFAULT_THRESHOLD,
                  user_filter: str = "", db_filter: str = "") -> dict:
    from pymongo import MongoClient

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "mongodb"
    started = time.monotonic()
    client = None
    try:
        # A dedicated ping (not a second connection -- the same already-
        # open socket) confirms liveness right after construction, kept
        # OUTSIDE the existing aggregate-with-fallback-to-command logic
        # below so a permission error on $currentOp (a query-level
        # concern the existing code already handles via its own fallback)
        # can never be misreported as a connection failure.
        with audited_connection(server, "mongodb", "query_monitor_list"):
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
            client.admin.command("ping")

        try:
            pipeline = [
                {"$currentOp": {"allUsers": True, "idleConnections": False}},
                {"$match": {"active": True}},
            ]
            ops = list(client.admin.aggregate(pipeline))
        except Exception:  # noqa: BLE001
            res = client.admin.command("currentOp", {"active": True})
            ops = res.get("inprog", [])

        for op in ops:
            secs = op.get("secs_running", 0) or 0
            if secs == 0:
                secs = (op.get("microsecs_running", 0) or 0) / 1_000_000

            opid = op.get("opid", "")
            ns = op.get("ns", "")
            db_name = ns.split(".")[0] if "." in ns else ns
            collection = ns.split(".", 1)[1] if "." in ns else ""
            op_type = op.get("op", op.get("type", ""))
            command_doc = op.get("command", op.get("query", {})) or {}
            waiting = op.get("waitingForLock", False)
            locks = op.get("locks", {})
            client_addr = op.get("client", "")
            user = ""
            effective_users = op.get("effectiveUsers", [])
            if effective_users:
                user = effective_users[0].get("user", "")

            # Apply filters
            if user_filter and user_filter.lower() not in user.lower():
                continue
            if db_filter and db_filter.lower() not in db_name.lower():
                continue

            # Stats from currentOp
            docs_examined = (op.get("keysExamined") or 0)
            keys_examined = (op.get("keysExamined") or 0)
            n_returned = (op.get("numYields") or 0)
            plan = op.get("planSummary", "")
            mem_bytes = (op.get("memUsage") or 0)
            memory_mb = round(mem_bytes / 1048576, 2) if mem_bytes else 0

            query_summary = _mongo_op_display(op)

            # command_doc stored as the FULL dict — Flask/jsonify serialises it
            # properly. The JS receives it already parsed (no JSON.parse needed).
            # command_doc_str is a human-readable one-liner for the green display
            # box; it is separate from the dict used for explain.
            clean_cmd = _clean_bson(command_doc)
            cmd_summary = _mongo_cmd_summary(clean_cmd)

            entry = {
                "id": opid,
                "user": user,
                "host": str(client_addr),
                "db": db_name,
                "duration_sec": int(secs),
                "state": "waitingForLock" if waiting else (plan or op_type),
                "query": query_summary[:500],
                "command": op_type,
                "command_doc": clean_cmd,       # full dict — used by explain
                "command_doc_str": cmd_summary, # display string for UI
                "collection": collection,
                "rows_examined": docs_examined,
                "rows_sent": n_returned,
                "examine_ratio": _ratio(docs_examined, max(n_returned, 1)) if docs_examined else None,
                "lock_wait_sec": None,
                "memory_mb": memory_mb or None,
                "plan": plan,
            }

            if secs >= threshold_sec and not waiting:
                result["long_running"].append(entry)
            elif waiting:
                result["blocking"].append({
                    "blocking_id": opid,
                    "blocking_query": query_summary[:400],
                    "blocking_sec": int(secs),
                    "waiting_id": opid,
                    "waiting_query": cmd_summary[:300],
                    "waiting_count": 1,
                    "rows_locked": 0,
                })

            if locks and secs >= threshold_sec:
                for lock_db, modes in locks.items():
                    for mode in (modes if isinstance(modes, list) else [modes]):
                        result["locking"].append({
                            "thread_id": opid,
                            "db": lock_db,
                            "table": ns,
                            "lock_type": "Global",
                            "lock_mode": str(mode),
                            "lock_status": "WAITING" if waiting else "HELD",
                            "query": query_summary[:300],
                        })

        result["connected"] = True
        result["summary"] = {
            "long_running_count": len(result["long_running"]),
            "blocking_count": len(result["blocking"]),
            "locking_count": len(result["locking"]),
        }
        result["status"] = _compute_status(result)
        result["message"] = "Reachable"

    except Exception as exc:  # noqa: BLE001
        logger.warning("MongoDB runtime check failed for server id=%s: %s", server.id, exc)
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


def _clean_bson(obj):
    """
    Recursively convert BSON-specific types (Timestamp, ObjectId, Decimal128,
    datetime, Regex, etc.) to plain Python types so Flask's jsonify can
    serialise the command_doc without errors.
    """
    import datetime
    if isinstance(obj, dict):
        return {k: _clean_bson(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean_bson(v) for v in obj]
    # Common pymongo types
    type_name = type(obj).__name__
    if type_name in ("ObjectId", "Decimal128", "Int64", "Int32"):
        return str(obj)
    if type_name == "Timestamp":
        return {"$timestamp": {"t": obj.time, "i": obj.inc}}
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.hex()
    return obj


def _mongo_cmd_summary(cmd: dict) -> str:
    """
    Build a concise, human-readable one-liner of a MongoDB command document.
    Shown in the green command display box. No truncation of the dict itself.
    """
    import json
    if not cmd:
        return ""
    op = next(iter(cmd), "")
    coll = str(cmd.get(op, ""))[:40]

    if op == "aggregate":
        pipeline = cmd.get("pipeline", [])
        stages = " → ".join(
            ("$" + next(iter(s), "?")) for s in pipeline[:6]
        )
        extra = f" (+{len(pipeline) - 6} more)" if len(pipeline) > 6 else ""
        return f"aggregate {coll}  ·  {stages}{extra}"

    if op == "find":
        filt = cmd.get("filter", {})
        keys = list(filt.keys())[:4]
        filt_hint = "{" + ", ".join(keys) + ("…" if len(filt) > 4 else "") + "}"
        sort = cmd.get("sort", {})
        sort_hint = ("  ·  sort " + str(sort)[:40]) if sort else ""
        limit = cmd.get("limit")
        limit_hint = (f"  ·  limit {limit}") if limit else ""
        return f"find {coll}  ·  filter {filt_hint}{sort_hint}{limit_hint}"

    if op in ("update", "findAndModify"):
        updates = cmd.get("updates", [{}])
        q = updates[0].get("q", {}) if updates else {}
        keys = list(q.keys())[:3]
        return f"{op} {coll}  ·  filter {{{', '.join(keys)}}}"

    if op == "delete":
        deletes = cmd.get("deletes", [{}])
        q = deletes[0].get("q", {}) if deletes else {}
        return f"delete {coll}  ·  filter {str(q)[:60]}"

    # Fallback: show first 200 chars of JSON
    try:
        return json.dumps(cmd, default=str)[:200]
    except Exception:  # noqa: BLE001
        return str(cmd)[:200]


def _mongo_op_display(op: dict) -> str:
    ns = op.get("ns", "")
    op_type = op.get("op", op.get("type", ""))
    command = op.get("command", op.get("query", {})) or {}
    if isinstance(command, dict):
        first_key = next(iter(command), "")
        return f"{op_type} {ns} [{first_key}]"
    return f"{op_type} {ns}"


def preview_bulk_kill_mysql(server, connect_timeout, query_timeout,
                             state, min_time, user, host, db, command):
    import pymysql
    from app.services.db_connection_audit import audited_connection
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "bulk_kill_preview"):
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
        sql = ("SELECT id, user, host, db, command, time, state, info "
               "FROM information_schema.processlist WHERE id != CONNECTION_ID()")
        params = []
        if state and state.lower() != "any":
            sql += " AND command = %s"; params.append(state)
        if min_time:
            sql += " AND time > %s"; params.append(int(min_time))
        if user:
            sql += " AND user = %s"; params.append(user)
        if host:
            sql += " AND host LIKE %s"; params.append(f"%{host}%")
        if db:
            sql += " AND db = %s"; params.append(db)
        if command and command.lower() != "any":
            sql += " AND command = %s"; params.append(command)
        sql += " ORDER BY time DESC LIMIT 100"
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [{"id": r["id"], "user": r["user"], "host": r["host"],
                     "db": r["db"] or "", "command": r["command"],
                     "duration_sec": r["time"], "state": r["state"] or "",
                     "query": (r["info"] or "")[:300]} for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Bulk kill preview failed: %s", exc)
        return []
    finally:
        if conn:
            try: conn.close()
            except Exception: pass  # noqa: BLE001


def run_check(server, connect_timeout, query_timeout,
              threshold_sec=DEFAULT_THRESHOLD,
              user_filter="", db_filter="") -> dict:
    from app.models.server import DatabaseType
    checkers = {
        DatabaseType.MYSQL: check_mysql,
        DatabaseType.MARIADB: check_mysql,
        DatabaseType.POSTGRESQL: check_postgresql,
        DatabaseType.MONGODB: check_mongodb,
    }
    checker = checkers.get(server.db_type)
    if not checker:
        r = _base_result()
        r["status"] = "critical"
        r["message"] = f"No runtime checker for {server.db_type}"
        return r
    return checker(server, connect_timeout, query_timeout,
                   threshold_sec, user_filter, db_filter)
