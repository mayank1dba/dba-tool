# DBA Tool — Architecture Review

Read-only review. Evidence-based; every claim below is grounded in code read during this review (file:line citations given where practical). Where evidence was insufficient, this is stated explicitly rather than inferred.

## 1. What it is

A Flask 3.0.3 server-rendered web application (app-factory pattern, `app/__init__.py::create_app()`) that gives DBAs a single dashboard over a fleet of MySQL/MariaDB/MongoDB/PostgreSQL servers. It is **agentless**: nothing is installed on monitored servers. Every check opens a short-lived, read-only, timeout-bounded connection from the Flask process itself (`pymysql`/`psycopg2`/`pymongo`), or — for two specific log-handling paths — pulls/receives log files via SSH or a pushed upload. The app's own metadata (`projects`, `servers`, `services`, `tool_users`) lives in a separate inventory MySQL/PostgreSQL database, accessed via Flask-SQLAlchemy.

## 2. Backend technologies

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

This is the single most concrete "would break on a clean install" finding in the whole review.

No `pyproject.toml`/`Pipfile` exists — `requirements.txt` is the only manifest.

## 3. Frontend technologies

- Bootstrap 5.3.3 via CDN, Tabler Icons 2.47.0 via CDN (`app/templates/base.html:9-10`).
- 100% vanilla JavaScript, one file per module under `app/static/js/` — no React/Vue/Alpine/htmx/jQuery anywhere.
- No build step: no `package.json`, no bundler config anywhere in the repo.
- Server-rendered Jinja2 templates, one `base.html` extended per module, with a light/dark/navy/slate theme + high-contrast setting driven by `ToolUser.theme`/`ToolUser.contrast`.

## 4. Database / storage technology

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

**No time-series/historical model exists at all** — confirmed by enumerating every `db.Model` subclass. Any "historical" view in the UI comes from either PMM's external VictoriaMetrics store (queried live) or flat files on disk (e.g. `log_manual`'s per-job JSON results). See DBA_TOOL_PRODUCTION_READINESS_REVIEW.md for the scaling implications.

**Test DB**: in-memory SQLite (`TestingConfig`), engine-agnostic via SQLAlchemy.

## 5. Application entry points

- `run.py` — loads `.env`, calls `create_app()` at module scope (the object gunicorn targets), only runs Flask's dev server under `if __name__ == "__main__"`.
- Production: `gunicorn -w 2 -b 0.0.0.0:8080 run:app` (documented, not pinned — see §2).
- **`init_db.py` is broken as shipped**: its `__main__` block calls `_run_migrations()` and `_init_rbac()`, neither defined nor imported anywhere in the codebase. Only `db.create_all()` (inside an unused `main()` function that the `__main__` block never calls) actually works. Running `python init_db.py` as documented raises `NameError`. There is also no admin-seeding step anywhere — a fresh install has zero `ToolUser` rows and no documented way to create the first admin account short of a manual Flask-shell insert.

## 6. Directory / module structure

One blueprint per module under `app/modules/<name>/`, 19 module folders total:

```
admin  common(unregistered)  dashboard  health  index_tester  log_analyzer  log_manual
pmm  projects  query_monitor  replication  schema_diff  servers  service_management
settings  slow_log  slow_queries  storage  users
```

`app/modules/common/` is confirmed empty and unregistered (not present in `_register_blueprints()`, `app/__init__.py:78-115`).

`index_tester` (Index Impact Tester) is the newest module (most recent commit) and is not documented in the project's own CLAUDE.md at all — a real drift between docs and code, independent of this review.

## 7. Configuration system

`app/config.py::get_config()`: explicit arg → `APP_ENV` env var → default `"production"`. Unknown env names silently fall back to `ProductionConfig`. Three config classes: `DevelopmentConfig` (`DEBUG=True`), `ProductionConfig` (`DEBUG=False`), `TestingConfig` (SQLite in-memory, `TESTING=True`).

**Undocumented environment variables** (present in code, absent from `config/.env.example`): `SLOW_LOG_RETENTION_DAYS`, `LOG_MANUAL_RETENTION_DAYS`, `PMM_URL`/`PMM_API_KEY`/`PMM_VERIFY_SSL`, `LOG_STORE_PATH`, `LOG_PUSH_TOKEN`, `SNAPSHOT_STORE_PATH` (Schema Diff), and the full mail block (`MAIL_SERVER`/`MAIL_PORT`/`MAIL_USERNAME`/`MAIL_PASSWORD`/`MAIL_FROM`/`MAIL_USE_TLS`) plus `SERVER_HOST` (used to build absolute password-reset URLs). An operator following only `config/.env.example` would be unaware these exist.

## 8. API architecture

Mixed, by design: server-rendered Jinja pages for navigation/list views (instant load, zero live connections), JSON APIs for the click-to-check actions and most `/api/*` endpoints. Example of doc/code drift found independent of CLAUDE.md: the `health` module's own route docstring and `README.md:225-226` both still say checks return "an HTML fragment" — the actual code returns `jsonify(result)` (JSON). Both are stale relative to the real contract.

## 9. Background jobs / scheduling

`app/scheduler.py` — APScheduler `BackgroundScheduler(daemon=True)`, skipped entirely under `TESTING`. **Two** registered jobs (not one, as the project's own CLAUDE.md states — a stale-doc finding independent of this review):
- `slow_log_cleanup`, 03:00 daily — deletes `logs/slow_logs/*` older than `SLOW_LOG_RETENTION_DAYS`.
- `log_manual_cleanup`, 03:15 daily — deletes Log Insight Manually's `.meta/*_results.json` + paired job/individual-query files older than `LOG_MANUAL_RETENTION_DAYS`.

Both jobs touch only the local filesystem, never a monitored server. `get_job_status()` exists (for a future admin panel) with confirmed zero callers anywhere in the codebase.

**Multi-worker risk, not addressed anywhere in code or docs**: with `gunicorn -w 2`, each worker process starts its own independent `BackgroundScheduler` — the two cleanup jobs would run twice nightly, one per worker. No lock/leader-election exists to prevent this.

## 10. Real-time mechanisms

None. No WebSocket, SSE, or push channel anywhere in the codebase (grep confirmed — the only "socket" hits are pymongo's `socketTimeoutMS=` connection option). All status polling (job progress, etc.) is plain `fetch()` on a `setInterval` loop.

## 11. Agents / collectors

Confirmed: everything is on-demand ("click-to-check"). No always-running collector process exists anywhere except the two local-filesystem-only cleanup jobs above. Every `checks.py` across health/replication/storage/slow_queries/servers/query_monitor opens one short-lived connection per click, always closes in `finally`, and is designed to never raise (see DBA_TOOL_CAPABILITY_INVENTORY.md per-module sections for verification of this contract).

## 12. Plugin / provider abstraction

**None exists.** No ABC/Protocol/interface for per-engine dispatch anywhere in the codebase — confirmed by grep. Dispatch is plain `if/elif` branching on `Server.db_type`, repeated independently in every module that needs it (health, replication, storage, servers, query_monitor, schema_diff each have their own copy of essentially the same three-way branch). This is the architecture review's single most important forward-looking finding — see DBA_TOOL_LESSONS_LEARNED.md.

## 13. Docker / CI/CD

No Dockerfile, docker-compose, or `.dockerignore` anywhere in the repository. CI: `.github/workflows/tests.yml` — single job, `pytest -v` via `python -m pytest` on Python 3.10, triggered on push/PR to `master`. Given the missing-dependency finding in §2, this CI workflow is only reliable if the runner environment happens to already have `apscheduler` cached/pre-installed — it is not a guaranteed-clean-room verification today.

## 14. External integrations

- **PMM** (`app/modules/pmm/pmm_service.py`) — wraps PMM's bundled VictoriaMetrics PromQL endpoints (`/victoriametrics/api/v1/query[_range]`), Bearer-token auth via `PMM_API_KEY`, 60-second flat in-process cache, `Server.pmm_node_name` as the join key. This is the *only* outbound HTTP integration in the codebase (grep for `requests.get/post` outside the PMM module returns zero hits).
- **SMTP email** — used for exactly two purposes: the forgot-password/reset-password flow (`app/auth.py`) and an on-demand Index Impact Tester report email (`app/modules/index_tester/report_builder.py`, a near-duplicate SMTP block). No Slack/Teams/PagerDuty/webhook integration exists anywhere.

## 15. Dependency direction between modules

Mostly matches the "one blueprint per module, self-contained" framing, but not entirely — a handful of modules import helper functions (never routes) directly from other modules, always one-directional, never circular:
- `projects`/`servers` → `schema_diff.loader` (for `project_dir`)
- `servers` → `pmm.pmm_service`
- `log_manual`/`log_analyzer` → `slow_log`'s `mysql_parser`/`mongo_parser`, and `log_manual` → `log_analyzer.pg_parser`

## Architecture diagram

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

## Doc-vs-code discrepancies found (independent of this review's own findings)

1. Scheduler job count: docs say one nightly job; code registers two.
2. `make_shell_context` also exposes `Service`, not just `db, Project, Server, ToolUser`.
3. Health/README both say checks return an "HTML fragment"; code returns JSON.
4. `apscheduler`/`requests`/`gunicorn` used throughout but absent from `requirements.txt`.
5. `index_tester` module entirely undocumented in the project's own architecture notes.
