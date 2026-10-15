"""
Storage drill-down queries.

These back the dedicated detail pages (full database list, all tables in
one database, indexes for one table, columns for one table) reached via
the "View all" / "Indexes" / "Columns" buttons on the main Storage card.

Unlike checks.py (which always returns a single result dict and never
raises), these functions are called directly by routes.py for one-off
page renders and are allowed to raise - the route wraps them and renders
an error state in the template instead of crashing, since these are
on-demand pages a DBA explicitly navigated to, not a background check.
"""

from app.modules.storage.checks import MONGO_SYSTEM_DBS, MYSQL_SYSTEM_SCHEMAS
from app.modules.storage.checks import _get_coll_stats, _mongo_coll_frag


def _connect_mysql(server, connect_timeout, query_timeout):
    import pymysql
    from app.services.db_connection_audit import audited_connection

    with audited_connection(server, server.db_type.value, "storage_drilldown"):
        return pymysql.connect(
            host=server.hostname or server.ip_address,
            port=server.port,
            user=server.username,
            password=server.password,
            connect_timeout=connect_timeout,
            read_timeout=query_timeout,
            write_timeout=query_timeout,
            cursorclass=pymysql.cursors.DictCursor,
        )


def _connect_postgresql(server, connect_timeout, query_timeout):
    import psycopg2
    from app.services.db_connection_audit import audited_connection

    with audited_connection(server, "postgresql", "storage_drilldown"):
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
    return conn


def _connect_mongodb(server, connect_timeout, query_timeout):
    from pymongo import MongoClient
    from app.services.db_connection_audit import audited_connection

    # This shared helper has 3 different callers below, each running its
    # own first real operation afterward -- rather than duplicate the
    # "construct + wait for the caller's own first call" wrapping three
    # times, this adds ONE cheap, side-effect-free ping (not a second
    # connection -- the same already-open socket) right here, so success
    # is confirmed exactly once, centrally, before returning to ANY
    # caller. This does not change what any caller already does or
    # catches; it only moves the FIRST real round-trip a few lines
    # earlier than wherever it already implicitly happens today.
    with audited_connection(server, "mongodb", "storage_drilldown"):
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
    return client


# ----------------------------------------------------------------------
# Full database list (no LIMIT, unlike the summary check)
# ----------------------------------------------------------------------

def list_all_databases(server, connect_timeout: int, query_timeout: int) -> list:
    from app.models.server import DatabaseType

    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        try:
            placeholders = ", ".join(["%s"] * len(MYSQL_SYSTEM_SCHEMAS))
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT table_schema AS name,
                           ROUND(SUM(data_length + index_length) / 1024 / 1024, 2) AS size_mb,
                           COUNT(*) AS table_count
                    FROM information_schema.tables
                    WHERE table_schema NOT IN ({placeholders})
                    GROUP BY table_schema
                    ORDER BY size_mb DESC
                    """,
                    MYSQL_SYSTEM_SCHEMAS,
                )
                return [
                    {"name": r["name"], "size_mb": float(r["size_mb"] or 0), "table_count": r["table_count"]}
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    if server.db_type == DatabaseType.POSTGRESQL:
        conn = _connect_postgresql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT datname AS name, pg_database_size(datname) AS size_bytes
                    FROM pg_database
                    WHERE datistemplate = false
                    ORDER BY size_bytes DESC
                    """
                )
                return [
                    {"name": r[0], "size_mb": round(r[1] / 1024 / 1024, 2), "table_count": None}
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    if server.db_type == DatabaseType.MONGODB:
        client = _connect_mongodb(server, connect_timeout, query_timeout)
        try:
            names = [d for d in client.list_database_names() if d not in MONGO_SYSTEM_DBS]
            results = []
            for name in names:
                stats = client[name].command("dbStats")
                storage_bytes = stats.get("storageSize", 0)
                index_bytes = stats.get("indexSize", 0)
                results.append(
                    {
                        "name": name,
                        "size_mb": round((storage_bytes + index_bytes) / 1024 / 1024, 2),
                        "table_count": stats.get("collections"),
                    }
                )
            results.sort(key=lambda d: d["size_mb"], reverse=True)
            return results
        finally:
            client.close()

    return []


# ----------------------------------------------------------------------
# All tables/collections in one database
# ----------------------------------------------------------------------

def list_tables_in_database(server, db_name: str, connect_timeout: int, query_timeout: int) -> list:
    from app.models.server import DatabaseType

    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name AS table_name,
                           ROUND(data_length / 1024 / 1024, 2) AS data_mb,
                           ROUND(index_length / 1024 / 1024, 2) AS index_mb,
                           ROUND((data_length + index_length) / 1024 / 1024, 2) AS total_mb,
                           table_rows AS row_estimate,
                           engine AS engine,
                           ROUND(data_free / 1024 / 1024, 2) AS data_free_mb,
                           ROUND(
                               CASE WHEN (data_length + index_length + data_free) > 0
                               THEN data_free / (data_length + index_length + data_free) * 100
                               ELSE 0 END, 1
                           ) AS frag_pct
                    FROM information_schema.tables
                    WHERE table_schema = %s
                    ORDER BY (data_length + index_length) DESC
                    """,
                    (db_name,),
                )
                return [
                    {
                        "table": r["table_name"],
                        "data_mb": float(r["data_mb"] or 0),
                        "index_mb": float(r["index_mb"] or 0),
                        "total_mb": float(r["total_mb"] or 0),
                        "row_estimate": r["row_estimate"],
                        "engine": r["engine"],
                        "data_free_mb": float(r["data_free_mb"] or 0),
                        "frag_pct": float(r["frag_pct"] or 0),
                    }
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    if server.db_type == DatabaseType.POSTGRESQL:
        conn = _connect_postgresql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT relname AS table_name,
                           pg_relation_size(relid) AS data_bytes,
                           pg_indexes_size(relid) AS index_bytes,
                           pg_total_relation_size(relid) AS total_bytes,
                           n_live_tup AS row_estimate
                    FROM pg_catalog.pg_stat_user_tables
                    ORDER BY pg_total_relation_size(relid) DESC
                    """
                )
                return [
                    {
                        "table": r[0],
                        "data_mb": round(r[1] / 1024 / 1024, 2),
                        "index_mb": round(r[2] / 1024 / 1024, 2),
                        "total_mb": round(r[3] / 1024 / 1024, 2),
                        "row_estimate": r[4],
                        "engine": None,
                    }
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    if server.db_type == DatabaseType.MONGODB:
        client = _connect_mongodb(server, connect_timeout, query_timeout)
        try:
            database = client[db_name]
            results = []
            for coll_name in database.list_collection_names():
                stats = _get_coll_stats(database, coll_name)
                if not stats:
                    continue
                storage_bytes = stats.get("storageSize", 0)   # on-disk, compressed (OS level)
                logical_bytes = stats.get("size", 0)           # uncompressed dataSize
                index_bytes = stats.get("totalIndexSize", 0)
                frag_pct, data_free_mb = _mongo_coll_frag(stats)
                compression = None
                if storage_bytes > 0 and logical_bytes > 0:
                    compression = round(logical_bytes / storage_bytes, 1)
                results.append(
                    {
                        "table": coll_name,
                        "data_mb": round(storage_bytes / 1024 / 1024, 2),     # on-disk
                        "logical_mb": round(logical_bytes / 1024 / 1024, 2),  # uncompressed
                        "compression": compression,
                        "index_mb": round(index_bytes / 1024 / 1024, 2),
                        "total_mb": round((storage_bytes + index_bytes) / 1024 / 1024, 2),
                        "row_estimate": stats.get("count"),
                        "engine": None,
                        "frag_pct": frag_pct,
                        "data_free_mb": data_free_mb,
                    }
                )
            results.sort(key=lambda c: c["total_mb"], reverse=True)
            return results
        finally:
            client.close()

    return []


# ----------------------------------------------------------------------
# Indexes for one table/collection
# ----------------------------------------------------------------------

def list_indexes_for_table(server, db_name: str, table_name: str, connect_timeout: int, query_timeout: int) -> list:
    """
    Full index detail per engine:
      name, columns, unique, index_type, properties[], size_mb, cardinality,
      usage_ops, usage_method, unused (bool|None), drop_command.

    Usage detection:
      MySQL fallback chain — (1) performance_schema, (2) userstat
      INDEX_STATISTICS (Percona/MariaDB), (3) InnoDB buffer-pool heuristic
      ("likely unused", amber, never definitive).
      MongoDB — $indexStats (per-node counters since restart).
      PostgreSQL — pg_stat_user_indexes.idx_scan.
    PRIMARY/_id_ indexes are never flagged unused.
    """
    from app.models.server import DatabaseType

    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SHOW INDEX FROM `{db_name}`.`{table_name}`")
                rows = cur.fetchall()
                indexes = {}
                for r in rows:
                    name = r.get("Key_name")
                    indexes.setdefault(name, {
                        "name": name,
                        "unique": r.get("Non_unique") == 0,
                        "columns": [],
                        "cardinality": r.get("Cardinality"),
                        "index_type": r.get("Index_type"),
                        "properties": [],
                        "size_mb": None,
                        "usage_ops": None, "usage_method": None,
                        "write_ops": None, "writes_per_read": None,
                        "unused": None, "drop_command": None,
                    })
                    indexes[name]["columns"].append(r.get("Column_name"))

                # Per-index size from innodb_index_stats (pages * 16KB)
                try:
                    cur.execute(
                        "SELECT index_name, stat_value * @@innodb_page_size AS bytes "
                        "FROM mysql.innodb_index_stats "
                        "WHERE database_name=%s AND table_name=%s AND stat_name='size'",
                        (db_name, table_name),
                    )
                    for r in cur.fetchall():
                        n = r["index_name"]
                        if n in indexes:
                            indexes[n]["size_mb"] = round(float(r["bytes"]) / 1048576, 2)
                except Exception:  # noqa: BLE001 — no SELECT on mysql.*
                    pass

                # ── Usage: fallback chain ────────────────────────────
                usage = {}
                writes = {}   # write maintenance ops per index (P_S only)
                method = None
                # 1) performance_schema — fetch + write maintenance counters
                try:
                    cur.execute(
                        "SELECT index_name, count_fetch, "
                        "count_insert + count_update + count_delete AS write_ops "
                        "FROM performance_schema.table_io_waits_summary_by_index_usage "
                        "WHERE object_schema=%s AND object_name=%s "
                        "AND index_name IS NOT NULL",
                        (db_name, table_name),
                    )
                    rows2 = cur.fetchall()
                    if rows2:
                        u = {r["index_name"]: int(r["count_fetch"] or 0) for r in rows2}
                        w = {r["index_name"]: int(r["write_ops"] or 0) for r in rows2}
                        # Reliability guard: a live table with EVERY counter at
                        # zero (reads AND writes, incl. PRIMARY) means the
                        # table-I/O instruments/consumers are disabled — the
                        # data is frozen, not "all indexes unused". Discard and
                        # fall through to userstat / buffer-pool heuristic.
                        if sum(u.values()) + sum(w.values()) > 0:
                            usage, writes = u, w
                            method = "performance_schema"
                except Exception:  # noqa: BLE001
                    pass
                # 2) userstat INDEX_STATISTICS (Percona / MariaDB)
                if not method:
                    try:
                        cur.execute(
                            "SELECT index_name, rows_read FROM "
                            "information_schema.INDEX_STATISTICS "
                            "WHERE table_schema=%s AND table_name=%s",
                            (db_name, table_name),
                        )
                        rows2 = cur.fetchall()
                        # userstat only lists indexes that WERE used
                        usage = {r["index_name"]: int(r["rows_read"] or 0) for r in rows2}
                        for n in indexes:
                            usage.setdefault(n, 0)
                        method = "userstat"
                    except Exception:  # noqa: BLE001
                        pass
                # 3) buffer-pool heuristic — likely-unused only
                heuristic = False
                if not method:
                    try:
                        cur.execute(
                            "SELECT i.name AS index_name, "
                            "COALESCE(c.n_cached_pages, 0) AS pages "
                            "FROM information_schema.INNODB_INDEXES i "
                            "JOIN information_schema.INNODB_TABLES t ON t.table_id = i.table_id "
                            "LEFT JOIN information_schema.INNODB_CACHED_INDEXES c "
                            "  ON c.index_id = i.index_id "
                            "WHERE t.name = %s",
                            (f"{db_name}/{table_name}",),
                        )
                        rows2 = cur.fetchall()
                        if rows2:
                            usage = {r["index_name"]: int(r["pages"] or 0) for r in rows2}
                            method = "buffer-pool heuristic"
                            heuristic = True
                    except Exception:  # noqa: BLE001
                        pass

                for n, idx in indexes.items():
                    if method and n in usage:
                        idx["usage_ops"] = usage[n]
                        idx["usage_method"] = method
                        if n in writes:
                            idx["write_ops"] = writes[n]
                            idx["writes_per_read"] = (
                                round(writes[n] / usage[n]) if usage[n] > 0
                                else None  # infinite — pure cost
                            )
                        if n not in ("PRIMARY",):
                            idx["unused"] = usage[n] == 0
                            if heuristic and idx["unused"]:
                                idx["usage_method"] = "buffer-pool heuristic (likely)"
                            if idx["unused"]:
                                idx["drop_command"] = (
                                    f"ALTER TABLE `{db_name}`.`{table_name}` "
                                    f"DROP INDEX `{n}`;  -- verify over a full business cycle first"
                                )
                return list(indexes.values())
        finally:
            conn.close()

    if server.db_type == DatabaseType.POSTGRESQL:
        conn = _connect_postgresql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT i.indexname, i.indexdef,
                           s.idx_scan,
                           pg_relation_size(s.indexrelid) AS bytes
                    FROM pg_indexes i
                    LEFT JOIN pg_stat_user_indexes s
                      ON s.indexrelname = i.indexname AND s.relname = i.tablename
                    WHERE i.schemaname NOT IN ('pg_catalog', 'information_schema')
                      AND i.tablename = %s
                    """,
                    (table_name,),
                )
                out = []
                for r in cur.fetchall():
                    name, definition, idx_scan, size_bytes = r[0], r[1], r[2], r[3]
                    # index type: "... USING btree (cols)"
                    itype = None
                    if " USING " in definition:
                        itype = definition.split(" USING ", 1)[1].split(" ", 1)[0].split("(", 1)[0]
                    unused = None
                    drop_cmd = None
                    if idx_scan is not None and "pkey" not in name and "UNIQUE" not in definition:
                        unused = int(idx_scan) == 0
                        if unused:
                            drop_cmd = f'DROP INDEX "{name}";  -- verify over a full business cycle first'
                    out.append({
                        "name": name,
                        "unique": "UNIQUE" in definition,
                        "columns": [],
                        "definition": definition,
                        "index_type": itype,
                        "cardinality": None,
                        "properties": [],
                        "size_mb": round(size_bytes / 1048576, 2) if size_bytes else None,
                        "usage_ops": int(idx_scan) if idx_scan is not None else None,
                        "usage_method": "pg_stat_user_indexes" if idx_scan is not None else None,
                        "write_ops": None, "writes_per_read": None,
                        "unused": unused,
                        "drop_command": drop_cmd,
                    })
                return out
        finally:
            conn.close()

    if server.db_type == DatabaseType.MONGODB:
        client = _connect_mongodb(server, connect_timeout, query_timeout)
        try:
            coll = client[db_name][table_name]
            info = coll.index_information()

            # Per-index sizes from collStats
            index_sizes = {}
            try:
                cs = client[db_name].command("collStats", table_name)
                index_sizes = cs.get("indexSizes", {}) or {}
            except Exception:  # noqa: BLE001
                pass

            # Usage from $indexStats — per-node, since restart
            usage = {}
            since = {}
            try:
                for st in coll.aggregate([{"$indexStats": {}}]):
                    usage[st["name"]] = int(st.get("accesses", {}).get("ops", 0))
                    s = st.get("accesses", {}).get("since")
                    if s:
                        since[st["name"]] = s.strftime("%Y-%m-%d")
            except Exception:  # noqa: BLE001
                pass

            out = []
            for name, spec in info.items():
                key = spec.get("key", [])
                # index type from key values
                vals = [str(v) for _, v in key]
                if "hashed" in vals:
                    itype = "hashed"
                elif "text" in vals:
                    itype = "text"
                elif "2dsphere" in vals:
                    itype = "2dsphere"
                elif any(k[0].startswith("$**") or k[0].endswith("$**") for k in key):
                    itype = "wildcard"
                else:
                    itype = "regular"

                props = []
                if spec.get("expireAfterSeconds") is not None:
                    props.append(f"TTL {spec['expireAfterSeconds']}s")
                if spec.get("partialFilterExpression"):
                    props.append("partial")
                if spec.get("sparse"):
                    props.append("sparse")
                if spec.get("hidden"):
                    props.append("hidden")
                if spec.get("collation"):
                    props.append("collation")

                ops = usage.get(name)
                unused = None
                drop_cmd = None
                if ops is not None and name != "_id_":
                    unused = ops == 0
                    if unused:
                        drop_cmd = (f'db.getSiblingDB("{db_name}").{table_name}'
                                    f'.dropIndex("{name}")  // per-node stats — check primary too')

                method = None
                if ops is not None:
                    method = "$indexStats since " + since.get(name, "restart")

                out.append({
                    "name": name,
                    "unique": spec.get("unique", False),
                    "columns": [f"{k}:{v}" for k, v in key],
                    "index_type": itype,
                    "cardinality": None,
                    "properties": props,
                    "size_mb": round(index_sizes.get(name, 0) / 1048576, 2)
                               if name in index_sizes else None,
                    "usage_ops": ops,
                    "usage_method": method,
                    "write_ops": None, "writes_per_read": None,
                    "unused": unused,
                    "drop_command": drop_cmd,
                })
            return out
        finally:
            client.close()

    return []


# ----------------------------------------------------------------------
# Columns for one table (MySQL/PostgreSQL only - MongoDB is schemaless)
# ----------------------------------------------------------------------

def list_columns_for_table(server, db_name: str, table_name: str, connect_timeout: int, query_timeout: int) -> list:
    from app.models.server import DatabaseType

    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name AS column_name, column_type AS column_type,
                           is_nullable AS is_nullable, column_default AS column_default,
                           extra AS extra, column_key AS column_key
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    ORDER BY ordinal_position
                    """,
                    (db_name, table_name),
                )
                return [
                    {
                        "name": r["column_name"],
                        "type": r["column_type"],
                        "nullable": r["is_nullable"] == "YES",
                        "default": r["column_default"],
                        "extra": r["extra"],
                        "key": r["column_key"],
                    }
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    if server.db_type == DatabaseType.POSTGRESQL:
        conn = _connect_postgresql(server, connect_timeout, query_timeout)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name, data_type, is_nullable, column_default
                    FROM information_schema.columns
                    WHERE table_name = %s
                    ORDER BY ordinal_position
                    """,
                    (table_name,),
                )
                return [
                    {
                        "name": r[0],
                        "type": r[1],
                        "nullable": r[2] == "YES",
                        "default": r[3],
                        "extra": None,
                        "key": None,
                    }
                    for r in cur.fetchall()
                ]
        finally:
            conn.close()

    # MongoDB has no fixed schema/columns to enumerate.
    return []
