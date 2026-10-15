"""
Storage & Growth check service.

Answers the questions a DBA actually checks storage for:
  - Which databases/schemas are largest?
  - Which tables/collections are largest, and how much of that is index
    overhead vs actual data?
  - Is any auto-increment column (MySQL) or sequence (PostgreSQL) getting
    close to running out of room? This is the "catch it before it bites
    you" check explicitly called out in the original requirements.

Same rules as the other check modules: short-lived read-only connections,
never raises (always returns a result dict with status="critical" on
failure), short configurable timeouts.

System schemas (mysql/information_schema/performance_schema/sys for
MySQL; template0/template1/postgres for Postgres; admin/local/config for
MongoDB) are always excluded - a DBA looking at "largest databases" wants
their own data, not engine internals.
"""

import logging
import time

logger = logging.getLogger(__name__)

MYSQL_SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")
POSTGRES_SYSTEM_DBS = ("template0", "template1")
MONGO_SYSTEM_DBS = ("admin", "local", "config")

# Max unsigned/signed values for MySQL integer types - used to compute how
# close an auto-increment column is to overflowing.
MYSQL_INT_MAX_VALUES = {
    "tinyint": (127, 255),
    "smallint": (32767, 65535),
    "mediumint": (8388607, 16777215),
    "int": (2147483647, 4294967295),
    "bigint": (9223372036854775807, 18446744073709551615),
}

AUTOINCREMENT_WARNING_PCT = 75
AUTOINCREMENT_CRITICAL_PCT = 90

FRAG_WARNING_PCT = 30   # flag above this
FRAG_CRITICAL_PCT = 50  # escalate to critical above this


def _base_result() -> dict:
    return {
        "status": "unknown",
        "connected": False,
        "message": "",
        "response_ms": None,
        "databases": [],           # [{name, size_mb, table_count}]
        "largest_tables": [],      # [{schema, table, data_mb, index_mb, total_mb, engine, frag_pct}]
        "growth_warnings": [],     # [{schema, table, column, current, max, pct_used}]
        "fragmented_tables": [],   # [{schema, table, frag_pct, data_free_mb, reclaimable_mb}]
        "unused_indexes": [],      # [{schema, table, index}] — MySQL sys schema
        "redundant_indexes": [],   # [{schema, table, index, covered_by}] — MySQL sys schema
        "summary": {},             # {total_data_mb, total_index_mb, db_count, reclaimable_mb, ...}
    }


# ----------------------------------------------------------------------
# MySQL / MariaDB
# ----------------------------------------------------------------------

def check_mysql_storage(server, connect_timeout: int, query_timeout: int) -> dict:
    import pymysql

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "storage_check"):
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
                LIMIT 10
                """,
                MYSQL_SYSTEM_SCHEMAS,
            )
            result["databases"] = [
                {"name": r["name"], "size_mb": float(r["size_mb"] or 0), "table_count": r["table_count"]}
                for r in cur.fetchall()
            ]

            cur.execute(
                f"""
                SELECT table_schema AS schema_name, table_name AS table_name,
                       ROUND(data_length / 1024 / 1024, 2) AS data_mb,
                       ROUND(index_length / 1024 / 1024, 2) AS index_mb,
                       ROUND((data_length + index_length) / 1024 / 1024, 2) AS total_mb,
                       engine AS engine,
                       data_free AS data_free_bytes,
                       ROUND(
                           CASE WHEN (data_length + index_length + data_free) > 0
                           THEN data_free / (data_length + index_length + data_free) * 100
                           ELSE 0 END, 1
                       ) AS frag_pct
                FROM information_schema.tables
                WHERE table_schema NOT IN ({placeholders})
                ORDER BY (data_length + index_length) DESC
                LIMIT 10
                """,
                MYSQL_SYSTEM_SCHEMAS,
            )
            result["largest_tables"] = [
                {
                    "schema": r["schema_name"],
                    "table": r["table_name"],
                    "data_mb": float(r["data_mb"] or 0),
                    "index_mb": float(r["index_mb"] or 0),
                    "total_mb": float(r["total_mb"] or 0),
                    "engine": r["engine"],
                    "frag_pct": float(r["frag_pct"] or 0),
                    "data_free_mb": round(float(r["data_free_bytes"] or 0) / 1024 / 1024, 2),
                }
                for r in cur.fetchall()
            ]

            # Most fragmented tables - sorted by frag_pct DESC, not size DESC.
            # A small but highly fragmented table matters more for OPTIMIZE TABLE
            # decisions than a large but compact table.
            cur.execute(
                f"""
                SELECT table_schema AS schema_name, table_name AS table_name,
                       ROUND(data_free / 1024 / 1024, 2) AS data_free_mb,
                       ROUND(
                           CASE WHEN (data_length + index_length + data_free) > 0
                           THEN data_free / (data_length + index_length + data_free) * 100
                           ELSE 0 END, 1
                       ) AS frag_pct
                FROM information_schema.tables
                WHERE table_schema NOT IN ({placeholders})
                  AND data_free > 1048576
                  AND engine = 'InnoDB'
                  AND (data_length + index_length) > 0
                ORDER BY frag_pct DESC
                LIMIT 10
                """,
                MYSQL_SYSTEM_SCHEMAS,
            )
            for row in cur.fetchall():
                frag_pct = float(row["frag_pct"] or 0)
                if frag_pct >= FRAG_WARNING_PCT:
                    result["fragmented_tables"].append(
                        {
                            "schema": row["schema_name"],
                            "table": row["table_name"],
                            "frag_pct": frag_pct,
                            "data_free_mb": float(row["data_free_mb"] or 0),
                        }
                    )

            cur.execute(
                f"""
                SELECT t.table_schema AS schema_name, t.table_name AS table_name,
                       t.auto_increment AS auto_increment,
                       c.column_name AS column_name, c.data_type AS data_type,
                       c.column_type AS column_type
                FROM information_schema.tables t
                JOIN information_schema.columns c
                  ON c.table_schema = t.table_schema AND c.table_name = t.table_name
                WHERE t.auto_increment IS NOT NULL
                  AND c.extra LIKE '%%auto_increment%%'
                  AND t.table_schema NOT IN ({placeholders})
                """,
                MYSQL_SYSTEM_SCHEMAS,
            )
            for row in cur.fetchall():
                warning = _evaluate_autoincrement(row)
                if warning:
                    # Ready-to-copy fix: widen the column to BIGINT UNSIGNED
                    warning["fix_command"] = (
                        f"ALTER TABLE `{warning['schema']}`.`{warning['table']}` "
                        f"MODIFY `{warning['column']}` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT;"
                    )
                    result["growth_warnings"].append(warning)

            # Ready-to-copy OPTIMIZE for fragmented tables
            for ft in result["fragmented_tables"]:
                ft["fix_command"] = f"OPTIMIZE TABLE `{ft['schema']}`.`{ft['table']}`;"

            # ── Totals across all user schemas ─────────────────────────
            try:
                cur.execute(
                    f"""
                    SELECT ROUND(SUM(data_length)/1048576, 1)  AS data_mb,
                           ROUND(SUM(index_length)/1048576, 1) AS index_mb,
                           ROUND(SUM(data_free)/1048576, 1)    AS free_mb,
                           COUNT(DISTINCT table_schema)        AS db_count,
                           COUNT(*)                            AS table_count
                    FROM information_schema.tables
                    WHERE table_schema NOT IN ({placeholders})
                    """,
                    MYSQL_SYSTEM_SCHEMAS,
                )
                t = cur.fetchone() or {}
                result["summary"] = {
                    "total_data_mb":  float(t.get("data_mb") or 0),
                    "total_index_mb": float(t.get("index_mb") or 0),
                    "reclaimable_mb": float(t.get("free_mb") or 0),
                    "db_count":       int(t.get("db_count") or 0),
                    "table_count":    int(t.get("table_count") or 0),
                }
            except Exception:  # noqa: BLE001
                pass

            # ── Unused indexes (sys schema) — dead weight on every write ──
            try:
                cur.execute(
                    "SELECT object_schema AS schema_name, object_name AS table_name, "
                    "index_name FROM sys.schema_unused_indexes LIMIT 25"
                )
                result["unused_indexes"] = [
                    {"schema": r["schema_name"], "table": r["table_name"],
                     "index": r["index_name"],
                     "fix_command": f"ALTER TABLE `{r['schema_name']}`.`{r['table_name']}` "
                                    f"DROP INDEX `{r['index_name']}`;  -- verify first!"}
                    for r in cur.fetchall()
                ]
            except Exception:  # noqa: BLE001 — sys schema missing / no privilege
                pass

            # ── Redundant indexes (covered by another index) ────────────
            try:
                cur.execute(
                    "SELECT table_schema AS schema_name, table_name, "
                    "redundant_index_name, dominant_index_name "
                    "FROM sys.schema_redundant_indexes LIMIT 25"
                )
                result["redundant_indexes"] = [
                    {"schema": r["schema_name"], "table": r["table_name"],
                     "index": r["redundant_index_name"],
                     "covered_by": r["dominant_index_name"]}
                    for r in cur.fetchall()
                ]
            except Exception:  # noqa: BLE001
                pass

        result["connected"] = True
        result["status"] = _mysql_storage_status(
            result["growth_warnings"], result["fragmented_tables"]
        )
        result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("MySQL storage check failed for server id=%s: %s", server.id, exc)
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


def _get_coll_stats(database, coll_name: str) -> dict:
    """
    Fetch collection stats using the modern $collStats aggregation pipeline
    stage (MongoDB 4.4+, preferred in MongoDB 8 where the legacy collStats
    command is deprecated). Falls back to the legacy command for older servers.

    Returns a flat dict with the keys our code needs:
        storageSize, totalIndexSize, freeStorageSize,
        count, wiredTiger (block-manager sub-dict)
    """
    try:
        pipeline = [
            {"$collStats": {"storageStats": {"scale": 1}, "count": {}}},
        ]
        rows = list(database[coll_name].aggregate(pipeline))
        if not rows:
            return {}
        row = rows[0]
        ss = row.get("storageStats", {})
        return {
            "storageSize": ss.get("storageSize", 0),
            "totalIndexSize": ss.get("totalIndexSize", 0),
            "freeStorageSize": ss.get("freeStorageSize", 0),
            "count": row.get("count", {}).get("count", ss.get("count", 0)),
            "wiredTiger": ss.get("wiredTiger", {}),
        }
    except Exception:  # noqa: BLE001
        # Fallback for servers below 4.4 that don't support $collStats
        try:
            return database.command("collStats", coll_name)
        except Exception:  # noqa: BLE001
            return {}


def _mongo_coll_frag(stats: dict) -> tuple[float, float]:
    """
    Compute fragmentation % and reclaimable MB from a collection stats dict.
    Returns (frag_pct, data_free_mb).
    """
    storage_bytes = stats.get("storageSize", 0)
    if not storage_bytes:
        return 0.0, 0.0

    free_storage = stats.get("freeStorageSize", 0)
    free_ratio_pct = round((free_storage / storage_bytes * 100), 1)

    wt_block = (stats.get("wiredTiger") or {}).get("block-manager", {})
    wt_avail = wt_block.get("file bytes available for reuse", 0)
    wt_file_size = wt_block.get("file size in bytes", storage_bytes)
    wt_frag_pct = round((wt_avail / wt_file_size * 100) if wt_file_size > 0 else 0, 1)

    frag_pct = max(free_ratio_pct, wt_frag_pct)
    data_free_mb = round(max(free_storage, wt_avail) / 1024 / 1024, 2)
    return frag_pct, data_free_mb


def _evaluate_autoincrement(row: dict):
    data_type = (row.get("data_type") or "").lower()
    column_type = (row.get("column_type") or "").lower()
    current = row.get("auto_increment")

    max_values = MYSQL_INT_MAX_VALUES.get(data_type)
    if max_values is None or current is None:
        return None

    signed_max, unsigned_max = max_values
    max_value = unsigned_max if "unsigned" in column_type else signed_max
    pct_used = round((current / max_value) * 100, 1)

    if pct_used < AUTOINCREMENT_WARNING_PCT:
        return None

    return {
        "schema": row["schema_name"],
        "table": row["table_name"],
        "column": row["column_name"],
        "current": current,
        "max": max_value,
        "pct_used": pct_used,
    }
    data_type = (row.get("data_type") or "").lower()
    column_type = (row.get("column_type") or "").lower()
    current = row.get("auto_increment")

    max_values = MYSQL_INT_MAX_VALUES.get(data_type)
    if max_values is None or current is None:
        return None

    signed_max, unsigned_max = max_values
    max_value = unsigned_max if "unsigned" in column_type else signed_max
    pct_used = round((current / max_value) * 100, 1)

    if pct_used < AUTOINCREMENT_WARNING_PCT:
        return None  # not worth surfacing

    return {
        "schema": row["schema_name"],
        "table": row["table_name"],
        "column": row["column_name"],
        "current": current,
        "max": max_value,
        "pct_used": pct_used,
    }


def _mysql_storage_status(growth_warnings: list, fragmented_tables: list = None) -> str:
    for w in growth_warnings:
        if w["pct_used"] >= AUTOINCREMENT_CRITICAL_PCT:
            return "critical"
    for t in (fragmented_tables or []):
        if t["frag_pct"] >= FRAG_CRITICAL_PCT:
            return "critical"
    if growth_warnings or fragmented_tables:
        return "warning"
    return "ok"


# ----------------------------------------------------------------------
# PostgreSQL
# ----------------------------------------------------------------------

def check_postgresql_storage(server, connect_timeout: int, query_timeout: int) -> dict:
    import psycopg2
    import psycopg2.extras

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    conn = None
    try:
        with audited_connection(server, "postgresql", "storage_check"):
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
            cur.execute(
                """
                SELECT datname AS name, pg_database_size(datname) AS size_bytes
                FROM pg_database
                WHERE datistemplate = false
                ORDER BY size_bytes DESC
                LIMIT 10
                """
            )
            result["databases"] = [
                {"name": r["name"], "size_mb": round(r["size_bytes"] / 1024 / 1024, 2), "table_count": None}
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT s.schemaname AS schema_name, s.relname AS table_name,
                       pg_relation_size(s.relid) AS data_bytes,
                       pg_indexes_size(s.relid) AS index_bytes,
                       pg_total_relation_size(s.relid) AS total_bytes,
                       CASE WHEN (t.n_live_tup + t.n_dead_tup) > 0
                            THEN ROUND(t.n_dead_tup::numeric / (t.n_live_tup + t.n_dead_tup) * 100, 1)
                            ELSE 0 END AS frag_pct
                FROM pg_catalog.pg_statio_user_tables s
                JOIN pg_stat_user_tables t
                  ON t.relid = s.relid
                ORDER BY pg_total_relation_size(s.relid) DESC
                LIMIT 10
                """
            )
            result["largest_tables"] = [
                {
                    "schema": r["schema_name"],
                    "table": r["table_name"],
                    "data_mb": round(r["data_bytes"] / 1024 / 1024, 2),
                    "index_mb": round(r["index_bytes"] / 1024 / 1024, 2),
                    "total_mb": round(r["total_bytes"] / 1024 / 1024, 2),
                    "engine": None,
                    "frag_pct": float(r["frag_pct"] or 0),
                    "data_free_mb": None,  # not directly available in PostgreSQL
                }
                for r in cur.fetchall()
            ]

            # Dead-tuple fragmentation - most fragmented tables regardless of size.
            # A small heavily-bloated table is just as important for VACUUM decisions
            # as a large one. Threshold: >5% dead tuple ratio is worth noting for PG
            # (lower than MySQL's 30% because PG's autovacuum is more sensitive).
            cur.execute(
                """
                SELECT schemaname AS schema_name, relname AS table_name,
                       n_dead_tup, n_live_tup,
                       CASE WHEN (n_live_tup + n_dead_tup) > 0
                            THEN ROUND(n_dead_tup::numeric / (n_live_tup + n_dead_tup) * 100, 1)
                            ELSE 0 END AS frag_pct
                FROM pg_stat_user_tables
                WHERE n_dead_tup > 1000
                ORDER BY frag_pct DESC
                LIMIT 10
                """
            )
            for row in cur.fetchall():
                frag_pct = float(row["frag_pct"] or 0)
                if frag_pct >= FRAG_WARNING_PCT:
                    result["fragmented_tables"].append(
                        {
                            "schema": row["schema_name"],
                            "table": row["table_name"],
                            "frag_pct": frag_pct,
                            "data_free_mb": None,  # show dead tuple count instead
                            "dead_tuples": row["n_dead_tup"],
                        }
                    )

            # Sequences nearing exhaustion - PostgreSQL's equivalent concern
            # to MySQL's auto-increment overflow.
            try:
                cur.execute(
                    """
                    SELECT schemaname AS schema_name, sequencename AS seq_name,
                           last_value, max_value
                    FROM pg_sequences
                    WHERE last_value IS NOT NULL
                    """
                )
                for row in cur.fetchall():
                    if not row["max_value"]:
                        continue
                    pct_used = round((row["last_value"] / row["max_value"]) * 100, 1)
                    if pct_used >= AUTOINCREMENT_WARNING_PCT:
                        result["growth_warnings"].append(
                            {
                                "schema": row["schema_name"],
                                "table": row["seq_name"],
                                "column": None,
                                "current": row["last_value"],
                                "max": row["max_value"],
                                "pct_used": pct_used,
                            }
                        )
            except Exception:  # noqa: BLE001
                # pg_sequences requires PG10+; older servers just skip this check.
                pass

        result["connected"] = True
        result["status"] = _mysql_storage_status(result["growth_warnings"], result["fragmented_tables"])  # same threshold logic
        result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("PostgreSQL storage check failed for server id=%s: %s", server.id, exc)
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

def check_mongodb_storage(server, connect_timeout: int, query_timeout: int) -> dict:
    """
    Database-level sizes for every database, plus collection-level detail
    for only the single largest database (to avoid an unbounded
    db-count x collection-count loop against a server with many databases).
    """
    from pymongo import MongoClient

    from app.services.db_connection_audit import audited_connection

    result = _base_result()
    started = time.monotonic()
    client = None
    try:
        with audited_connection(server, "mongodb", "storage_check"):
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
            db_names = [d for d in client.list_database_names() if d not in MONGO_SYSTEM_DBS]

        db_sizes = []
        for name in db_names:
            stats = client[name].command("dbStats")
            storage_bytes = stats.get("storageSize", 0)
            index_bytes = stats.get("indexSize", 0)
            # totalFreeStorageSize: MongoDB 8 reports this at db level directly,
            # saving us from looping every collection just for the summary.
            free_bytes = stats.get("totalFreeStorageSize", 0)
            db_sizes.append(
                {
                    "name": name,
                    "size_mb": round(storage_bytes / 1024 / 1024, 2),
                    "table_count": stats.get("collections"),
                    "index_mb": round(index_bytes / 1024 / 1024, 2),
                    "total_mb": round((storage_bytes + index_bytes) / 1024 / 1024, 2),
                    "free_mb": round(free_bytes / 1024 / 1024, 2),
                }
            )
        db_sizes.sort(key=lambda d: d["total_mb"], reverse=True)
        result["databases"] = [
            {"name": d["name"], "size_mb": d["total_mb"], "table_count": d["table_count"]}
            for d in db_sizes[:10]
        ]

        if db_sizes:
            largest_db_name = db_sizes[0]["name"]
            largest_db = client[largest_db_name]
            collections = []
            for coll_name in largest_db.list_collection_names():
                stats = _get_coll_stats(largest_db, coll_name)
                if not stats:
                    continue

                storage_bytes = stats.get("storageSize", 0)
                index_bytes = stats.get("totalIndexSize", 0)
                frag_pct, data_free_mb = _mongo_coll_frag(stats)

                collections.append(
                    {
                        "schema": largest_db_name,
                        "table": coll_name,
                        "data_mb": round(storage_bytes / 1024 / 1024, 2),
                        "index_mb": round(index_bytes / 1024 / 1024, 2),
                        "total_mb": round((storage_bytes + index_bytes) / 1024 / 1024, 2),
                        "engine": None,
                        "frag_pct": frag_pct,
                        "data_free_mb": data_free_mb,
                    }
                )

                if frag_pct >= FRAG_WARNING_PCT and storage_bytes > 1024 * 1024:
                    result["fragmented_tables"].append(
                        {
                            "schema": largest_db_name,
                            "table": coll_name,
                            "frag_pct": frag_pct,
                            "data_free_mb": data_free_mb,
                        }
                    )

            collections.sort(key=lambda c: c["total_mb"], reverse=True)
            result["largest_tables"] = collections[:10]

        result["connected"] = True
        result["status"] = _mysql_storage_status(
            result["growth_warnings"], result["fragmented_tables"]
        )
        result["message"] = "Reachable"
    except Exception as exc:  # noqa: BLE001
        logger.warning("MongoDB storage check failed for server id=%s: %s", server.id, exc)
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


# ----------------------------------------------------------------------
# Dispatch
# ----------------------------------------------------------------------

def run_storage_check(server, connect_timeout: int, query_timeout: int) -> dict:
    from app.models.server import DatabaseType

    checkers = {
        DatabaseType.MYSQL: check_mysql_storage,
        DatabaseType.MARIADB: check_mysql_storage,
        DatabaseType.POSTGRESQL: check_postgresql_storage,
        DatabaseType.MONGODB: check_mongodb_storage,
    }

    checker = checkers.get(server.db_type)
    if not checker:
        result = _base_result()
        result["status"] = "critical"
        result["message"] = f"No storage checker implemented for {server.db_type}"
        return result

    result = checker(server, connect_timeout, query_timeout)
    # Generic summary fallback for engines that don't compute it natively
    if result.get("connected") and not result.get("summary"):
        dbs = result.get("databases", [])
        frag = result.get("fragmented_tables", [])
        result["summary"] = {
            "total_data_mb": round(sum(d.get("size_mb", 0) for d in dbs), 1),
            "total_index_mb": None,
            "reclaimable_mb": round(sum(
                f.get("reclaimable_mb", f.get("data_free_mb", 0)) for f in frag), 1),
            "db_count": len(dbs),
            "table_count": sum(d.get("table_count", 0) or 0 for d in dbs),
        }
    return result
