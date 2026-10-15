# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Flask-based internal dashboard for DBAs managing many customer database
fleets across MySQL, MariaDB, MongoDB, and PostgreSQL. It is **agentless**:
nothing is installed on customer DB servers. Every module connects remotely
using credentials stored (Fernet-encrypted) in the tool's own inventory
database, or reads log files that customer servers push/are pulled from via
SSH. The inventory database (this app's own metadata store — `projects`,
`servers`, `tool_users` tables) is a separate MySQL/PostgreSQL server from
any database being monitored.

## Commands

```bash
pip install -r requirements.txt

cp config/.env.example .env     # then edit: INVENTORY_DB_*, FERNET_KEY, SECRET_KEY
python init_db.py               # create inventory tables (see gotcha below)

python run.py                   # dev server, http://<host>:8080/
gunicorn -w 2 -b 0.0.0.0:8080 run:app   # production

pytest -v                       # full suite
pytest tests/test_health.py -v          # single file
pytest tests/test_health.py::test_name -v   # single test
```

Tests run against in-memory SQLite (`TestingConfig` in `app/config.py`), so
the suite needs no real MySQL/Postgres server or driver installed — this is
test-only; production always uses the configured MySQL/PostgreSQL inventory
server. `tests/conftest.py` sets dummy `FERNET_KEY`/`SECRET_KEY` before
importing the app, and its `authed_client` fixture logs in for real via
`POST /login` rather than injecting a session.

**`init_db.py` is currently broken as written**: its `__main__` block calls
`_run_migrations()` and `_init_rbac()`, neither of which is defined or
imported anywhere in the codebase — running it as documented raises
`NameError`. Only `db.create_all()` actually runs (table creation). There is
also no admin-seeding step anywhere: a fresh install has zero `ToolUser`
rows and no way to log in until one is inserted manually (e.g. via Flask
shell — `make_shell_context` in `app/__init__.py` exposes `db`, `Project`,
`Server`, `ToolUser`).

## Architecture

**App factory**: `app/__init__.py::create_app()` wires config, logging
(rotating file handler + console, `logs/dba_tool.log`), Flask-SQLAlchemy
(`app/extensions.py::db`), Flask-Login (`app/auth.py`), one blueprint per
module (`_register_blueprints`), error handlers, and a background
APScheduler (`app/scheduler.py`, skipped under `TESTING`).

**Config resolution**: `app/config.py::get_config()` picks
Development/Production/Testing by `APP_ENV` env var (default production).
All config is env-driven — see the full var list by grepping
`os.environ.get(` under `app/`; `config/.env.example` now covers audit
retention, auth-pattern detection, and connection-pattern rollup/
detection vars (see "Audit logging, RBAC V2, and connection-pattern
anomaly detection" below) but still omits `PMM_*`.

**Two separate "user" concepts — do not conflate them:**
- `app/models/tool_user.py::ToolUser` — accounts for logging into *this
  tool*, with an RBAC hierarchy `admin > dba > readonly > viewer`
  (`app/auth.py::role_required` for exact-role match, `min_role_required`
  for a privilege floor). Managed under the `admin` blueprint.
- `app/modules/users/` — a monitoring module that reads **database
  accounts/privileges on monitored servers** (`mysql.user`, PG `pg_roles`,
  Mongo `usersInfo`) and flags risky grants (SUPER/FILE/GRANT OPTION/etc).
  Completely unrelated to `ToolUser` despite the name collision.

**RBAC V2 coexists with the legacy role hierarchy above, layered on top
of it, not a replacement**: `app/models/rbac.py`'s `Role`/`Permission`/
`RolePermission` tables plus `ToolUser.role_id`, seeded by
`app/rbac_v2_seed.py` (the permission catalog — grep `PERMISSIONS` there
for the full list, e.g. `audit.view`, `audit.export`). Routes migrated to
this model use `app/auth.py::permission_required(key)` instead of
`role_required`/`min_role_required` — it fails closed on an unknown/
removed permission key (denies everyone, including admin, rather than
silently granting or denying based on a typo) and, for every `/api/`-
prefixed route, returns a JSON 403 instead of the HTML redirect
`role_required`/`min_role_required` give on denial (see
`app/auth.py::_wants_json_response`). Not every module has been migrated
— `role_required`/`min_role_required` and `permission_required` are both
live, in different modules, by design. `app/navigation.py`'s sidebar is
presentation-only either way; the real boundary is always the route's
own decorator.

**RBAC is inconsistently enforced**: `query_monitor`'s kill/bulk-kill/explain
routes import `min_role_required`/`ToolRole` but never apply them — those
routes are gated only by `@login_required`, so any logged-in user (even
`viewer`) can kill queries/connections, unlike the `admin` blueprint's RBAC
CRUD which is properly gated by `role_required(ToolRole.ADMIN)`. Be aware of
this when touching either module.

**One blueprint per module** (`app/modules/<name>/`), each self-contained
and registered with one line in `_register_blueprints`. Adding a module
means a new folder + one registration line — nothing else changes. Note the
blueprint-name-vs-URL-prefix mismatch: the `log_analyzer` module registers
as blueprint `slow_log_insights` (folder `log_analyzer`) under URL prefix
`/slow-log-insights`.

**The click-to-check pattern** (used by health, replication, storage,
slow_queries, servers, query_monitor): the index page loads instantly and
lists servers as cards — **opening a list page makes zero connections to
customer servers.** Each card has a "Check" button; clicking it hits a
per-server endpoint that opens one short-lived, read-only, tightly-timed
connection (`REMOTE_CONNECT_TIMEOUT_SECONDS`/`REMOTE_QUERY_TIMEOUT_SECONDS`),
runs cheap status queries, and returns **JSON** (not an HTML fragment). The
matching `app/static/js/<module>.js` fetches that JSON and builds the result
DOM with `document.createElement` — no `innerHTML` of markup, no Jinja
fragment templates. Checks must never raise: every `checks.py` always
returns a result dict, with unreachable/erroring servers reporting
CRITICAL + the underlying error text, so one hung/broken customer server
can never hang or crash the dashboard. Any new operational module should
follow this same shape.

**Per-engine dispatch** is the norm throughout `checks.py`/`explainer.py`/
`killer.py` files: MySQL/MariaDB via `pymysql`, PostgreSQL via `psycopg2`,
MongoDB via `pymongo` (with `directConnection=True` where a single node's
own state is wanted, vs relying on `replSetGetStatus`/`serverStatus` where
the whole replica set's view is wanted). Look at the existing engine
branches in a neighboring `checks.py` before adding a new query — the
threshold/status-escalation philosophy (WARNING at moderate degradation,
CRITICAL at a hard failure or breach) is meant to be consistent across
modules.

**Query Monitor** (`app/modules/query_monitor/`) adds destructive actions on
top of the check pattern: `killer.py` distinguishes `soft` kill (cancel the
query — MySQL `KILL QUERY`, PG `pg_cancel_backend`) from `hard` kill (drop
the connection — MySQL `KILL`, PG `pg_terminate_backend`; Mongo only has one
mode via `killOp`). Bulk-kill loops individual kills so one failure doesn't
block the rest. `explainer.py` runs EXPLAIN/EXPLAIN ANALYZE per engine and
regex-extracts WHERE/ORDER BY columns from the raw query text (not the
catalog) to suggest ready-to-copy `CREATE INDEX` statements. For MongoDB,
which has no "explain a currently-running op by id," it reconstructs the op
from the `command_doc` captured out of `currentOp` and refuses `getMore` ops.

**PMM integration** (`app/modules/pmm/`, `pmm_service.py`) wraps PMM's
VictoriaMetrics PromQL endpoint (`/victoriametrics/api/v1/query[_range]`),
authenticated with a Bearer `PMM_API_KEY`. `Server.pmm_node_name` is the
join key between inventory rows and PMM's node labels; when blank, a server
just falls back to direct DB checks with no PMM data. Results are memoized
in a module-level dict with a flat 60s TTL; `/pmm/api/clear-cache` also
resets the lazily-created `PMMService` singleton so `.env` changes apply
without a restart. Feeds both the dashboard KPI row and per-server
CPU/mem/disk sparklines on the server-detail page.

**Log tooling is three distinct, non-overlapping paths — don't assume they
share a pipeline:**
- `slow_log` (`/slow-log`) — an interactive **SSH-pull** wizard, MySQL/
  MariaDB and MongoDB only (no PostgreSQL support). Per-request SSH creds
  are never persisted; `log_detector.py` locates the remote log path via a
  normal DB connection, `ssh_service.py` (paramiko) execs a remote filter
  script into a remote temp file, SFTPs it down to `logs/slow_logs/`,
  deletes the remote temp copy, then `mysql_parser.py`/`mongo_parser.py`
  parse and fingerprint it locally. A background thread + in-memory `_jobs`
  dict backs the polling status endpoint — explicitly not durable across a
  restart, acceptable only because this is a single-DBA internal tool.
- `log_analyzer` (blueprint `slow_log_insights`, prefix `/slow-log-insights`)
  — a **push-based** system: a cron job on each monitored server gzips its
  log and `POST`s it to `/api/push`, authenticated by a shared `X-Token`
  header checked against `LOG_PUSH_TOKEN` (not per-user auth). Supports all
  four engines — reuses `slow_log`'s `mysql_parser`/`mongo_parser` for those
  two engines, and has its own `pg_parser.py` for PostgreSQL (which
  `slow_log` cannot handle at all). Files land under `LOG_STORE_PATH`
  (default `<repo>/logs/`), one directory per server plus a `.meta/`
  sidecar.
- `log_manual` (`/log-manual`) — no SSH, no push trigger; just browses
  whatever `log_analyzer`'s push endpoint has already deposited under
  `LOG_STORE_PATH` and runs the parse/diagnose job on a chosen file on
  demand.

**`app/modules/common/`** is an unregistered, empty placeholder blueprint —
the actual shared bits are `app/templates/common/` (navbar, generic error
page used by the 404/500 handlers) and `app/services/crypto_service.py`
(Fernet encrypt/decrypt, used by both `Server.password` and
`Server.ssh_password` property setters/getters).

**`servers/checks.py` vs `health/checks.py`**: `health` is the fast
dashboard-card check (connect, status, no history). `servers/checks.py`
backs the deeper server-detail page — direct DB introspection (buffer pool,
variables, processes, replication state) merged with PMM historical
timeseries (`hours`/`step` params) for sparklines.

**Background scheduler** (`app/scheduler.py`, APScheduler
`BackgroundScheduler`, one independent instance per gunicorn worker —
correctness across workers comes from PostgreSQL advisory locks, not
from there being a single scheduler process): six possible jobs today —
`slow_log_cleanup` (nightly 03:00, pre-existing), `log_manual_cleanup`
(nightly 03:15), `audit_log_cleanup` (nightly 03:30), `auth_pattern_
detection` (every 5 min), `connection_rollup` (every 15 min, gated by
`CONNECTION_ROLLUP_ENABLED`, default `false`), `connection_pattern_
detection` (every 15 min, gated by `CONNECTION_PATTERN_DETECTION_ENABLED`,
default `false` — both monitoring flags are independent of each other).
`get_job_status()` exists for surfacing job state in an admin panel but has
no callers anywhere — not wired into any route yet.

**Data model**: `Project` (customer grouping) → `Server` (one row per DB
node, any engine/role — `db_type`, `role`, connection fields, optional SSH
fields, `pmm_node_name`). Topology (e.g. "1 primary + 8 replicas" vs "15
Mongo nodes") is just rows with different `role` values on one flexible
table, not per-engine schemas. `ToolUser` is unrelated to `Server`/`Project`
(see RBAC note above). Audit/anomaly-detection tables (all additive,
`db.create_all()`, no Alembic anywhere in this repo — see below):
`AuditLog` (`app/models/audit_log.py`); `KnownSourceIP`
(`app/models/auth_pattern.py`, Category A — this tool's own login
history); `ConnectionHourlyStat`/`ConnectionKnownOperationCategory`
(`app/models/connection_pattern.py`, Category B — this tool's own
connections *to* customer servers, never customer-database-native
telemetry).

**Audit logging, RBAC V2, and connection-pattern anomaly detection
(Phases 1–6d)** — a large, additive subsystem layered on top of
everything above, read `docs/PHASE_6C_CONNECTION_PATTERNS.md` for full
detail before touching any of it:
- **Audit logging** (`app/services/audit_service.py`,
  `app/services/audit_events.py`): every event is one of three
  reliability tiers (`security_critical`/`administrative`/`operational`),
  written via `record_security_critical_event()` (no-commit, caller's own
  transaction), `record_standalone_security_event()`/`record_event()`
  (own commit, swallows a write failure rather than blocking the real
  action), never raw `AuditLog(...)` construction elsewhere. Retention is
  tiered (180 days security-critical, 15 days everything else,
  `app/services/audit_retention.py`). **Audit History Viewer**
  (`app/modules/audit_viewer/`, `/admin/audit-log/`) is the one place to
  browse/export it — server-rendered, no JSON API, gated by `audit.view`/
  `audit.export`.
- **Category A — auth pattern detection** (`app/services/
  auth_pattern_detection.py`): new-source-IP and repeated-login-failure
  detectors over this tool's *own* login history only.
- **Category B — connection instrumentation + anomaly detection**:
  `app/services/db_connection_audit.py::audited_connection()` is the
  *only* place that writes a `db_connection.success`/`db_connection.
  failure` event, wrapped around every direct connection this tool makes
  to a monitored server (one event per real connection, across every
  `checks.py`/`explainer.py`/`killer.py` et al.). `app/services/
  connection_rollup.py` (hourly per-server rollup) and `app/services/
  connection_pattern_detection.py` (three detectors: `new_operation_
  category`, `repeated_failures`, `volume_spike`) read that telemetry —
  never a customer database directly. Both the rollup job and the
  detection job are **disabled by default** (`CONNECTION_ROLLUP_ENABLED`/
  `CONNECTION_PATTERN_DETECTION_ENABLED`, both `false`) — confirm before
  assuming either is live in any given environment.
- **Connection Patterns Dashboard** (`app/modules/connection_patterns/`,
  `/admin/connection-patterns/`): read-only JSON APIs + a fleet dashboard
  + a per-server drill-down page, Chart.js, reusing `audit.view` (no new
  permission). Never opens a customer-database connection itself — it
  only reads what the rollup/detection jobs already recorded. `audit.view`
  is global (no project-level ACL exists anywhere in this app); the
  dashboard's project/engine/server filters are query-narrowing
  conveniences, not an access-control boundary.

## Known stale/leftover state

- `README.md` predates the auth/RBAC system and several modules
  (query_monitor, pmm, slow_log, log_analyzer, log_manual, users, admin) —
  it still says "No authentication/RBAC" and only documents Projects/
  Servers/Health/Replication/Storage. It also predates all of Phases 1–6d
  (audit logging, RBAC V2, `audit_viewer`, auth/connection pattern
  detection, `connection_patterns`) — none of that is mentioned in it
  either. Trust the code (and `docs/PHASE_6C_CONNECTION_PATTERNS.md` for
  the Phase 6c/6d subsystem specifically) over the README for anything
  beyond Projects/Servers/Health/Replication/Storage.
- The repo root has stale, out-of-date duplicate copies of three files that
  actually live under `app/`: `pmm_service.py`, `custom.css`, `detail.html`.
  They are **not imported/served from anywhere** — the real, actively-edited
  files are `app/modules/pmm/pmm_service.py`, `app/static/css/custom.css`,
  `app/templates/servers/detail.html` (all newer and non-identical to the
  root copies). Edit the `app/` versions; don't confuse the two.
- `servers/checks.py` defines `collect_server_detail()` and its PMM
  dispatcher twice (byte-for-byte identical blocks) — harmless dead
  duplication, safe to remove if you're in that file anyway.
