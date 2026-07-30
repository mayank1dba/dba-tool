# Schema Diff — snapshot format & generation

Schema Diff never connects to a customer database directly. Everything it
compares comes from a JSON **snapshot** file, generated *on or near* each
environment by a small standalone script (`scripts/schema_diff/extract_*.py`)
and dropped into a shared snapshot directory the Flask app reads from.

## Hierarchy: Project → Environment → Engine → Service → Databases → Schema

A **Service** represents one whole database **instance or cluster** — e.g.
Tata's "Main MySQL" server, its separate "Session DB" server, its "Hopper"
server. It is **not** a single database: one instance typically hosts many
application databases, and the extraction script **auto-discovers every
one of them**, excluding system databases/schemas — there is no manual
per-database mapping step.

- **Service** (`app/models/service.py`, managed under **Service
  Management** at `/service-management/`) — a pure logical label: name +
  engine + description + display order. Never carries connection info,
  never project-specific. Admin-only CRUD.
- **Server** (`app/models/server.py`, the same connection-metadata model
  every other module already uses) — optionally tagged with
  `Server.service_id` to say "this Server is the connection for this
  Service, in this Server's project+environment". This is the **only**
  place a Service's host/port/credentials live — Schema Diff has no
  connection storage of its own, it reuses Servers entirely (including its
  existing password encryption).
- **Snapshot files** (`snapshots/<project>/<environment>/<engine>.json`)
  — written by the extraction scripts. Each file can hold **multiple
  Services** (each independently extracted, possibly from different
  physical instances at different times) in a top-level `"services"`
  list; every entry carries its own `service_name`, its own
  `generated_at`/`server_version`/`generator` (since different Services in
  the same file can come from entirely different servers), and a
  `"databases"` dict of every application database discovered on that
  instance.
- **Comparison**: pick an Engine → pick a Service (options come from the
  Service catalog) → pick 2+ Projects, each with its own Environment →
  optionally pick a Baseline (defaults to the first selected project if
  omitted, always shown clearly in the result) → run. The comparison
  includes **every database** the Service's snapshot contains for each
  project — a database present in one project's instance but missing from
  another's is reported exactly like a missing table would be, since
  that's a real, meaningful difference (e.g. Tata's "Main MySQL" instance
  having a `kamailio` database that another project's doesn't).

This module has gone through two prior revisions before landing here — an
earlier one scoped a Service to exactly *one* hand-mapped database per
project (deliberately hiding physical database names from comparison); this
one restores full multi-database comparison, scoped by Service *instance*
rather than by "the whole server" or "one mapped database", so an
instance's databases are compared as a set and a missing one is a real,
surfaced signal.

## Directory structure — unchanged across those revisions

```
snapshots/
    <project.name>/
        Production/
            mysql.json
            mongo.json
            postgres.json
        DR/
            mysql.json
```

- One directory per **Project** (`Project.name`, exactly as in the
  Projects page).
- One subdirectory per **environment** (a free-form folder name — see
  `app/modules/schema_diff/loader.py`'s module docstring for why this is
  deliberately not a database-backed concept).
- One JSON file per **engine**. Root configurable via `SNAPSHOT_STORE_PATH`
  (default `<repo>/snapshots`). Since d94dc5b, creating a Project
  auto-creates `snapshots/<project.name>/`.

### Default environment per project

When you check a project on the Schema Diff Setup page, its environment
dropdown auto-selects: an environment literally named `Production`
(case-insensitive) if this project has *this Service* extracted there,
otherwise whichever environment has the most recent extraction of it. You
can always override it per project before running.

## Quick start — from zero to a comparison

1. **Create the Service(s) you need**, if they don't exist yet, in
   **Service Management** (`/service-management/`) — name, engine,
   description, display order. One Service per distinct instance/cluster
   (not per database). Admin role required.
2. **Tag a Server with that Service**: open the Servers module
   (`/servers/`), create or edit the `Server` row for that
   project+environment+instance, pick the Service from the new "Schema
   Diff Service" dropdown on the form (must match the Server's own
   Database engine), Save. This is the *only* configuration step — no
   database names to enter.
3. **Download the extraction config** — once saved, the Server's edit
   page shows a "Download extraction config" button (DBA role or above,
   since it includes the Server's real decrypted password — reusing the
   exact same credential already stored for monitoring is safe here
   *because* a Service now represents the same scope as a Server, the
   whole instance, not a narrower one). Produces:

   ```json
   {
     "project": "Tata",
     "environment": "Production",
     "engine": "mysql",
     "service": "Main MySQL",
     "connection": {
       "host": "db1.prod.internal", "port": 3306, "user": "snapshot_ro",
       "password": "...", "password_file": null, "connect_timeout": 10
     },
     "out_dir": "snapshots/Tata"
   }
   ```
4. **Run the extraction script for your engine**, pointing `--config` at
   that file:

   ```bash
   python3 scripts/schema_diff/extract_mysql.py --config tata-production-main-mysql.json
   python3 scripts/schema_diff/extract_mongo.py --config tata-production-main-mongo.json
   python3 scripts/schema_diff/extract_postgres.py --config tata-production-voicebot-postgres.json
   ```

   Each script is standalone — no Flask/SQLAlchemy import, runs anywhere
   with network access to the target (the site itself, a jump host, a
   customer server, CI/CD, a scheduled task, cron — anywhere Python +
   that engine's driver exist). It auto-discovers **every** application
   database on the instance (excluding system schemas) — nothing to name
   up front — and writes/**merges** its Service's entry into
   `<out_dir>/<environment>/<engine>.json`, leaving any *other* Service
   already extracted into that same file untouched. Prints the database
   count and duration on success; always exits non-zero with a message on
   `stderr` on failure.
5. **Repeat steps 2–4 for every other project** you want to compare, and
   for every other Service.
6. **Open Schema Diff** (`/schema-diff/`) — pick the Engine, pick the
   Service, check 2+ projects (each auto-defaults to "Production" if
   present), Run.

### Future configuration sources

`load_config()` in each extraction script is the only seam to a
configuration source — today that's a local JSON file. Adding a REST API,
an agent, or plain CLI flags as alternative sources later only means
adding another `load_config_from_*()` function and a dispatch inside
`load_config()`; the extraction/discovery functions never change, since
they only ever see a plain config dict.

## Why a snapshot, not a live connection

Projects being compared are isolated customer environments — the
extraction script runs *at* the environment (or wherever has network
access to it), with a read-only-in-spirit credential (in practice, the
same one already stored for monitoring — see above), and produces a
small, portable JSON file. Getting that file into the shared `snapshots/`
directory (scp, a shared mount, rsync, whatever fits your network) is a
separate, deliberate step — the Flask app itself only ever reads files
that are already there.

## Snapshot format

```json
{
  "schema_version": "3.0",
  "engine": "mysql | mongodb | postgresql",
  "project": "Tata",
  "environment": "Production",
  "services": [
    {
      "service_name": "Main MySQL",
      "generated_at": "2026-07-24T03:00:00Z",
      "server_version": "8.0.39",
      "generator": {"host": "db1.prod.internal", "duration_ms": 2352},
      "databases": {
        "tatatel": { "...": "engine-specific body, see below" },
        "kamailio": { "...": "..." }
      }
    },
    {
      "service_name": "Session DB",
      "generated_at": "2026-07-24T04:00:00Z",
      "server_version": "8.0.36",
      "generator": {"host": "db2.prod.internal", "duration_ms": 410},
      "databases": { "sessiondb": { "...": "..." } }
    }
  ]
}
```

`schema_version` lets the loader/parsers evolve without breaking older
snapshots. Earlier versions (`1.0` — single flat `"databases"`/`"schemas"`
dict, no Service concept; `2.0` — one hand-mapped database per Service)
must be re-extracted with the current scripts before they're usable; the
comparison engine only reads `3.0`'s `"services"[].databases` shape.
`generated_at`/`server_version`/`generator` live **per service**, not at
the file's top level — different Services in the same file can come from
entirely different physical instances extracted at different times, so a
single shared timestamp wouldn't mean anything.

### MySQL / MariaDB — one database's body (inside `databases.<name>`)

```json
{
  "tables": {
    "orders": {
      "engine": "InnoDB",
      "charset": "utf8mb4",
      "collation": "utf8mb4_unicode_ci",
      "auto_increment": 105233,
      "columns": [
        {"name": "id", "type": "int(11)", "nullable": false, "default": null,
         "collation": null, "auto_increment": true},
        {"name": "email", "type": "varchar(255)", "nullable": true, "default": null,
         "collation": "utf8mb4_unicode_ci", "auto_increment": false}
      ],
      "indexes": [
        {"name": "PRIMARY", "columns": ["id"], "order": ["ASC"], "unique": true, "type": "BTREE"},
        {"name": "idx_email", "columns": ["email"], "order": ["ASC"], "unique": true, "type": "BTREE"}
      ],
      "constraints": {
        "primary_key": {"name": "PRIMARY", "columns": ["id"]},
        "foreign_keys": [
          {"name": "fk_orders_customer", "columns": ["customer_id"],
           "ref_table": "customers", "ref_columns": ["id"],
           "on_delete": "CASCADE", "on_update": "RESTRICT"}
        ],
        "unique": [{"name": "idx_email", "columns": ["email"]}]
      }
    }
  }
}
```

**Captured but ignorable at comparison time** (Comparison Options on
Page 1 — all default ON): `engine`, `charset`, `collation`,
`auto_increment` (the table's current counter — the per-column
`auto_increment` boolean flag is structural and always compared; the
*value* is not). Never captured: row counts, table statistics, or
anything else that isn't schema structure.

### MongoDB — one database's body (inside `databases.<name>`)

Deliberately narrow — **collections and indexes only**. Document schema is
never inferred or sampled.

```json
{
  "collections": {
    "orders": {
      "type": "collection",
      "indexes": [
        {"name": "_id_", "keys": [["_id", 1]], "unique": true, "sparse": false, "ttl_seconds": null},
        {"name": "email_1", "keys": [["email", 1]], "unique": true, "sparse": false, "ttl_seconds": null},
        {"name": "createdAt_1", "keys": [["createdAt", 1]], "unique": false, "sparse": false, "ttl_seconds": 86400}
      ]
    },
    "active_orders_view": {"type": "view", "indexes": []}
  }
}
```

Views (`"type": "view"`) always have an empty `indexes` list — MongoDB
views have no storage of their own and can't hold indexes.

### PostgreSQL — one database's body (inside `databases.<name>`)

The largest surface — internal Postgres schemas (`public`, others),
tables (including partitioned tables), columns, indexes, constraints,
views, materialized views, sequences, triggers, functions/procedures, and
extensions. Postgres needs a separate connection per database (unlike
MySQL/Mongo), so the extractor discovers the instance's databases via
`pg_database`, then connects to each one individually.

```json
{
  "schemas": {
    "public": {
      "tables": {
        "orders": {
          "is_partitioned": false,
          "partition_strategy": null,
          "partition_key": null,
          "columns": [
            {"name": "id", "data_type": "integer", "nullable": false,
             "default": "nextval('orders_id_seq'::regclass)",
             "identity": null, "collation": null},
            {"name": "email", "data_type": "character varying(255)", "nullable": true,
             "default": null, "identity": null, "collation": "en_US.utf8"}
          ],
          "indexes": [
            {"name": "orders_pkey", "columns": ["id"], "included_columns": [],
             "method": "btree", "unique": true, "predicate": null}
          ],
          "constraints": {
            "primary_key": {"name": "orders_pkey", "columns": ["id"]},
            "foreign_keys": [], "unique": [], "check": [], "exclusion": []
          }
        }
      },
      "views": {
        "active_orders": {"definition": "SELECT * FROM orders WHERE ...", "dependencies": ["public.orders"]}
      },
      "materialized_views": {},
      "sequences": {
        "orders_id_seq": {"start_value": 1, "increment": 1, "min_value": 1,
                           "max_value": 9223372036854775807, "cache_size": 1, "cycle": false}
      },
      "triggers": {},
      "functions": {
        "calc_total(integer)": {"arguments": ["integer"], "return_type": "numeric",
                                 "language": "plpgsql", "definition": "...",
                                 "definition_hash": "sha256:…"}
      },
      "procedures": {}
    }
  },
  "extensions": {"pgcrypto": {"version": "1.3"}}
}
```

Note `"extensions"` sits alongside `"schemas"` **inside each database's
body** — Postgres extensions are per-database, so with a Service spanning
multiple databases, extensions are tracked per database too (comparison
key: `<database>.extensions.<name>`).

**Captured but ignorable**: storage/tablespace metadata, ownership.
**Never captured**: `reltuples`/`relpages`, VACUUM/ANALYZE timestamps,
current sequence *values*. Functions/procedures store both the full
`definition` and a `definition_hash` for fast equality checks.

## Comparison keys

- MySQL / MongoDB: `<database_name>.<object_name>`.
- PostgreSQL: `<database_name>.<schema_name>.<object_name>` (extensions:
  `<database_name>.extensions.<name>`).

The physical database name **is** part of the key here — deliberately, so
a database's presence/absence across projects is itself a comparable,
surfaced signal (see the Hierarchy section above for why this differs
from an earlier revision of this module).

## Generating snapshots on a schedule — cron / systemd

```bash
# Nightly via cron (03:00, staggered from the app's own 03:00/03:15 cleanup jobs)
30 3 * * * /usr/bin/python3 /opt/dba-tool/scripts/schema_diff/extract_mysql.py \
    --config /etc/dba-tool/tata-production-main-mysql.json >> /var/log/schema_diff_extract.log 2>&1
```

A systemd timer works the same way. The credential in the config's
`connection` is whatever's on the tagged `Server` row — prefer
`password_file` over a plaintext `password` in a config file that will
live on disk long-term.

## Configuring the snapshot directory

```bash
# .env
SNAPSHOT_STORE_PATH=/mnt/shared/snapshots   # default: <repo>/snapshots
```

If the directory (or a project/environment/engine/service combination) is
missing, the Setup page shows it as unavailable rather than erroring —
same "never crash on missing data" contract as the rest of this tool's
check pattern.
