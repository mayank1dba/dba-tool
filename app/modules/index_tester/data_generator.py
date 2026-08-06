"""
Index Impact Tester — synthetic data generator.

Generates realistic-looking values per column (using the column's detected
type plus a handful of name-based heuristics — e.g. a column named
`phone`/`mobile` gets a 10-digit number, not a random string) and builds
the actual INSERT/UPDATE/DELETE/SELECT statements the load runner executes
in "random" mode. Deliberately stdlib-only (random/string/uuid) — no new
dependency (e.g. Faker) for what's a load-testing helper, not user-facing
data.

Every generated value is synthetic — this module never reads or copies
real row data (only read_mysql/read_postgresql/read_mongodb's *shape*
sampling in schema_reader.py touches real values, and only to know a
plausible numeric/date range).
"""

import random
import string
import uuid
from datetime import datetime, timedelta

from app.modules.index_tester.schema_reader import ColumnInfo

_STATUS_VALUES = ["active", "inactive", "pending", "expired"]
_FIRST_NAMES = ["Aarav", "Priya", "Rohan", "Ananya", "Vikram", "Neha", "Karan", "Isha",
                "Arjun", "Divya", "Suresh", "Kavya", "Rahul", "Meera", "Amit", "Sneha"]
_LAST_NAMES = ["Sharma", "Verma", "Patel", "Iyer", "Nair", "Reddy", "Gupta", "Singh",
               "Kumar", "Das", "Mehta", "Joshi", "Rao", "Chopra", "Bose", "Kapoor"]
_EMAIL_DOMAINS = ["example.com", "test-mail.com", "loadtest.io", "mailbox.dev"]
_WORDS = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod "
          "tempor incididunt ut labore et dolore magna aliqua enim ad minim veniam "
          "quis nostrud exercitation ullamco laboris nisi aliquip ex ea commodo "
          "consequat duis aute irure reprehenderit voluptate velit esse cillum "
          "fugiat nulla pariatur excepteur sint occaecat cupidatat non proident").split()

_NUMERIC_TYPES = {"tinyint", "smallint", "mediumint", "int", "integer", "bigint", "serial", "bigserial"}
_FLOAT_TYPES = {"decimal", "numeric", "float", "double", "real", "double precision"}
_DATETIME_TYPES = {"datetime", "timestamp", "timestamp without time zone", "timestamp with time zone"}
_TEXT_TYPES = {"text", "mediumtext", "longtext", "tinytext"}
_VARCHAR_TYPES = {"varchar", "char", "character varying", "character"}


class DataGenerator:
    """Stateless — every method takes whatever ColumnInfo(s) it needs
    explicitly, so a single instance can be reused freely across runs."""

    # ── single-value generation ────────────────────────────────────────

    def generate_value(self, col: ColumnInfo):
        if col.is_auto_increment:
            return None  # generate_insert() filters these out entirely

        return self._generate_value_for(col)

    def _generate_targeting_value(self, col: ColumnInfo):
        """Like generate_value(), but for a WHERE-clause target rather
        than an INSERT payload — an auto-increment column is exactly what
        you'd target a row by, so it must NOT collapse to None here the
        way it does in generate_value() (a real bug this caught: an
        UPDATE/DELETE targeting an auto-increment PK was matching zero
        rows because the WHERE value came out NULL)."""
        if col.is_auto_increment:
            lo = col.sample_min if col.sample_min is not None else 1
            hi = col.sample_max if col.sample_max is not None else 100000
            if lo > hi:
                lo, hi = hi, lo
            return random.randint(int(lo), int(hi))
        return self._generate_value_for(col)

    def _generate_value_for(self, col: ColumnInfo):
        if col.enum_values:
            return random.choice(col.enum_values)

        dtype = col.data_type

        if dtype in _VARCHAR_TYPES:
            return self._generate_varchar(col)
        if dtype in _NUMERIC_TYPES:
            lo = col.sample_min if col.sample_min is not None else 1
            hi = col.sample_max if col.sample_max is not None else 100000
            if lo > hi:
                lo, hi = hi, lo
            return random.randint(int(lo), int(hi))
        if dtype in _FLOAT_TYPES:
            return round(random.random() * 1000, 2)
        if dtype in _DATETIME_TYPES:
            return self._random_recent_datetime()
        if dtype == "date":
            return self._random_recent_datetime().date()
        if dtype == "boolean" or (dtype == "tinyint" and (col.char_max_length or 0) <= 1):
            return random.choice([0, 1])
        if dtype in _TEXT_TYPES:
            return self._random_sentence()

        # Unknown/unsupported type — safest fallback is a short string.
        return self._random_string(col.char_max_length or 20)

    def _generate_varchar(self, col: ColumnInfo) -> str:
        name = col.name.lower()
        max_len = col.char_max_length or 20

        if any(p in name for p in ("caller_id", "phone", "mobile")):
            return "9" + "".join(random.choices(string.digits, k=9))
        if "email" in name:
            first = random.choice(_FIRST_NAMES).lower()
            return f"{first}.{random.randint(1, 9999)}@{random.choice(_EMAIL_DOMAINS)}"
        if "first_name" in name:
            return random.choice(_FIRST_NAMES)
        if "last_name" in name:
            return random.choice(_LAST_NAMES)
        if "name" in name:
            return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"
        if "status" in name:
            return random.choice(_STATUS_VALUES)
        if any(p in name for p in ("uuid", "guid")):
            return str(uuid.uuid4())
        if any(p in name for p in ("code", "ref")):
            return self._random_string(8, alnum=True)

        return self._random_string(min(max_len, 20))

    @staticmethod
    def _random_string(length: int, alnum: bool = False) -> str:
        length = max(1, length)
        pool = (string.ascii_uppercase + string.digits) if alnum else (string.ascii_lowercase + " ")
        return "".join(random.choices(pool, k=length)).strip() or "x"

    @staticmethod
    def _random_sentence() -> str:
        n = random.randint(10, 50)
        return " ".join(random.choices(_WORDS, k=n)).capitalize() + "."

    @staticmethod
    def _random_recent_datetime() -> datetime:
        days_ago = random.uniform(0, 90)
        return datetime.utcnow() - timedelta(days=days_ago)

    # ── statement builders ──────────────────────────────────────────────
    # SQL only (MySQL/PostgreSQL both accept a %s placeholder style via
    # pymysql/psycopg2). MongoDB has no SQL — the load runner builds
    # filter/update documents directly from generate_value() instead of
    # calling these.

    def generate_insert(self, table: str, columns: list):
        usable = [c for c in columns if not c.is_auto_increment]
        values = [self.generate_value(c) for c in usable]
        col_list = ", ".join(f"`{c.name}`" for c in usable)
        placeholders = ", ".join(["%s"] * len(usable))
        sql = f"INSERT INTO `{table}` ({col_list}) VALUES ({placeholders})"
        return sql, values

    def generate_update(self, table: str, columns: list):
        writable = [c for c in columns if not c.is_primary_key and not c.is_auto_increment]
        target_col = random.choice(writable) if writable else columns[0]
        new_value = self.generate_value(target_col)

        where_col = next((c for c in columns if c.is_primary_key), None) \
            or next((c for c in columns if c.is_foreign_key), None) \
            or columns[0]
        where_value = self._generate_targeting_value(where_col)

        sql = f"UPDATE `{table}` SET `{target_col.name}` = %s WHERE `{where_col.name}` = %s LIMIT 1"
        return sql, [new_value, where_value]

    def generate_delete(self, table: str, columns: list):
        date_col = next((c for c in columns if c.data_type in _DATETIME_TYPES or c.data_type == "date"), None)
        if date_col:
            # Strictly older than 60-89 days ago — a bounded slice of
            # rows generated near the tail of the 90-day insert window,
            # never "all rows" (see generate_value's 0-90 day spread).
            cutoff = datetime.utcnow() - timedelta(days=random.uniform(60, 89))
            sql = f"DELETE FROM `{table}` WHERE `{date_col.name}` < %s LIMIT 100"
            return sql, [cutoff]

        # No date column to bound by — fall back to a small PK/FK range
        # so a delete still can't wipe the whole table.
        key_col = next((c for c in columns if c.is_primary_key), None) or columns[0]
        lo = self._generate_targeting_value(key_col)
        sql = f"DELETE FROM `{table}` WHERE `{key_col.name}` BETWEEN %s AND %s LIMIT 100"
        return sql, [lo, (lo or 0) + 10]

    def generate_select(self, table: str, columns: list):
        candidates = [c for c in columns if c.data_type not in _TEXT_TYPES]
        if not candidates:
            candidates = columns
        chosen = random.sample(candidates, k=min(random.choice([1, 2]), len(candidates)))

        clauses, params = [], []
        for col in chosen:
            value = self._generate_targeting_value(col)
            if col.data_type in _VARCHAR_TYPES and not col.enum_values:
                clauses.append(f"`{col.name}` LIKE %s")
                params.append(f"{str(value)[:4]}%")
            elif col.data_type in _NUMERIC_TYPES or col.data_type in _FLOAT_TYPES or col.data_type in _DATETIME_TYPES:
                op = random.choice(["=", ">", "<", ">=", "<="])
                clauses.append(f"`{col.name}` {op} %s")
                params.append(value)
            else:
                clauses.append(f"`{col.name}` = %s")
                params.append(value)

        sql = f"SELECT * FROM `{table}` WHERE " + " AND ".join(clauses) + " LIMIT 50"
        return sql, params
