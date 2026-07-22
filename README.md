# DBA Operations Tool — Skeleton

A lightweight, agentless internal dashboard for DBAs managing many customer
projects across MySQL, MariaDB, MongoDB, and PostgreSQL. This is the
**architectural skeleton**: a working Flask app, a real inventory database
(your own MySQL/PostgreSQL server, not SQLite), and one fully functional
slice (Projects + Servers) that every future operational module (Health,
Replication, Backup, Locks, Slow Queries, ...) will build on top of.

## Why this shape

- **No agents, no exporters, nothing installed on customer DB servers.**
  Every future module will connect remotely using the credentials stored
  in the `servers` table (DB protocol connections, optionally SSH for
  OS-level metrics). This skeleton sets up exactly that inventory and
  nothing else, so there's no temptation to bolt on a collector later.
- **One blueprint per module.** `app/modules/<name>/routes.py` is fully
  self-contained. Phase 2 modules (Health, Replication, Backup, ...) are
  added by creating a new folder and registering one line in
  `app/__init__.py::_register_blueprints`. Nothing else changes.
- **The inventory database is separate from the databases you monitor.**
  `projects` and `servers` tables live in a MySQL or PostgreSQL server you
  already operate (configured via `INVENTORY_DB_*` env vars). This is
  metadata about your fleet, not a copy of your fleet's data.
- **Passwords are encrypted at rest** with Fernet (symmetric, authenticated
  encryption). The key lives only in `FERNET_KEY` (env var), never in code
  or in the database. See `app/services/crypto_service.py`.
- **No charts, no heavy JS, no build step.** Bootstrap 5 via CDN, server-
  rendered Jinja templates, cards/tables/badges only — per the
  "instant load, no overengineering" requirement.

## Folder structure

```
dba_tool/
├── app/
│   ├── __init__.py          # application factory, blueprint registration, logging
│   ├── config.py            # env-driven configuration (dev/prod/testing)
│   ├── extensions.py        # shared SQLAlchemy instance
│   ├── models/
│   │   ├── project.py       # Project (top-level grouping per customer)
│   │   └── server.py        # Server (one row per DB node, any engine/role)
│   ├── modules/
│   │   ├── dashboard/       # morning landing page
│   │   ├── projects/        # CRUD - working today
│   │   └── servers/         # CRUD - working today
│   │       # health/, replication/, backup/, locks/, ... added the same way
│   ├── services/
│   │   └── crypto_service.py  # Fernet encrypt/decrypt for stored credentials
│   ├── templates/
│   │   ├── base.html, common/_navbar.html, common/error.html
│   │   ├── dashboard/, projects/, servers/
│   └── static/css/custom.css
├── tests/                   # pytest, runs against in-memory SQLite
├── config/.env.example
├── logs/                    # rotating app log written here at runtime
├── backups/                 # reserved for the future Backup module
├── run.py                   # entry point (flask dev server / gunicorn target)
├── init_db.py               # one-time inventory table creation
└── requirements.txt
```

## Data model (this build-out)

**Project** — `name`, `description`, `owner`, `is_active`, timestamps.

**Server** — one row per database node:
`project_id`, `name`, `environment` (production/staging/development/dr),
`db_type` (mysql/mariadb/mongodb/postgresql), `role` (primary/secondary/
replica/hidden/arbiter/standby/master), `hostname`/`ip_address`, `port`,
`username`, `encrypted_password`, optional SSH fields (`ssh_host`,
`ssh_port`, `ssh_username`, `ssh_encrypted_password`, `ssh_key_path`),
`location`, `tags`, `owner`, `notes`, `is_active`, timestamps.

This single, flexible table is what `Project A`'s "1 Primary + 8 Replicas"
or another project's "15 MongoDB nodes" both map onto — topology is just
rows with different `role` values, not separate schemas per engine.

## Installation

```bash
# 1. Inside your existing Ubuntu 22.04 container
cd dba_tool
pip install -r requirements.txt

# 2. Configure
cp config/.env.example .env
# edit .env: INVENTORY_DB_* (point at your existing MySQL/Postgres),
#            FERNET_KEY (generate one - see comment in .env.example),
#            SECRET_KEY

# 3. Create the inventory tables (projects, servers) on that server
python init_db.py

# 4. Run
python run.py                 # dev
# or, in production:
gunicorn -w 2 -b 0.0.0.0:8080 run:app
```

Open `http://<container-host>:8080/` — you'll land on the Dashboard.
Add a Project, then add Servers under it.

## Testing

```bash
pytest -v
```

Tests run against an in-memory SQLite database (test-only, via
`SQLALCHEMY_DATABASE_URI` override in `TestingConfig`) so the suite needs
no real MySQL/Postgres server or driver installed. Production always uses
the MySQL/PostgreSQL inventory server you configure in `.env`.

## Replication module (implemented)

`GET /replication/` loads instantly, same click-to-check pattern as
Health. The view shown depends on the server's `role`:

- **Primary / master** (`app/modules/replication/checks.py::_fill_mysql_primary_view`,
  `check_postgresql_replication`): shows binlog file/position (MySQL) and
  the list of currently connected replicas/standbys.
- **Replica / secondary / standby**: shows upstream source host, lag,
  IO/SQL thread state (MySQL) or recovery state (PostgreSQL), and the
  last IO/SQL error text if replication has actually broken - this is
  usually more actionable during an incident than lag alone.
- **MongoDB** (any role): `replSetGetStatus` returns the whole replica
  set's member list regardless of which node you ask, so every MongoDB
  card shows the full topology - state, health, and lag-vs-primary for
  each member, including hidden nodes and arbiters.

Status escalates to CRITICAL on an explicit thread/member failure or a
reported replication error, to WARNING on moderate lag (60-300s) or an
unrecognized/missing lag value, and to CRITICAL on lag ≥300s - same
philosophy as the Health module's connection-pressure logic.

## Health and Replication: JSON + vanilla JS, not HTML fragments

Both modules' "Check" endpoints (`/health/check/<id>`, `/replication/check/<id>`)
return **JSON**, not server-rendered HTML. The corresponding JS file
(`app/static/js/health.js`, `app/static/js/replication.js`) fetches that
JSON and builds the result DOM with `document.createElement` - no HTML
strings, no `innerHTML` of markup, no Jinja fragment templates.

Why this is the better fit here:
- **Lighter payload** - a JSON result is meaningfully smaller than the
  equivalent HTML (no repeated `<div class="...">` boilerplate per row).
- **Single source of truth for rendering** - the result shape used by
  Python (`checks.py`) and the rendering logic (`*.js`) line up directly
  as plain dictionaries/objects, instead of being duplicated across a
  Python dict and a separate Jinja template.
- **No tag-stripping transfer risk** - HTML fragment templates are full of
  angle-bracket tags, which some terminal/clipboard paste paths can
  silently strip when files are copy-pasted instead of transferred as
  real files. A `.js` file built with `createElement` calls has no HTML
  tags in its source text at all, so this class of corruption can't
  happen to it.

This pattern is what every future click-to-check module (Backup, Locks,
Slow Queries, ...) should follow: a route returning `jsonify(result)`,
and a small renderer function in that module's JS file.

## Storage & Growth module (implemented)

Same instant-list + click-to-check + JSON pattern as Health and
Replication. Each check returns:

- **Largest databases/schemas** - top 10 by size (MySQL/MariaDB via
  `information_schema.tables`, PostgreSQL via `pg_database_size`,
  MongoDB via `dbStats` per database).
- **Largest tables/collections** - top 10 by total size, broken into data
  vs index size, so a DBA can immediately see if a table's footprint is
  mostly index bloat. For MongoDB, collection-level detail is computed
  only for the single largest database, to avoid an unbounded
  database-count x collection-count loop against a server with many
  databases.
- **Growth warnings** - MySQL auto-increment columns and PostgreSQL
  sequences approaching their data-type ceiling (≥75% triggers a warning,
  ≥90% triggers critical). This correctly distinguishes signed vs
  unsigned integer ranges for MySQL, since the same current value can be
  93% of a signed `int`'s range but under 50% of an unsigned `int`'s
  range - getting this wrong would mean false alarms or, worse, missed
  ones right before a table hits a hard write failure.

## Storage & Growth: management-presentable summary + dedicated drill-down pages

The per-server check now renders as a presentation-ready summary rather
than a bare list: metric cards (total size, database count, table count,
growth-warning count), a warning banner surfaced above the fold, a
database list with relative-size bars, and a largest-tables list with
stacked data/index bars. This is built for showing to non-DBAs (management,
other engineers) at a glance, not just for the DBA's own troubleshooting.

"View all", "Indexes", and "Columns" are real links (not inline
expansion, not AJAX) to dedicated server-rendered pages:
- `/storage/server/<id>/databases` - every database/schema, no LIMIT 10
- `/storage/server/<id>/database/<db>/tables` - every table/collection in
  one database, with row-count estimates
- `/storage/server/<id>/table/<db>/<table>/indexes` - every index, with
  unique/cardinality/type (MySQL composite indexes are correctly grouped
  from SHOW INDEX's one-row-per-column output back into one row per index)
- `/storage/server/<id>/table/<db>/<table>/columns` - every column with
  type/nullable/default/key (MongoDB collections show a "schemaless"
  notice here instead, since there's no fixed column list to enumerate)

These pages run their query at request time when a DBA explicitly
navigates to them - they are not part of the auto-loading summary, so
opening the main Storage list still makes zero connections.

## What's deliberately NOT here yet

- Health module is implemented (see below) but Dashboard's Health/Replication/
  Backup *summary cards* are still placeholders (`—`) - wiring the dashboard
  counts to real health results is a small follow-up once you're ready.
- Replication, Backup, Slow Queries, Locks/Blocking, Storage/Growth,
  Users/Privileges, Logs modules not yet built.
- No authentication/RBAC — internal tool assumption for now; flagged
  below for when you're ready.

## Health module (implemented)

`GET /health/` loads instantly and lists every active server as a card -
**no connections are made just by opening the page.** Each card has a
"Check" button; clicking it fetches `/health/check/<server_id>`, which
opens one short-lived, read-only connection to that single server, runs a
handful of cheap status queries, and returns an HTML fragment that's
swapped into just that card (plain JS, `app/static/js/health.js`, no
framework). Other cards are untouched - this is the "click Replication,
only replication loads" pattern applied to Health, and it's the template
every future module should follow.

Per engine (`app/modules/health/checks.py`):
- **MySQL / MariaDB** (pymysql): version, uptime, current connections,
  max connections, threads running - via `SHOW GLOBAL STATUS` / `SHOW VARIABLES`.
- **PostgreSQL** (psycopg2): version, uptime (via `pg_postmaster_start_time()`),
  active connections from `pg_stat_activity`, `max_connections`.
- **MongoDB** (pymongo, `directConnection=True` so it checks exactly the
  node in inventory, not the whole replica set): version, uptime,
  connections from `serverStatus`.

A connection-pressure percentage (current/max) drives the green/yellow/red
status badge; an unreachable or erroring server always reports **CRITICAL**
with the underlying error message - checks never raise or crash the page,
they always return a result dict (see the module docstring for why this
matters operationally).

Connect/query timeouts are short and configurable via
`REMOTE_CONNECT_TIMEOUT_SECONDS` / `REMOTE_QUERY_TIMEOUT_SECONDS` in `.env`,
so one hung customer server can never hang this dashboard.

## Future improvements (Phase 2, as scoped in the original brief)

- **Backup, Slow Queries, Locks/Blocking, Users/Privileges,
  Logs** modules, each as an independent blueprint, each loading only on
  click (no eager loading), per the "runtime troubleshooting" requirement.
- **Flask-Migrate/Alembic** once the schema needs versioned migrations
  instead of `create_all()`.
- **Authentication & RBAC**, audit logging, SSO/LDAP — explicitly called
  out as Phase 2 in the original brief; not needed for a single-DBA
  internal tool today but the blueprint structure won't need rework to add it.
- **AI Recommendations, PMM/Grafana/CloudWatch integration, Slack/Teams/
  Email alerts, plugin system** — all additive, all fit as new modules
  without touching this skeleton's core.
