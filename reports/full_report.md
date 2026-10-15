# DBA Tool — Full Review Report

Combined output of a read-only architecture, functionality, DBA-domain, security, and production-readiness review. No code modified, no destructive commands run, no live database touched. Source documents: `docs/review/DBA_TOOL_ARCHITECTURE_REVIEW.md`, `DBA_TOOL_CAPABILITY_INVENTORY.md`, `DBA_TOOL_ENGINE_SUPPORT_MATRIX.md`, `DBA_TOOL_SCHEMA_DIFF_REVIEW.md`, `DBA_TOOL_SECURITY_REVIEW.md`, `DBA_TOOL_PRODUCTION_READINESS_REVIEW.md`, `DBA_TOOL_LESSONS_LEARNED.md`.

---

# Executive Summary

**What it is.** An agentless Flask 3.0.3 dashboard for DBAs managing MySQL/MariaDB/MongoDB/PostgreSQL fleets. Nothing is installed on monitored servers; every check opens a short-lived, read-only, timeout-bounded connection on click. A separate inventory MySQL/PostgreSQL database holds the tool's own metadata (projects, servers, tool users).

**Architecture.** App-factory Flask, one blueprint per module (19 modules), Flask-SQLAlchemy + 6 models total, Flask-Login RBAC, Fernet-encrypted credentials, APScheduler for two local-filesystem-only nightly cleanup jobs, vanilla-JS frontend with no build step, zero real-time channel (polling only). No plugin/provider interface exists — every module reimplements its own per-engine dispatch. `apscheduler`, `requests`, and `gunicorn` are used throughout but missing from `requirements.txt` — a clean install breaks.

**Supported engines.** MySQL, MariaDB, MongoDB, PostgreSQL only — confirmed via full-repo grep, no trace of Oracle/SQL Server/Redis/Elasticsearch/Cassandra/Kafka anywhere. MariaDB is silently unsupported in Schema Diff despite working everywhere else.

**Fully implemented.** Health/Replication/Slow-Queries/Storage current-size checks (all engines, never-raise contract verified), Runtime Query kill/EXPLAIN mechanics, all three log-analysis paths (SSH-pull, push, manual-browse), Schema Diff's snapshot extraction and comparison engine, Index Impact Tester's real benchmark execution, Admin RBAC CRUD, PMM integration.

**Partial/unfinished.** Storage "Growth" (no history, no forecasting — current-size only), Health's frontend (reads JSON fields the backend never sends), Dashboard health-KPI counts (hardcoded 0), `log_analyzer`'s own cleanup job (written, never scheduled), `crypto_service`'s documented-but-missing key-rotation function, MariaDB in Schema Diff.

**Top 10 strongest features.** (1) Click-to-check list-page discipline. (2) Never-raise check contract, two layers deep. (3) Replication module's byte-level WAL/LSN + inactive-slot detection. (4) Storage's per-engine fragmentation/bloat/auto-increment-exhaustion heuristics. (5) Schema Diff's snapshot-not-live architecture with hard-won explicit-database-selection design. (6) MongoDB document-shape query fingerprinting. (7) `log_manual`'s atomic multi-worker-safe job store. (8) Ready-to-copy index-suggestion generation from filter-field extraction. (9) Sound RBAC *model* (4-tier hierarchy, properly applied in `admin`/`service_management`). (10) Fernet credential encryption with clean encapsulation.

**Top 10 architectural weaknesses.** (1) No per-engine dispatch abstraction — three modules independently compute replication lag with three different threshold sets. (2) No historical/time-series model anywhere. (3) In-memory-only job tracking in two of three log modules — broken today under the documented `-w 2` production command. (4) APScheduler runs once per worker, unguarded — cleanup jobs double-fire in production. (5) Byte-identical duplicate function definitions found in two separate files. (6) No pagination on Schema Diff results or servers/projects lists. (7) Six env vars used in code but absent from `.env.example`. (8) Missing dependencies in `requirements.txt`. (9) Doc/code drift in several places (scheduler job count, JSON-fragment-vs-JSON contract, Schema Diff export completeness). (10) No plugin/provider interface, so every new engine-aware feature starts from scratch.

**Top 10 security/production risks.** (1) **Critical** — PostgreSQL EXPLAIN endpoint: stacked-statement SQL injection, reachable by the lowest-privilege role. (2) **High** — `query_monitor` kill/bulk-kill/explain: RBAC imported, never applied. (3) **High** — Index Impact Tester: zero RBAC on real destructive DDL/DML. (4) **High** — `log_analyzer` push endpoint: path traversal → arbitrary file write, gated only by a static shared token. (5) **Medium-High** — `log_manual`: path traversal → arbitrary file read. (6) **Medium** — MySQL EXPLAIN ANALYZE executes arbitrary SELECT text. (7) **Medium** — no CSRF protection anywhere in the app. (8) **Medium** — Index Impact Tester is an SSRF-shaped internal-probe primitive for the lowest role. (9) **Medium** — no TLS on any monitored-server connection, any engine. (10) **Zero historical persistence + zero real alerting** — the tool cannot notify anyone of anything without an open browser tab.

**Top DBA workflows worth preserving.** Click-to-check health/replication/storage/slow-query monitoring; soft-vs-hard kill distinction; auto-increment/sequence exhaustion detection; inactive-replication-slot detection; per-engine slow-query fingerprinting and index suggestion; snapshot-based cross-environment schema comparison with human-confirmed database alignment.

**Schema Diff findings.** Most architecturally mature module in the codebase. Snapshot-vs-snapshot only, never live; rich object coverage for MySQL/PostgreSQL, deliberately narrow for MongoDB. **Verified correctness bug**: composite index/constraint column-order differences are silently masked as a match (list-sorting in the comparator) — exactly the kind of difference a schema-diff tool exists to catch. MariaDB completely unreachable despite being advertised implicitly. No migration-SQL generation, no destructive-change flagging, no test coverage.

**Historical/monitoring model findings.** Zero time-series persistence anywhere in the data model — confirmed by enumerating all 6 model classes. Everything "historical" in the UI is either borrowed from PMM (external, 60s-cached) or a flat file on disk. This is the foundational gap behind both the missing-forecasting and missing-real-alerting findings.

**Features hidden outside the visible UI.** Index Impact Tester (newest module, highest risk, load-benchmark + real DDL); the DB-account/privilege-risk scanner (`users` module, unrelated to tool logins); Schema Diff's underlying snapshot-extraction CLI scripts and `SNAPSHOT_STORE_PATH`; `get_job_status()` (built, never wired to any route).

**Things that should NOT be carried forward.** Per-module reimplemented engine dispatch; RBAC primitives imported but unused; in-memory-only job state; client-side-only confirmation as a security control; convention-only (docstring-only) isolation for dangerous capability; unconfigured multi-worker background scheduling; ungitignored credential/schema-dump output; module names that promise more than the code delivers.

**Missing DBA capabilities.** *Evidenced-intent gaps*: health.js/backend JSON-contract mismatch, unscheduled `log_analyzer` cleanup, missing `rotate_key()`, MariaDB in Schema Diff. *Domain-analysis suggestions (not evidenced as intended here)*: persisted metric history, a real alert/notification pipeline, backup monitoring/restore, HA/failover awareness, migration-SQL generation, PII redaction in log/query display, a global outbound-connection concurrency throttle.

**Top lessons for a future platform.** Build the engine-neutral dispatch contract, the historical-metric model, and the destructive-action authorization guarantee *before* the third module that needs each of them — this tool's own inconsistencies (three drifted lag thresholds, two unauthorized kill/DDL surfaces) are the direct, observable cost of deferring exactly those three things.

**Foundation decisions expensive to add late.** (1) Per-engine provider/adapter interface. (2) Structurally-enforced destructive-action role gating (not decorator-by-convention). (3) A shared, hard-to-misuse query/command-building primitive. (4) A durable, multi-worker-safe job-execution model.

**Items that can safely wait.** Historical/time-series model (needed before alerting/capacity-planning features, not before today's check-and-display features); credential/target-scope isolation (needed before a *second* feature like Index Impact Tester exists, not urgently today); pagination-by-default (needed once a result set is observed to scale with fleet/schema/log size, not for genuinely small fixed lists).

**Overall production-readiness rating.** **Functional internal tool, not production-hardened for its own stated purpose.** Strong core instincts (agentless design, never-raise contract, sound RBAC *model*) are undermined by one Critical and two High authorization/injection findings on genuinely destructive actions reachable by the lowest-privilege role, a High arbitrary-file-write vulnerability gated only by a static token, and a complete absence of historical persistence or real alerting. All are fixable within the existing architecture — none require a rewrite — but none are cosmetic either, given the tool operates against real production database fleets today (evidenced by real, live customer credentials and schema dumps already sitting in the working tree).

---

# 1. Architecture Review

## 1.1 What it is

A Flask 3.0.3 server-rendered web application (app-factory pattern, `app/__init__.py::create_app()`) that gives DBAs a single dashboard over a fleet of MySQL/MariaDB/MongoDB/PostgreSQL servers. It is **agentless**: nothing is installed on monitored servers. Every check opens a short-lived, read-only, timeout-bounded connection from the Flask process itself (`pymysql`/`psycopg2`/`pymongo`), or — for two specific log-handling paths — pulls/receives log files via SSH or a pushed upload. The app's own metadata (`projects`, `servers`, `services`, `tool_users`) lives in a separate inventory MySQL/PostgreSQL database, accessed via Flask-SQLAlchemy.

## 1.2 Backend technologies

`requirements.txt` (verified full contents):
```
flask==3.0.3
flask-sqlalchemy==3.1.1
python-dotenv==1.0.1
cryptography==42.0.8
pymysql==1.1.1
psycopg2-binary==2.9.9
pymongo==4.7.3
paramiko==3.4.0
flask-login==0.6.3
openpyxl==3.1.5
pytest==8.2.2
```

**Finding — missing declared dependencies.** Three packages are imported and used throughout the codebase but never listed in `requirements.txt`:
- `apscheduler` — imported unconditionally in `app/scheduler.py:26`, invoked from `create_app()` on every app start (`app/__init__.py:49-50`). A clean `pip install -r requirements.txt` followed by `python run.py` raises `ModuleNotFoundError` at import time.
- `requests` — used by `app/modules/pmm/pmm_service.py:55` for all PMM integration.
- `gunicorn` — referenced in `README.md:98` and run.py as the production server, with a dangling `# Production WSGI server` comment in `requirements.txt:15` immediately before it, but no actual `gunicorn==` line.

This is the single most concrete "would break on a clean install" finding in the whole review. No `pyproject.toml`/`Pipfile` exists — `requirements.txt` is the only manifest.

## 1.3 Frontend technologies

- Bootstrap 5.3.3 via CDN, Tabler Icons 2.47.0 via CDN (`app/templates/base.html:9-10`).
- 100% vanilla JavaScript, one file per module under `app/static/js/` — no React/Vue/Alpine/htmx/jQuery anywhere.
- No build step: no `package.json`, no bundler config anywhere in the repo.
- Server-rendered Jinja2 templates, one `base.html` extended per module, with a light/dark/navy/slate theme + high-contrast setting driven by `ToolUser.theme`/`ToolUser.contrast`.

## 1.4 Database / storage technology

**Inventory DB**: MySQL or PostgreSQL (operator's choice via `INVENTORY_DB_ENGINE`), built from discrete env vars in `app/config.py::_build_sqlalchemy_uri()`. Connection pooling: `pool_size`/`max_overflow` from env (default 5/5), `pool_recycle=1800`, `pool_pre_ping=True`.

**Models** (`app/models/*.py` — six total, this is the entire persisted data model of the tool):

| Model | Purpose |
|---|---|
| `Project` | Customer/grouping entity |
| `Server` | One row per monitored DB node — engine, role, connection fields, optional SSH fields, `pmm_node_name`, Fernet-encrypted password |
| `Service` | A pure logical label (name + engine) used to align "the same" DB instance across projects for Schema Diff — carries no connection info |
| `ToolUser` | Login account for this tool itself, RBAC role, password hash, password-reset fields |
| `LoadTestServer` | A **deliberately separate** connection profile for the Index Impact Tester, so load tests can never accidentally target a `Server` row |
| `LoadTestRun` | One row per Index Impact Tester benchmark run |

**No time-series/historical model exists at all** — confirmed by enumerating every `db.Model` subclass. Any "historical" view in the UI comes from either PMM's external VictoriaMetrics store (queried live) or flat files on disk (e.g. `log_manual`'s per-job JSON results).

**Test DB**: in-memory SQLite (`TestingConfig`), engine-agnostic via SQLAlchemy.

## 1.5 Application entry points

- `run.py` — loads `.env`, calls `create_app()` at module scope (the object gunicorn targets), only runs Flask's dev server under `if __name__ == "__main__"`.
- Production: `gunicorn -w 2 -b 0.0.0.0:8080 run:app` (documented, not pinned).
- **`init_db.py` is broken as shipped**: its `__main__` block calls `_run_migrations()` and `_init_rbac()`, neither defined nor imported anywhere in the codebase. Only `db.create_all()` (inside an unused `main()` function that the `__main__` block never calls) actually works. Running `python init_db.py` as documented raises `NameError`. There is also no admin-seeding step anywhere — a fresh install has zero `ToolUser` rows and no documented way to create the first admin account short of a manual Flask-shell insert.

## 1.6 Directory / module structure

One blueprint per module under `app/modules/<name>/`, 19 module folders total:

```
admin  common(unregistered)  dashboard  health  index_tester  log_analyzer  log_manual
pmm  projects  query_monitor  replication  schema_diff  servers  service_management
settings  slow_log  slow_queries  storage  users
```

`app/modules/common/` is confirmed empty and unregistered (not present in `_register_blueprints()`, `app/__init__.py:78-115`).

`index_tester` (Index Impact Tester) is the newest module (most recent commit) and is not documented in the project's own CLAUDE.md at all — a real drift between docs and code, independent of this review.

## 1.7 Configuration system

`app/config.py::get_config()`: explicit arg → `APP_ENV` env var → default `"production"`. Unknown env names silently fall back to `ProductionConfig`. Three config classes: `DevelopmentConfig` (`DEBUG=True`), `ProductionConfig` (`DEBUG=False`), `TestingConfig` (SQLite in-memory, `TESTING=True`).

**Undocumented environment variables** (present in code, absent from `config/.env.example`): `SLOW_LOG_RETENTION_DAYS`, `LOG_MANUAL_RETENTION_DAYS`, `PMM_URL`/`PMM_API_KEY`/`PMM_VERIFY_SSL`, `LOG_STORE_PATH`, `LOG_PUSH_TOKEN`, `SNAPSHOT_STORE_PATH` (Schema Diff), and the full mail block (`MAIL_SERVER`/`MAIL_PORT`/`MAIL_USERNAME`/`MAIL_PASSWORD`/`MAIL_FROM`/`MAIL_USE_TLS`) plus `SERVER_HOST` (used to build absolute password-reset URLs).

## 1.8 API architecture

Mixed, by design: server-rendered Jinja pages for navigation/list views (instant load, zero live connections), JSON APIs for the click-to-check actions and most `/api/*` endpoints. Doc/code drift found: the `health` module's own route docstring and `README.md:225-226` both still say checks return "an HTML fragment" — the actual code returns `jsonify(result)` (JSON).

## 1.9 Background jobs / scheduling

`app/scheduler.py` — APScheduler `BackgroundScheduler(daemon=True)`, skipped entirely under `TESTING`. **Two** registered jobs (not one, as the project's own CLAUDE.md states):
- `slow_log_cleanup`, 03:00 daily — deletes `logs/slow_logs/*` older than `SLOW_LOG_RETENTION_DAYS`.
- `log_manual_cleanup`, 03:15 daily — deletes Log Insight Manually's `.meta/*_results.json` + paired job/individual-query files older than `LOG_MANUAL_RETENTION_DAYS`.

Both jobs touch only the local filesystem, never a monitored server. `get_job_status()` exists (for a future admin panel) with confirmed zero callers anywhere in the codebase.

**Multi-worker risk, not addressed anywhere in code or docs**: with `gunicorn -w 2`, each worker process starts its own independent `BackgroundScheduler` — the two cleanup jobs would run twice nightly, one per worker. No lock/leader-election exists to prevent this.

## 1.10 Real-time mechanisms

None. No WebSocket, SSE, or push channel anywhere in the codebase. All status polling (job progress, etc.) is plain `fetch()` on a `setInterval` loop.

## 1.11 Agents / collectors

Confirmed: everything is on-demand ("click-to-check"). No always-running collector process exists anywhere except the two local-filesystem-only cleanup jobs above. Every `checks.py` across health/replication/storage/slow_queries/servers/query_monitor opens one short-lived connection per click, always closes in `finally`, and is designed to never raise.

## 1.12 Plugin / provider abstraction

**None exists.** No ABC/Protocol/interface for per-engine dispatch anywhere in the codebase. Dispatch is plain `if/elif` branching on `Server.db_type`, repeated independently in every module that needs it (health, replication, storage, servers, query_monitor, schema_diff each have their own copy of essentially the same three-way branch). This is the architecture review's single most important forward-looking finding.

## 1.13 Docker / CI/CD

No Dockerfile, docker-compose, or `.dockerignore` anywhere in the repository. CI: `.github/workflows/tests.yml` — single job, `pytest -v` via `python -m pytest` on Python 3.10, triggered on push/PR to `master`. Given the missing-dependency finding in §1.2, this CI workflow is only reliable if the runner environment happens to already have `apscheduler` cached/pre-installed.

## 1.14 External integrations

- **PMM** (`app/modules/pmm/pmm_service.py`) — wraps PMM's bundled VictoriaMetrics PromQL endpoints (`/victoriametrics/api/v1/query[_range]`), Bearer-token auth via `PMM_API_KEY`, 60-second flat in-process cache, `Server.pmm_node_name` as the join key. This is the *only* outbound HTTP integration in the codebase.
- **SMTP email** — used for exactly two purposes: the forgot-password/reset-password flow (`app/auth.py`) and an on-demand Index Impact Tester report email (`app/modules/index_tester/report_builder.py`, a near-duplicate SMTP block). No Slack/Teams/PagerDuty/webhook integration exists anywhere.

## 1.15 Dependency direction between modules

Mostly matches the "one blueprint per module, self-contained" framing, but not entirely — a handful of modules import helper functions (never routes) directly from other modules, always one-directional, never circular:
- `projects`/`servers` → `schema_diff.loader` (for `project_dir`)
- `servers` → `pmm.pmm_service`
- `log_manual`/`log_analyzer` → `slow_log`'s `mysql_parser`/`mongo_parser`, and `log_manual` → `log_analyzer.pg_parser`

## 1.16 Architecture diagram

```mermaid
flowchart TB
    Browser["Browser (DBA user)"]

    subgraph FlaskApp["Flask App — app/__init__.py::create_app()"]
        direction TB
        Auth["auth.py — Flask-Login, RBAC decorators"]
        subgraph Blueprints["One blueprint per module (app/modules/*)"]
            direction LR
            Dash["dashboard"]
            Health["health"]
            Repl["replication"]
            Storage["storage"]
            SlowQ["slow_queries"]
            QMon["query_monitor"]
            Servers["servers / projects"]
            PMMbp["pmm"]
            SlowLog["slow_log (SSH-pull)"]
            LogAnalyzer["log_analyzer (push)"]
            LogManual["log_manual"]
            SchemaDiff["schema_diff"]
            IdxTester["index_tester"]
            Admin["admin / settings / users / service_management"]
        end
        Scheduler["APScheduler — nightly local cleanup jobs only"]
    end

    subgraph Services["app/services + app/models"]
        Crypto["crypto_service.py — Fernet encrypt/decrypt"]
        Models["Project / Server / Service / ToolUser / LoadTestServer / LoadTestRun"]
    end

    InventoryDB[("Inventory DB — MySQL or PostgreSQL")]

    subgraph CustomerFleet["Customer DB servers (agentless, remote)"]
        direction TB
        MySQLSrv[("MySQL / MariaDB")]
        PGSrv[("PostgreSQL")]
        MongoSrv[("MongoDB")]
    end

    PMMExt["PMM / VictoriaMetrics (external)"]
    CronPush["cron job on customer server (gzip + POST)"]
    SSHTarget["customer server (paramiko SSH/SFTP)"]

    Browser -->|session cookie| Auth --> Blueprints
    Health -->|short-lived, read-only, timed| CustomerFleet
    Repl --> CustomerFleet
    Storage --> CustomerFleet
    SlowQ --> CustomerFleet
    QMon -->|EXPLAIN, KILL / cancel| CustomerFleet
    Servers --> CustomerFleet
    Blueprints --> Models --> InventoryDB
    Models --> Crypto
    PMMbp --> PMMExt
    Servers -.->|pmm_node_name| PMMbp
    SlowLog -->|SSH exec + SFTP pull| SSHTarget
    CronPush -->|POST /slow-log-insights/api/push| LogAnalyzer
    LogAnalyzer -->|writes| LogStore[("LOG_STORE_PATH")]
    LogManual -->|reads/parses on demand| LogStore
    SchemaDiff -->|reads pre-extracted JSON only, no live connection| Snapshots[("snapshots/ — SNAPSHOT_STORE_PATH")]
    Scheduler --> LogStore
    IdxTester -->|dedicated LoadTestServer only, never Server| LoadTarget[("dedicated load-test instance")]
```

## 1.17 Doc-vs-code discrepancies found

1. Scheduler job count: docs say one nightly job; code registers two.
2. `make_shell_context` also exposes `Service`, not just `db, Project, Server, ToolUser`.
3. Health/README both say checks return an "HTML fragment"; code returns JSON.
4. `apscheduler`/`requests`/`gunicorn` used throughout but absent from `requirements.txt`.
5. `index_tester` module entirely undocumented in the project's own architecture notes.

---

# 2. Complete Capability Inventory

Every capability below was verified against actual code, not menu labels. Implementation status uses: Fully implemented / Implemented but limited / Partially implemented / UI only-placeholder / Backend only / Experimental / Dead-unused / Not implemented / Cannot determine.

## Dashboard

- **Purpose**: landing page KPI/server-count summary.
- **Frontend**: `app/templates/dashboard/`, client-side fetch of `/api/server-counts` and (separately) PMM metrics.
- **Backend**: `app/modules/dashboard/routes.py` — two routes. `index()` renders with no data. `server_counts()` queries only the inventory DB (`Server`/`Project` counts) — **zero connections to monitored servers**.
- **Key finding**: health-status fields (`healthy`/`warning`/`critical` counts) are hardcoded to `0` in the route — not computed from any check history, because no check history is ever persisted anywhere in the app.
- **Implementation status**: Implemented but limited.
- **Key files**: `app/modules/dashboard/routes.py`.

## Alerts

- **Purpose**: fleet-wide alert list.
- **Finding**: no `Alert` model exists anywhere in `app/models/`. The only related code is a per-request, non-persisted `alerts: []` list built fresh inside `servers/checks.py`'s deep-check function (populated in exactly one place — inactive-replication-slot detection). No rule engine, no deduplication, no acknowledgement workflow, no notification channel.
- **Implementation status**: Not implemented (as a real alerting system). What exists is an ephemeral, per-check-call visual status.
- **Key files**: `app/modules/servers/checks.py`.

## Inventory — Projects / Servers

- **Purpose**: core inventory — `Project` (customer grouping) → `Server` (one row per DB node, any engine/role).
- **Backend**: `app/modules/projects/routes.py`, `app/modules/servers/routes.py`, `app/modules/servers/checks.py` (deep server-detail page, merges live DB introspection with PMM historical timeseries via `hours`/`step` params).
- **Discovery model**: **100% manual entry.** No network/cloud scanning exists anywhere — every host/port/credential field is typed into a form by a human.
- **Known limitations**: `collect_server_detail()` and its PMM dispatcher are defined twice, byte-for-byte identical, in `servers/checks.py`. A second, independent dead-code artifact was found: an orphaned unreachable copy of `_validate_server_form`'s body after a `return` statement in `server_detail_api`.
- **Implementation status**: Fully implemented (manual CRUD + live detail introspection); Not implemented (automated discovery).
- **Key files**: `app/modules/projects/routes.py`, `app/modules/servers/routes.py`, `app/modules/servers/checks.py`, `app/models/project.py`, `app/models/server.py`.

## Monitoring — Health

- **Purpose**: fast, per-server up/down + resource-pressure check, dashboard-card pattern.
- **Backend**: `app/modules/health/checks.py`, `routes.py`.
- **Engines**: MySQL/MariaDB, PostgreSQL, MongoDB — each with a distinct metric set (connection pressure 75/90% shared threshold helper; MySQL additionally checks buffer-pool hit ratio, tmp-disk-table %, QPS; PG is purely connection-pressure-based with no replication folded in; MongoDB adds WiredTiger cache %, queued ops, and a 30-second replica-lag escalation inconsistent with MySQL's 60/300-second thresholds).
- **Never-raises contract**: confirmed at two layers — every engine function has its own try/except/finally, and the route wraps the whole dispatcher in a second try/except.
- **Known limitations**: **the frontend (`health.js`) reads response JSON fields (`d.qps`, `d.buffer_pool_hit`, `d.warnings`, `d.criticals`, etc.) that the backend never actually produces** — a real, verified schema mismatch.
- **Historical health**: none — every result is ephemeral.
- **Implementation status**: Implemented but limited.
- **Key files**: `app/modules/health/checks.py`, `app/modules/health/routes.py`, `app/static/js/health.js`.

## Monitoring — Replication

- **Purpose**: dedicated topology/lag/slot health page, deeper than Health's connection-pressure view.
- **Engines**: MySQL/MariaDB (`SHOW REPLICA STATUS` with fallback to `SHOW SLAVE STATUS`, handles both old/new column names); PostgreSQL (`pg_stat_replication`, `pg_replication_slots` with byte-level `pg_wal_lsn_diff`, explicitly commented as a "silent killer" check); MongoDB (`replSetGetStatus` + `replSetGetConfig`, `directConnection=True`).
- **Patroni**: not present anywhere in the codebase.
- **Topology detection**: hybrid — MySQL/PG role manually set (`Server.role`), MongoDB role live-detected every check.
- **Alert thresholds**: MySQL/PG lag ≥300s critical, ≥60s warning; MongoDB ≥300s critical, ≥30s warning (secondaries only) — **the 30s vs 60s threshold inconsistency between Mongo and MySQL/PG is a verified inconsistency**.
- **Cross-module duplication**: three separate code paths (`health/checks.py`, `replication/checks.py`, `servers/checks.py`) each independently re-derive primary/replica state and lag with slightly different thresholds.
- **Failover/timeline awareness**: absent.
- **Implementation status**: Implemented but limited.
- **Key files**: `app/modules/replication/checks.py`, `app/modules/health/checks.py`, `app/modules/servers/checks.py`.

## Monitoring — Storage & Growth

- **Purpose**: per-engine database/table/index size reporting plus fragmentation and datatype-ceiling warnings.
- **Backend**: `app/modules/storage/checks.py` (summary card), `app/modules/storage/drilldown.py` (unbounded drill-down pages, documented exception to the never-raise rule).
- **Table-level**: MySQL fragmentation heuristic (`data_free / total`), Postgres dead-tuple ratio, MongoDB compression ratio — all useful, well-established DBA signals.
- **Confirmed absent**: OS/host disk usage (lives in a different module via PMM); Postgres schema-level rollup; Postgres tablespace size (`pg_tablespace` never queried anywhere).
- **Growth rate / historical persistence / forecasting**: **entirely absent.** No `StorageHistory` model, no scheduled sampling job, no "days until full" projection logic anywhere.
- **Notable bug**: both the summary check and drill-down connect Postgres with a hardcoded `dbname="postgres"` regardless of which database was requested.
- **Implementation status**: (a) current-size reporting: Fully implemented at database/table/collection level, Not implemented at schema/tablespace/host-OS-disk level. (b) historical growth tracking: Not implemented. (c) forecasting: Not implemented.
- **Key files**: `app/modules/storage/checks.py`, `app/modules/storage/drilldown.py`.

## Monitoring — Slow Queries

- **Purpose**: live, in-memory-state slow-query snapshot (distinct from log-file-based tooling).
- **Sources**: MySQL `performance_schema.events_statements_summary_by_digest` + processlist; PostgreSQL `pg_stat_statements` (gracefully degraded if missing) + `pg_stat_activity`; MongoDB `system.profile`.
- **Thresholds**: running-query threshold user-configurable (default 5s); "worth investigating" floor (1s) hardcoded, consistent for MySQL/PG, not applied to MongoDB's top-patterns list.
- **Historical trend**: none.
- **Implementation status**: Fully implemented and internally consistent with the click-to-check contract.
- **Key files**: `app/modules/slow_queries/checks.py`.

## Monitoring — Runtime Queries (Query Monitor)

- **Purpose**: active sessions, blocking/locking detection, destructive kill/EXPLAIN actions.
- **Listing**: MySQL — long-running via processlist joined to `performance_schema.events_statements_current`, blocking via `data_lock_waits` with fallback to `INNODB_LOCK_WAITS`. PostgreSQL — `pg_stat_activity` filtered to `state='active'` (does **not** surface idle-in-transaction sessions), blocking via `pg_locks` self-join. MongoDB — `$currentOp` classified by `waitingForLock` (no blocker/waiter graph).
- **Kill actions**: soft (cancel) vs hard (drop connection) confirmed exactly as documented; bulk kill (MySQL/MariaDB only) loops individually, catches per-thread failures, continues.
- **EXPLAIN**: plain `EXPLAIN` by default; `EXPLAIN ANALYZE` (genuinely executes the query) gated SELECT-only for MySQL server-side (no equivalent guard confirmed for PostgreSQL). Index suggestions via regex-parsing raw query text (not catalog-based) — can misfire on complex queries.
- **Safety controls**: client-side JS `confirm()` dialogs only — not access controls, bypassed by direct API calls.
- **RBAC — critical finding**: `routes.py` imports `min_role_required`/`ToolRole` but never applies them anywhere. Every route gated only by `@login_required`. **Any authenticated user, including `viewer`, can kill arbitrary connections/queries and run EXPLAIN/EXPLAIN ANALYZE against any inventoried production server.**
- **Implementation status**: Functionally complete, security-incomplete.
- **Key files**: `app/modules/query_monitor/checks.py`, `killer.py`, `explainer.py`, `routes.py`.

## Management — Log Analyzer / Slow Log Insights (push-based)

- **Purpose**: passive receiver — a cron job on each monitored server gzips its log and `POST`s it to `/api/push`.
- **Auth**: shared `X-Token` header checked against `LOG_PUSH_TOKEN`, compared with plain `!=` (not constant-time).
- **Engines**: all four — reuses `slow_log`'s MySQL/Mongo parsers, own `pg_parser.py` (fragile to non-default `log_line_prefix`, fails silently).
- **Critical finding**: `/api/push`'s `server` and `date` form fields used **unsanitized** to build the on-disk write path — a path-traversal/arbitrary-file-write vulnerability gated only by the one static shared token.
- **Retention gap**: module's own `run_nightly_cleanup()` is never actually scheduled — pushed raw `.gz` logs accumulate indefinitely unless manually cleaned.
- **Implementation status**: Functional, but carries the single most severe security defect found in this entire review.
- **Key files**: `app/modules/log_analyzer/routes.py`, `app/modules/log_analyzer/pg_parser.py`.

## Management — Slow Log (SSH-pull wizard)

- **Purpose**: interactive, per-request SSH-pull for MySQL/MariaDB and MongoDB only — **PostgreSQL confirmed unsupported**.
- **Credential handling**: confirmed never written to disk/DB outside the per-request flow.
- **Command construction**: filter-script embedding is safe (Python `repr()`-escaped). **Two real command-injection surfaces found**: `estimate()` route's grep-preview commands, and a client-controlled `db_type` value spliced unescaped into a remote temp filename.
- **Job model**: in-memory-only `_jobs` dict — not durable across restart; frontend polling has no fallback for "not_found," spins forever.
- **Cleanup gap**: remote temp file deletion not guaranteed if SFTP download fails.
- **Implementation status**: Functional but with real, verified security holes.
- **Key files**: `app/modules/slow_log/routes.py`, `ssh_service.py`, `log_detector.py`, `mysql_parser.py`, `mongo_parser.py`.

## Management — Log Insight Manually (log_manual)

- **Purpose**: on-demand browse/diagnose over what `log_analyzer` has already deposited. The most recently and heavily developed module in the repo.
- **Job model — a genuine architectural improvement**: atomic, file-based job store (`LOG_STORE_PATH/.jobs/<id>.json`, write-to-temp + `Path.replace()`) — durable across restarts and correct under multi-worker deployment, unlike the two older modules' in-memory dicts.
- **Known limitation**: `filename` parameter joined into a filesystem path with no traversal check (lower severity, requires auth first).
- **Sensitive-data handling**: **no redaction anywhere in the triad** — raw query literal values (potential PII) are displayed and exported as-is.
- **Implementation status**: Fully implemented — the most mature and complete of the three log-tooling paths.
- **Key files**: `app/modules/log_manual/routes.py`.

## Management — Schema Diff

See Section 3 (dedicated deep review). Summary: snapshot-vs-snapshot only, explicit per-project database selection, rich object coverage for MySQL/PostgreSQL, deliberately narrow for MongoDB. **Critical correctness bug**: composite index/constraint column-order differences silently masked as a match. **MariaDB completely unreachable.** No migration-SQL generation, no destructive-change flagging, no test coverage.

## Management — Service Management

- **What it actually is**: a pure CRUD catalog for a `Service` label used only to let Schema Diff align "the same" logical instance across projects. **No route ever contacts a monitored server, opens SSH, or calls systemctl/Docker/anything else.**
- **RBAC**: the one module in the codebase with fully consistent gating.
- **Implementation status**: Fully implemented as a Service-catalog CRUD feature; Not implemented as the daemon/process-control capability its name suggests.
- **Key files**: `app/modules/service_management/routes.py`, `app/models/service.py`.

## Other modules found during full-repository sweep

### Index Impact Tester (`index_tester`) — newest module, highest operational risk

- **What it actually does — not simulated**: runs real DML (up to 200 concurrent worker threads) against a target server, then executes actual `CREATE INDEX`/`createIndex` DDL, then re-benchmarks.
- **No rollback**: confirmed — grep for `DROP INDEX` anywhere in the module returns nothing.
- **No content validation, no RBAC** — same class of gap as Query Monitor, for a strictly more destructive action set.
- **Mitigating, human-enforced-only control**: separate `LoadTestServer` model, docstring-only enforcement.
- **Implementation status**: Fully implemented, functionally — and the highest-risk module in the entire codebase.
- **Key files**: `app/modules/index_tester/routes.py`, `load_runner.py`, `data_generator.py`, `schema_reader.py`, `report_builder.py`.

### PMM Integration

Confirmed exactly as internally documented. A byte-identical stale copy of `pmm_service.py` exists at the repo root, confirmed dead.

### Settings, Admin, Users

Settings: per-`ToolUser` theme/contrast, appropriately ungated beyond login. Admin: properly ADMIN-gated RBAC CRUD with sound additional guards. Users: confirmed genuinely unrelated to `ToolUser` — reads real DB accounts/privileges on monitored servers, flags risky grants per engine.

---

# 3. Database Engine Support Matrix

FULL = complete, correct-looking coverage. PARTIAL = works but with real gaps. PLACEHOLDER = UI/model presence with no working logic. NONE = confirmed absent.

Engines actually referenced anywhere in the codebase: **MySQL, MariaDB, MongoDB, PostgreSQL** only. Oracle, SQL Server, Redis, Elasticsearch/OpenSearch, Cassandra, and Kafka have **zero references anywhere**.

| Capability | MySQL | MariaDB | MongoDB | PostgreSQL |
|---|---|---|---|---|
| Server inventory / CRUD | FULL | FULL | FULL | FULL |
| Health check | FULL | FULL | FULL | PARTIAL — no replication lag folded into health status |
| Replication topology/lag | FULL | FULL (shares MySQL path) | FULL (live role detection) | FULL (incl. byte-level WAL/LSN, replication slots) |
| Patroni awareness | NONE | NONE | n/a | NONE |
| Storage size | FULL | FULL | FULL (incl. compression ratio) | PARTIAL — hardcoded `dbname="postgres"` bug; no schema/tablespace rollup |
| OS/host disk usage | NONE in Storage module (exists via PMM in Servers module) | NONE | NONE | NONE |
| Storage growth history / forecasting | NONE | NONE | NONE | NONE |
| Slow query — live source | perf_schema digest + processlist | shares MySQL | `system.profile` | `pg_stat_statements` + `pg_stat_activity`, degrades gracefully |
| Runtime active-session / lock monitoring | FULL (`data_lock_waits` + legacy fallback) | shares MySQL | PARTIAL — simpler classification, no blocker/waiter graph | FULL (`pg_locks` self-join); no idle-in-transaction surfacing |
| Query kill — soft | FULL | shares MySQL | n/a | FULL |
| Query kill — hard | FULL | shares MySQL | FULL (only mode) | FULL |
| EXPLAIN | FULL | shares MySQL | FULL, 5 op types + `getMore` refusal | FULL |
| EXPLAIN ANALYZE | FULL, SELECT-only guard server-side | shares MySQL | n/a | FULL, guard not confirmed server-side |
| Index-impact benchmarking | FULL | assumed via MySQL path | FULL | FULL |
| Slow-log SSH-pull | FULL | FULL | FULL | **NONE — confirmed unsupported** |
| Slow-log push-based ingestion | FULL | FULL | FULL | FULL (fragile to non-default `log_line_prefix`) |
| Manual log browse/diagnose | FULL | FULL | FULL | FULL |
| Schema Diff — object extraction | FULL for tables/columns/keys/indexes; NONE for views/triggers/check-constraints | **NONE — confirmed completely unreachable** | PARTIAL — deliberately narrow, collections+indexes only | FULL — most complete coverage of any engine |
| Schema Diff — composite index/constraint column order | Silently masked as a match | n/a (unreachable) | Same masking bug | Same masking bug |
| DB-account / privilege risk scanning | FULL | assumed via MySQL | FULL | FULL |
| SSL/TLS on monitored-server connections | NONE confirmed | NONE | NONE | NONE |

**MariaDB**: treated as "use the MySQL path" everywhere in live-check modules — reasonable and working. **Not safe in Schema Diff**, where MariaDB is completely absent from the engine picker despite the extractor script's own docstring calling itself the "MySQL/MariaDB snapshot extractor."

**MongoDB**: consistently treated as structurally different rather than forced into a relational shape — a positive design choice (document-shape fingerprinting, deliberately narrow Schema Diff scope).

---

# 4. Schema Diff Deep Review

This is the most architecturally mature module in the codebase.

## 4.1 What can be compared

**Project-to-project, snapshot-vs-snapshot only — never live, never server-to-server, never name-matched.** Input: `engine` + `service_id` + a list of `{project_id, environment, database}` (2..N entries) + optional `baseline_project_id` + ignore-option flags. The module's own docstring states automatic name-based database alignment was tried twice and abandoned after breaking down on real customer naming divergence. There is no live-connection compare path at all.

## 4.2 Object coverage

| Object | MySQL/MariaDB | PostgreSQL | MongoDB |
|---|---|---|---|
| Tables | FULL | FULL | n/a (collections, FULL) |
| Columns | FULL | FULL | n/a |
| Primary/foreign/unique keys | FULL | FULL | n/a |
| Check constraints | NONE | FULL | n/a |
| Indexes | FULL | FULL (incl. method/predicate/included columns) | FULL |
| Views | NONE | FULL | n/a |
| Sequences | n/a | FULL | n/a |
| Functions/procedures | NONE | FULL, with SHA-256 definition hash | n/a |
| Triggers | NONE | FULL | n/a |
| Partitions | n/a | FULL | n/a |
| Extensions | n/a | FULL | n/a |
| Users/roles/permissions/grants | NONE, any engine | NONE | NONE |

MongoDB's narrow scope (collections + indexes only) is deliberate, not a gap.

## 4.3 Normalization model

No shared engine-neutral dataclass model exists. Each engine's raw extraction JSON is flattened into a plain dict per object name; one row-builder per object *type*. Engine-specific field names leak through with ad hoc `if "field" in sample` checks.

## 4.4 Comparison algorithm

Name-based alignment only, never positional; no fuzzy-matching for renames (always drop+add).

**Verified correctness bug: composite-index/PK/FK/unique-constraint column-order differences are silently masked as a match.** The internal `_norm()` function sorts every list value (including index/constraint `columns`) before comparing. A composite index whose leading-column order differs between two sites is reported identical — exactly the kind of structural difference that matters most for query performance. The raw unsorted values are still shown in the detail UI, so the summary row is actively misleading, not merely incomplete.

## 4.5 Engine abstraction

No cross-engine comparison possible or attempted. **MariaDB is confirmed completely unreachable end-to-end** — the engine picker, every API route's validation, and even the extractor script's own runtime guard all reject `"mariadb"`, despite `DatabaseType` having a `MARIADB` member and the extractor's own docstring calling itself the "MySQL/MariaDB snapshot extractor."

## 4.6 Filtering / ignore rules

Category-level toggles only (autoincrement/engine/charset/collation/storage-params/tablespace, all default on). No named per-table/per-column exclusion list.

## 4.7 Output format

Two-level severity (`match`/`soft`/`hard`). No third breaking-vs-informational tier, and (per §4.4) some genuinely breaking changes are mis-scored as `match`.

## 4.8 Migration SQL generation

**Absent entirely.** Report-only, never a reconciliation tool.

## 4.9 Destructive-change detection

No distinct signal for "this diff would delete data" — a missing column is scored identically to a cosmetic default-value difference.

## 4.10 Export / report functionality

CSV (summary-only) and JSON export exist. **Verified doc/code drift**: the project's own doc states JSON export includes "every field-level detail row already computed" — checked against a real saved result file, it does not; field-level rows are computed on demand and never persisted.

## 4.11 Snapshot model

Confirmed: point-in-time JSON export, produced by standalone CLI scripts with no Flask/live-DB dependency, written atomically, merged not overwritten. Triggered manually — nothing in this codebase schedules extraction automatically. Loader functions never raise on missing/corrupt snapshots.

## 4.12 Scale concerns

The `compare_sites()` docstring claims detail-row computation is deferred until a user opens an object — **this claim does not hold**: full field-by-field diffing runs for every matching object during the initial synchronous compare call, then is **recomputed a second time** on detail-page open. Entire result is one unpaginated JSON blob (already 274KB for a real 3-project/~1,455-object comparison). **No automated test coverage exists for this module at all.**

## Data-handling finding

Two untracked files under `scripts/schema_diff/` are real "Download extraction config" outputs containing a live plaintext database password for a real customer, **not covered by `.gitignore`**, with world/group-readable permissions. Real customer schema-dump files under `snapshots/` have inconsistent permissions across projects, and the entire `snapshots/` tree is likewise not gitignored. A routine `git add -A` would commit a live production credential.

## SCHEMA_DIFF_FINDINGS

**Worth conceptually preserving**: snapshot-not-live architecture; explicit per-project database choice over name-matching (a hard-won lesson from two failed attempts); Service as a pure label decoupled from connection metadata; merge-not-overwrite snapshot files; never-raise read path; atomic writes everywhere; definition hashing for functions/procedures; an explicit config-loading extension seam in each extractor.

**Would become problematic at enterprise scale**: composite-index/constraint column-order masking (systematic blind spot, not a one-off); no destructive-change classification; docstring-claimed-but-undelivered laziness plus duplicate detail-row computation; no server-side pagination or retention policy on cached results; MariaDB completely unreachable; ungitignored credentials/schema dumps with inconsistent permissions; zero automated test coverage.

---

# 5. Security Review

Static analysis only. No exploitation attempted. Each finding states which role tier can trigger it today, per the code.

## Critical

**PostgreSQL EXPLAIN endpoint allows stacked-statement SQL injection.** `app/modules/query_monitor/explainer.py` builds `f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {query}"` where `query` is taken verbatim from the request JSON body. `psycopg2`'s simple-query protocol runs multiple `;`-separated statements in one call. Reachable by **any authenticated role, including viewer**, because this route has no role gate beyond `@login_required`.

## High

- **`query_monitor` kill/bulk-kill/explain routes import RBAC primitives but never apply them.** Every action route carries only `@login_required`. Any logged-in account, including `viewer` (documented "dashboard only"), can kill arbitrary queries/connections and run EXPLAIN/EXPLAIN ANALYZE on any inventoried server.
- **Index Impact Tester has zero role gating for a genuinely destructive capability.** Any logged-in user can register a `LoadTestServer` pointing at any host and execute free-text DDL/DML against it, no rollback, no content validation.
- **`/log-analyzer/api/push` path traversal → arbitrary file write, gated only by a shared static token.** `server`/`date` form fields used unsanitized to build the on-disk write path; no character-set validation, no containment check. Reachable by anyone holding the shared token, no ToolUser login needed.

## Medium-High

**`log_manual`'s diagnose endpoint: unsanitized filename → arbitrary local file read.** Reachable by any authenticated role.

## Medium

- MySQL/MariaDB `EXPLAIN ANALYZE` executes attacker-supplied SELECT text, gated only by `@login_required`.
- No CSRF protection exists anywhere in the application — no `flask-wtf` dependency, no token on any state-changing route.
- Index Impact Tester's unrestricted `LoadTestServer` creation is an SSRF-shaped internal-network probe primitive for the lowest-privilege role.
- No SSL/TLS parameters found on any monitored-server database connection, any engine, any module.
- `SECRET_KEY` has an insecure literal fallback (`"change-me-in-.env"`) if unset.
- `slow_log`'s `estimate()` route and remote-temp-filename construction interpolate request-controlled values unescaped into SSH-executed shell commands (downgraded from High since exploitation requires already-valid SSH creds), and the wizard itself has no role gate.

## Low / Informational

Cleartext password-reset link logged when no SMTP configured; non-constant-time push-token comparison; `crypto_service.py` docstring references a non-existent `rotate_key()`; cosmetic log-line-forgery surface; dead `ssh_key_path` schema field.

## What was checked and found sound

`ToolUser` password hashing (pbkdf2-sha256, 256,000 iterations); forgot-password flow (strong tokens, 1-hour expiry, rate limiting, enumeration-resistant); parameterized SQL used correctly in the large majority of query-building code; SSH filter-script construction correctly escaped; `admin` blueprint properly and consistently RBAC-gated; `service_management` fully consistent RBAC; credentials Fernet-encrypted at rest, never logged.

## Severity summary

| Severity | Finding | Reachable by |
|---|---|---|
| Critical | PostgreSQL EXPLAIN stacked-statement SQL injection | Any logged-in role (viewer+) |
| High | query_monitor kill/bulk-kill/explain missing RBAC | Any logged-in role (viewer+) |
| High | index_tester zero RBAC on destructive DDL/DML | Any logged-in role (viewer+) |
| High | log_analyzer push-endpoint path traversal / arbitrary write | Shared push-token holder (no ToolUser login) |
| Medium-High | log_manual diagnose-endpoint path traversal / arbitrary read | Any logged-in role (viewer+) |
| Medium | MySQL EXPLAIN ANALYZE executes arbitrary SELECT | Any logged-in role (viewer+) |
| Medium | No CSRF protection anywhere | Any web attacker inducing a cross-site request |
| Medium | index_tester SSRF-shaped probe primitive | Any logged-in role (viewer+) |
| Medium | No TLS on any monitored-server connection | Network position |
| Medium | `SECRET_KEY` insecure fallback if unset | Misconfiguration-dependent |
| Medium | slow_log command injection + no RBAC on wizard | Any logged-in role (viewer+) |
| Low/Informational | Various (see above) | Varies, low impact |

---

# 6. Production Readiness Review

## Testing

7 test files, 50 test functions, all passing at time of review. All unit-style — either an unused loopback port or a monkeypatched driver. **No test connects to a real MySQL/PostgreSQL/MongoDB server.** No frontend/JS/E2E tests. Zero coverage for `admin`, `index_tester` (highest-risk module), `log_analyzer`'s vulnerable push endpoint, `log_manual`/`slow_log`'s SSH/SFTP paths, `schema_diff` (including the composite-index-order bug), `pmm`, `users`, `service_management`.

## Historical / time-series data model

Confirmed zero time-series models anywhere in `app/models/`. All "historical" data is either PMM-borrowed (live-queried, 60s-cached) or a disk flat-file. Health/replication-lag/storage-growth/slow-query trends are all ephemeral.

## Alerting — reality check

A visual status computed fresh on every click, with exactly one place in the entire codebase where anything resembling an "alert" is appended to a list — itself per-request and discarded immediately. No `Alert` model, no rule engine, no dedup, no ack workflow, no outbound notification channel. The tool cannot notify anyone of anything without an open browser tab.

## Performance / scale ceiling

List pages are architecturally sound at any scale — two flat inventory-DB queries, zero monitored-server connections at page load.

- **~100 servers**: nothing breaks; Health's `/check-multiple` capped at 20 per click is the one soft ceiling.
- **~1,000 servers**: `servers`/`projects` list pages render fully unbounded, no server-side pagination — DOM/page-weight grows linearly.
- **~10,000 DB instances / many concurrent users**: Schema Diff's unbounded result JSON, no global outbound-connection concurrency throttle anywhere, APScheduler's unconfigured executor pool would become a real ceiling if per-server periodic collection were ever added.

**Multi-worker correctness risk**: `gunicorn -w 2` means each worker runs its own independent scheduler (double-firing cleanup jobs) and the two older log modules' in-memory job dicts are invisible across workers — a real production deployment can silently show "job not found" depending which worker a request lands on. `log_manual` already solved this correctly; the fix isn't applied to the two older modules.

## Error handling / resiliency

"Never raise, always return a safe result dict" is real and consistently implemented across health/replication/storage/slow_queries/query_monitor, verified directly by reading the except blocks (two-layer defense: per-engine and route-level). One provider/DB failure cannot cascade.

## Observability

No correlation IDs, no tracing, no structured logging, no metrics pipeline. `get_job_status()` has zero callers — an admin has no in-app way to see whether the cleanup jobs are running.

## Code quality / maintainability signals

No per-engine dispatch interface (most consequential finding); confirmed duplicate byte-identical `collect_server_detail()`; a second independent instance of the same duplication pattern in `storage/checks.py`; an orphaned unreachable code block in `servers/routes.py`; three cross-cutting nearly-identical replication checks with drifted thresholds; undocumented env vars; missing declared dependencies.

## Overall production-readiness assessment

Genuinely useful, actively-developed internal tool with sound core instincts, **not production-ready as a multi-tenant or externally-exposed system today** for three concrete reasons: (1) Critical SQL injection + two High RBAC gaps on destructive actions reachable by the lowest-privilege role; (2) High path-traversal arbitrary-file-write gated only by a static token; (3) zero historical persistence and zero real alerting. None require an architectural rewrite; none are cosmetic either, given the tool operates against real production fleets today.

---

# 7. Lessons Learned

## Top ideas worth preserving (domain/capability ideas)

1. Click-to-check, never poll-by-default — the single most important scalability property in the tool.
2. "Never raise" as an enforced contract for anything touching a monitored server.
3. Threshold logic that escalates but never downgrades across signals.
4. Trust an explicit state flag over a possibly-stale derived number (e.g. `Replica_IO_Running=No` always wins).
5. Inactive-replication-slot detection for Postgres.
6. Auto-increment / sequence exhaustion detection.
7. Document-shape query fingerprinting for MongoDB.
8. WHERE/filter-field extraction feeding ready-to-copy index-suggestion commands.
9. Explicit per-project database selection for schema comparison, abandoning automatic name-matching.
10. Separate credential domains by capability tier (sound idea; enforcement was not — see below).

## Implementation worth reusing (technique-level)

Literal-stripping SQL fingerprint regex pattern; the atomic multi-worker-safe file-based job store (`log_manual`); the cross-parser schema-normalization adapter pattern; definition hashing (SHA-256) for large text-object equality checks.

## Do not carry forward

1. Per-engine `if/elif` dispatch repeated independently in every module — directly responsible for the tool's drifted-threshold inconsistency.
2. RBAC primitives imported but not applied.
3. In-memory-only job-status dicts for anything user-facing.
4. Client-side-only confirmation as the sole safety control for destructive actions.
5. Convention-only (docstring-only) isolation for genuinely dangerous capability.
6. Scheduling background jobs without considering multi-worker deployment.
7. Un-gitignored credential and schema-dump output paths.
8. String-building shell/SQL commands from request-controlled values without a uniform parameterization discipline.
9. A module name that promises more than the code delivers.

## Missing DBA capabilities

**A. Evidenced-intent gaps in dba_tool**: health.js/backend JSON-contract mismatch; `get_job_status()` never wired up; `log_analyzer`'s own cleanup never scheduled; `crypto_service`'s documented `rotate_key()` never written; MariaDB support in Schema Diff.

**B. Domain-analysis suggestions (not evidenced as intended here)**: persisted metric history; a real alert/notification pipeline; backup monitoring/restore; configuration-drift tracking beyond schema; failover/HA awareness; destructive-change/migration-SQL generation for Schema Diff; query-value redaction/PII-masking; a global outbound-connection concurrency throttle.

## Early-architecture lessons

| # | Lesson | Urgency |
|---|---|---|
| 1 | Engine-neutral capability contract (per-engine dispatch abstraction) — directly caused the three-way drifted replication-lag threshold inconsistency | **Foundation-level** |
| 2 | Historical/time-series metric model — zero persistence anywhere blocks capacity planning, real alerting, trend comparison | Before related capability (alerting/capacity-planning) |
| 3 | Destructive-action authorization as a structural guarantee, not a per-route decorator — currently lets the lowest-privilege role kill connections and run arbitrary DDL/DML | **Foundation-level** |
| 4 | Credential/target-scope isolation for dangerous capability — currently docstring-only, not technically enforced | Before a second feature needing this isolation |
| 5 | Query/command-building discipline as a shared primitive — the safe majority and the unsafe exceptions coexist because there's no shared helper making the safe pattern the default | **Foundation-level** |
| 6 | Job-execution model (durability, multi-worker visibility) — two of three log modules already broken under the documented production command | Before any new background-job feature |
| 7 | Pagination/large-result handling as a default, not an add-on — Schema Diff and servers/projects lists already show the retrofit cost | Can defer for small fixed lists; before capability whose result scales with fleet/schema/log size |

Each lesson's full problem/evidence/prevention reasoning is in `docs/review/DBA_TOOL_LESSONS_LEARNED.md`.
