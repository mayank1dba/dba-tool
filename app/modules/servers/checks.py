"""
Server detail checks — combines PMM (OS-level) and direct DB connection (DB-level).

PMM provides:  CPU, Memory, Load, IOPS, Network, Disk mounts, System info, sparklines
DB direct:     Connections, QPS, threads, buffer pool, slow queries, replication,
               processes, variables, health checks, MySQL/PG/Mongo metadata
"""

from __future__ import annotations
import logging
import time
from datetime import datetime

logger = logging.getLogger(__name__)


# ── helpers ─────────────────────────────────────────────────────────

def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _fmt_uptime(seconds: int) -> str:
    if not seconds:
        return "—"
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m or not parts:
        parts.append(f"{m}m")
    return " ".join(parts)


# ── PMM helpers ──────────────────────────────────────────────────────


# ── MySQL detail ─────────────────────────────────────────────────────

def collect_mysql_detail(server, pmm=None, hours:int=24, step:str='1800') -> dict:
    import pymysql
    result = {
        "ok": False, "message": "", "engine": "mysql",
        "system": {}, "db": {}, "replication": {},
        "processes": [], "alerts": [], "health_checks": [],
        "sparklines": {}, "disk_mounts": [], "response_ms": 0,
    }
    from app.services.db_connection_audit import audited_connection

    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "server_detail_drilldown"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                connect_timeout=8,
                read_timeout=30,
                cursorclass=pymysql.cursors.DictCursor,
            )

        def gstat(name):
            with conn.cursor() as c:
                c.execute("SHOW GLOBAL STATUS LIKE %s", (name,))
                r = c.fetchone()
                return int(r["Value"]) if r else 0

        def gvar(name):
            with conn.cursor() as c:
                c.execute("SHOW VARIABLES LIKE %s", (name,))
                r = c.fetchone()
                return r["Value"] if r else None

        def gstats(pattern):
            with conn.cursor() as c:
                c.execute("SHOW GLOBAL STATUS LIKE %s", (pattern,))
                return {r["Variable_name"]: r["Value"] for r in c.fetchall()}

        # ── DB core metrics ──────────────────────────────────────
        uptime         = gstat("Uptime")
        threads_conn   = gstat("Threads_connected")
        threads_run    = gstat("Threads_running")
        questions      = gstat("Questions")
        slow_queries   = gstat("Slow_queries")
        aborted        = gstat("Aborted_connects")
        max_conn       = int(gvar("max_connections") or 500)
        max_used       = gstat("Max_used_connections")
        open_tables    = gstat("Open_tables")
        open_files     = gstat("Open_files")
        bp_reads       = gstat("Innodb_buffer_pool_reads")
        bp_requests    = gstat("Innodb_buffer_pool_read_requests")
        tmp_disk       = gstat("Created_tmp_disk_tables")
        tmp_total      = gstat("Created_tmp_tables")
        bp_hit         = round((1 - bp_reads / max(bp_requests, 1)) * 100, 2)

        result["db"] = {
            "version":        gvar("version") or "—",
            "version_comment":gvar("version_comment") or "",
            "uptime_sec":     uptime,
            "uptime_fmt":     _fmt_uptime(uptime),
            "started_at":     _safe(lambda: (datetime.utcnow() - __import__("datetime").timedelta(seconds=uptime)).strftime("%Y-%m-%d %H:%M")),
            "server_id":      gvar("server_id") or "—",
            "datadir":        gvar("datadir") or "—",
            "threads_connected": threads_conn,
            "threads_running":   threads_run,
            "max_connections":   max_conn,
            "max_used_connections": max_used,
            "conn_pct":          round(threads_conn / max_conn * 100, 1) if max_conn else 0,
            "qps":               round(questions / max(uptime, 1), 1),
            "questions":         questions,
            "slow_queries":      slow_queries,
            "aborted_connects":  aborted,
            "open_tables":       open_tables,
            "open_files":        open_files,
            "buffer_pool_hit":   bp_hit,
            "tmp_disk_pct":      round(tmp_disk / max(tmp_total, 1) * 100, 1),
            "max_user_connections": int(gvar("max_user_connections") or 0),
            "open_files_limit":  int(gvar("open_files_limit") or 0),
            "table_open_cache":  int(gvar("table_open_cache") or 0),
            "sync_binlog":       gvar("sync_binlog") or "—",
            "local_infile":      gvar("local_infile") or "—",
            "log_bin":           gvar("log_bin") or "OFF",
            "gtid_mode":         gvar("gtid_mode") or "OFF",
            "binlog_format":     gvar("binlog_format") or "—",
            "innodb_buffer_pool_size": int(gvar("innodb_buffer_pool_size") or 0),
        }

        # ── Replication ──────────────────────────────────────────
        try:
            with conn.cursor() as c:
                try:
                    c.execute("SHOW REPLICA STATUS")
                except Exception:
                    c.execute("SHOW SLAVE STATUS")
                row = c.fetchone()
            if row:
                lag = row.get("Seconds_Behind_Master")
                if lag is None:
                    lag = row.get("Seconds_Behind_Source")
                # Handle empty string or "NULL" from MariaDB
                try:
                    lag = int(lag) if lag not in (None, "", "NULL") else None
                except (ValueError, TypeError):
                    lag = None
                result["replication"] = {
                    "role":           "replica",
                    "source":         f"{row.get('Master_Host') or row.get('Source_Host')}:{row.get('Master_Port') or row.get('Source_Port')}",
                    "lag_seconds":    lag,
                    "io_running":     row.get("Replica_IO_Running") or row.get("Slave_IO_Running"),
                    "sql_running":    row.get("Replica_SQL_Running") or row.get("Slave_SQL_Running"),
                    "state":          "Running" if (row.get("Replica_IO_Running") or row.get("Slave_IO_Running")) == "Yes" else "Stopped",
                    "binlog_file":    row.get("Master_Log_File") or row.get("Source_Log_File"),
                    "binlog_pos":     row.get("Read_Master_Log_Pos") or row.get("Read_Source_Log_Pos"),
                    "exec_gtid_set":  (row.get("Executed_Gtid_Set") or "")[:60],
                    "last_error":     row.get("Last_SQL_Error") or row.get("Last_IO_Error") or None,
                    "connected_replicas": None,
                }
            else:
                # Primary — get binlog and connected replicas
                with conn.cursor() as c:
                    try:
                        c.execute("SHOW BINARY LOG STATUS")
                    except Exception:
                        c.execute("SHOW MASTER STATUS")
                    bs = c.fetchone()
                with conn.cursor() as c:
                    try:
                        c.execute("SHOW REPLICAS")
                    except Exception:
                        c.execute("SHOW SLAVE HOSTS")
                    replicas = c.fetchall()
                result["replication"] = {
                    "role":               "primary",
                    "state":              "Running",
                    "binlog_file":        bs.get("File") if bs else "—",
                    "binlog_pos":         bs.get("Position") if bs else "—",
                    "connected_replicas": len(replicas),
                    "gtid_mode":          result["db"].get("gtid_mode"),
                    "exec_gtid_set":      (bs.get("Executed_Gtid_Set") or "")[:60] if bs else "",
                    "lag_seconds":        0,
                }
        except Exception as exc:
            logger.debug("Replication check: %s", exc)
            result["replication"] = {"role": "unknown", "state": "—"}

        # ── Processes ────────────────────────────────────────────
        with conn.cursor() as c:
            c.execute("""
                SELECT id, user, host, db, command, time, state,
                       SUBSTRING(info, 1, 80) AS info
                FROM information_schema.processlist
                WHERE command != 'Sleep'
                ORDER BY time DESC LIMIT 10
            """)
            result["processes"] = [dict(r) for r in c.fetchall()]

        # ── DB I/O — two readings 2s apart for ops/s ─────────────
        try:
            import time as _time
            r1_reads  = gstat("Innodb_data_reads")
            r1_writes = gstat("Innodb_data_writes")
            r1_bytes  = gstat("Innodb_data_read")
            r1_wbytes = gstat("Innodb_data_written")
            _time.sleep(1)
            r2_reads  = gstat("Innodb_data_reads")
            r2_writes = gstat("Innodb_data_writes")
            r2_bytes  = gstat("Innodb_data_read")
            r2_wbytes = gstat("Innodb_data_written")
            result["db_io"] = {
                "reads_per_sec":      round((r2_reads  - r1_reads),  1),
                "writes_per_sec":     round((r2_writes - r1_writes), 1),
                "read_mb_per_sec":    round((r2_bytes  - r1_bytes)  / 1048576, 3),
                "write_mb_per_sec":   round((r2_wbytes - r1_wbytes) / 1048576, 3),
                "total_reads":        r2_reads,
                "total_writes":       r2_writes,
            }
        except Exception as exc:
            logger.debug("DB I/O measurement failed: %s", exc)
            result["db_io"] = {}

        # ── Health checks ─────────────────────────────────────────
        hc = []
        hc.append({"name": "InnoDB buffer pool hit",   "status": "ok" if bp_hit >= 95 else "warn", "value": f"{bp_hit}%"})
        hc.append({"name": "Connections",              "status": "ok" if result["db"]["conn_pct"] < 70 else "warn", "value": f"{result['db']['conn_pct']}% used"})
        hc.append({"name": "Slow queries",             "status": "ok" if slow_queries < 1000 else "warn", "value": str(slow_queries)})
        hc.append({"name": "Binary log",               "status": "ok" if result["db"]["log_bin"] == "ON" else "warn", "value": result["db"]["log_bin"]})
        rep = result["replication"]
        if rep.get("role") == "replica":
            lag = rep.get("lag_seconds")
            hc.append({"name": "Replication lag", "status": "ok" if (lag or 0) < 30 else "critical", "value": f"{lag}s" if lag is not None else "—"})
            hc.append({"name": "read_only", "status": "ok", "value": gvar("read_only") or "?"})
        result["health_checks"] = hc

        result["ok"] = True
        result["message"] = "OK"

    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("MySQL detail failed server=%s: %s", server.id, exc)
    finally:
        if conn:
            _safe(conn.close)
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    # ── PMM overlay ──────────────────────────────────────────────
    if pmm and server.pmm_node_name:
        _apply_pmm_data(result, pmm, server.pmm_node_name,
                        is_docker=getattr(server, 'is_docker', False),
                        hours=hours, step=step)

    return result


# ── MongoDB detail ───────────────────────────────────────────────────

def collect_mongodb_detail(server, pmm=None, hours:int=24, step:str='1800') -> dict:
    from pymongo import MongoClient
    result = {
        "ok": False, "message": "", "engine": "mongodb",
        "system": {}, "db": {}, "replication": {},
        "processes": [], "alerts": [], "health_checks": [],
        "sparklines": {}, "disk_mounts": [], "response_ms": 0,
    }
    from app.services.db_connection_audit import audited_connection

    started = time.monotonic()
    client = None
    try:
        with audited_connection(server, "mongodb", "server_detail_drilldown"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=8000,
                directConnection=True,
            )
            ss = client.admin.command("serverStatus")
        uptime = ss.get("uptime", 0)
        opc    = ss.get("opcounters", {})
        wt     = ss.get("wiredTiger", {}).get("cache", {})
        conns  = ss.get("connections", {})
        mem    = ss.get("mem", {})

        wt_used  = wt.get("bytes currently in the cache", 0)
        wt_max   = wt.get("maximum bytes configured", 1)
        wt_pct   = round(wt_used / wt_max * 100, 1) if wt_max else 0

        total_ops = sum(int(opc.get(k, 0)) for k in ("insert","query","update","delete","command"))
        result["db"] = {
            "version":           ss.get("version", "—"),
            "uptime_sec":        uptime,
            "uptime_fmt":        _fmt_uptime(uptime),
            "connections_current": conns.get("current", 0),
            "connections_available": conns.get("available", 0),
            "active_clients":    ss.get("globalLock", {}).get("activeClients", {}).get("total", 0),
            "ops_per_sec":       round(total_ops / max(uptime, 1), 1),
            "wt_cache_pct":      wt_pct,
            "wt_cache_used_gb":  round(wt_used / 1073741824, 1),
            "wt_cache_max_gb":   round(wt_max  / 1073741824, 1),
            "queued_readers":    ss.get("globalLock", {}).get("currentQueue", {}).get("readers", 0),
            "queued_writers":    ss.get("globalLock", {}).get("currentQueue", {}).get("writers", 0),
            "cursors_open":      ss.get("metrics", {}).get("cursor", {}).get("open", {}).get("total", 0),
            "cursors_timedout":  ss.get("metrics", {}).get("cursor", {}).get("timedOut", 0),
            "user_asserts":      ss.get("asserts", {}).get("user", 0),
            "resident_mb":       mem.get("resident", 0),
            "virtual_mb":        mem.get("virtual", 0),
        }

        # Replication
        try:
            rs = client.admin.command("replSetGetStatus")
            members = rs.get("members", [])
            primary_optime = None
            for m in members:
                if m.get("stateStr") == "PRIMARY":
                    primary_optime = m.get("optimeDate")
            self_m = next((m for m in members if m.get("self")), None)
            lag = None
            if self_m and primary_optime and self_m.get("stateStr") != "PRIMARY":
                lag = max(0, int((primary_optime - self_m.get("optimeDate", primary_optime)).total_seconds()))
            result["replication"] = {
                "role":       self_m.get("stateStr", "—") if self_m else "—",
                "set_name":   rs.get("set", "—"),
                "members":    len(members),
                "lag_seconds": lag,
                "state":      "Running",
                "sync_source": self_m.get("syncSourceHost", "") if self_m else "",
            }
        except Exception:
            result["replication"] = {"role": "standalone", "state": "—"}

        # Top operations (currentOp)
        try:
            cur_op = client.admin.command({"aggregate": 1, "pipeline": [
                {"$currentOp": {"allUsers": True, "idleConnections": False}},
                {"$match": {"active": True, "secs_running": {"$gt": 1}}},
                {"$sort": {"secs_running": -1}},
                {"$limit": 8},
            ], "cursor": {}})
            result["processes"] = [
                {"id": op.get("opid"), "user": str(op.get("effectiveUsers", [{}])[0].get("user", "—")),
                 "command": op.get("op", "—"), "secs_running": op.get("secs_running", 0),
                 "desc": op.get("desc", "—")}
                for op in cur_op.get("cursor", {}).get("firstBatch", [])
            ]
        except Exception:
            pass

        # Health checks
        hc = []
        hc.append({"name": "WT cache", "status": "ok" if wt_pct < 85 else "warn", "value": f"{wt_pct}%"})
        hc.append({"name": "Connections", "status": "ok", "value": str(conns.get("current", 0))})
        hc.append({"name": "Queued ops", "status": "ok" if (result["db"]["queued_readers"] + result["db"]["queued_writers"]) == 0 else "warn", "value": str(result["db"]["queued_readers"] + result["db"]["queued_writers"])})
        lag_v = result["replication"].get("lag_seconds")
        if lag_v is not None:
            hc.append({"name": "Replication lag", "status": "ok" if lag_v < 30 else "critical", "value": f"{lag_v}s"})
        result["health_checks"] = hc
        result["ok"] = True
        result["message"] = "OK"

    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("MongoDB detail failed server=%s: %s", server.id, exc)
    finally:
        if client:
            _safe(client.close)
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    if pmm and server.pmm_node_name:
        node = server.pmm_node_name
        _apply_pmm_data(result, pmm, node, hours=hours, step=step)

    return result


# ── PostgreSQL detail ────────────────────────────────────────────────

def collect_postgresql_detail(server, pmm=None, hours:int=24, step:str='1800') -> dict:
    import psycopg2, psycopg2.extras
    result = {
        "ok": False, "message": "", "engine": "postgresql",
        "system": {}, "db": {}, "replication": {},
        "processes": [], "alerts": [], "health_checks": [],
        "sparklines": {}, "disk_mounts": [], "response_ms": 0,
    }
    from app.services.db_connection_audit import audited_connection

    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "server_detail_drilldown"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                dbname="postgres",
                connect_timeout=8,
                options="-c statement_timeout=12000",
            )
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT version(), pg_postmaster_start_time(), current_setting('server_version') AS ver")
            row = cur.fetchone()
            ver = row["ver"] if row else "—"
            started_at = row[1].strftime("%Y-%m-%d %H:%M") if row and row[1] else "—"

            cur.execute("""
                SELECT count(*) AS total,
                       sum(CASE WHEN state='active' THEN 1 ELSE 0 END) AS active,
                       sum(CASE WHEN state='idle' THEN 1 ELSE 0 END) AS idle
                FROM pg_stat_activity WHERE pid != pg_backend_pid()
            """)
            conns = cur.fetchone()

            cur.execute("SELECT current_setting('max_connections')::int AS mc")
            max_conn = cur.fetchone()["mc"]

            cur.execute("""
                SELECT sum(xact_commit+xact_rollback) AS txn,
                       sum(blks_hit) AS bh, sum(blks_read) AS br
                FROM pg_stat_database
            """)
            st = cur.fetchone()
            bh = st["bh"] or 0; br = st["br"] or 0
            cache_hit = round(bh / max(bh + br, 1) * 100, 2)

            cur.execute("SELECT pg_is_in_recovery() AS replica")
            is_replica = cur.fetchone()["replica"]

            result["db"] = {
                "version":        ver,
                "started_at":     started_at,
                "connections_total": conns["total"] or 0,
                "connections_active": conns["active"] or 0,
                "connections_idle": conns["idle"] or 0,
                "max_connections": max_conn,
                "conn_pct":        round((conns["total"] or 0) / max_conn * 100, 1),
                "cache_hit_pct":   cache_hit,
                "uptime_fmt":      "—",
            }

            # Replication
            if is_replica:
                cur.execute("""
                    SELECT EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp()))::int AS lag
                """)
                lag_row = cur.fetchone()
                result["replication"] = {
                    "role":        "replica",
                    "lag_seconds": lag_row["lag"] if lag_row else None,
                    "state":       "Running",
                }
            else:
                cur.execute("SELECT count(*) AS n FROM pg_stat_replication")
                n = cur.fetchone()["n"]
                result["replication"] = {"role": "primary", "connected_replicas": n, "state": "Running"}

            # Processes
            cur.execute("""
                SELECT pid, usename, client_addr::text, datname, state,
                       EXTRACT(EPOCH FROM (now()-query_start))::int AS secs,
                       LEFT(query, 80) AS query
                FROM pg_stat_activity
                WHERE state='active' AND pid != pg_backend_pid()
                ORDER BY secs DESC LIMIT 10
            """)
            result["processes"] = [dict(r) for r in cur.fetchall()]

            # Health checks
            result["health_checks"] = [
                {"name": "Cache hit", "status": "ok" if cache_hit >= 95 else "warn", "value": f"{cache_hit}%"},
                {"name": "Connections", "status": "ok" if result["db"]["conn_pct"] < 70 else "warn", "value": f"{result['db']['conn_pct']}%"},
                {"name": "Replica", "status": "ok", "value": "In Recovery" if is_replica else "Primary"},
            ]

            # Inactive replication slots
            cur.execute("SELECT count(*) AS n FROM pg_replication_slots WHERE NOT active")
            inactive = cur.fetchone()["n"]
            if inactive > 0:
                result["health_checks"].append({"name": "Replication slots", "status": "critical", "value": f"{inactive} inactive"})
                result["alerts"].append({"level": "critical", "msg": f"{inactive} inactive replication slot(s) — WAL accumulating", "time": "now"})

        result["ok"] = True
        result["message"] = "OK"
    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("PG detail failed server=%s: %s", server.id, exc)
    finally:
        if conn:
            _safe(conn.close)
        result["response_ms"] = round((time.monotonic() - started) * 1000)

    if pmm and server.pmm_node_name:
        node = server.pmm_node_name
        _apply_pmm_data(result, pmm, node, hours=hours, step=step)

    return result


# ── dispatcher ───────────────────────────────────────────────────────

def collect_server_detail(server, pmm=None, hours:int=24, step:str='1800') -> dict:
    from app.models.server import DatabaseType
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        return collect_mysql_detail(server, pmm, hours=hours, step=step)
    if server.db_type == DatabaseType.MONGODB:
        return collect_mongodb_detail(server, pmm, hours=hours, step=step)
    if server.db_type == DatabaseType.POSTGRESQL:
        return collect_postgresql_detail(server, pmm, hours=hours, step=step)
    return {"ok": False, "message": f"Unsupported engine: {server.db_type}", "engine": "unknown"}


def _apply_pmm_data(result: dict, pmm, node: str, is_docker: bool = False, hours:int=24, step:str='1800') -> None:
    """
    Overlay PMM data. node may be a node_name (host) or service_name (DB process).
    - service_name → per-process CPU/memory (accurate for multi-service hosts)
    - node_name    → host-level OS metrics
    - Always resolve actual_node for disk/filesystem/load/IOPS/network
    """
    actual_node   = node
    actual_service = node   # the PMM service_name to use for per-service metrics
    is_service     = False

    # ── resolve to node_name + find actual service_name ──────────────
    try:
        nm = pmm.get_node_metrics_for(node)
        if not nm:
            # Try to find by service_name OR node_name match
            # Use mysql_global_status_uptime / mongodb_up for canonical service_name
            # (these use the proper agent service_name, not the hostname alias)
            for metric in ['mysql_global_status_uptime', 'mongodb_up', 'mysql_up']:
                r = pmm._q(metric)
                for item in r:
                    m = item.get("metric", {})
                    svc   = m.get("service_name", "")
                    nname = m.get("node_name", "")
                    # Match when node appears in service_name OR equals node_name
                    if nname == node or svc == node:
                        actual_node    = nname or node
                        actual_service = svc
                        is_service     = True
                        break
                if is_service:
                    break
            # If still not resolved, try matching node as a hostname fragment
            if not is_service:
                for metric in ['mysql_global_status_uptime', 'mongodb_up']:
                    r = pmm._q(metric)
                    for item in r:
                        m = item.get("metric", {})
                        svc   = m.get("service_name", "")
                        nname = m.get("node_name", "")
                        if node.split(".")[0].lower() in svc.lower() or                            node.split(".")[0].lower() in nname.lower():
                            actual_node    = nname or node
                            actual_service = svc
                            is_service     = True
                            break
                    if is_service:
                        break
            nm = pmm.get_node_metrics_for(actual_node)

        result["system"] = {
            "hostname": actual_node, "ip": "—", "os": "—", "kernel": "—",
            "cpu_model": "—", "vcpus": "—", "total_ram": "—",
            "cpu_pct": None, "mem_pct": None, "mem_mb": None, "load1": None,
            "read_iops": None, "write_iops": None, "net_in_mbps": None, "net_out_mbps": None,
            "is_service": is_service, "service_name": node if is_service else None,
            "shared_host": is_service,
            "is_docker": is_docker,
        }
    except Exception as exc:
        logger.debug("PMM node lookup failed: %s", exc)
        result["system"] = {"is_service": False, "shared_host": False}

    # ── per-service CPU + memory ─────────────────────────────────────
    if is_service:
        try:
            def _sv(q):
                r = pmm._q(q)
                return round(float(r[0]["value"][1]), 1) if r else None

            engine   = (result.get("engine") or "").lower()
            is_mongo = engine == "mongodb" or "mongo" in node.lower()

            if is_mongo:
                result["system"]["cpu_pct"] = _sv(f'rate(process_cpu_seconds_total{{service_name="{actual_service}"}}[5m])*100')
                mem_mb = _sv(f'mongodb_memory{{service_name="{actual_service}",type="resident"}}')
                result["system"]["mem_mb"]  = round(mem_mb) if mem_mb else None
                result["system"]["mem_label"] = "resident"
            else:
                result["system"]["cpu_pct"] = _sv(f'rate(process_cpu_seconds_total{{service_name="{actual_service}"}}[5m])*100')
                bp_gb = _sv(f'mysql_global_variables_innodb_buffer_pool_size{{service_name="{actual_service}"}}/1073741824')
                if bp_gb:
                    result["system"]["mem_mb"]    = round(bp_gb * 1024)
                    result["system"]["mem_label"] = "InnoDB BP"
                else:
                    mem_b = _sv(f'process_resident_memory_bytes{{service_name="{actual_service}"}}')
                    result["system"]["mem_mb"]    = round(mem_b / 1048576) if mem_b else None
                    result["system"]["mem_label"] = "proc"
        except Exception as exc:
            logger.debug("PMM per-service metrics failed: %s", exc)

    # ── host scalars (CPU only if not service) ────────────────────────
    try:
        def _qs(q):
            r = pmm._q(q)
            return pmm._val(r, node_name=actual_node) if r else None

        if not is_service:
            cpu_h = _qs(f'100-(avg by(node_name)(avg by(node_name,cpu)(rate(node_cpu_seconds_total{{mode="idle",node_name="{actual_node}"}}[5m]))))*100')
            mem_h = _qs(f'(node_memory_MemTotal_bytes{{node_name="{actual_node}"}}-node_memory_MemAvailable_bytes{{node_name="{actual_node}"}})/node_memory_MemTotal_bytes{{node_name="{actual_node}"}}*100')
            result["system"]["cpu_pct"] = round(cpu_h, 1) if cpu_h else None
            result["system"]["mem_pct"] = round(mem_h, 1) if mem_h else None

        result["system"]["load1"]        = round(_qs(f'node_load1{{node_name="{actual_node}"}}') or 0, 2)
        result["system"]["read_iops"]    = round(_qs(f'avg by(node_name)(rate(node_disk_reads_completed_total{{node_name="{actual_node}"}}[5m]))') or 0)
        result["system"]["write_iops"]   = round(_qs(f'avg by(node_name)(rate(node_disk_writes_completed_total{{node_name="{actual_node}"}}[5m]))') or 0)
        result["system"]["net_in_mbps"]  = round(_qs(f'sum by(node_name)(rate(node_network_receive_bytes_total{{node_name="{actual_node}",device!~"lo"}}[5m]))*8/1048576') or 0, 1)
        result["system"]["net_out_mbps"] = round(_qs(f'sum by(node_name)(rate(node_network_transmit_bytes_total{{node_name="{actual_node}",device!~"lo"}}[5m]))*8/1048576') or 0, 1)
    except Exception as exc:
        logger.debug("PMM host scalars failed: %s", exc)

    # ── disk mounts ───────────────────────────────────────────────────
    try:
        total_r = pmm._q(f'node_filesystem_size_bytes{{node_name="{actual_node}",fstype!~"tmpfs|overlay|devtmpfs|squashfs"}}')
        avail_r = pmm._q(f'node_filesystem_avail_bytes{{node_name="{actual_node}",fstype!~"tmpfs|overlay|devtmpfs|squashfs"}}')
        avail_map = {r["metric"].get("mountpoint",""): float(r["value"][1]) for r in (avail_r or [])}
        mounts = []
        for r in (total_r or []):
            mp = r["metric"].get("mountpoint","")
            tot = float(r["value"][1]); av = avail_map.get(mp, 0); used = tot - av
            pct = round(used/tot*100,1) if tot > 0 else 0
            mounts.append({"mount":mp,"total_gb":round(tot/1073741824,1),
                           "used_gb":round(used/1073741824,1),"free_gb":round(av/1073741824,1),"pct":pct})
        result["disk_mounts"] = sorted(mounts, key=lambda m: m["mount"])
    except Exception as exc:
        logger.debug("PMM disk mounts failed: %s", exc)

    # ── sparklines ────────────────────────────────────────────────────
    try:
        def _spark(q):
            pts = pmm._qr(q, hours=hours, step=step)
            return [round(float(v),1) for _,v in pmm._series(pts)] if pts else []

        engine   = (result.get("engine") or "").lower()
        is_mongo = engine == "mongodb" or (is_service and "mongo" in node.lower())

        if is_service and is_mongo:
            cpu_spark = f'rate(process_cpu_seconds_total{{service_name="{node}"}}[5m])*100'
            mem_spark = f'mongodb_memory{{service_name="{node}",type="resident"}}'
        elif is_service:
            cpu_spark = f'rate(process_cpu_seconds_total{{service_name="{node}"}}[5m])*100'
            mem_spark = f'process_resident_memory_bytes{{service_name="{node}"}}/1048576'
        else:
            cpu_spark = f'100-(avg by(node_name)(avg by(node_name,cpu)(rate(node_cpu_seconds_total{{mode="idle",node_name="{actual_node}"}}[5m]))))*100'
            mem_spark = f'(node_memory_MemTotal_bytes{{node_name="{actual_node}"}}-node_memory_MemAvailable_bytes{{node_name="{actual_node}"}})/node_memory_MemTotal_bytes{{node_name="{actual_node}"}}*100'

        result["sparklines"] = {
            "cpu":        _spark(cpu_spark),
            "memory":     _spark(mem_spark),
            "load":       _spark(f'node_load1{{node_name="{actual_node}"}}'),
            "read_iops":  _spark(f'avg by(node_name)(rate(node_disk_reads_completed_total{{node_name="{actual_node}"}}[5m]))'),
            "write_iops": _spark(f'avg by(node_name)(rate(node_disk_writes_completed_total{{node_name="{actual_node}"}}[5m]))'),
            "net_in":     _spark(f'sum by(node_name)(rate(node_network_receive_bytes_total{{node_name="{actual_node}",device!~"lo"}}[5m]))*8/1048576'),
            "net_out":    _spark(f'sum by(node_name)(rate(node_network_transmit_bytes_total{{node_name="{actual_node}",device!~"lo"}}[5m]))*8/1048576'),
        }
    except Exception as exc:
        logger.debug("PMM sparklines failed: %s", exc)


# ── dispatcher ───────────────────────────────────────────────────────

def collect_server_detail(server, pmm=None, hours:int=24, step:str='1800') -> dict:
    from app.models.server import DatabaseType
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        return collect_mysql_detail(server, pmm, hours=hours, step=step)
    if server.db_type == DatabaseType.MONGODB:
        return collect_mongodb_detail(server, pmm, hours=hours, step=step)
    if server.db_type == DatabaseType.POSTGRESQL:
        return collect_postgresql_detail(server, pmm, hours=hours, step=step)
    return {"ok": False, "message": f"Unsupported engine: {server.db_type}", "engine": "unknown"}
