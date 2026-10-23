"""
Replication check service.

Unlike the Health module (which answers "is this single server OK?"),
Replication answers "what does this server's role in the topology look
like?" - very different questions depending on whether the clicked server
is a primary/master (show its connected replicas) or a
replica/secondary/standby (show its upstream source, lag, and any thread
errors). MongoDB is the exception: replSetGetStatus gives the whole
member topology regardless of which node you ask, so we show that for
any MongoDB role.

Design follows the same rules as app/modules/health/checks.py:
  - short-lived, read-only connections only, no agents
  - NEVER raises - always returns a result dict, status="critical" on failure
  - short configurable timeouts so a hung server can't hang this page
"""

import logging
import time

logger = logging.getLogger(__name__)


def _base_result() -> dict:
    return {
        "status": "unknown",      # ok | warning | critical
        "connected": False,
        "message": "",
        "response_ms": None,
        "view": None,             # "primary" | "replica" | "replicaset"
        # --- primary view ---
        "binlog_file": None,
        "binlog_position": None,
        "connected_replicas": [],   # list of dicts: {host, server_id, state}
        # --- replica/standby view ---
        "source_host": None,
        "source_port": None,
        "lag_seconds": None,
        "io_running": None,
        "sql_running": None,
        "last_io_error": None,
        "last_sql_error": None,
        # binlog positions
        "master_log_file": None,
        "read_master_log_pos": None,
        "relay_master_log_file": None,
        "exec_master_log_pos": None,
        "relay_log_file": None,
        "relay_log_pos": None,
        "relay_log_space": None,
        "apply_backlog_bytes": None,
        "apply_backlog_same_file": None,
        # GTID
        "gtid_mode": None,
        "retrieved_gtid_set": None,
        "executed_gtid_set": None,
        "gtid_in_sync": None,
        # parallel replication
        "parallel_workers": None,
        "parallel_type": None,
        "worker_util_pct": None,
        "binlog_events_applied": None,
        "retried_transactions": None,
        # safety flags
        "read_only": None,
        "super_read_only": None,
        "sql_delay": None,
        "slave_skip_errors": None,
        "sql_skip_counter": None,
        "channel": None,
        # --- mongo replica set view (any role) ---
        "rs_members": [],
        "oplog_window_hours": None,
        "oplog_used_mb": None,
        "oplog_max_mb": None,
        "oplog_used_pct": None,
        "oplog_rate_ops": None,
        "repl_buffer_size_mb": None,
        "repl_buffer_count": None,
        "repl_buffer_used_pct": None,
        "executor_queued": None,
        "executor_unsignaled": None,
        "network_bytes_total": None,
        "network_getmores_num": None,
        "network_getmore_avg_ms": None,
        "apply_batches_num": None,
        "apply_ops_per_batch": None,
        "apply_avg_batch_ms": None,
        "wt_cache_used_pct": None,
        "wt_cache_used_gb": None,
        "wt_cache_max_gb": None,
        "wt_pages_evicted": None,
        "wt_dirty_pct": None,
        # --- engine-specific extras: [{label, value, warn}] ---
        "extras": [],
    }


# ----------------------------------------------------------------------
# MySQL / MariaDB
# ----------------------------------------------------------------------

def check_mysql_replication(server, connect_timeout: int, query_timeout: int) -> dict:
    import pymysql
    from app.models.server import DatabaseType, ServerRole

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    is_mariadb = server.db_type == DatabaseType.MARIADB
    try:
        with audited_connection(server, server.db_type.value, "replication_check"):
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
            if server.role in (ServerRole.PRIMARY, ServerRole.MASTER):
                result["view"] = "primary"
                _fill_mysql_primary_view(cur, result, is_mariadb)
            else:
                result["view"] = "replica"
                _fill_mysql_replica_view(cur, result, is_mariadb)

        result["connected"] = True
        result["status"] = _mysql_status(result)
        if not result["message"]:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("MySQL replication check failed for server id=%s: %s", server.id, exc)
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


def _fill_mysql_primary_view(cur, result: dict, is_mariadb: bool = False) -> None:
    """Binlog position + list of currently connected replicas, as seen from a primary.

    Engine-aware command selection (Phase C1 fix): MariaDB has never, at
    any released version, implemented MySQL 8.0.22's renamed
    `SHOW BINARY LOG STATUS` / `SHOW REPLICAS` commands -- it only ever
    supports the legacy `SHOW MASTER STATUS` / `SHOW SLAVE HOSTS` syntax
    for these two, regardless of version. For a MariaDB server we go
    straight to the legacy syntax instead of trying-then-falling-back,
    so a real MariaDB server never sees the unsupported new syntax at
    all.

    For MySQL, the try-new-then-fall-back-to-legacy shape is preserved
    for older MySQL (< 8.0.22) servers -- but the except clause now also
    catches ProgrammingError, not just OperationalError. This matters: a
    MySQL/MariaDB syntax error (error 1064, "you have an error in your
    SQL syntax") is raised by pymysql as ProgrammingError, a SIBLING of
    OperationalError under DatabaseError, not a subclass (confirmed
    directly against pymysql's own error_map) -- `except
    OperationalError` alone never catches it. This was the actual root
    cause of the original MariaDB bug: the fallback never fired because
    the exception type it was watching for was never the one actually
    raised.
    """
    import pymysql

    if is_mariadb:
        cur.execute("SHOW MASTER STATUS")
        row = cur.fetchone()
    else:
        try:
            cur.execute("SHOW BINARY LOG STATUS")
            row = cur.fetchone()
        except (pymysql.err.OperationalError, pymysql.err.ProgrammingError):
            cur.execute("SHOW MASTER STATUS")
            row = cur.fetchone()
    if row:
        result["binlog_file"] = row.get("File")
        result["binlog_position"] = row.get("Position")

    if is_mariadb:
        cur.execute("SHOW SLAVE HOSTS")
        rows = cur.fetchall()
    else:
        try:
            cur.execute("SHOW REPLICAS")
            rows = cur.fetchall()
        except (pymysql.err.OperationalError, pymysql.err.ProgrammingError):
            cur.execute("SHOW SLAVE HOSTS")
            rows = cur.fetchall()

    for row in rows or []:
        result["connected_replicas"].append(
            {
                "host": row.get("Host") or row.get("host"),
                "server_id": row.get("Server_id") or row.get("server_id"),
                "port": row.get("Port") or row.get("port"),
            }
        )

    # ── Primary-side extras a DBA checks daily ─────────────────────
    def _var(name):
        cur.execute("SHOW VARIABLES LIKE %s", (name,))
        r = cur.fetchone()
        return r["Value"] if r else None

    gtid_mode      = _var("gtid_mode")
    binlog_format  = _var("binlog_format")
    expire_seconds = _var("binlog_expire_logs_seconds")
    retention_days = None
    if expire_seconds and str(expire_seconds).isdigit():
        retention_days = round(int(expire_seconds) / 86400, 1)
    else:
        legacy = _var("expire_logs_days")
        if legacy and str(legacy).isdigit():
            retention_days = float(legacy)

    binlog_count = None
    binlog_total_gb = None
    try:
        cur.execute("SHOW BINARY LOGS")
        logs = cur.fetchall()
        binlog_count = len(logs)
        total = sum(int(l.get("File_size", 0)) for l in logs)
        binlog_total_gb = round(total / 1073741824, 2)
    except Exception:  # noqa: BLE001 — needs REPLICATION CLIENT
        pass

    semi_sync = None
    try:
        cur.execute("SHOW GLOBAL STATUS LIKE 'Rpl_semi_sync_%_status'")
        for r in cur.fetchall():
            if "master" in r["Variable_name"] or "source" in r["Variable_name"]:
                semi_sync = r["Value"]
    except Exception:  # noqa: BLE001
        pass

    result["extras"] = [
        {"label": "GTID mode", "value": gtid_mode or "—",
         "warn": gtid_mode not in ("ON", None)},
        {"label": "Binlog format", "value": binlog_format or "—",
         "warn": binlog_format == "STATEMENT"},
        {"label": "Binlog retention", "value": f"{retention_days} days" if retention_days else "—",
         "warn": bool(retention_days is not None and retention_days < 3)},
        {"label": "Binlogs on disk",
         "value": f"{binlog_count} files / {binlog_total_gb} GB" if binlog_count is not None else "—",
         "warn": bool(binlog_total_gb and binlog_total_gb > 100)},
        {"label": "Semi-sync", "value": semi_sync or "OFF/not installed", "warn": False},
    ]


def _fill_mysql_replica_view(cur, result: dict, is_mariadb: bool = False) -> None:
    """Full replica view: threads, positions, GTID, parallel workers, safety flags.

    Engine-aware command selection (Phase C1 fix, see
    _fill_mysql_primary_view()'s docstring for the confirmed root-cause
    detail on why ProgrammingError must be caught here too).

    MariaDB 10.5.1+ does support `SHOW REPLICA STATUS` as an alias for
    `SHOW SLAVE STATUS` (part of MariaDB's own, separate replica-
    terminology initiative) -- but rather than depend on pinpointing the
    exact MariaDB version boundary without a live server to verify
    against (explicitly out of scope for this fix per the "do not
    execute any changes against customer databases" restriction), this
    always uses `SHOW SLAVE STATUS` for MariaDB: it is guaranteed to
    work, unchanged, on every MariaDB version ever released, with
    identical column names across all of them. The existing dual-key
    lookups below (e.g. `row.get("Source_Host") or
    row.get("Master_Host")`) already handle whichever naming scheme the
    server actually returns, so this choice costs nothing in coverage.
    """
    import pymysql

    if is_mariadb:
        cur.execute("SHOW SLAVE STATUS")
        row = cur.fetchone()
    else:
        try:
            cur.execute("SHOW REPLICA STATUS")
            row = cur.fetchone()
        except (pymysql.err.OperationalError, pymysql.err.ProgrammingError):
            cur.execute("SHOW SLAVE STATUS")
            row = cur.fetchone()

    if not row:
        result["message"] = "No replication source configured on this server."
        return

    result["source_host"] = row.get("Source_Host") or row.get("Master_Host")
    result["source_port"] = row.get("Source_Port") or row.get("Master_Port")

    # `or` is wrong here: Seconds_Behind_Master == 0 (fully caught up --
    # the single most common healthy value) is falsy in Python, so
    # `0 or row.get("Seconds_Behind_Source")` silently discards the real
    # 0 and falls through to the (usually absent) second key, turning
    # lag_seconds into None -- which _mysql_status() below then reports
    # as "warning" for a perfectly healthy, fully-synced replica. Found
    # via test_mariadb_replica_view_never_attempts_mysql_only_syntax
    # while fixing the Phase C1 MariaDB bug; fixed here since it directly
    # affects replication health evaluation (preserve/improve requirement).
    lag = row.get("Seconds_Behind_Master")
    if lag is None:
        lag = row.get("Seconds_Behind_Source")
    result["lag_seconds"] = int(lag) if lag is not None else None

    result["io_running"]     = row.get("Replica_IO_Running")  or row.get("Slave_IO_Running")
    result["sql_running"]    = row.get("Replica_SQL_Running") or row.get("Slave_SQL_Running")
    result["last_io_error"]  = row.get("Last_IO_Error")  or None
    result["last_sql_error"] = row.get("Last_SQL_Error") or None

    # ── Binlog positions ────────────────────────────────────────────
    read_file  = row.get("Master_Log_File")        or row.get("Source_Log_File")
    read_pos   = row.get("Read_Master_Log_Pos")    or row.get("Read_Source_Log_Pos")
    exec_file  = row.get("Relay_Master_Log_File")  or row.get("Relay_Source_Log_File")
    exec_pos   = row.get("Exec_Master_Log_Pos")    or row.get("Exec_Source_Log_Pos")
    relay_file = row.get("Relay_Log_File")
    relay_pos  = row.get("Relay_Log_Pos")
    relay_space = row.get("Relay_Log_Space")

    result["master_log_file"]       = read_file
    result["read_master_log_pos"]   = int(read_pos)   if read_pos   else None
    result["relay_master_log_file"] = exec_file
    result["exec_master_log_pos"]   = int(exec_pos)   if exec_pos   else None
    result["relay_log_file"]        = relay_file
    result["relay_log_pos"]         = int(relay_pos)  if relay_pos  else None
    result["relay_log_space"]       = round(int(relay_space) / 1048576, 1) if relay_space else None

    same_file = (read_file and exec_file and read_file == exec_file)
    result["apply_backlog_same_file"] = same_file
    if same_file and read_pos is not None and exec_pos is not None:
        result["apply_backlog_bytes"] = int(read_pos) - int(exec_pos)

    # ── GTID ────────────────────────────────────────────────────────
    retrieved = row.get("Retrieved_Gtid_Set")
    executed  = row.get("Executed_Gtid_Set")
    result["retrieved_gtid_set"] = retrieved or None
    result["executed_gtid_set"]  = executed  or None
    if retrieved is not None and executed is not None:
        result["gtid_in_sync"] = retrieved.strip() == executed.strip()

    # ── Variables ────────────────────────────────────────────────────
    def _var(name):
        try:
            cur.execute("SHOW VARIABLES LIKE %s", (name,))
            r = cur.fetchone()
            return r["Value"] if r else None
        except Exception:  # noqa: BLE001
            return None

    def _status(name):
        try:
            cur.execute("SHOW GLOBAL STATUS LIKE %s", (name,))
            r = cur.fetchone()
            return r["Value"] if r else None
        except Exception:  # noqa: BLE001
            return None

    result["gtid_mode"]        = _var("gtid_mode")
    result["read_only"]        = _var("read_only")
    result["super_read_only"]  = _var("super_read_only")
    result["slave_skip_errors"]= _var("slave_skip_errors") or _var("replica_skip_errors")
    result["parallel_workers"] = _var("slave_parallel_workers") or _var("replica_parallel_workers")
    result["parallel_type"]    = _var("slave_parallel_type") or _var("replica_parallel_type")
    result["sql_delay"]        = int(row.get("SQL_Delay") or 0)
    result["channel"]          = row.get("Channel_Name") or None

    # Skip counter
    sc = _status("Slave_skipped_queries") or _status("Replica_skipped_queries")
    result["sql_skip_counter"] = int(sc) if sc else 0

    # Binlog events applied — from performance_schema if available
    try:
        cur.execute(
            "SELECT VARIABLE_VALUE FROM performance_schema.global_status "
            "WHERE VARIABLE_NAME = 'Slave_rows_event_count' "
            "OR VARIABLE_NAME = 'Replica_rows_event_count' LIMIT 1"
        )
        r = cur.fetchone()
        if r:
            result["binlog_events_applied"] = int(r["VARIABLE_VALUE"] or 0)
    except Exception:  # noqa: BLE001
        pass

    rt = _status("Slave_retried_transactions") or _status("Replica_retried_transactions")
    result["retried_transactions"] = int(rt) if rt else 0

    # Worker utilisation estimate (P_S if available)
    try:
        workers = int(result["parallel_workers"] or 0)
        if workers > 0:
            cur.execute(
                "SELECT COUNT(*) AS busy FROM performance_schema.replication_applier_status "
                "WHERE service_state = 'ON'"
            )
            r = cur.fetchone()
            busy = int(r["busy"] or 0) if r else 0
            result["worker_util_pct"] = round(busy / workers * 100)
    except Exception:  # noqa: BLE001
        pass

    writable = result["read_only"] == "OFF"
    if writable:
        result["message"] = "Replica is WRITABLE (read_only=OFF) — data drift risk"

    # Keep extras for the legacy JS renderer (brief list)
    backlog_val = f"{result['apply_backlog_bytes']:,} bytes" if result.get("apply_backlog_bytes") is not None else (
        "different binlog file" if not same_file and read_file else "0 bytes")
    result["extras"] = [
        {"label": "Apply backlog",   "value": backlog_val,
         "warn": bool(result.get("apply_backlog_bytes") and result["apply_backlog_bytes"] > 10_000_000)},
        {"label": "Relay log space", "value": f"{result['relay_log_space']} MB" if result.get("relay_log_space") else "—",
         "warn": bool(result.get("relay_log_space") and result["relay_log_space"] > 1024)},
        {"label": "GTID mode",       "value": result.get("gtid_mode") or "—", "warn": False},
        {"label": "read_only",       "value": result.get("read_only") or "—", "warn": writable},
        {"label": "super_read_only", "value": result.get("super_read_only") or "—", "warn": False},
    ]


def _mysql_status(result: dict) -> str:
    if result["view"] == "primary":
        return "ok"  # a primary with no connected replicas isn't itself unhealthy

    if result["last_io_error"] or result["last_sql_error"]:
        return "critical"
    if result["io_running"] == "No" or result["sql_running"] == "No":
        return "critical"
    if result["lag_seconds"] is None:
        return "warning"
    if result["lag_seconds"] >= 300:
        return "critical"
    if result["lag_seconds"] >= 60:
        return "warning"
    return "ok"


# ----------------------------------------------------------------------
# PostgreSQL
# ----------------------------------------------------------------------

def check_postgresql_replication(server, connect_timeout: int, query_timeout: int) -> dict:
    import psycopg2
    import psycopg2.extras
    from app.models.server import ServerRole

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "replication_check"):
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
            if server.role in (ServerRole.PRIMARY, ServerRole.MASTER):
                result["view"] = "primary"
                cur.execute(
                    "SELECT client_addr, state, sync_state, "
                    "EXTRACT(EPOCH FROM replay_lag)::int AS replay_lag_seconds "
                    "FROM pg_stat_replication"
                )
                for row in cur.fetchall():
                    result["connected_replicas"].append(
                        {
                            "host": row["client_addr"] or "unix socket",
                            "state": row["state"],
                            "lag_seconds": row["replay_lag_seconds"],
                        }
                    )

                # Replication slots — an INACTIVE slot retains WAL forever
                # and will eventually fill the disk. Classic silent killer.
                try:
                    cur.execute(
                        "SELECT slot_name, active, "
                        "pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) "
                        "AS retained_wal FROM pg_replication_slots"
                    )
                    slots = cur.fetchall()
                    inactive = [s for s in slots if not s["active"]]
                    result["extras"] = [
                        {"label": "Replication slots",
                         "value": f"{len(slots)} total, {len(inactive)} inactive",
                         "warn": len(inactive) > 0},
                    ]
                    for s in inactive:
                        result["extras"].append({
                            "label": f"Slot {s['slot_name']} (inactive)",
                            "value": f"retaining {s['retained_wal']} WAL",
                            "warn": True,
                        })
                except Exception:  # noqa: BLE001
                    pass
            else:
                result["view"] = "replica"
                cur.execute("SELECT pg_is_in_recovery()")
                in_recovery = cur.fetchone()[0]
                if not in_recovery:
                    result["message"] = "This server is not currently in recovery (not acting as a standby)."
                else:
                    cur.execute(
                        "SELECT EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp()))::int "
                        "AS lag_seconds"
                    )
                    row = cur.fetchone()
                    result["lag_seconds"] = row[0] if row else None

                    # Byte-level: received-but-not-yet-replayed WAL
                    try:
                        cur.execute(
                            "SELECT pg_size_pretty(pg_wal_lsn_diff("
                            "pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn())) AS replay_gap"
                        )
                        row = cur.fetchone()
                        if row:
                            result["extras"] = [
                                {"label": "Replay gap (received, not applied)",
                                 "value": row[0] or "0 bytes", "warn": False},
                            ]
                    except Exception:  # noqa: BLE001
                        pass

        result["connected"] = True
        result["status"] = _postgresql_status(result)
        if not result["message"]:
            result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("PostgreSQL replication check failed for server id=%s: %s", server.id, exc)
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


def _postgresql_status(result: dict) -> str:
    if result["view"] == "primary":
        return "ok"
    if result["lag_seconds"] is None:
        return "warning"
    if result["lag_seconds"] >= 300:
        return "critical"
    if result["lag_seconds"] >= 60:
        return "warning"
    return "ok"


# ----------------------------------------------------------------------
# MongoDB
# ----------------------------------------------------------------------

def check_mongodb_replication(server, connect_timeout: int, query_timeout: int) -> dict:
    """
    replSetGetStatus gives the whole replica set's member list regardless
    of which member you ask, so this is the same view for primary,
    secondary, hidden, or arbiter roles.
    """
    from pymongo import MongoClient

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    result["view"] = "replicaset"
    started = time.monotonic()
    client = None
    try:
        with audited_connection(server, "mongodb", "replication_check"):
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
            status_doc = client.admin.command("replSetGetStatus")
        ss          = client.admin.command("serverStatus")
        members     = status_doc.get("members", [])

        # ── Member config (priority / votes / hidden) ────────────────
        cfg_map = {}
        try:
            cfg = client.admin.command("replSetGetConfig")
            for cm in cfg.get("config", {}).get("members", []):
                cfg_map[cm.get("host")] = {
                    "priority": cm.get("priority"),
                    "votes": cm.get("votes"),
                    "hidden": cm.get("hidden", False),
                    "member_id": cm.get("_id"),
                }
        except Exception:  # noqa: BLE001
            pass

        primary_optime = None
        for m in members:
            if m.get("stateStr") == "PRIMARY":
                primary_optime = m.get("optimeDate")

        for m in members:
            lag_seconds = None
            optime = m.get("optimeDate")
            if primary_optime and optime and m.get("stateStr") not in ("PRIMARY", "ARBITER"):
                lag_seconds = max(0, int((primary_optime - optime).total_seconds()))

            cfg_m = cfg_map.get(m.get("name"), {})
            uptime = m.get("uptime")
            result["rs_members"].append({
                "name":          m.get("name"),
                "state":         m.get("stateStr"),
                "health":        "Yes" if m.get("health") == 1 else "No",
                "lag_seconds":   lag_seconds,
                "is_self":       m.get("self", False),
                "ping_ms":       m.get("pingMs"),
                "uptime_days":   round(uptime / 86400, 1) if uptime else None,
                "sync_source":   m.get("syncSourceHost") or "",
                "priority":      cfg_m.get("priority"),
                "votes":         cfg_m.get("votes"),
                "hidden":        cfg_m.get("hidden", False),
                "member_id":     cfg_m.get("member_id"),
                "heartbeat_msg": m.get("lastHeartbeatMessage") or "",
            })

        # ── Oplog window ─────────────────────────────────────────────
        try:
            local   = client["local"]
            first_e = local["oplog.rs"].find_one(sort=[("$natural", 1)])
            last_e  = local["oplog.rs"].find_one(sort=[("$natural", -1)])
            if first_e and last_e:
                window_sec = last_e["ts"].time - first_e["ts"].time
                result["oplog_window_hours"] = round(window_sec / 3600, 1)
            cstats = client["local"].command("collStats", "oplog.rs")
            result["oplog_used_mb"] = round(cstats.get("size", 0)    / 1048576)
            result["oplog_max_mb"]  = round(cstats.get("maxSize", 0) / 1048576)
            if result["oplog_max_mb"] and result["oplog_max_mb"] > 0:
                result["oplog_used_pct"] = round(result["oplog_used_mb"] / result["oplog_max_mb"] * 100, 1)
        except Exception:  # noqa: BLE001
            pass

        # ── Oplog write rate ─────────────────────────────────────────
        try:
            opc = ss.get("opcounters", {})
            uptime_sec = ss.get("uptime", 1) or 1
            total_ops  = sum(int(opc.get(k, 0)) for k in ("query","insert","update","delete","command","getmore"))
            result["oplog_rate_ops"] = round(total_ops / uptime_sec, 0)
        except Exception:  # noqa: BLE001
            pass

        # ── Replication buffer ────────────────────────────────────────
        try:
            buf = ss.get("repl", {}).get("buffer", {})
            size_bytes  = buf.get("sizeBytes", 0) or 0
            count       = buf.get("count", 0) or 0
            used_bytes  = buf.get("used", {}).get("bytes", 0) if isinstance(buf.get("used"), dict) else 0
            result["repl_buffer_size_mb"]    = round(size_bytes / 1048576, 1)
            result["repl_buffer_count"]      = count
            if size_bytes > 0 and used_bytes:
                result["repl_buffer_used_pct"] = round(used_bytes / size_bytes * 100, 1)
        except Exception:  # noqa: BLE001
            pass

        # ── Replication executor ──────────────────────────────────────
        try:
            exe = ss.get("repl", {}).get("executor", {})
            result["executor_queued"]     = exe.get("queues", {}).get("networkInProgress", 0)
            result["executor_unsignaled"] = exe.get("unsignaledEvents", 0)
        except Exception:  # noqa: BLE001
            pass

        # ── Network / getmore ─────────────────────────────────────────
        try:
            net = ss.get("repl", {}).get("network", {})
            result["network_bytes_total"]   = net.get("bytes", 0)
            gm  = net.get("getmores", {})
            num = gm.get("num", 0) or 0
            ms  = gm.get("totalMillis", 0) or 0
            result["network_getmores_num"]  = num
            result["network_getmore_avg_ms"] = round(ms / num, 1) if num > 0 else 0
        except Exception:  # noqa: BLE001
            pass

        # ── Apply rate ────────────────────────────────────────────────
        try:
            ab     = ss.get("metrics", {}).get("repl", {}).get("apply", {}).get("batches", {})
            num_b  = ab.get("num", 0) or 0
            total_ms = ab.get("totalMillis", 0) or 0
            total_ops_applied = ss.get("metrics", {}).get("repl", {}).get("apply", {}).get("ops", 0) or 0
            result["apply_batches_num"]    = num_b
            result["apply_avg_batch_ms"]   = round(total_ms / num_b, 1) if num_b > 0 else 0
            result["apply_ops_per_batch"]  = round(total_ops_applied / num_b) if num_b > 0 else 0
        except Exception:  # noqa: BLE001
            pass

        # ── WiredTiger cache ──────────────────────────────────────────
        try:
            wt    = ss.get("wiredTiger", {}).get("cache", {})
            used  = wt.get("bytes currently in the cache", 0) or 0
            maxb  = wt.get("maximum bytes configured", 0) or 0
            evict = wt.get("pages evicted by application threads", 0) or 0
            dirty = wt.get("tracked dirty bytes in the cache", 0) or 0
            result["wt_cache_used_gb"]    = round(used / 1073741824, 1)
            result["wt_cache_max_gb"]     = round(maxb / 1073741824, 1)
            result["wt_cache_used_pct"]   = round(used / maxb * 100, 1) if maxb > 0 else None
            result["wt_pages_evicted"]    = evict
            result["wt_dirty_pct"]        = round(dirty / used * 100, 1) if used > 0 else 0
        except Exception:  # noqa: BLE001
            pass

        # ── extras (legacy short list) ────────────────────────────────
        result["extras"] = []
        if result.get("oplog_window_hours") is not None:
            result["extras"].append({
                "label": "Oplog window",
                "value": f"{result['oplog_window_hours']} hours",
                "warn": result["oplog_window_hours"] < 24,
            })
        if result.get("oplog_used_mb") is not None:
            result["extras"].append({
                "label": "Oplog used / max",
                "value": f"{result['oplog_used_mb']:,} / {result['oplog_max_mb']:,} MB",
                "warn": False,
            })
        if result.get("wt_cache_used_pct") is not None:
            result["extras"].append({
                "label": "WT cache used",
                "value": f"{result['wt_cache_used_pct']}%",
                "warn": result["wt_cache_used_pct"] > 85,
            })

        result["connected"] = True
        result["status"] = _mongo_status(result)
        if not result["message"]:
            result["message"] = "Reachable"

    except Exception as exc:  # noqa: BLE001
        logger.warning("MongoDB replication check failed for server id=%s: %s", server.id, exc)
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



def _mongo_status(result: dict) -> str:
    members = result.get("rs_members", [])
    if not members:
        return "warning"
    # Any unhealthy member
    for m in members:
        if m.get("health") == "No":
            return "critical"
    # Max lag across secondaries
    lags = [m["lag_seconds"] for m in members
            if m.get("lag_seconds") is not None and m.get("state") == "SECONDARY"]
    if lags:
        worst = max(lags)
        if worst >= 300:
            return "critical"
        if worst >= 30:
            return "warning"
    # Oplog window
    w = result.get("oplog_window_hours")
    if w is not None and w < 4:
        return "critical"
    if w is not None and w < 24:
        return "warning"
    return "ok"


def check_replication(server, connect_timeout: int, query_timeout: int) -> dict:
    from app.models.server import DatabaseType
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        return check_mysql_replication(server, connect_timeout, query_timeout)
    if server.db_type == DatabaseType.POSTGRESQL:
        return check_postgresql_replication(server, connect_timeout, query_timeout)
    if server.db_type == DatabaseType.MONGODB:
        return check_mongodb_replication(server, connect_timeout, query_timeout)
    return {"status": "unknown", "message": f"Unsupported engine: {server.db_type}",
            "connected": False, "view": None, "extras": [], "rs_members": []}
