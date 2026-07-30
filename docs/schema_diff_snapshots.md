# Schema Diff — snapshot format & generation

Schema Diff never connects to a customer database directly. Everything it
compares comes from a JSON **snapshot** file, generated *on or near* each
environment by a small standalone script (`scripts/schema_diff/extract_*.py`)
and dropped into a shared snapshot directory the Flask app reads from.

## Comparison hierarchy: Engine → Service → Project → Environment → Schema

Schema Diff compares by logical **Service**, never by physical database
name. A Service (e.g. "Main MySQL", "Session DB", "Lead MongoDB") is a
category of database that exists across every project, even though the
actual database name backing it can differ per project — Tata's "Session
DB" might be a database literally named `sessiondb`, while Info's "Session
DB" is named `session`. Comparing by physical database name would silently
compare the wrong things (or nothing at all) the moment names diverge like
this; comparing by Service compares the right thing regardless of naming.

The full picture:

- **Service** (`app/models/service.py`) — a logical service scoped to one
  engine (MySQL/MongoDB/PostgreSQL), managed under **Service Management**
  (`/service-management/`). Never project-specific, never carries a
  physical database name itself.
- **Project → Service → Environment → database name**
  (`app/models/project_service_mapping.py`, the **Project Database
  Mapping** page at `/service-management/mapping`) — each project maps
  each Service it uses to its own physical database name, per environment
  (e.g. Tata/Production/"Session DB" → `sessiondb`, Tata/DR/"Session DB" →
  `sessiondb_dr`). This mapping is **only** consulted when generating an
  extraction config (see below) — Schema Diff's comparison engine and
  loader never read this table directly, they only ever read
  already-generated snapshot files.
- **Snapshot files** (`snapshots/<project>/<environment>/<engine>.json`)
  — written by the extraction scripts, each containing a `"services"` list
  where every entry already carries the resolved `service_name`,
  `database_name`, and extracted `schema` together (see format below).
- **Comparison** always: pick an Engine → pick a Service (its options come
  from the Service catalog) → pick 2+ Projects, each with its own
  Environment → pick a Baseline project → run. The comparison itself only
  ever looks at the one matching `services[]` entry per project's
  snapshot — never anything else in that project's databases.

This is a deliberate change from an earlier revision of this module that
compared whole snapshots (effectively "every database on the server") —
that model made it impossible to compare correctly once two projects
named their databases differently for the same logical purpose.

## Directory structure — unchanged by the Service-scoping above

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

- One directory per **Project** (`Project.name`, exactly as it appears in
  the Projects page).
- One subdirectory per **environment** (a free-form folder name — see
  `app/modules/schema_diff/loader.py`'s module docstring for why this is
  deliberately not a database-backed concept).
- One JSON file per **engine**. The root is configurable via
  `SNAPSHOT_STORE_PATH` (default `<repo>/snapshots`).
- Since d94dc5b, creating a Project auto-creates
  `snapshots/<project.name>/`; for a project created before that, just
  `mkdir` it once.

### Default environment per project

When you check a project on the Schema Diff Setup page, its environment
dropdown auto-selects: an environment literally named `Production`
(case-insensitive) if this project has a snapshot for it under the chosen
engine, otherwise whichever environment has the most recently generated
snapshot. You can always override it per project before running.

## Quick start — from zero to a comparison

1. **Create the Service(s) you need**, if they don't exist yet, in
   **Service Management** (`/service-management/`) — name, engine,
   description, display order. Admin role required. A Service is created
   once and reused by every project; you are not naming a database here.
2. **Map each Project's Service → physical database name**, per
   environment, on the **Project Database Mapping** page
   (`/service-management/mapping?project_id=<id>`) — pick the project,
   fill in each service's database name for each environment you use
   ("Add environment" for a new one), Save. DBA role or above required to
   save.
3. **Export an extraction config** from the same mapping page — pick an
   Engine + Environment, click "Download config". This produces a JSON
   file like:

   ```json
   {
     "project": "Tata",
     "environment": "Production",
     "engine": "mysql",
     "connection": {
       "host": "", "port": 3306, "user": "", "password": "",
       "password_file": null, "connect_timeout": 10
     },
     "services": [
       {"service": "Main MySQL", "database": "tatatel"},
       {"service": "Session DB", "database": "sessiondb"}
     ],
     "out_dir": "snapshots/Tata",
     "options": {}
   }
   ```

   `connection.host`/`port`/`user` are best-effort prefilled from an
   existing `Server` row for that project+engine+environment if one
   matches (see the Projects/Servers module) — **`password` is always
   left blank**: the credential stored against a `Server` is for live
   monitoring and may carry broader privileges than the read-only account
   extraction should use, so it's a deliberate manual step to fill it in
   (or point `password_file` at one instead).
4. **Run the extraction script for your engine**, pointing `--config` at
   that file:

   ```bash
   python3 scripts/schema_diff/extract_mysql.py --config tata-production-mysql.json
   python3 scripts/schema_diff/extract_mongo.py --config tata-production-mongo.json
   python3 scripts/schema_diff/extract_postgres.py --config tata-production-postgres.json
   ```

   Each script is standalone — no Flask/SQLAlchemy import, runs anywhere
   with network access to the target (the site itself, a jump host, a
   customer server, CI/CD, a scheduled task, cron — anywhere Python +
   that engine's driver exist), and never lists "every database on the
   server": it only ever connects to the databases named in
   `services[]`. It writes `<out_dir>/<environment>/<engine>.json`,
   prints the full path and service count on success, and always exits
   non-zero with a message on `stderr` on failure.
5. **Repeat steps 2–4 for every other project** you want to compare
   (each with its own database names — that's the whole point).
6. **Open Schema Diff** (`/schema-diff/`) — pick the Engine, pick the
   Service, check 2+ projects (each auto-defaults to "Production" if
   present), pick a Baseline, Run.

### Future configuration sources

`load_config()` in each extraction script is the only seam to a
configuration source — today that's a local JSON file. Adding a REST API,
an agent, or plain CLI flags as alternative sources later only means
adding another `load_config_from_*()` function and a dispatch inside
`load_config()`; the extraction functions never change, since they only
ever see a plain config dict.

## Why a snapshot, not a live connection

Projects being compared are isolated customer environments — the
extraction script runs *at* the environment (or wherever has network
access to it), with a read-only credential, and produces a small, portable
JSON file. Getting that file into the shared `snapshots/` directory (scp,
a shared mount, rsync, whatever fits your network) is a separate,
deliberate step — the Flask app itself only ever reads files that are
already there.

## Snapshot format

```json
{
  "schema_version": "2.0",
  "engine": "mysql | mongodb | postgresql",
  "project": "Tata",
  "environment": "Production",
  "generated_at": "2026-07-24T03:00:00Z",
  "server_version": "8.0.39",
  "generator": {"host": "db1.prod.internal", "duration_ms": 842},
  "services": [
    {
      "service_name": "Main MySQL",
      "database_name": "tatatel",
      "schema": { "...": "engine-specific body, see below" }
    },
    {
      "service_name": "Session DB",
      "database_name": "sessiondb",
      "schema": { "...": "..." }
    }
  ]
}
```

`schema_version` lets the loader/parsers evolve without breaking older
snapshots (`1.0` was the pre-Service-scoping format with a top-level
`"databases"`/`"schemas"` key instead of `"services"` — a `1.0` snapshot
must be re-extracted with the current scripts before it's usable, since
the comparison engine only ever reads a service's `schema` body).
`project`/`environment` are recorded for traceability, but the app never
trusts them over the actual `<project>/<environment>` directory path a
file was found under.

### MySQL / MariaDB — a service's `schema` body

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

**Captured but ignorable at comparison time** (see Comparison Options on
Page 1 — all default ON, i.e. ignored by default): `engine`, `charset`,
`collation`, `auto_increment` (the table's current counter — the
per-column `auto_increment` boolean flag is structural and always
compared; the *value* is not). Never captured at all: row counts, table
statistics, or anything else that isn't schema structure.

### MongoDB — a service's `schema` body

Deliberately narrow — **collections and indexes only**. Document schema is
never inferred or sampled (Mongo has no fixed schema to diff, and sampling
documents from a customer's live data is out of scope for a schema tool).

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

### PostgreSQL — a service's `schema` body

The largest surface — internal schemas, tables (including partitioned
tables), columns, indexes, constraints, views, materialized views,
sequences, triggers, functions/procedures, and extensions. Note this is
one level *inside* a service's `schema` — a service maps to one Postgres
**database**, which can still contain multiple internal Postgres
*schemas* (`public`, others); that's a real structural distinction Schema
Diff preserves (object keys are `<internal_schema>.<object_name>`), unlike
the physical database name, which never appears in a comparison key.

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

**Captured but ignorable**: storage/tablespace metadata, ownership. **Never
captured**: `reltuples`/`relpages`, VACUUM/ANALYZE timestamps, current
sequence *values* (only the sequence *definition* is captured; `nextval()`
position is data, not schema). Functions/procedures store both the full
`definition` (for the Page 3 side-by-side view) and a `definition_hash`
(sha256 of the normalized body) for fast equality checks.

## Generating snapshots on a schedule — cron / systemd

Since extraction is fully config-driven, scheduling it is just running the
same command on a timer — regenerate the config once (it rarely changes)
and point cron/systemd at it:

```bash
# Nightly via cron (03:00, staggered from the app's own 03:00/03:15 cleanup jobs)
30 3 * * * /usr/bin/python3 /opt/dba-tool/scripts/schema_diff/extract_mysql.py \
    --config /etc/dba-tool/tata-production-mysql.json >> /var/log/schema_diff_extract.log 2>&1
```

A systemd timer works the same way — a oneshot service running the script
with a `.timer` unit instead of cron. The credential in the config's
`connection` should be **read-only** (`SELECT` on `information_schema`/
`pg_catalog`, or Mongo's built-in read-only role) — the script never
writes to the database being snapshotted. Prefer `password_file` over a
plaintext `password` in a config file that will live on disk long-term.

## Configuring the snapshot directory

```bash
# .env
SNAPSHOT_STORE_PATH=/mnt/shared/snapshots   # default: <repo>/snapshots
```

If the directory (or a project/environment/engine file within it) is
missing, the Setup page shows it as unavailable rather than erroring —
same "never crash on missing data" contract as the rest of this tool's
check pattern.
