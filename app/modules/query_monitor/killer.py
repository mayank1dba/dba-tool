"""
Kill operations.

Two kill modes for every engine:
  soft  — cancel the current query but keep the connection alive.
          Preferred for application connection pools since the pool
          can reuse the connection for new queries.
  hard  — terminate the connection entirely. Use when soft fails or
          when you want to force a reconnect (e.g. stuck transactions).

MySQL:  soft = KILL QUERY <id>    hard = KILL <id>
PG:     soft = pg_cancel_backend  hard = pg_terminate_backend
MongoDB: only one mode — killOp(opid)

Bulk kill (MySQL/MariaDB only) runs individual KILL statements in a
loop rather than a single multi-kill statement, so each kill is
independent and a failure on one doesn't prevent the others.
"""

import logging

logger = logging.getLogger(__name__)


class KillError(Exception):
    pass


def _connect_mysql(server, connect_timeout, query_timeout):
    import pymysql
    from app.services.db_connection_audit import audited_connection
    # Shared helper -- used by both _kill_mysql (single kill) and
    # bulk_kill_mysql below -- instrumented exactly here, once, so
    # neither caller needs its own wiring and neither can double-record.
    with audited_connection(server, server.db_type.value, "query_kill"):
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


def kill_single(server, thread_id, kill_mode: str,
                connect_timeout: int, query_timeout: int) -> dict:
    """
    Kill one query or connection.
    kill_mode: 'soft' (query only) or 'hard' (connection)
    Returns {ok, message, thread_id, mode}
    """
    from app.models.server import DatabaseType

    result = {"ok": False, "message": "", "thread_id": thread_id, "mode": kill_mode}

    try:
        if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
            result.update(_kill_mysql(server, thread_id, kill_mode, connect_timeout, query_timeout))

        elif server.db_type == DatabaseType.POSTGRESQL:
            result.update(_kill_postgresql(server, thread_id, kill_mode, connect_timeout, query_timeout))

        elif server.db_type == DatabaseType.MONGODB:
            result.update(_kill_mongodb(server, thread_id, connect_timeout, query_timeout))

        else:
            result["message"] = f"Kill not supported for {server.db_type}"

    except Exception as exc:  # noqa: BLE001
        logger.warning("Kill failed for server id=%s thread %s: %s", server.id, thread_id, exc)
        result["message"] = str(exc)

    return result


def _kill_mysql(server, thread_id, kill_mode, connect_timeout, query_timeout) -> dict:
    conn = None
    try:
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        with conn.cursor() as cur:
            if kill_mode == "soft":
                cur.execute(f"KILL QUERY {int(thread_id)}")
                return {"ok": True, "message": f"Query {thread_id} killed (connection kept alive)"}
            else:
                cur.execute(f"KILL {int(thread_id)}")
                return {"ok": True, "message": f"Connection {thread_id} terminated"}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _kill_postgresql(server, pid, kill_mode, connect_timeout, query_timeout) -> dict:
    import psycopg2
    from app.services.db_connection_audit import audited_connection

    conn = None
    try:
        with audited_connection(server, "postgresql", "query_kill"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password,
                dbname="postgres",
                connect_timeout=connect_timeout,
            )
        conn.autocommit = True
        with conn.cursor() as cur:
            if kill_mode == "soft":
                cur.execute("SELECT pg_cancel_backend(%s)", (int(pid),))
                success = cur.fetchone()[0]
                return {
                    "ok": success,
                    "message": f"Query {pid} cancelled" if success else f"Process {pid} not found or already finished",
                }
            else:
                cur.execute("SELECT pg_terminate_backend(%s)", (int(pid),))
                success = cur.fetchone()[0]
                return {
                    "ok": success,
                    "message": f"Connection {pid} terminated" if success else f"Process {pid} not found",
                }
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _kill_mongodb(server, opid, connect_timeout, query_timeout) -> dict:
    from pymongo import MongoClient
    from app.services.db_connection_audit import audited_connection

    client = None
    try:
        # killOp itself is the confirming round-trip (MongoDB's killOp is
        # best-effort/no-op for a nonexistent opid -- it does not raise
        # for "not found," only for a real connection/auth problem), so
        # construction and the kill command are wrapped together.
        with audited_connection(server, "mongodb", "query_kill"):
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
            # opid can be int or "shard:int" format
            try:
                opid_val = int(opid)
            except (ValueError, TypeError):
                opid_val = opid

            client.admin.command("killOp", op=opid_val)
        return {"ok": True, "message": f"Operation {opid} killed"}
    finally:
        if client:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def bulk_kill_mysql(server, thread_ids: list,
                    connect_timeout: int, query_timeout: int,
                    kill_mode: str = "soft") -> dict:
    """
    Kill a list of MySQL thread IDs. Returns a summary of results.
    thread_ids is expected to come from a prior preview_bulk_kill call
    so the DBA has already reviewed what will be killed.
    """
    conn = None
    killed = []
    failed = []
    try:
        conn = _connect_mysql(server, connect_timeout, query_timeout)
        with conn.cursor() as cur:
            for tid in thread_ids:
                try:
                    if kill_mode == "soft":
                        cur.execute(f"KILL QUERY {int(tid)}")
                    else:
                        cur.execute(f"KILL {int(tid)}")
                    killed.append(tid)
                except Exception as exc:  # noqa: BLE001
                    failed.append({"id": tid, "error": str(exc)})

        return {
            "ok": True,
            "killed_count": len(killed),
            "failed_count": len(failed),
            "killed": killed,
            "failed": failed,
            "message": f"Killed {len(killed)} thread(s). {len(failed)} failed.",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc), "killed_count": 0, "failed_count": 0}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
