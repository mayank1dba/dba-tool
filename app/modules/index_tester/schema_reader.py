"""
Index Impact Tester — schema reader.

Reads the live column shape of one target table (MySQL/PostgreSQL) or
collection (MongoDB) on a dedicated LoadTestServer, so the Setup page can
show the DBA exactly what a column looks like before generating synthetic
load data for it (see data_generator.py). Every read is a metadata-only
query (information_schema / pg_catalog / a bounded document sample) — this
module never touches, locks, or mutates the target table itself, and every
connection uses the same connect/read timeout convention as the rest of
this tool's remote-check modules (REMOTE_CONNECT_TIMEOUT_SECONDS /
REMOTE_QUERY_TIMEOUT_SECONDS — see app/config.py), so a slow or unreachable
load test server can never hang a request.

Min/max sampling is deliberately restricted to numeric and date/time
columns — a MIN()/MAX() on those is index-friendly and cheap even on a
large table, whereas doing the same for text/blob columns would force a
full scan for no useful benefit to the data generator.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from flask import current_app

logger = logging.getLogger(__name__)

# information_schema/pg_catalog data types worth sampling MIN/MAX for.
_NUMERIC_TYPES = {
    "tinyint", "smallint", "mediumint", "int", "integer", "bigint",
    "decimal", "numeric", "float", "double", "real", "double precision",
    "serial", "bigserial",
}
_DATE_TYPES = {
    "date", "datetime", "timestamp", "time",
    "timestamp without time zone", "timestamp with time zone",
}


@dataclass
class ColumnInfo:
    name: str
    data_type: str
    is_nullable: bool = True
    enum_values: Optional[list] = None
    sample_min: Any = None
    sample_max: Any = None
    is_primary_key: bool = False
    is_foreign_key: bool = False
    referenced_table: Optional[str] = None
    char_max_length: Optional[int] = None
    is_auto_increment: bool = False

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        for k in ("sample_min", "sample_max"):
            if isinstance(d[k], (datetime,)):
                d[k] = d[k].isoformat()
        return d


def _timeouts():
    try:
        return (
            current_app.config.get("REMOTE_CONNECT_TIMEOUT_SECONDS", 5),
            current_app.config.get("REMOTE_QUERY_TIMEOUT_SECONDS", 10),
        )
    except RuntimeError:
        # Outside an app context (e.g. called from a background thread) —
        # fall back to the same defaults app/config.py itself uses.
        return 5, 10


class SchemaReader:
    """Stateless — every method takes the LoadTestServer to connect to
    plus the database/table (or collection) name explicitly, so a single
    instance can be reused freely."""

    def read_mysql(self, server, database: str, table: str,
                   correlation_id: str | None = None,
                   actor_user_id: int | None = None, actor_username: str | None = None) -> list:
        import pymysql
        from app.services.db_connection_audit import audited_connection

        connect_timeout, query_timeout = _timeouts()
        conn = None
        try:
            with audited_connection(server, server.engine, "index_test_schema_read",
                                    correlation_id=correlation_id,
                                    actor_user_id=actor_user_id, actor_username=actor_username):
                conn = pymysql.connect(
                    host=server.hostname, port=server.port, user=server.username,
                    password=server.password, database=database,
                    connect_timeout=connect_timeout, read_timeout=query_timeout,
                    write_timeout=query_timeout, cursorclass=pymysql.cursors.DictCursor,
                )
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name AS column_name, data_type AS data_type,
                           is_nullable AS is_nullable, column_type AS column_type,
                           character_maximum_length AS character_maximum_length,
                           extra AS extra
                    FROM information_schema.columns
                    WHERE table_schema=%s AND table_name=%s
                    ORDER BY ordinal_position
                    """,
                    (database, table),
                )
                rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT k.column_name AS column_name,
                           k.referenced_table_name AS referenced_table_name
                    FROM information_schema.key_column_usage k
                    WHERE k.table_schema=%s AND k.table_name=%s
                    """,
                    (database, table),
                )
                key_rows = cur.fetchall()

            pk_cols = {r["column_name"] for r in key_rows if not r["referenced_table_name"]}
            fk_map = {r["column_name"]: r["referenced_table_name"]
                      for r in key_rows if r["referenced_table_name"]}

            columns = []
            for r in rows:
                data_type = (r["data_type"] or "").lower()
                name = r["column_name"]
                enum_values = None
                if data_type == "enum":
                    # column_type looks like: enum('active','inactive','pending')
                    raw = r["column_type"] or ""
                    inner = raw[raw.find("(") + 1:raw.rfind(")")]
                    enum_values = [v.strip().strip("'") for v in inner.split(",") if v.strip()]

                col = ColumnInfo(
                    name=name, data_type=data_type,
                    is_nullable=(r["is_nullable"] == "YES"),
                    enum_values=enum_values,
                    is_primary_key=name in pk_cols,
                    is_foreign_key=name in fk_map,
                    referenced_table=fk_map.get(name),
                    char_max_length=r["character_maximum_length"],
                    is_auto_increment="auto_increment" in (r["extra"] or ""),
                )
                self._sample_mysql_range(conn, database, table, col)
                columns.append(col)
            return columns
        except Exception:  # noqa: BLE001
            logger.exception("read_mysql failed for %s.%s on server %s", database, table, server.name)
            raise
        finally:
            if conn:
                conn.close()

    def _sample_mysql_range(self, conn, database, table, col: ColumnInfo) -> None:
        if col.data_type not in _NUMERIC_TYPES and col.data_type not in _DATE_TYPES:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT MIN(`{col.name}`) AS lo, MAX(`{col.name}`) AS hi FROM `{database}`.`{table}`"
                )
                row = cur.fetchone()
                if row:
                    col.sample_min, col.sample_max = row["lo"], row["hi"]
        except Exception:  # noqa: BLE001
            logger.warning("Could not sample range for %s.%s.%s", database, table, col.name)

    def read_postgresql(self, server, database: str, table: str,
                        correlation_id: str | None = None,
                        actor_user_id: int | None = None, actor_username: str | None = None) -> list:
        import psycopg2
        from app.services.db_connection_audit import audited_connection

        connect_timeout, query_timeout = _timeouts()
        conn = None
        try:
            with audited_connection(server, "postgresql", "index_test_schema_read",
                                    correlation_id=correlation_id,
                                    actor_user_id=actor_user_id, actor_username=actor_username):
                conn = psycopg2.connect(
                    host=server.hostname, port=server.port, user=server.username,
                    password=server.password, dbname=database, connect_timeout=connect_timeout,
                    options=f"-c statement_timeout={query_timeout * 1000}",
                )
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name, data_type, is_nullable, character_maximum_length,
                           udt_name
                    FROM information_schema.columns
                    WHERE table_schema='public' AND table_name=%s
                    ORDER BY ordinal_position
                    """,
                    (table,),
                )
                rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT a.attname AS column_name, con.contype AS contype,
                           con.confrelid::regclass::text AS referenced_table
                    FROM pg_constraint con
                    JOIN pg_class t ON t.oid = con.conrelid
                    JOIN LATERAL unnest(con.conkey) AS x(attnum) ON true
                    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = x.attnum
                    WHERE t.relname = %s AND con.contype IN ('p', 'f')
                    """,
                    (table,),
                )
                key_rows = cur.fetchall()

            pk_cols = {r[0] for r in key_rows if r[1] == "p"}
            fk_map = {r[0]: r[2] for r in key_rows if r[1] == "f"}

            columns = []
            for column_name, data_type, is_nullable, char_max_length, udt_name in rows:
                dtype = (data_type or "").lower()
                enum_values = None
                if dtype == "user-defined":
                    enum_values = self._read_postgres_enum(conn, udt_name)
                    if enum_values:
                        dtype = "enum"

                col = ColumnInfo(
                    name=column_name, data_type=dtype,
                    is_nullable=(is_nullable == "YES"),
                    enum_values=enum_values,
                    is_primary_key=column_name in pk_cols,
                    is_foreign_key=column_name in fk_map,
                    referenced_table=fk_map.get(column_name),
                    char_max_length=char_max_length,
                )
                self._sample_postgres_range(conn, table, col)
                columns.append(col)
            return columns
        except Exception:  # noqa: BLE001
            logger.exception("read_postgresql failed for %s.%s on server %s", database, table, server.name)
            raise
        finally:
            if conn:
                conn.close()

    def _read_postgres_enum(self, conn, udt_name) -> Optional[list]:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT e.enumlabel FROM pg_enum e "
                    "JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = %s "
                    "ORDER BY e.enumsortorder",
                    (udt_name,),
                )
                values = [r[0] for r in cur.fetchall()]
                return values or None
        except Exception:  # noqa: BLE001
            return None

    def _sample_postgres_range(self, conn, table, col: ColumnInfo) -> None:
        if col.data_type not in _NUMERIC_TYPES and col.data_type not in _DATE_TYPES:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(f'SELECT MIN("{col.name}"), MAX("{col.name}") FROM "{table}"')
                row = cur.fetchone()
                if row:
                    col.sample_min, col.sample_max = row[0], row[1]
        except Exception:  # noqa: BLE001
            logger.warning("Could not sample range for %s.%s", table, col.name)

    def read_mongodb(self, server, database: str, collection: str,
                     correlation_id: str | None = None,
                     actor_user_id: int | None = None, actor_username: str | None = None) -> list:
        """
        MongoDB has no fixed schema, so field "columns" are inferred by
        sampling up to 100 existing documents and detecting each field's
        Python type across the sample. Returns an empty list (not an
        error) for an empty/nonexistent collection — the UI's fallback is
        letting the user add fields manually, exactly per spec.
        """
        from pymongo import MongoClient
        from app.services.db_connection_audit import audited_connection

        connect_timeout, query_timeout = _timeouts()
        client = None
        try:
            # $sample aggregate below doubles as the liveness-confirming
            # round-trip for this lazy client -- wrapped together, same
            # reasoning as every other Mongo site in this inventory.
            with audited_connection(server, "mongodb", "index_test_schema_read",
                                    correlation_id=correlation_id,
                                    actor_user_id=actor_user_id, actor_username=actor_username):
                client = MongoClient(
                    host=server.hostname, port=server.port,
                    username=server.username or None, password=server.password or None,
                    serverSelectionTimeoutMS=connect_timeout * 1000,
                    connectTimeoutMS=connect_timeout * 1000,
                    socketTimeoutMS=query_timeout * 1000,
                    directConnection=True,
                )
                coll = client[database][collection]
                docs = list(coll.aggregate([{"$sample": {"size": 100}}]))
            if not docs:
                return []

            field_types: dict = {}
            field_values: dict = {}
            for doc in docs:
                for key, value in doc.items():
                    field_types.setdefault(key, set()).add(type(value).__name__)
                    field_values.setdefault(key, []).append(value)

            columns = []
            for name, types_seen in field_types.items():
                py_type = next(iter(types_seen))
                data_type = self._mongo_type_to_data_type(py_type)
                values = [v for v in field_values[name] if v is not None]
                sample_min = sample_max = None
                if data_type in ("int", "float", "datetime") and values:
                    try:
                        sample_min, sample_max = min(values), max(values)
                    except TypeError:
                        pass
                columns.append(ColumnInfo(
                    name=name, data_type=data_type,
                    is_nullable=any(v is None for v in field_values[name]),
                    is_primary_key=(name == "_id"),
                    sample_min=sample_min, sample_max=sample_max,
                ))
            return columns
        except Exception:  # noqa: BLE001
            logger.exception("read_mongodb failed for %s.%s on server %s", database, collection, server.name)
            raise
        finally:
            if client:
                client.close()

    @staticmethod
    def _mongo_type_to_data_type(py_type: str) -> str:
        # "datetime" here, never "date" — BSON has one Date type (a full
        # datetime), no date-only type. Mapping it to "date" caused the
        # data generator to produce a date-only value that pymongo can't
        # encode at all (bson.errors.InvalidDocument), silently failing
        # every insert against a real Mongo collection with a date field.
        return {
            "int": "int", "float": "float", "str": "varchar", "bool": "boolean",
            "datetime": "datetime", "ObjectId": "objectid", "dict": "object", "list": "array",
        }.get(py_type, "varchar")
