"""
Connection detail service — answers "where are my connections coming from?"

For each engine, opens one short-lived read-only connection and returns:
  total / internal / external counts
  series_wise — grouped by first 3 octets (e.g. "172.1.128": 9475)
  exact_ip    — per-IP counts, sorted desc
  by_user     — per DB user
  by_state    — per command/state (MySQL command, PG state, Mongo op/idle)
  by_app      — application name where the engine exposes it (PG, Mongo)
  self_ip     — this exact check's own connection, as the SERVER itself
                reports seeing it back (added for Client IP Connection
                Analysis Stage 1; see below) — None when it couldn't be
                determined. Purely additive: every key/value this
                function already returned is unchanged, existing callers
                (the Health -> Connections page/API) are unaffected.

"Internal" means: localhost / 127.0.0.1 / ::1 / unix socket / system users /
server-internal threads (Mongo ops without a client address). This is
NOT the same thing as self_ip below -- "internal" is a display-only
classification already shown on the existing page; self_ip is specifically
THIS check's own connection, which normally appears as any other external
row in exact_ip (it is not localhost from the server's point of view
unless the server and this app happen to share a host). self_ip is used
only by app/services/client_ip_capture.py to exclude this app's own
monitoring traffic from what gets persisted for the new Client IP
Connection Analysis feature -- the live counts/exact_ip list returned
here and shown on the existing page are deliberately left exactly as
they always were.

Self-identification asks each engine what IP IT sees for the current
connection (CONNECTION_ID()+processlist for MySQL/MariaDB,
pg_backend_pid()+pg_stat_activity for PostgreSQL, the official
"whatsmyuri" diagnostic command for MongoDB) rather than inspecting this
process's own local socket -- the server-reported value is exactly what
will appear in exact_ip, so matching against it is correct regardless of
NAT or a multi-homed host, and all three calls require no privilege
beyond what this module's existing queries already need (a session can
always see its own process-list/pg_stat_activity row and run
whatsmyuri regardless of PROCESS/pg_monitor/admin privileges). If
self-identification fails for any reason, self_ip is simply None and
nothing is excluded by the caller -- this must never raise or affect the
check's own result, exactly like every other best-effort piece of this
app.
"""

import logging
from collections import Counter

logger = logging.getLogger(__name__)

INTERNAL_MYSQL_USERS = {"event_scheduler", "system user"}


def _series(ip: str) -> str:
    parts = ip.split(".")
    return ".".join(parts[:3]) if len(parts) == 4 else ip


def _is_internal_ip(ip: str) -> bool:
    return ip in ("localhost", "127.0.0.1", "::1", "")


def _empty(message: str = "") -> dict:
    return {
        "ok": False, "message": message,
        "total": 0, "internal": 0, "external": 0,
        "series_wise": [], "exact_ip": [], "by_user": [],
        "by_state": [], "by_app": [], "self_ip": None,
    }


def _build_mysql_result(rows: list[dict], my_connection_id) -> dict:
    """Pure (no I/O) — testable without a real MySQL connection. `rows`
    is the fetchall() result of
    `SELECT id, user, host, command, db, state FROM information_schema.processlist`.
    """
    series, exact, users, states = Counter(), Counter(), Counter(), Counter()
    internal = 0
    self_ip = None
    for r in rows:
        user = r["user"] or ""
        host = (r["host"] or "").strip()
        ip = host.split(":")[0]
        users[user] += 1
        states[r["command"] or "—"] += 1
        if my_connection_id is not None and r.get("id") == my_connection_id:
            self_ip = ip
        if user in INTERNAL_MYSQL_USERS or _is_internal_ip(ip):
            internal += 1
            continue
        exact[ip] += 1
        series[_series(ip)] += 1

    total = len(rows)
    return {
        "ok": True, "message": "ok",
        "total": total, "internal": internal, "external": total - internal,
        "series_wise": _pack(series, "prefix"),
        "exact_ip": _pack(exact, "ip"),
        "by_user": _pack(users),
        "by_state": _pack(states),
        "by_app": [],
        "self_ip": self_ip,
    }


def _build_pg_result(rows: list[dict], my_pid) -> dict:
    """Pure (no I/O) — testable without a real PostgreSQL connection.
    `rows` is the fetchall() result of the existing pg_stat_activity
    query, extended with a `pid` column."""
    series, exact, users, states, apps = (Counter() for _ in range(5))
    internal = 0
    self_ip = None
    for r in rows:
        ip = r["ip"] or ""
        users[r["usename"] or "—"] += 1
        states[r["state"]] += 1
        if r["app"]:
            apps[r["app"]] += 1
        if my_pid is not None and r.get("pid") == my_pid:
            self_ip = ip or None
        if _is_internal_ip(ip) or not ip:
            internal += 1
            continue
        exact[ip] += 1
        series[_series(ip)] += 1

    total = len(rows)
    return {
        "ok": True, "message": "ok",
        "total": total, "internal": internal, "external": total - internal,
        "series_wise": _pack(series, "prefix"),
        "exact_ip": _pack(exact, "ip"),
        "by_user": _pack(users),
        "by_state": _pack(states),
        "by_app": _pack(apps),
        "self_ip": self_ip,
    }


def _build_mongo_result(ops: list[dict], my_client_addr) -> dict:
    """Pure (no I/O) — testable without a real MongoDB connection. `ops`
    is the list of documents from the existing $currentOp aggregate.
    `my_client_addr` is the exact "ip:port" string `whatsmyuri` returned
    for this connection."""
    series, exact, users, states, apps = (Counter() for _ in range(5))
    internal = 0
    counted = 0
    self_ip = None
    for op in ops:
        desc = op.get("desc", "")
        if not desc.startswith("conn"):
            internal += 1
            continue
        counted += 1

        client_addr = op.get("client", "") or ""
        ip = client_addr.split(":")[0]

        if my_client_addr is not None and client_addr == my_client_addr:
            self_ip = ip or None

        app = op.get("appName", "") or ""
        if app:
            apps[app] += 1

        eff = op.get("effectiveUsers", [])
        user = eff[0].get("user", "—") if eff else "—"
        users[user] += 1

        states["active" if op.get("active") else "idle"] += 1

        if _is_internal_ip(ip):
            internal += 1
            continue
        exact[ip] += 1
        series[_series(ip)] += 1

    total = counted + internal
    return {
        "ok": True, "message": "ok",
        "total": total, "internal": internal, "external": total - internal,
        "series_wise": _pack(series, "prefix"),
        "exact_ip": _pack(exact, "ip"),
        "by_user": _pack(users),
        "by_state": _pack(states),
        "by_app": _pack(apps),
        "self_ip": self_ip,
    }


def _pack(counter: Counter, key_name: str = "name") -> list[dict]:
    return [{key_name: k, "count": v}
            for k, v in sorted(counter.items(), key=lambda x: -x[1])]


def get_connection_details(server, connect_timeout: int, query_timeout: int) -> dict:
    from app.models.server import DatabaseType
    try:
        if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
            return _mysql_connections(server, connect_timeout, query_timeout)
        if server.db_type == DatabaseType.POSTGRESQL:
            return _pg_connections(server, connect_timeout, query_timeout)
        if server.db_type == DatabaseType.MONGODB:
            return _mongo_connections(server, connect_timeout, query_timeout)
        return _empty(f"Unsupported engine {server.db_type}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Connection details failed for server id=%s: %s", server.id, exc)
        return _empty(str(exc))


def _mysql_connections(server, connect_timeout, query_timeout) -> dict:
    import pymysql
    from app.services.db_connection_audit import audited_connection
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "connection_detail_view"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port, user=server.username, password=server.password,
                connect_timeout=connect_timeout,
                read_timeout=query_timeout, write_timeout=query_timeout,
                cursorclass=pymysql.cursors.DictCursor,
            )
        with conn.cursor() as cur:
            cur.execute("SELECT id, user, host, command, db, state FROM information_schema.processlist")
            rows = cur.fetchall()

        my_connection_id = None
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT CONNECTION_ID() AS id")
                my_connection_id = cur.fetchone()["id"]
        except Exception:  # noqa: BLE001 — self-id is best-effort, never fatal
            logger.warning("Could not determine own CONNECTION_ID() for server id=%s", server.id)

        return _build_mysql_result(rows, my_connection_id)
    finally:
        if conn:
            try: conn.close()
            except Exception: pass  # noqa: BLE001


def _pg_connections(server, connect_timeout, query_timeout) -> dict:
    import psycopg2
    import psycopg2.extras
    from app.services.db_connection_audit import audited_connection
    conn = None
    try:
        with audited_connection(server, "postgresql", "connection_detail_view"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port, user=server.username, password=server.password,
                dbname="postgres", connect_timeout=connect_timeout,
                options=f"-c statement_timeout={query_timeout * 1000}",
            )
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT pid, usename, client_addr::text AS ip,
                       COALESCE(state,'—') AS state,
                       COALESCE(application_name,'') AS app
                FROM pg_stat_activity
            """)
            rows = cur.fetchall()

        my_pid = None
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                my_pid = cur.fetchone()[0]
        except Exception:  # noqa: BLE001 — self-id is best-effort, never fatal
            logger.warning("Could not determine own pg_backend_pid() for server id=%s", server.id)

        return _build_pg_result(rows, my_pid)
    finally:
        if conn:
            try: conn.close()
            except Exception: pass  # noqa: BLE001


def _mongo_connections(server, connect_timeout, query_timeout) -> dict:
    from pymongo import MongoClient
    from app.services.db_connection_audit import audited_connection
    client = None
    try:
        # MongoClient(...) is lazy -- wrap construction AND the existing
        # $currentOp call together, since that aggregate is what actually
        # confirms the node is reachable (same reasoning as
        # health/checks.py::check_mongodb).
        with audited_connection(server, "mongodb", "connection_detail_view"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None, password=server.password or None,
                serverSelectionTimeoutMS=connect_timeout * 1000,
                connectTimeoutMS=connect_timeout * 1000,
                socketTimeoutMS=max(query_timeout, 30) * 1000,
                directConnection=True,
            )

            # idleConnections:true is the key — without it only active ops show.
            ops = list(client.admin.aggregate([
                {"$currentOp": {"allUsers": True, "idleConnections": True,
                                "idleSessions": True}}
            ]))

        my_client_addr = None
        try:
            my_client_addr = client.admin.command("whatsmyuri").get("you")
        except Exception:  # noqa: BLE001 — self-id is best-effort, never fatal
            logger.warning("Could not determine own whatsmyuri for server id=%s", server.id)

        result = _build_mongo_result(ops, my_client_addr)

        # serverStatus total for cross-check — currentOp may undercount on
        # heavily loaded nodes.
        try:
            result["server_status_current"] = client.admin.command("serverStatus")["connections"]["current"]
        except Exception:  # noqa: BLE001
            result["server_status_current"] = None

        return result
    finally:
        if client:
            try: client.close()
            except Exception: pass  # noqa: BLE001
