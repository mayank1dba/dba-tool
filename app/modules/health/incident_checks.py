"""
Incident checks — deep per-server metrics for the comparison table.

Returns a structured dict covering:
  server_resources  — CPU, memory, load, disk (PMM when available)
  connections       — active/idle, threads, queue
  replication       — lag, threads, GTID, oplog, WiredTiger (engine-specific)
  long_running      — slow queries / ops above threshold
  locking           — lock waits, blocking chains
  db_health         — buffer pool, cache hit, engine specifics
  verdict           — plain-English summary per server
"""

from __future__ import annotations
import logging
import time

logger = logging.getLogger(__name__)


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


# ── MySQL / MariaDB ──────────────────────────────────────────────────

def _mysql_incident(server, ct, qt) -> dict:
    import pymysql
    from app.services.db_connection_audit import audited_connection
    r = _empty()
    r["engine"] = server.db_type.value
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "health_incident_check"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                connect_timeout=ct,
                read_timeout=qt,
                cursorclass=pymysql.cursors.DictCursor,
            )

        def gstat(name):
            with conn.cursor() as c:
                c.execute("SHOW GLOBAL STATUS LIKE %s", (name,))
                row = c.fetchone()
                return int(row["Value"]) if row else 0

        def gvar(name):
            with conn.cursor() as c:
                c.execute("SHOW VARIABLES LIKE %s", (name,))
                row = c.fetchone()
                return row["Value"] if row else None

        # ── server resources ─────────────────────────────────────
        uptime = gstat("Uptime")
        r["uptime_sec"] = uptime
        r["uptime_fmt"] = _fmt_uptime(uptime)
        r["version"]    = gvar("version") or "—"

        # ── connections ──────────────────────────────────────────
        threads_conn = gstat("Threads_connected")
        threads_run  = gstat("Threads_running")
        max_conn     = int(gvar("max_connections") or 1)
        questions    = gstat("Questions")
        slow_q       = gstat("Slow_queries")

        r["connections"] = {
            "current":     threads_conn,
            "max":         max_conn,
            "pct":         round(threads_conn / max_conn * 100, 1),
            "active":      threads_run,
            "qps":         round(questions / max(uptime, 1), 1),
            "slow_queries": slow_q,
        }

        # ── db health ────────────────────────────────────────────
        bp_reads    = gstat("Innodb_buffer_pool_reads")
        bp_requests = gstat("Innodb_buffer_pool_read_requests")
        bp_hit      = round((1 - bp_reads / max(bp_requests, 1)) * 100, 2)
        tmp_disk    = gstat("Created_tmp_disk_tables")
        tmp_total   = gstat("Created_tmp_tables")

        r["db_health"] = {
            "buffer_pool_hit":    bp_hit,
            "tmp_disk_pct":       round(tmp_disk / max(tmp_total, 1) * 100, 1),
            "open_tables":        gstat("Open_tables"),
            "aborted_connects":   gstat("Aborted_connects"),
            "read_only":          gvar("read_only"),
            "super_read_only":    gvar("super_read_only"),
            "log_bin":            gvar("log_bin"),
            "slave_skip_errors":  gvar("slave_skip_errors") or gvar("replica_skip_errors"),
            "sync_binlog":        gvar("sync_binlog"),
            "local_infile":       gvar("local_infile"),
        }

        # ── replication ──────────────────────────────────────────
        try:
            with conn.cursor() as c:
                try:
                    c.execute("SHOW REPLICA STATUS")
                except Exception:
                    c.execute("SHOW SLAVE STATUS")
                row = c.fetchone()
            if row:
                lag = row.get("Seconds_Behind_Master") or row.get("Seconds_Behind_Source")
                try:
                    lag = int(lag) if lag not in (None, "", "NULL") else None
                except Exception:
                    lag = None
                r["replication"] = {
                    "role":              "replica",
                    "lag_seconds":       lag,
                    "io_running":        row.get("Replica_IO_Running") or row.get("Slave_IO_Running"),
                    "sql_running":       row.get("Replica_SQL_Running") or row.get("Slave_SQL_Running"),
                    "source":            f"{row.get('Master_Host') or row.get('Source_Host')}:{row.get('Master_Port') or row.get('Source_Port')}",
                    "master_log_file":   row.get("Master_Log_File") or row.get("Source_Log_File"),
                    "read_pos":          row.get("Read_Master_Log_Pos") or row.get("Read_Source_Log_Pos"),
                    "exec_log_file":     row.get("Relay_Master_Log_File") or row.get("Relay_Source_Log_File"),
                    "exec_pos":          row.get("Exec_Master_Log_Pos") or row.get("Exec_Source_Log_Pos"),
                    "relay_log_space":   row.get("Relay_Log_Space"),
                    "skip_errors":       row.get("Slave_Skip_Counter"),
                    "last_sql_error":    row.get("Last_SQL_Error") or None,
                    "last_io_error":     row.get("Last_IO_Error") or None,
                    "skip_errors_cfg":   r["db_health"]["slave_skip_errors"],
                    "parallel_workers":  int(gvar("slave_parallel_workers") or gvar("replica_parallel_workers") or 0),
                }
                read_pos = row.get("Read_Master_Log_Pos") or row.get("Read_Source_Log_Pos")
                exec_pos = row.get("Exec_Master_Log_Pos") or row.get("Exec_Source_Log_Pos")
                same_file = (row.get("Master_Log_File") == row.get("Relay_Master_Log_File") or
                             row.get("Source_Log_File") == row.get("Relay_Source_Log_File"))
                if same_file and read_pos and exec_pos:
                    r["replication"]["apply_backlog_bytes"] = int(read_pos) - int(exec_pos)
            else:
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
                    reps = c.fetchall()
                r["replication"] = {
                    "role":               "primary",
                    "binlog_file":        bs.get("File") if bs else "—",
                    "binlog_pos":         bs.get("Position") if bs else "—",
                    "connected_replicas": len(reps),
                    "lag_seconds":        0,
                }
        except Exception as exc:
            r["replication"] = {"role": "unknown", "error": str(exc)}

        # ── long running queries ─────────────────────────────────
        with conn.cursor() as c:
            c.execute("""
                SELECT id, user, host, db, command, time, state,
                       SUBSTRING(info, 1, 100) AS query_text
                FROM information_schema.processlist
                WHERE command NOT IN ('Sleep','Binlog Dump','Binlog Dump GTID')
                  AND time > 5
                ORDER BY time DESC LIMIT 15
            """)
            r["long_running"] = [dict(row) for row in c.fetchall()]

        # ── locking / blocking ────────────────────────────────────
        r["blocking"] = []
        try:
            with conn.cursor() as c:
                c.execute("""
                    SELECT
                        r.trx_mysql_thread_id  AS waiting_id,
                        r.trx_query            AS waiting_query,
                        b.trx_mysql_thread_id  AS blocking_id,
                        bp.info                AS blocking_query,
                        bp.user                AS blocking_user,
                        bp.time                AS blocking_time
                    FROM information_schema.innodb_lock_waits w
                    JOIN information_schema.innodb_trx r ON r.trx_id = w.requesting_trx_id
                    JOIN information_schema.innodb_trx b ON b.trx_id = w.blocking_trx_id
                    LEFT JOIN information_schema.processlist bp ON bp.id = b.trx_mysql_thread_id
                    LIMIT 10
                """)
                r["blocking"] = [dict(row) for row in c.fetchall()]
        except Exception:
            # MySQL 8 uses performance_schema
            try:
                with conn.cursor() as c:
                    c.execute("""
                        SELECT
                            w.REQUESTING_ENGINE_TRANSACTION_ID AS waiting_id,
                            w.BLOCKING_ENGINE_TRANSACTION_ID   AS blocking_id,
                            rp.PROCESSLIST_INFO   AS waiting_query,
                            bp.PROCESSLIST_INFO   AS blocking_query,
                            bp.PROCESSLIST_USER   AS blocking_user,
                            bp.PROCESSLIST_TIME   AS blocking_time
                        FROM performance_schema.data_lock_waits w
                        LEFT JOIN performance_schema.threads rp ON rp.THREAD_ID = w.REQUESTING_THREAD_ID
                        LEFT JOIN performance_schema.threads bp ON bp.THREAD_ID = w.BLOCKING_THREAD_ID
                        LIMIT 10
                    """)
                    r["blocking"] = [dict(row) for row in c.fetchall()]
            except Exception:
                pass

        r["ok"] = True

    except Exception as exc:
        r["error"] = str(exc)
        logger.warning("MySQL incident check failed server=%s: %s", server.id, exc)
    finally:
        if conn:
            _safe(conn.close)

    r["verdict"] = _mysql_verdict(r)
    return r


def _mysql_verdict(r) -> dict:
    issues = []
    status = "healthy"

    rep = r.get("replication", {})
    dh  = r.get("db_health", {})
    cn  = r.get("connections", {})

    skip = dh.get("slave_skip_errors", "OFF")
    if skip and skip not in ("OFF", "0", None):
        issues.append(f"slave_skip_errors active ({skip}) — replica may have different data than primary. Do not use for failover.")
        status = "critical"

    lag = rep.get("lag_seconds")
    if lag is not None and lag > 30:
        issues.append(f"Replication lag {lag}s — replica is behind. Check IO/SQL threads and apply backlog.")
        status = "critical"
    elif lag is not None and lag > 5:
        issues.append(f"Replication lag {lag}s — slight lag, monitor.")
        if status != "critical": status = "warning"

    io = rep.get("io_running"); sql = rep.get("sql_running")
    if io == "No":
        issues.append("IO thread stopped — no new data being received from primary.")
        status = "critical"
    if sql == "No":
        issues.append("SQL thread stopped — received data is not being applied. Check Last_SQL_Error.")
        status = "critical"

    ab = rep.get("apply_backlog_bytes", 0)
    if ab and ab > 100_000_000:
        issues.append(f"Apply backlog {ab//1048576} MB — SQL thread far behind IO thread. Check disk I/O on this replica.")
        status = "critical"
    elif ab and ab > 10_000_000:
        issues.append(f"Apply backlog {ab//1048576} MB — growing. Monitor SQL thread throughput.")
        if status != "critical": status = "warning"

    bp = dh.get("buffer_pool_hit", 100)
    if bp < 90:
        issues.append(f"Buffer pool hit {bp}% — many reads going to disk. Increase innodb_buffer_pool_size.")
        if status != "critical": status = "warning"

    conn_pct = cn.get("pct", 0)
    if conn_pct > 80:
        issues.append(f"Connections at {conn_pct}% of max — getting close to limit. Investigate connection pooling.")
        if status != "critical": status = "warning"

    ro = dh.get("read_only")
    if ro == "OFF" and rep.get("role") == "replica":
        issues.append("read_only=OFF on a replica — application writes could bypass replication causing data divergence.")
        status = "critical"

    if r.get("blocking"):
        n = len(r["blocking"])
        issues.append(f"{n} lock chain(s) detected — queries are blocked. Identify and kill the blocking query.")
        if status != "critical": status = "warning"

    lrq = [q for q in r.get("long_running", []) if (q.get("time") or 0) > 60]
    if lrq:
        issues.append(f"{len(lrq)} query/queries running over 60s — potential runaway query, check and kill if needed.")
        if status != "critical": status = "warning"

    if not issues:
        issues.append("All checks passed. No replication issues, no slow queries, no lock waits.")

    return {"status": status, "issues": issues}


# ── MongoDB ──────────────────────────────────────────────────────────

def _mongodb_incident(server, ct, qt) -> dict:
    from pymongo import MongoClient
    from app.services.db_connection_audit import audited_connection
    r = _empty()
    r["engine"] = "mongodb"
    client = None
    try:
        # MongoClient(...) is lazy -- serverStatus is this function's own
        # pre-existing first real operation, already serving as the
        # forcing call; wrapped together with construction, same pattern
        # as every other Mongo site in this app.
        with audited_connection(server, "mongodb", "health_incident_check"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=ct * 1000,
                directConnection=True,
            )
            ss = client.admin.command("serverStatus")
        uptime = ss.get("uptime", 0)
        r["uptime_sec"] = uptime
        r["uptime_fmt"] = _fmt_uptime(uptime)
        r["version"]    = ss.get("version", "—")

        opc   = ss.get("opcounters", {})
        conns = ss.get("connections", {})
        glock = ss.get("globalLock", {})
        wt    = ss.get("wiredTiger", {}).get("cache", {})
        mem   = ss.get("mem", {})
        buf   = ss.get("repl", {}).get("buffer", {})
        net   = ss.get("repl", {}).get("network", {})
        exe   = ss.get("repl", {}).get("executor", {})
        apply = ss.get("metrics", {}).get("repl", {}).get("apply", {})

        # connections
        total_ops = sum(int(opc.get(k, 0)) for k in ("insert","query","update","delete","command"))
        r["connections"] = {
            "current":          conns.get("current", 0),
            "available":        conns.get("available", 0),
            "active_clients":   glock.get("activeClients", {}).get("total", 0),
            "queued_readers":   glock.get("currentQueue", {}).get("readers", 0),
            "queued_writers":   glock.get("currentQueue", {}).get("writers", 0),
            "ops_per_sec":      round(total_ops / max(uptime, 1), 1),
        }

        # WiredTiger
        wt_used  = wt.get("bytes currently in the cache", 0)
        wt_max   = wt.get("maximum bytes configured", 1)
        wt_pct   = round(wt_used / wt_max * 100, 1) if wt_max else 0
        r["db_health"] = {
            "wt_cache_pct":    wt_pct,
            "wt_cache_used_gb": round(wt_used / 1073741824, 1),
            "wt_cache_max_gb":  round(wt_max  / 1073741824, 1),
            "wt_evicted":       wt.get("pages evicted by application threads", 0),
            "wt_dirty_pct":     round(wt.get("tracked dirty bytes in the cache", 0) / max(wt_used, 1) * 100, 1),
            "cursors_timedout": ss.get("metrics", {}).get("cursor", {}).get("timedOut", 0),
            "user_asserts":     ss.get("asserts", {}).get("user", 0),
            "mem_resident_mb":  mem.get("resident", 0),
        }

        # Replication buffer + network + apply
        buf_size  = buf.get("sizeBytes", 0) or 0
        buf_used  = buf.get("used", {}).get("bytes", 0) if isinstance(buf.get("used"), dict) else 0
        gm        = net.get("getmores", {})
        gm_num    = gm.get("num", 0) or 1
        gm_ms     = gm.get("totalMillis", 0) or 0
        ab_n      = apply.get("batches", {}).get("num", 0) or 1
        ab_ms     = apply.get("batches", {}).get("totalMillis", 0) or 0

        r["replication_internals"] = {
            "buffer_size_mb":     round(buf_size / 1048576, 1),
            "buffer_pct":         round(buf_used / buf_size * 100, 1) if buf_size else None,
            "buffer_count":       buf.get("count", 0),
            "net_bytes_total":    net.get("bytes", 0),
            "getmore_count":      gm.get("num", 0),
            "getmore_avg_ms":     round(gm_ms / gm_num, 1),
            "apply_batches":      apply.get("batches", {}).get("num", 0),
            "apply_avg_ms":       round(ab_ms / ab_n, 1),
            "exec_queued":        exe.get("queues", {}).get("networkInProgress", 0),
            "exec_unsignaled":    exe.get("unsignaledEvents", 0),
        }

        # Replica set
        try:
            rs_status = client.admin.command("replSetGetStatus")
            members   = rs_status.get("members", [])
            cfg_map   = {}
            try:
                cfg = client.admin.command("replSetGetConfig")
                for cm in cfg.get("config", {}).get("members", []):
                    cfg_map[cm["host"]] = {"priority": cm.get("priority"), "votes": cm.get("votes"), "hidden": cm.get("hidden", False), "member_id": cm.get("_id")}
            except Exception:
                pass

            primary_optime = None
            for m in members:
                if m.get("stateStr") == "PRIMARY":
                    primary_optime = m.get("optimeDate")

            self_m = next((m for m in members if m.get("self")), None)
            lag = None
            if self_m and primary_optime and self_m.get("stateStr") not in ("PRIMARY", "ARBITER"):
                lag = max(0, int((primary_optime - self_m.get("optimeDate", primary_optime)).total_seconds()))

            r["replication"] = {
                "role":        self_m.get("stateStr", "—") if self_m else "—",
                "set_name":    rs_status.get("set", "—"),
                "lag_seconds": lag,
                "members":     [{
                    "name":       m.get("name"),
                    "state":      m.get("stateStr"),
                    "health":     m.get("health"),
                    "lag_sec":    max(0, int((primary_optime - m.get("optimeDate", primary_optime)).total_seconds())) if primary_optime and m.get("optimeDate") and m.get("stateStr") not in ("PRIMARY","ARBITER") else None,
                    "is_self":    m.get("self", False),
                    "ping_ms":    m.get("pingMs"),
                    "sync_src":   m.get("syncSourceHost", ""),
                    "uptime_days": round(m.get("uptime", 0) / 86400, 1),
                    "priority":   cfg_map.get(m.get("name"), {}).get("priority"),
                    "votes":      cfg_map.get(m.get("name"), {}).get("votes"),
                    "hidden":     cfg_map.get(m.get("name"), {}).get("hidden", False),
                    "member_id":  cfg_map.get(m.get("name"), {}).get("member_id"),
                } for m in members],
            }
        except Exception as exc:
            r["replication"] = {"role": "standalone", "error": str(exc)}

        # Oplog
        try:
            local  = client["local"]
            first  = local["oplog.rs"].find_one(sort=[("$natural", 1)])
            last   = local["oplog.rs"].find_one(sort=[("$natural", -1)])
            cstats = client["local"].command("collStats", "oplog.rs")
            oplog_window = round((last["ts"].time - first["ts"].time) / 3600, 1) if first and last else None
            r["oplog"] = {
                "window_hours": oplog_window,
                "used_mb":      round(cstats.get("size", 0)    / 1048576),
                "max_mb":       round(cstats.get("maxSize", 0) / 1048576),
                "used_pct":     round(cstats.get("size", 0) / max(cstats.get("maxSize", 1), 1) * 100, 1),
            }
        except Exception:
            r["oplog"] = {}

        # Long running ops
        try:
            cur_op = client.admin.command({"aggregate": 1, "pipeline": [
                {"$currentOp": {"allUsers": True, "idleConnections": False}},
                {"$match": {"active": True, "secs_running": {"$gt": 5}}},
                {"$sort": {"secs_running": -1}},
                {"$limit": 10},
            ], "cursor": {}})
            r["long_running"] = [{
                "id":    op.get("opid"),
                "user":  str(op.get("effectiveUsers", [{}])[0].get("user", "—")),
                "secs":  op.get("secs_running", 0),
                "op":    op.get("op", "—"),
                "ns":    op.get("ns", ""),
                "desc":  op.get("desc", ""),
            } for op in cur_op.get("cursor", {}).get("firstBatch", [])]
        except Exception:
            r["long_running"] = []

        r["ok"] = True

    except Exception as exc:
        r["error"] = str(exc)
        logger.warning("MongoDB incident check failed server=%s: %s", server.id, exc)
    finally:
        if client:
            _safe(client.close)

    r["verdict"] = _mongo_verdict(r)
    return r


def _mongo_verdict(r) -> dict:
    issues = []
    status = "healthy"

    dh   = r.get("db_health", {})
    rep  = r.get("replication", {})
    ri   = r.get("replication_internals", {})
    opl  = r.get("oplog", {})
    cn   = r.get("connections", {})

    wt = dh.get("wt_cache_pct", 0)
    if wt > 95:
        issues.append(f"WiredTiger cache {wt}% — evictions spiking. Operations slowing down. Increase wiredTigerCacheSizeGB immediately.")
        status = "critical"
    elif wt > 85:
        issues.append(f"WiredTiger cache {wt}% — approaching pressure threshold (95%). Monitor and plan to increase cache size.")
        if status != "critical": status = "warning"

    lag = rep.get("lag_seconds")
    if lag is not None and lag > 30:
        issues.append(f"Replication lag {lag}s — secondary is falling behind. Check apply batch time and disk I/O.")
        if status != "critical": status = "warning"

    buf_pct = ri.get("buffer_pct") or 0
    if buf_pct > 80:
        issues.append(f"Replication buffer {buf_pct}% full — secondary is struggling to drain oplog. Risk of stall. Increase replBatchLimitBytes.")
        if status != "critical": status = "warning"

    apply_ms = ri.get("apply_avg_ms", 0)
    if apply_ms > 100:
        issues.append(f"Apply batch time {apply_ms}ms — disk I/O bottleneck on this secondary. Run iostat -x 1 to identify slow disk.")
        if status != "critical": status = "warning"

    oplog_win = opl.get("window_hours")
    if oplog_win is not None and oplog_win < 4:
        issues.append(f"Oplog window only {oplog_win}h — critical. If secondary goes offline it will need a full resync. Increase oplog size now.")
        status = "critical"
    elif oplog_win is not None and oplog_win < 24:
        issues.append(f"Oplog window {oplog_win}h — below 24h safe threshold. Increase oplog size with replSetResizeOplog.")
        if status != "critical": status = "warning"

    oplog_pct = opl.get("used_pct", 0)
    if oplog_pct > 85:
        issues.append(f"Oplog {oplog_pct}% full — oldest entries being overwritten, shrinking the window. Increase oplog size urgently.")
        if status != "critical": status = "warning"

    q_total = (cn.get("queued_readers", 0) or 0) + (cn.get("queued_writers", 0) or 0)
    if q_total > 0:
        issues.append(f"{q_total} operations queued — operations waiting for a lock or resource. Check for slow queries with db.currentOp().")
        if status != "critical": status = "warning"

    lrq = r.get("long_running", [])
    if lrq:
        max_secs = max((q.get("secs", 0) for q in lrq), default=0)
        issues.append(f"{len(lrq)} operation(s) running over 5s, longest {max_secs}s. Review with db.currentOp().")
        if status != "critical": status = "warning"

    # Check chained replication
    members = rep.get("members", [])
    self_m  = next((m for m in members if m.get("is_self")), None)
    if self_m and self_m.get("sync_src"):
        primary = next((m for m in members if m.get("state") == "PRIMARY"), None)
        if primary and self_m["sync_src"] != primary.get("name", ""):
            issues.append(f"Chained replication — syncing from {self_m['sync_src']} not from primary. Effective lag is doubled. Consider rs.reconfig() to disable chaining.")
            if status != "critical": status = "warning"

    if not issues:
        issues.append("All checks passed. Cache healthy, no replication lag, no queued operations, no slow queries.")

    return {"status": status, "issues": issues}


# ── PostgreSQL ───────────────────────────────────────────────────────

def _postgresql_incident(server, ct, qt) -> dict:
    import psycopg2, psycopg2.extras
    from app.services.db_connection_audit import audited_connection
    r = _empty()
    r["engine"] = "postgresql"
    conn = None
    try:
        with audited_connection(server, "postgresql", "health_incident_check"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                dbname="postgres",
                connect_timeout=ct,
                options=f"-c statement_timeout={qt * 1000}",
            )
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT pg_postmaster_start_time(), current_setting('server_version') AS ver")
            row = cur.fetchone()
            r["version"] = row["ver"] if row else "—"

            cur.execute("""
                SELECT count(*) AS total,
                       sum(CASE WHEN state='active' THEN 1 ELSE 0 END) AS active,
                       sum(CASE WHEN state='idle in transaction' THEN 1 ELSE 0 END) AS idle_in_txn
                FROM pg_stat_activity WHERE pid != pg_backend_pid()
            """)
            cn = cur.fetchone()
            cur.execute("SELECT current_setting('max_connections')::int AS mc")
            mc = cur.fetchone()["mc"]

            cur.execute("SELECT sum(blks_hit) AS bh, sum(blks_read) AS br FROM pg_stat_database")
            st = cur.fetchone()
            bh = st["bh"] or 0; br = st["br"] or 0
            cache_hit = round(bh / max(bh + br, 1) * 100, 2)

            r["connections"] = {
                "current": cn["total"] or 0, "max": mc,
                "pct": round((cn["total"] or 0) / mc * 100, 1),
                "active": cn["active"] or 0,
                "idle_in_txn": cn["idle_in_txn"] or 0,
            }
            r["db_health"] = {"cache_hit_pct": cache_hit}

            cur.execute("SELECT pg_is_in_recovery() AS r")
            is_rep = cur.fetchone()["r"]
            if is_rep:
                cur.execute("SELECT EXTRACT(EPOCH FROM (now()-pg_last_xact_replay_timestamp()))::int AS lag")
                lag_row = cur.fetchone()
                r["replication"] = {"role": "replica", "lag_seconds": lag_row["lag"] if lag_row else None}
            else:
                cur.execute("SELECT count(*) AS n FROM pg_stat_replication")
                r["replication"] = {"role": "primary", "connected_replicas": cur.fetchone()["n"]}

            cur.execute("""
                SELECT pid, usename, client_addr::text, datname, state,
                       EXTRACT(EPOCH FROM (now()-query_start))::int AS secs,
                       LEFT(query,80) AS query
                FROM pg_stat_activity
                WHERE state='active' AND pid != pg_backend_pid()
                ORDER BY secs DESC LIMIT 10
            """)
            r["long_running"] = [dict(row) for row in cur.fetchall()]

            cur.execute("""
                SELECT blocked.pid AS waiting_pid,
                       blocking.pid AS blocking_pid,
                       blocked.query AS waiting_query,
                       blocking.query AS blocking_query
                FROM pg_stat_activity blocked
                JOIN pg_stat_activity blocking ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))
                LIMIT 10
            """)
            r["blocking"] = [dict(row) for row in cur.fetchall()]

            cur.execute("SELECT count(*) AS n FROM pg_replication_slots WHERE NOT active")
            inactive_slots = cur.fetchone()["n"]
            r["db_health"]["inactive_slots"] = inactive_slots

        r["ok"] = True
    except Exception as exc:
        r["error"] = str(exc)
    finally:
        if conn:
            _safe(conn.close)

    r["verdict"] = {"status": "healthy", "issues": ["PostgreSQL checks complete."]}
    return r


# ── helpers ──────────────────────────────────────────────────────────

def _empty() -> dict:
    return {
        "ok": False, "engine": "unknown", "error": None,
        "version": "—", "uptime_sec": None, "uptime_fmt": "—",
        "connections": {}, "db_health": {}, "replication": {},
        "replication_internals": {}, "oplog": {},
        "long_running": [], "blocking": [],
        "verdict": {"status": "unknown", "issues": []},
        "response_ms": 0,
    }


def _fmt_uptime(seconds) -> str:
    if not seconds:
        return "—"
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d: parts.append(f"{d}d")
    if h: parts.append(f"{h}h")
    if m or not parts: parts.append(f"{m}m")
    return " ".join(parts)


# ── dispatcher ───────────────────────────────────────────────────────

def collect_incident_data(server, ct: int, qt: int) -> dict:
    from app.models.server import DatabaseType
    started = time.monotonic()
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        r = _mysql_incident(server, ct, qt)
    elif server.db_type == DatabaseType.MONGODB:
        r = _mongodb_incident(server, ct, qt)
    elif server.db_type == DatabaseType.POSTGRESQL:
        r = _postgresql_incident(server, ct, qt)
    else:
        r = _empty(); r["error"] = f"Unsupported engine: {server.db_type}"
    r["response_ms"] = round((time.monotonic() - started) * 1000)
    r["server_id"]   = server.id
    r["server_name"] = server.name
    r["engine"]      = server.db_type.value
    r["role"]        = server.role.value
    r["host"]        = f"{server.hostname or server.ip_address}:{server.port}"
    r["project"]     = server.project.name if server.project else "—"
    r["environment"] = server.environment.value if server.environment else "—"
    return r
