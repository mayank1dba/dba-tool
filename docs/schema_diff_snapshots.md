# Schema Diff — snapshot format & generation

Schema Diff never connects to a customer database directly. Everything it
compares comes from a JSON **snapshot** file, generated *on or near* each
environment by a small standalone script (`scripts/schema_diff/extract_*.py`)
and dropped into a shared snapshot directory the Flask app reads from.

Snapshots are scoped by **Project** — the same `Project` every other module
in this tool already uses (`app/models/project.py`, managed under the
Projects page). Schema Diff does not maintain its own project list or
config: a Project must already exist in the Projects module before its
snapshots can be placed/found.

Schema Diff compares **any number of projects (2 or more) at once**, not
just two — pick an engine, check 2+ projects, pick a per-project
environment (each project can be on a different environment — e.g. Tata on
"Production" vs Info on "DR"), pick one of the selected projects as the
**baseline**, and run. Every other selected project is compared against the
baseline, plus an overall N-way summary/matrix across all of them.
"Environment" is deliberately **not** a database concept — it's just a
subdirectory name discovered on disk under each project's own folder (see
`app/modules/schema_diff/loader.py`'s module docstring). This keeps
environment resolution isolated so it could later be swapped for a
DB-backed `Environment` model without touching the comparison engine or the
UI flow — nothing outside `loader.py` would need to change.

## Quick start — generating your first snapshot

1. **Make sure the Project already exists** in the Projects page (Schema
   Diff never creates projects — it only reads the existing list). Since
   d94dc5b, creating a project auto-creates `snapshots/<project.name>/`;
   for a project created before that, just `mkdir` it once by hand.
2. **Pick an environment name** (e.g. `Production`, `DR`, `UAT`) — this is
   only ever a folder name, not something configured anywhere else.
3. **Run the extraction script for your engine**, pointing `--out-dir` at
   the **project's** own subdirectory (not a generic path, and not the
   engine file itself) — the script appends `<environment>/<engine>.json`
   on its own:

   ```bash
   # MySQL / MariaDB
   python3 scripts/schema_diff/extract_mysql.py \
       --site Production --host db1.prod.internal \
       --user snapshot_ro --password-file /etc/dba-tool/prod-mysql.pass \
       --out-dir /home/dba_tool/snapshots/<ProjectName>

   # MongoDB
   python3 scripts/schema_diff/extract_mongo.py \
       --site Production --host db1.prod.internal \
       --user snapshot_ro --password-file /etc/dba-tool/prod-mongo.pass \
       --out-dir /home/dba_tool/snapshots/<ProjectName>

   # PostgreSQL
   python3 scripts/schema_diff/extract_postgres.py \
       --site Production --host db1.prod.internal --dbname shop \
       --user snapshot_ro --password-file /etc/dba-tool/prod-pg.pass \
       --out-dir /home/dba_tool/snapshots/<ProjectName>
   ```

   Common mistakes: there is no `--output` flag (use `--out-dir`, a
   *directory*); `--site`, `--user`, and `--out-dir` are all required with
   no defaults; `--out-dir` must be the **project's** folder under
   `SNAPSHOT_STORE_PATH`, matching an existing Project's name exactly —
   not an arbitrary path.
4. **Confirm it landed correctly**:
   `snapshots/<ProjectName>/Production/mysql.json` (or `mongo.json` /
   `postgres.json`) should now exist. The script prints the full path and
   object count on success, and always exits non-zero with a message on
   `stderr` on failure — nothing it does can silently produce a bad file.
5. **Open Schema Diff in the app** — the new environment appears
   immediately in that project's per-project environment picker on the
   Setup page (no restart needed), and defaults to "Production" if that's
   what you named it.

Repeat step 3 for every project + environment you want to compare, then
follow the same steps under **Generating snapshots — cron/systemd** below
to automate it instead of running it by hand each time.

```
snapshots/
    <project.name>/
        Production/
            mysql.json
            mongo.json
            postgres.json
        DR/
            mysql.json
            mongo.json
            postgres.json
```

- One directory per **Project** (`Project.name`, exactly as it appears in
  the Projects page) — this is the first level, so two different projects
  can each have an environment named e.g. "prod" without colliding.
- Within a project's directory, one subdirectory per **environment** (a
  site/location/tier — the name is whatever you call it, it's just a
  folder name, unrelated to any table).
- One JSON file per **engine** (`mysql.json` / `mongo.json` /
  `postgres.json`) — an environment only needs the files for the engines it
  actually runs.
- The root directory is configurable via the `SNAPSHOT_STORE_PATH`
  environment variable (default: `<repo>/snapshots`), same convention as
  `LOG_STORE_PATH` for the Log Insight Manually module. The `<project.name>`
  and `<environment>` levels underneath it are not separately configurable —
  they come directly from the Project you picked and the folder names you
  create.

### Default environment per project

When you check a project on the Setup page, its environment dropdown
auto-selects a default so simple cases (comparing everyone's "Production")
need zero extra clicks:

1. An environment literally named `Production` (case-insensitive), if this
   project has a snapshot for it under the chosen engine.
2. Otherwise, whichever environment has the most recently generated
   snapshot for that engine.

You can always override the picked environment per project before running
— e.g. to compare Tata's "DR" against Info's "Production".

## Why a snapshot, not a live connection

Environments being compared are isolated customer environments — the tool
that generates a snapshot runs *at* the environment (or wherever has
network access to it), with that environment's own credentials, and
produces a small, portable JSON file. Getting that file into the shared
`snapshots/<project.name>/<environment>/` directory (scp, a shared mount,
rsync, whatever fits your network) is a separate, deliberate step — the
Flask app itself only ever reads files that are already there.

## Versioning a snapshot

Each file is one point-in-time snapshot. To keep history instead of
overwriting, name it with a timestamp and let the loader pick the latest:

```
snapshots/Tata_Servetel/Production/mysql.json                    # always the newest (symlink or plain overwrite)
snapshots/Tata_Servetel/Production/mysql.2026-07-24T030000Z.json # optional dated copies for history
```

The loader (`app/modules/schema_diff/loader.py`) resolves "Latest" by
picking the most recently modified file matching `{engine}*.json` in a
project+environment's directory. The Page 1 "Snapshot Version" selector
currently only offers "Latest" — dated snapshots are read but not yet
individually selectable (see the module's routes.py docstring for what's
implemented vs. planned).

## Common envelope (all three engines)

```json
{
  "schema_version": "1.0",
  "engine": "mysql | mongodb | postgresql",
  "site": "Production",
  "generated_at": "2026-07-24T03:00:00Z",
  "server_version": "8.0.39",
  "generator": {"host": "db1.prod.internal", "duration_ms": 842},
  ... engine-specific body, see below ...
}
```

`schema_version` lets the loader/parsers evolve without breaking older
snapshots — bump it if you change the shape below.

## MySQL / MariaDB — `mysql.json`

```json
{
  "schema_version": "1.0",
  "engine": "mysql",
  "site": "Production",
  "generated_at": "2026-07-24T03:00:00Z",
  "server_version": "8.0.39",
  "databases": {
    "shop": {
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
  }
}
```

**Captured but ignorable at comparison time** (see Comparison Options on
Page 1 — all default ON, i.e. ignored by default): `engine`, `charset`,
`collation`, `auto_increment` (the table's current counter — the
per-column `auto_increment` boolean flag is structural and always
compared; the *value* is not). Never captured at all: row counts, table
statistics (`information_schema.tables` cardinality etc.), or anything
else that isn't schema structure.

## MongoDB — `mongo.json`

Deliberately narrow — **collections and indexes only**. Document schema is
never inferred or sampled (Mongo has no fixed schema to diff, and sampling
documents from a customer's live data is out of scope for a schema tool).

```json
{
  "schema_version": "1.0",
  "engine": "mongodb",
  "site": "Production",
  "generated_at": "2026-07-24T03:00:00Z",
  "server_version": "7.0.5",
  "databases": {
    "shop": {
      "collections": {
        "orders": {
          "type": "collection",
          "indexes": [
            {"name": "_id_", "keys": [["_id", 1]], "unique": true, "sparse": false, "ttl_seconds": null},
            {"name": "email_1", "keys": [["email", 1]], "unique": true, "sparse": false, "ttl_seconds": null},
            {"name": "createdAt_1", "keys": [["createdAt", 1]], "unique": false, "sparse": false, "ttl_seconds": 86400}
          ]
        }
      }
    }
  }
}
```

## PostgreSQL — `postgres.json`

The largest surface — schemas, tables (including partitioned tables),
columns, indexes, constraints, views, materialized views, sequences,
triggers, functions/procedures, and (optionally) extensions.

```json
{
  "schema_version": "1.0",
  "engine": "postgresql",
  "site": "Production",
  "generated_at": "2026-07-24T03:00:00Z",
  "server_version": "16.2",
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
sequence *values* (only the sequence *definition* — start/increment/min/
max/cache/cycle — is captured; `nextval()` position is data, not schema).
Functions/procedures store both the full `definition` (for the Page 3
side-by-side view) and a `definition_hash` (sha256 of the normalized body)
used for fast equality checks in the comparison engine.

## Generating snapshots — cron / systemd

Each extraction script (`scripts/schema_diff/extract_mysql.py`,
`extract_mongo.py`, `extract_postgres.py`) is standalone — it only needs
that engine's driver (already in `requirements.txt`) and DB credentials
via environment variables or CLI flags; it does **not** import anything
from the Flask app, and has no idea what a "Project" is — that's a
Schema-Diff/Flask-app concept, not an extraction-script one.

The scripts still only take `--site` (the environment name) and
`--out-dir`; point `--out-dir` at the **project's own subdirectory** so the
result lands where the app expects it
(`SNAPSHOT_STORE_PATH/<project.name>/<environment>/<engine>.json`). The
project name must exactly match an existing Project's name in the Projects
page.

```bash
# One-off, writes snapshots/Tata_Servetel/Production/mysql.json
python3 scripts/schema_diff/extract_mysql.py \
    --site Production --host db1.prod.internal --user snapshot_ro --password '...' \
    --out-dir /path/to/snapshots/Tata_Servetel

# Nightly via cron (03:00, staggered from the app's own 03:00/03:15 cleanup jobs)
30 3 * * * /usr/bin/python3 /opt/dba-tool/scripts/schema_diff/extract_mysql.py \
    --site Production --host db1.prod.internal --user snapshot_ro \
    --password-file /etc/dba-tool/prod-mysql.pass --out-dir /mnt/shared/snapshots/Tata_Servetel >> /var/log/schema_diff_extract.log 2>&1
```

A systemd timer works the same way — a oneshot service running the script
with a `.timer` unit instead of cron; use whichever your site standardizes
on. The credentials the script uses should be **read-only** (`SELECT` on
`information_schema`/`pg_catalog`, or Mongo's built-in read-only role) —
the script never writes to the database being snapshotted.

## Configuring the snapshot directory

```bash
# .env
SNAPSHOT_STORE_PATH=/mnt/shared/snapshots   # default: <repo>/snapshots
```

If the directory (or a site/engine file within it) is missing, the Setup
page shows it as unavailable rather than erroring — same "never crash on
missing data" contract as the rest of this tool's check pattern.
