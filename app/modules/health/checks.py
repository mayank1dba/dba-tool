"""
Health check service - one function per database engine.

Each function:
  - Opens a short-lived, read-only connection directly to the customer's
    database server (no agent, nothing installed there).
  - Runs a handful of cheap status queries.
  - Always closes the connection in a `finally` block.
  - Returns a plain dict so callers (routes/templates) never need to know
    which driver or engine produced the result.
  - NEVER raises - connection/query failures are caught and reported back
    as part of the result dict (status="critical"), because a DBA opening
    this page during an outage needs to see "unreachable", not a 500 page.

Adding a new engine later (e.g. Oracle in Phase 2) means adding one more
function here and one line in `run_health_check()` - nothing else changes.
"""

import logging
import time

logger = logging.getLogger(__name__)

# Connection-level timeouts are intentionally short and configurable -
# see app/config.py REMOTE_CONNECT_TIMEOUT_SECONDS / REMOTE_QUERY_TIMEOUT_SECONDS.
# A hung customer server must never hang this dashboard.


def _base_result() -> dict:
    return {
        "status": "unknown",       # ok | warning | critical
        "connected": False,        # True once the connection + queries actually succeeded
        "message": "",
        "version": None,
        "uptime_seconds": None,
        "current_connections": None,
        "max_connections": None,
        "threads_running": None,
        "slow_queries": None,
        "aborted_connects": None,
        "replication_lag_seconds": None,  # None if not applicable (not a replica) or not checked
        "replica_io_running": None,   # "Yes"/"No"/None (unknown/not applicable)
        "replica_sql_running": None,
        "is_replica": False,
        "checked_at": None,
        "response_ms": None,
        "db_type": None,           # mysql | postgresql | mongodb — lets the UI render engine-specific rows
        "extras": [],              # engine-specific rows: [{label, value, warn}]
    }


def check_mysql(server, connect_timeout: int, query_timeout: int) -> dict:
    """Health check for MySQL / MariaDB (same wire protocol, same checks)."""
    import pymysql

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "mysql"
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "health_check"):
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
            cur.execute("SELECT VERSION() AS version")
            result["version"] = cur.fetchone()["version"]

            cur.execute("SHOW GLOBAL STATUS LIKE 'Uptime'")
            row = cur.fetchone()
            result["uptime_seconds"] = int(row["Value"]) if row else None

            cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
            row = cur.fetchone()
            result["current_connections"] = int(row["Value"]) if row else None

            cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_running'")
            row = cur.fetchone()
            result["threads_running"] = int(row["Value"]) if row else None

            cur.execute("SHOW VARIABLES LIKE 'max_connections'")
            row = cur.fetchone()
            result["max_connections"] = int(row["Value"]) if row else None

            cur.execute("SHOW GLOBAL STATUS LIKE 'Slow_queries'")
            row = cur.fetchone()
            result["slow_queries"] = int(row["Value"]) if row else None

            cur.execute("SHOW GLOBAL STATUS LIKE 'Aborted_connects'")
            row = cur.fetchone()
            result["aborted_connects"] = int(row["Value"]) if row else None

            # ── Engine-specific extras (cheap status reads only) ──────
            def _status(name):
                cur.execute("SHOW GLOBAL STATUS LIKE %s", (name,))
                r = cur.fetchone()
                return int(r["Value"]) if r and str(r["Value"]).isdigit() else None

            def _var(name):
                cur.execute("SHOW VARIABLES LIKE %s", (name,))
                r = cur.fetchone()
                return r["Value"] if r else None

            uptime = result["uptime_seconds"] or 1
            questions = _status("Questions")
            qps = round(questions / uptime, 1) if questions else None

            max_used = _status("Max_used_connections")

            bp_reads = _status("Innodb_buffer_pool_reads")
            bp_requests = _status("Innodb_buffer_pool_read_requests")
            bp_hit = None
            if bp_requests and bp_requests > 0:
                bp_hit = round(100 * (1 - (bp_reads or 0) / bp_requests), 2)

            tmp_disk = _status("Created_tmp_disk_tables")
            tmp_all = _status("Created_tmp_tables")
            tmp_disk_pct = None
            if tmp_all and tmp_all > 0:
                tmp_disk_pct = round(100 * (tmp_disk or 0) / tmp_all, 1)

            read_only = _var("read_only")
            log_bin = _var("log_bin")

            result["extras"] = [
                {"label": "Queries / sec (avg)", "value": qps if qps is not None else "—", "warn": False},
                {"label": "Max used connections", "value": max_used if max_used is not None else "—",
                 "warn": bool(max_used and result["max_connections"]
                              and max_used > 0.9 * result["max_connections"])},
                {"label": "Buffer pool hit", "value": f"{bp_hit}%" if bp_hit is not None else "—",
                 "warn": bool(bp_hit is not None and bp_hit < 95)},
                {"label": "Tmp tables on disk", "value": f"{tmp_disk_pct}%" if tmp_disk_pct is not None else "—",
                 "warn": bool(tmp_disk_pct is not None and tmp_disk_pct > 25)},
                {"label": "Binary log", "value": "ON" if log_bin == "ON" else (log_bin or "—"), "warn": False},
                {"label": "read_only", "value": read_only or "—", "warn": False},
            ]

            # Replication lag - only meaningful on a replica. SHOW REPLICA STATUS
            # is the modern (MySQL 8.0.22+) name; SHOW SLAVE STATUS is the
            # equivalent on older MySQL/MariaDB. Try the new name first, fall
            # back to the old one rather than branching on version strings.
            replica_row = None
            try:
                cur.execute("SHOW REPLICA STATUS")
                replica_row = cur.fetchone()
            except pymysql.err.OperationalError:
                try:
                    cur.execute("SHOW SLAVE STATUS")
                    replica_row = cur.fetchone()
                except pymysql.err.OperationalError:
                    replica_row = None  # genuinely not a replica, or no privilege

            if replica_row:
                result["is_replica"] = True
                logger.debug(
                    "Replica status row for server id=%s: %s", server.id, replica_row
                )

                # MySQL column naming is inconsistent across 8.0.x builds and 8.4+:
                # some report the legacy 'Seconds_Behind_Master'/'Slave_IO_Running'/
                # 'Slave_SQL_Running', others already use the renamed
                # 'Seconds_Behind_Source'/'Replica_IO_Running'/'Replica_SQL_Running'.
                # Check both rather than assuming one based on version number.
                lag = replica_row.get("Seconds_Behind_Master")
                if lag is None:
                    lag = replica_row.get("Seconds_Behind_Source")
                result["replication_lag_seconds"] = int(lag) if lag is not None else None

                io_running = replica_row.get("Replica_IO_Running") or replica_row.get(
                    "Slave_IO_Running"
                )
                sql_running = replica_row.get("Replica_SQL_Running") or replica_row.get(
                    "Slave_SQL_Running"
                )
                # If both threads are confirmed running, trust that even if lag
                # somehow came back None (e.g. a column-name variant we haven't
                # seen yet) - "threads running" is the more reliable signal.
                if io_running == "Yes" and sql_running == "Yes" and result["replication_lag_seconds"] is None:
                    result["replication_lag_seconds"] = 0
                result["replica_io_running"] = io_running
                result["replica_sql_running"] = sql_running

        thread_stopped = result["replica_io_running"] == "No" or result["replica_sql_running"] == "No"

        result["status"] = _connection_pressure_status(
            result["current_connections"], result["max_connections"]
        )
        result["status"] = _apply_replication_status(
            result["status"], result["is_replica"], result["replication_lag_seconds"], thread_stopped
        )
        result["connected"] = True
        if result["is_replica"] and thread_stopped:
            result["message"] = (
                f"Connected, but replication thread(s) stopped "
                f"(IO={result['replica_io_running']}, SQL={result['replica_sql_running']})"
            )
        elif result["is_replica"] and result["replication_lag_seconds"] is None:
            result["message"] = "Connected, but replication lag could not be determined"
        elif result["is_replica"] and result["status"] in ("warning", "critical"):
            result["message"] = f"Connected, replication lag is {result['replication_lag_seconds']}s"
        else:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001 - intentionally broad, see module docstring
        logger.warning("MySQL/MariaDB health check failed for server id=%s: %s", server.id, exc)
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


def check_postgresql(server, connect_timeout: int, query_timeout: int) -> dict:
    """Health check for PostgreSQL."""
    import psycopg2
    import psycopg2.extras

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "postgresql"
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "health_check"):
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
            cur.execute("SELECT version()")
            result["version"] = cur.fetchone()[0]

            cur.execute(
                "SELECT EXTRACT(EPOCH FROM (now() - pg_postmaster_start_time()))::bigint"
            )
            result["uptime_seconds"] = cur.fetchone()[0]

            cur.execute("SELECT count(*) FROM pg_stat_activity")
            result["current_connections"] = cur.fetchone()[0]

            cur.execute("SHOW max_connections")
            result["max_connections"] = int(cur.fetchone()[0])

            cur.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE state = 'active'"
            )
            result["threads_running"] = cur.fetchone()[0]

        result["status"] = _connection_pressure_status(
            result["current_connections"], result["max_connections"]
        )
        result["connected"] = True
        result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("PostgreSQL health check failed for server id=%s: %s", server.id, exc)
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


def check_mongodb(server, connect_timeout: int, query_timeout: int) -> dict:
    """Health check for MongoDB (works against a single node, replica member, or arbiter)."""
    from pymongo import MongoClient

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["db_type"] = "mongodb"
    started = time.monotonic()
    client = None
    try:
        # MongoClient(...) is lazy -- it does not touch the network at
        # construction. server_info() is the existing (pre-Phase-6b)
        # call that actually confirms the node is reachable, so both are
        # wrapped together: recording "success" right after construction
        # alone would misreport a dead node as a successful connection.
        with audited_connection(server, "mongodb", "health_check"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=connect_timeout * 1000,
                connectTimeoutMS=connect_timeout * 1000,
                socketTimeoutMS=query_timeout * 1000,
                directConnection=True,  # talk to exactly this node, not the whole replica set
            )
            server_info = client.server_info()
        result["version"] = server_info.get("version")

        status = client.admin.command("serverStatus")
        result["uptime_seconds"] = int(status.get("uptime", 0))
        connections = status.get("connections", {})
        result["current_connections"] = connections.get("current")
        result["max_connections"] = connections.get("available", 0) + (
            connections.get("current") or 0
        )
        result["threads_running"] = status.get("globalLock", {}).get("activeClients", {}).get(
            "total"
        )

        # slow_queries / aborted_connects are MySQL concepts — leave None so
        # the UI hides those rows for MongoDB and shows engine extras instead.

        # ── MongoDB engine extras ─────────────────────────────────────
        uptime = result["uptime_seconds"] or 1
        opc = status.get("opcounters", {})
        ops_total = sum(int(opc.get(k, 0)) for k in
                        ("query", "insert", "update", "delete", "command", "getmore"))
        ops_per_sec = round(ops_total / uptime, 1)

        wt = status.get("wiredTiger", {}).get("cache", {})
        cache_used = wt.get("bytes currently in the cache")
        cache_max = wt.get("maximum bytes configured")
        cache_pct = None
        if cache_used is not None and cache_max:
            cache_pct = round(100 * cache_used / cache_max, 1)

        gl_q = status.get("globalLock", {}).get("currentQueue", {})
        queued = (gl_q.get("readers") or 0) + (gl_q.get("writers") or 0)

        metrics_cur = status.get("metrics", {}).get("cursor", {})
        cursors_open = metrics_cur.get("open", {}).get("total")
        cursors_timed_out = metrics_cur.get("timedOut")

        asserts = status.get("asserts", {})

        result["extras"] = [
            {"label": "Ops / sec (avg)", "value": ops_per_sec, "warn": False},
            {"label": "WT cache used", "value": f"{cache_pct}%" if cache_pct is not None else "—",
             "warn": bool(cache_pct is not None and cache_pct > 95)},
            {"label": "Queued readers+writers", "value": queued, "warn": queued > 0},
            {"label": "Open cursors", "value": cursors_open if cursors_open is not None else "—", "warn": False},
            {"label": "Cursors timed out", "value": cursors_timed_out if cursors_timed_out is not None else "—",
             "warn": bool(cursors_timed_out and int(cursors_timed_out) > 0)},
            {"label": "User asserts", "value": asserts.get("user", "—"), "warn": False},
        ]

        # ── Replication (replica set member) ─────────────────────────
        try:
            rs = client.admin.command("replSetGetStatus")
            my_state = rs.get("myState")
            if my_state == 2:  # SECONDARY
                result["is_replica"] = True
                primary_optime = None
                my_optime = None
                for m in rs.get("members", []):
                    optime = m.get("optimeDate")
                    if m.get("stateStr") == "PRIMARY":
                        primary_optime = optime
                    if m.get("self"):
                        my_optime = optime
                if primary_optime and my_optime:
                    result["replication_lag_seconds"] = max(
                        0, int((primary_optime - my_optime).total_seconds())
                    )
                result["replica_io_running"] = "Yes"
                result["replica_sql_running"] = "Yes"
        except Exception:  # noqa: BLE001 — standalone node or no permission
            pass

        result["status"] = _connection_pressure_status(
            result["current_connections"], result["max_connections"]
        )
        if result["is_replica"] and result["replication_lag_seconds"] is not None \
                and result["replication_lag_seconds"] > 30 and result["status"] == "ok":
            result["status"] = "warning"
            result["message"] = f"Replica lag {result['replication_lag_seconds']}s"
        result["connected"] = True
        if not result["message"]:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("MongoDB health check failed for server id=%s: %s", server.id, exc)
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


def _apply_replication_status(
    current_status: str, is_replica: bool, lag_seconds, thread_stopped: bool = False
) -> str:
    """
    Escalate the overall status if this is a replica with replication lag
    or broken replication. Never downgrades a status set by connection
    pressure - only escalates (critical wins over warning wins over ok).

    `thread_stopped` (Replica_IO_Running/Replica_SQL_Running == "No") is
    the most reliable signal and always wins - it's an explicit fact from
    MySQL, not an inference from a possibly-missing lag column.
    """
    if not is_replica:
        return current_status

    if thread_stopped:
        return "critical"

    if lag_seconds is None:
        # Lag column came back NULL/missing even though threads weren't
        # explicitly reported stopped - usually means the column name
        # variant wasn't recognized, or threads are mid-restart. Flag as
        # warning (not critical) since we can't be fully certain.
        replica_status = "warning"
    elif lag_seconds >= 300:
        replica_status = "critical"
    elif lag_seconds >= 60:
        replica_status = "warning"
    else:
        replica_status = "ok"

    severity_order = {"ok": 0, "warning": 1, "critical": 2, "unknown": 0}
    if severity_order.get(replica_status, 0) > severity_order.get(current_status, 0):
        return replica_status
    return current_status


def _connection_pressure_status(current, maximum) -> str:
    """Shared red/yellow/green logic based on connection usage percentage."""
    if current is None or not maximum:
        return "ok"
    try:
        pct = (current / maximum) * 100
    except ZeroDivisionError:
        return "ok"
    if pct >= 90:
        return "critical"
    if pct >= 75:
        return "warning"
    return "ok"


def run_health_check(server, connect_timeout: int, query_timeout: int) -> dict:
    """
    Dispatch to the correct engine-specific checker based on server.db_type.

    This is the single entry point routes.py should call - it never needs
    to know which driver or query set is behind a given db_type.
    """
    from app.models.server import DatabaseType

    checkers = {
        DatabaseType.MYSQL: check_mysql,
        DatabaseType.MARIADB: check_mysql,  # same wire protocol/queries
        DatabaseType.POSTGRESQL: check_postgresql,
        DatabaseType.MONGODB: check_mongodb,
    }

    checker = checkers.get(server.db_type)
    if not checker:
        result = _base_result()
        result["status"] = "critical"
        result["message"] = f"No health checker implemented for {server.db_type}"
        return result

    return checker(server, connect_timeout, query_timeout)
