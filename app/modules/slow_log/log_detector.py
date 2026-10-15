"""
Log path auto-detection.

Detects the slow query log / MongoDB log path using the existing
DB connection - no SSH required for this step.

MySQL: SHOW VARIABLES returns the exact path configured in my.cnf.
MongoDB: getCmdLineOpts returns the startup arguments including --logpath.
"""

import logging

logger = logging.getLogger(__name__)


def detect_mysql_log_path(server, connect_timeout: int, query_timeout: int) -> dict:
    """
    Returns:
      {
        'log_path': str or None,
        'log_enabled': bool,
        'long_query_time': float,
        'log_queries_not_using_indexes': bool,
      }
    """
    import pymysql
    from app.services.db_connection_audit import audited_connection

    result = {
        "log_path": None,
        "log_enabled": False,
        "long_query_time": 1.0,
        "log_queries_not_using_indexes": False,
    }
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "slow_log_path_detection"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                connect_timeout=connect_timeout,
                read_timeout=query_timeout,
                cursorclass=pymysql.cursors.DictCursor,
            )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT variable_name AS name, variable_value AS value "
                "FROM performance_schema.global_variables "
                "WHERE variable_name IN ("
                "  'slow_query_log','slow_query_log_file',"
                "  'long_query_time','log_queries_not_using_indexes'"
                ")"
            )
            rows = {r["name"]: r["value"] for r in cur.fetchall()}

        result["log_enabled"] = rows.get("slow_query_log", "OFF") == "ON"
        result["log_path"] = rows.get("slow_query_log_file") or None
        result["log_queries_not_using_indexes"] = (
            rows.get("log_queries_not_using_indexes", "OFF") == "ON"
        )
        try:
            result["long_query_time"] = float(rows.get("long_query_time", 1.0))
        except (ValueError, TypeError):
            result["long_query_time"] = 1.0

    except Exception as exc:
        logger.warning("MySQL log path detection failed for server id=%s: %s", server.id, exc)
        result["error"] = str(exc)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    return result


def detect_mongodb_log_path(server, connect_timeout: int, query_timeout: int) -> dict:
    """
    Returns:
      {
        'log_path': str or None,
        'log_destination': 'file' | 'syslog' | None,
        'verbosity': int,
      }
    Uses db.adminCommand({getCmdLineOpts:1}) which returns parsed startup
    config including systemLog.path - the definitive log file location
    regardless of how mongod was started.
    """
    from pymongo import MongoClient
    from app.services.db_connection_audit import audited_connection

    result = {
        "log_path": None,
        "log_destination": None,
        "verbosity": 0,
        "error": None,
    }
    client = None
    try:
        # MongoClient(...) is lazy -- getCmdLineOpts is this function's own
        # pre-existing first real operation, which already serves as the
        # forcing call that confirms liveness; wrapped together with
        # construction, same pattern as every other Mongo site in this app.
        with audited_connection(server, "mongodb", "slow_log_path_detection"):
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
            opts = client.admin.command({"getCmdLineOpts": 1})
        parsed = opts.get("parsed", {})
        system_log = parsed.get("systemLog", {})

        result["log_destination"] = system_log.get("destination")
        result["log_path"] = system_log.get("path")
        result["verbosity"] = (
            parsed.get("systemLog", {}).get("verbosity", 0)
        )

        # Also check argv in case systemLog isn't populated (older config style)
        if not result["log_path"]:
            argv = opts.get("argv", [])
            for i, arg in enumerate(argv):
                if arg in ("--logpath", "--log-path") and i + 1 < len(argv):
                    result["log_path"] = argv[i + 1]
                    break

    except Exception as exc:
        logger.warning(
            "MongoDB log path detection failed for server id=%s: %s", server.id, exc
        )
        result["error"] = str(exc)
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    return result
