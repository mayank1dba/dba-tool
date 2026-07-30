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
- **Comparison**: pick 2+ Projects → pick an Engine → pick a Service
  (options come from the Service catalog) → for **each** selected
  project, pick its Environment and then **explicitly pick which one
  database** (from that project's Service snapshot) participates —
  optionally pick a Baseline (defaults to the first selected project if
  omitted, always shown clearly in the result) → run. **Database names
  are never assumed to match across projects.** Different projects
  routinely use completely different physical database names for what is
  conceptually the "same" application database (e.g. Tata's `t1_DB` vs
  Info's `t3_DB` vs Ace UK's `t6_DB` might all be the same logical
  billing application) — the extraction snapshot still discovers *every*
  database on the instance (nothing is filtered out at extraction time),
  but the comparison itself only ever looks at the one database each
  project's user explicitly chose. Within that chosen database, every
  table/column/index/etc. is compared normally.

This module has gone through three prior revisions before landing here.
Two earlier ones: scoped a Service to exactly *one* hand-mapped database
per project (hiding physical names entirely), then scoped a Service to a
whole instance with *every* database auto-compared and aligned by
matching name across projects. That second approach broke the moment two
projects used different physical names for the same logical database —
this revision keeps the auto-discovery (nothing to hand-map at extraction
time) but removes any name-based alignment: the user's explicit
per-project database choice is the only thing that decides what's
compared against what.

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

## Step-by-step — from zero to a comparison result

### Step 1 — Create the Service(s) you need

A Service is a *category* of instance that recurs across projects (e.g.
"Main MySQL", "Session DB", "Lead MongoDB", "Voice Bot") — you create each
one **once**, not once per project.

1. Go to **Service Management** (`/service-management/`).
2. Click **Add service** (top right — only visible to Admin role).
3. Fill in:
   - **Service name** — e.g. `Main MySQL`. Must be unique for that engine
     (you *can* reuse the same name across different engines, e.g. a
     MySQL "Main" and a MongoDB "Main" are two different Services).
   - **Database engine** — MySQL, MariaDB, MongoDB, or PostgreSQL. Cannot
     be changed after creation (create a new Service instead if you got
     it wrong).
   - **Description** (optional) — a human-readable note, shown as a
     tooltip on the Schema Diff Setup page's service buttons.
   - **Display order** — lower numbers appear first everywhere this
     Service is listed.
   - **Active** — unchecked services disappear from every Service picker
     (Schema Diff, Servers form) without deleting them; use this to
     retire a Service without losing its history.
4. Click **Create service**. Repeat for every instance-type you need
   (you'll typically do this once per engine per customer-agnostic
   category, not per customer).

### Step 2 — Tag each project's Server with the right Service

This is the *only* place you tell the system "here's where this Service's
data actually lives for this project" — no database names, no per-database
mapping.

1. Go to **Servers** (`/servers/`).
2. Either click **New Server** for a brand-new connection, or open an
   existing Server's **Edit** if you already track this instance for
   monitoring (Health/Replication/etc.) and just want to reuse the same
   connection for Schema Diff too.
3. Fill in the normal Server fields — Project, Environment, Database
   engine, Role, hostname/IP, port, username, password — exactly as you
   would for any monitored server.
4. Scroll to the **Schema Diff Service** section (just below PMM
   integration) and pick the Service from the dropdown — it must match
   this Server's own Database engine, or saving will be rejected with a
   clear error.
5. Click **Save**.
6. Repeat for every project you want in the comparison, and for every
   environment of each project you want available (e.g. Tata's
   Production **and** DR instances, if you'll ever compare against DR).

> If two Services live on genuinely different servers within the same
> project+environment (e.g. Tata's "Main MySQL" and "Session DB" are
> separate instances), that's two separate `Server` rows, each tagged
> with its own Service — exactly like tracking two physical servers for
> monitoring already works.

### Step 3 — Download the extraction config

1. Re-open the Server you just tagged (**Servers → Edit**).
2. Since it now has a Service tagged, a **Download extraction config**
   button appears (visible to DBA role and above — it embeds a real,
   decrypted password, so it's gated one level above plain viewing).
3. Click it — your browser downloads a small JSON file, e.g.
   `Tata-Production-Main_MySQL.json`:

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
4. Move this file to wherever you'll actually run the extraction from —
   it needs network access to `connection.host`, not to this app. That
   can be the same machine this app runs on, a jump host, the customer's
   own server, a CI/CD runner, or a scheduled task — see "Generating
   snapshots on a schedule" below for automating this step.
5. (Optional) Edit `connection.password` to `""` and set
   `connection.password_file` to a path instead, if you'd rather not keep
   a plaintext password inside the downloaded file long-term.

### Step 4 — Run the extraction script

Pick the script matching this Service's engine and point `--config` at
the file from Step 3:

```bash
python3 scripts/schema_diff/extract_mysql.py --config Tata-Production-Main_MySQL.json
python3 scripts/schema_diff/extract_mongo.py --config Tata-Production-Main_Mongo.json
python3 scripts/schema_diff/extract_postgres.py --config Tata-Production-Voice_Bot.json
```

What happens:

- Each script is completely standalone (no Flask/SQLAlchemy import) — it
  only needs Python and that engine's driver (`pymysql`/`pymongo`/
  `psycopg2-binary`, all already in `requirements.txt`).
- It connects using `connection` and **auto-discovers every application
  database** on that instance by itself (`SHOW DATABASES` for MySQL,
  `list_database_names()` for Mongo, the `pg_database` catalog for
  Postgres) — system databases/schemas are always excluded, and there is
  nothing for you to name individually.
- It writes (or **merges into**) `<out_dir>/<environment>/<engine>.json`
  — if another Service was already extracted into that same file, this
  run only replaces *its own* entry, leaving the other Service's data
  untouched.
- On success it prints something like:
  `Wrote snapshots/Tata/Production/mysql.json — service 'Main MySQL': 5 database(s), 2352ms`
- On failure it prints a message to `stderr` and exits non-zero — it
  never writes a partial/corrupt file (writes to a temp file first, then
  atomically renames it into place).

#### Running it: localhost vs. remote

The script only needs network access to `connection.host` in the config —
it doesn't matter where it actually runs. Pick whichever is reachable:

**On this app's own machine** (localhost), if it can reach the target
database directly:

```bash
cd /home/dba_tool
python3 scripts/schema_diff/extract_mysql.py --config /path/to/tata-production-main-mysql.json
```

**From a remote machine** (a jump host, the customer's own server, your
laptop) that has network access to the target but not to this app —
copy the config there first, then run it:

```bash
scp /path/to/tata-production-main-mysql.json user@jumphost:/tmp/
ssh user@jumphost "cd /path/to/dba-tool && python3 scripts/schema_diff/extract_mysql.py --config /tmp/tata-production-main-mysql.json"
```

Either way the script writes into `out_dir` from *its own* filesystem —
if that run happens somewhere other than this app's machine, copy the
resulting `<out_dir>/<environment>/<engine>.json` back into this app's
`snapshots/` directory afterward (scp, rsync, a shared mount — whatever
fits your network) so Schema Diff can read it. Running it directly on
this app's machine (when reachable) skips that copy-back step entirely,
since `out_dir` already points straight at `snapshots/<project>/`.

### Step 5 — Repeat for every project and every Service

Repeat Steps 2–4 for:
- Every other **project** you want in the comparison (each with its own
  real connection details — that's the whole point).
- Every other **Service** you want to be able to compare (e.g. also set
  up "Session DB" the same way, independently of "Main MySQL").
- Every other **environment** of a project you might want to compare
  against later (e.g. also extract Tata's DR instance).

### Step 6 — Run a comparison in Schema Diff

Open **Schema Diff** (`/schema-diff/`) — the Setup page has 5 steps, left
to right:

1. **① Engine** — click MySQL / MongoDB / PostgreSQL.
2. **② Service** — the button list loads automatically once you've
   picked an engine; click the Service you extracted (e.g. "Main
   MySQL"). If nothing appears, no active Service exists for that engine
   yet — go back to Step 1 above.
3. **③ Projects** — check 2 or more. Each checked project reveals its own
   **Environment** dropdown next to it, auto-populated from what's
   actually been extracted for that project+Service, defaulting to
   "Production" if present (else whatever was extracted most recently).
   A project showing "No mysql snapshot" here hasn't had Steps 2–4 done
   for it yet. As soon as an Environment is chosen (or its default
   applies), a second **Database** dropdown appears next to it, listing
   every database that project's Service snapshot actually discovered —
   pick whichever one represents the application you want to compare for
   *this* project. **These dropdowns are completely independent per
   project** — nothing requires (or even suggests) that the names match
   across projects; if Tata's dropdown shows `t1_DB` and Info's shows
   `t3_DB`, picking one from each compares them against each other
   directly, with no assumption they're "the same" beyond your choice.
4. **④ Baseline** — pick which checked project is the reference for
   comparison. If you skip this, the first project you checked is used
   automatically, and the Summary page's title always states clearly
   which project ended up as the baseline either way.
5. **⑤ Options and run** — an optional object-name search filter, the
   "ignore cosmetic differences" checkboxes (engine/charset/collation/
   storage params/tablespace/auto-increment — all ON by default), and the
   **Run comparison** button (stays disabled until every checked project
   has an Environment *and* a Database chosen, and a Baseline is set).

A **Snapshot status** panel below the setup cards shows the freshness
(age in hours/days, colour-coded: green ≤24h, amber ≤7d, red older) of
each selected project+environment's data for the chosen Service, plus the
database each project has picked so far, so you can see at a glance both
staleness and exactly what's about to be compared.

### Step 7 — Read the results

Clicking **Run comparison** takes you to the **Summary** page:

- Header states the Engine, Service, and which project+database is the
  Baseline vs. which project+database(s) it's being compared against
  (e.g. "Baseline: Tata (Production → t1_DB) vs Info (Production →
  t3_DB)").
- Summary cards: Projects Compared, Objects Compared, Matching Objects,
  Objects with Differences, Missing Objects, Snapshot Freshness (oldest
  snapshot involved).
- A per-project **Snapshot status** list (same freshness info as Setup,
  plus which database was actually compared for each project).
- The **object grid** — one row per table/collection/view/etc. **within
  the chosen database** (object names are no longer prefixed by a
  database name, since exactly one is in scope per project already — for
  Postgres, still `schema.table`, since a chosen database can have
  multiple internal Postgres schemas), with a search box, a status
  filter (Differences/Missing/Match), a sort dropdown, and pagination.
  Columns: Object name, Type, Baseline status (✓/✗), Project status
  matrix (✓/✗ per project), Differences (hard/soft counts).
- Click any row → **Detail** page: a field-by-field matrix, one column
  per project (baseline labeled), colour-coded 🔴 hard / 🟠 soft / ⚪
  match, grouped by section (table/columns/indexes/constraints/etc).
- **Export CSV** / **Export JSON** buttons on the Summary page download
  the full result — CSV is a flat one-row-per-object summary; JSON is the
  complete result including every field-level detail row already computed.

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

- MySQL / MongoDB: `<object_name>` — exactly one database is in scope per
  project already (the user's explicit choice), so no prefix is needed.
- PostgreSQL: `<schema_name>.<object_name>` (extensions:
  `extensions.<name>`) — the chosen database can still contain multiple
  internal Postgres schemas (e.g. `public`, `reports`); that's real
  structural detail worth preserving, unlike the outer database name.

The physical database name plays **no role** in the comparison key —
deliberately, since it's already resolved (by the user's explicit
per-project choice) before this module ever sees the data; see the
Hierarchy section above for why an earlier revision did the opposite and
why that broke down.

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
