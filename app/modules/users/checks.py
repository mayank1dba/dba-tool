"""
Users & Privileges checks — per-engine user enumeration and risk analysis.

MySQL:  mysql.user + SHOW GRANTS per user
MongoDB: usersInfo admin command
PostgreSQL: pg_roles + information_schema.role_table_grants

Risk flags (engine-agnostic keys):
  danger   — requires immediate review (SUPER on replica, root role, superuser)
  warning  — elevated privilege worth auditing (GRANT OPTION, FILE, wildcard host)
  info     — informational only
"""

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# ── MySQL privileges we flag ─────────────────────────────────────────
MYSQL_DANGER  = {"super", "file", "shutdown", "create user",
                 "replication slave", "binlog admin"}
MYSQL_WARNING = {"grant option", "process", "reload", "all privileges",
                 "execute", "create routine", "alter routine"}


def check_mysql_users(server, connect_timeout: int, query_timeout: int) -> dict:
    import pymysql
    from app.services.db_connection_audit import audited_connection

    result = {"ok": False, "message": "", "users": [], "engine": "mysql"}
    conn = None
    try:
        with audited_connection(server, server.db_type.value, "user_privilege_audit"):
            conn = pymysql.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                connect_timeout=connect_timeout,
                read_timeout=query_timeout,
                write_timeout=query_timeout,
                cursorclass=pymysql.cursors.DictCursor,
            )
        with conn.cursor() as cur:
            # Full user list with metadata
            cur.execute("""
                SELECT
                    user, host,
                    plugin AS auth_plugin,
                    password_expired,
                    account_locked,
                    password_last_changed,
                    CASE WHEN authentication_string = '' OR authentication_string IS NULL
                         THEN 'YES' ELSE 'NO' END AS empty_password
                FROM mysql.user
                ORDER BY user, host
            """)
            rows = cur.fetchall()

            # Uptime for context
            uptime_sec = 0
            try:
                cur.execute("SHOW GLOBAL STATUS LIKE 'Uptime'")
                r = cur.fetchone()
                uptime_sec = int(r["Value"] or 0) if r else 0
            except Exception:
                pass

            # read_only status — affects SUPER risk level
            read_only = "OFF"
            super_read_only = "OFF"
            try:
                cur.execute("SHOW VARIABLES WHERE Variable_name IN ('read_only','super_read_only')")
                for r in cur.fetchall():
                    if r["Variable_name"] == "read_only":
                        read_only = r["Value"]
                    elif r["Variable_name"] == "super_read_only":
                        super_read_only = r["Value"]
            except Exception:
                pass

            for row in rows:
                user = row["user"] or ""
                host = row["host"] or ""

                # ── Risk analysis ──
                risks = []
                if not user:
                    risks.append({"level": "danger", "msg": "Anonymous user — anyone can connect without credentials"})
                if host == "%":
                    risks.append({"level": "warning", "msg": "Accessible from any host (wildcard %)"})
                if row["empty_password"] == "YES" and user:
                    risks.append({"level": "danger", "msg": "Empty/no password set"})
                if row["password_expired"] == "Y":
                    risks.append({"level": "warning", "msg": "Password expired"})
                if row["account_locked"] == "Y":
                    risks.append({"level": "info", "msg": "Account locked"})

                # ── Per-user grants ──
                grants_raw = []
                grant_privs = set()
                try:
                    cur.execute(f"SHOW GRANTS FOR %s@%s", (user, host))
                    for g in cur.fetchall():
                        line = list(g.values())[0]
                        grants_raw.append(line)
                        # Parse privilege keywords
                        if "GRANT " in line:
                            priv_part = line.split("GRANT ", 1)[1].split(" ON ")[0]
                            for priv in priv_part.split(","):
                                grant_privs.add(priv.strip().lower())
                except Exception:
                    pass

                for priv in grant_privs:
                    if priv in MYSQL_DANGER:
                        if priv == "super" and read_only == "ON":
                            risks.append({"level": "danger",
                                "msg": f"SUPER on a READ-ONLY replica — can bypass read_only and write directly"})
                        else:
                            risks.append({"level": "danger" if priv in MYSQL_DANGER else "warning",
                                "msg": f"Privilege: {priv.upper()}"})
                    elif priv in MYSQL_WARNING:
                        risks.append({"level": "warning",
                            "msg": f"Privilege: {priv.upper()}"})

                highest = ("danger" if any(r["level"] == "danger" for r in risks)
                           else "warning" if any(r["level"] == "warning" for r in risks)
                           else "ok")

                plc = row.get("password_last_changed")
                result["users"].append({
                    "user": user,
                    "host": host,
                    "auth_plugin": row.get("auth_plugin", ""),
                    "password_expired": row.get("password_expired", "N") == "Y",
                    "account_locked": row.get("account_locked", "N") == "Y",
                    "password_last_changed": plc.strftime("%Y-%m-%d") if isinstance(plc, datetime) else str(plc or ""),
                    "grants_raw": grants_raw,
                    "grant_privs": sorted(grant_privs),
                    "risks": risks,
                    "risk_level": highest,
                })

        result["ok"] = True
        result["message"] = f"{len(result['users'])} users"
        result["read_only"] = read_only
        result["super_read_only"] = super_read_only
        result["uptime_sec"] = uptime_sec
    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("MySQL user check failed server=%s: %s", server.id, exc)
    finally:
        if conn:
            try: conn.close()
            except Exception: pass
    return result


def check_mongodb_users(server, connect_timeout: int, query_timeout: int) -> dict:
    from pymongo import MongoClient
    result = {"ok": False, "message": "", "users": [], "engine": "mongodb"}
    client = None

    MONGO_DANGER  = {"root", "__system", "dbowner", "useradminanydatabase",
                     "dbadminanydatabase", "clusteradmin", "clustermonitor"}
    MONGO_WARNING = {"readwriteanydatabase", "readanydatabase",
                     "backupmanager", "hostmanager"}

    from app.services.db_connection_audit import audited_connection

    try:
        # A dedicated ping (same already-open socket, not a second
        # connection) confirms liveness separately from the usersInfo
        # command below, which already distinguishes "unauthorized" (a
        # permission concern, not a connection failure) from a true
        # connect/auth problem -- wrapping construction+usersInfo
        # together would misreport that distinction.
        with audited_connection(server, "mongodb", "user_privilege_audit"):
            client = MongoClient(
                host=server.hostname or server.ip_address,
                port=server.port,
                username=server.username or None,
                password=server.password or None,
                serverSelectionTimeoutMS=connect_timeout * 1000,
                connectTimeoutMS=connect_timeout * 1000,
                socketTimeoutMS=max(query_timeout, 15) * 1000,
                directConnection=True,
            )
            client.admin.command("ping")
        try:
            info = client.admin.command({"usersInfo": 1, "showPrivileges": False,
                                         "showCredentials": False})
        except Exception as cmd_exc:
            code = getattr(cmd_exc, "code", None)
            if code == 13:  # Unauthorized
                result["message"] = (
                    "Not authorized — the monitoring user needs the 'userAdmin' or "
                    "'readAnyDatabase' role on admin, or run this check on the PRIMARY node "
                    "where the monitoring user has listUsers privilege."
                )
            else:
                result["message"] = str(cmd_exc)
            return result
        for u in info.get("users", []):
            user = u.get("user", "")
            db   = u.get("db", "")
            roles = u.get("roles", [])

            risks = []
            role_names = [r.get("role", "").lower() for r in roles]

            for rn in role_names:
                if rn in MONGO_DANGER:
                    risks.append({"level": "danger", "msg": f"Role: {rn}"})
                elif rn in MONGO_WARNING:
                    risks.append({"level": "warning", "msg": f"Role: {rn}"})

            highest = ("danger" if any(r["level"] == "danger" for r in risks)
                       else "warning" if any(r["level"] == "warning" for r in risks)
                       else "ok")

            result["users"].append({
                "user": user,
                "db": db,
                "roles": roles,
                "risks": risks,
                "risk_level": highest,
            })

        result["ok"] = True
        result["message"] = f"{len(result['users'])} users"
    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("MongoDB user check failed server=%s: %s", server.id, exc)
    finally:
        if client:
            try: client.close()
            except Exception: pass
    return result


def check_postgresql_users(server, connect_timeout: int, query_timeout: int) -> dict:
    import psycopg2
    import psycopg2.extras
    from app.services.db_connection_audit import audited_connection

    result = {"ok": False, "message": "", "users": [], "engine": "postgresql"}
    conn = None
    try:
        with audited_connection(server, "postgresql", "user_privilege_audit"):
            conn = psycopg2.connect(
                host=server.hostname or server.ip_address,
                port=server.port,
                user=server.username,
                password=server.password or "",
                dbname="postgres",
                connect_timeout=connect_timeout,
                options=f"-c statement_timeout={query_timeout * 1000}",
            )
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT rolname, rolsuper, rolcreaterole, rolcreatedb,
                       rolreplication, rolcanlogin, rolconnlimit,
                       rolvaliduntil,
                       pg_catalog.shobj_description(oid, 'pg_authid') AS comment
                FROM pg_roles
                ORDER BY rolname
            """)
            rows = cur.fetchall()
            for row in rows:
                risks = []
                if row["rolsuper"]:
                    risks.append({"level": "danger", "msg": "SUPERUSER — full unrestricted access"})
                if row["rolcreaterole"]:
                    risks.append({"level": "warning", "msg": "CREATEROLE — can create/drop roles"})
                if row["rolcreatedb"]:
                    risks.append({"level": "warning", "msg": "CREATEDB — can create databases"})
                if row["rolreplication"]:
                    risks.append({"level": "warning", "msg": "REPLICATION — can connect as streaming replica"})
                expiry = row["rolvaliduntil"]
                if expiry and expiry < datetime.utcnow():
                    risks.append({"level": "info", "msg": f"Password expired {expiry.strftime('%Y-%m-%d')}"})

                highest = ("danger" if any(r["level"] == "danger" for r in risks)
                           else "warning" if any(r["level"] == "warning" for r in risks)
                           else "ok")
                result["users"].append({
                    "user": row["rolname"],
                    "can_login": row["rolcanlogin"],
                    "superuser": row["rolsuper"],
                    "createrole": row["rolcreaterole"],
                    "createdb": row["rolcreatedb"],
                    "replication": row["rolreplication"],
                    "conn_limit": row["rolconnlimit"],
                    "valid_until": expiry.strftime("%Y-%m-%d") if expiry else None,
                    "comment": row["comment"] or "",
                    "risks": risks,
                    "risk_level": highest,
                })
        result["ok"] = True
        result["message"] = f"{len(result['users'])} roles"
    except Exception as exc:
        result["message"] = str(exc)
        logger.warning("PG user check failed server=%s: %s", server.id, exc)
    finally:
        if conn:
            try: conn.close()
            except Exception: pass
    return result


def check_users(server, connect_timeout: int, query_timeout: int) -> dict:
    from app.models.server import DatabaseType
    if server.db_type in (DatabaseType.MYSQL, DatabaseType.MARIADB):
        return check_mysql_users(server, connect_timeout, query_timeout)
    if server.db_type == DatabaseType.MONGODB:
        return check_mongodb_users(server, connect_timeout, query_timeout)
    if server.db_type == DatabaseType.POSTGRESQL:
        return check_postgresql_users(server, connect_timeout, query_timeout)
    return {"ok": False, "message": f"Unsupported engine {server.db_type}", "users": []}
