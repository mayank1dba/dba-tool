# DBA Tool — Complete Capability Inventory

Every capability below was verified against actual code, not menu labels. Implementation status uses: Fully implemented / Implemented but limited / Partially implemented / UI only-placeholder / Backend only / Experimental / Dead-unused / Not implemented / Cannot determine.

---

## Dashboard

- **Purpose**: landing page KPI/server-count summary.
- **Frontend**: `app/templates/dashboard/`, client-side fetch of `/api/server-counts` and (separately) PMM metrics.
- **Backend**: `app/modules/dashboard/routes.py` — two routes. `index()` renders with no data. `server_counts()` queries only the inventory DB (`Server`/`Project` counts) — **zero connections to monitored servers**.
- **Key finding**: health-status fields (`healthy`/`warning`/`critical` counts) are hardcoded to `0` in the route — not computed from any check history, because no check history is ever persisted anywhere in the app.
- **Implementation status**: Implemented but limited (structurally correct/fast, but its headline health-status numbers are placeholders, not live data).
- **Key files**: `app/modules/dashboard/routes.py`.

## Alerts

- **Purpose**: (as suggested by sidebar) fleet-wide alert list.
- **Finding**: no `Alert` model exists anywhere in `app/models/`. The only related code is a per-request, non-persisted `alerts: []` list built fresh inside `servers/checks.py`'s deep-check function (populated in exactly one place — inactive-replication-slot detection). No rule engine, no deduplication, no acknowledgement workflow, no notification channel (no Slack/webhook/PagerDuty integration exists anywhere in the codebase; SMTP exists only for password-reset and an Index Impact Tester report email, unrelated to alerting).
- **Implementation status**: Not implemented (as a real alerting system). What exists is an ephemeral, per-check-call visual status (ok/warning/critical) computed fresh each time, not a persisted alert.
- **Key files**: `app/modules/servers/checks.py` (the one `alerts.append` call site).

---

## Inventory

### Projects / Servers

- **Purpose**: core inventory — `Project` (customer grouping) → `Server` (one row per DB node, any engine/role).
- **Frontend**: `app/templates/projects/`, `app/templates/servers/`.
- **Backend**: `app/modules/projects/routes.py`, `app/modules/servers/routes.py`, `app/modules/servers/checks.py` (deep server-detail page, merges live DB introspection with PMM historical timeseries via `hours`/`step` params).
- **Database dependencies**: inventory DB only for CRUD; live connections to the monitored server for the detail page's "Check" actions.
- **Supported engines**: all four (MySQL, MariaDB, MongoDB, PostgreSQL) at the model level (`DatabaseType` enum).
- **Discovery model**: **100% manual entry.** No network/cloud scanning exists anywhere — every host/port/credential field is typed into a form by a human. `_validate_server_form` only checks presence/format, never probes a network.
- **Known limitations**: `collect_server_detail()` and its PMM dispatcher are defined twice, byte-for-byte identical, in `servers/checks.py` (confirmed, harmless dead duplication). A second, independent dead-code artifact was found: an orphaned unreachable copy of `_validate_server_form`'s body sitting after a `return` statement in `server_detail_api` (never executes, but is leftover cruft).
- **Implementation status**: Fully implemented (as manual CRUD + live detail-page introspection); Not implemented (as automated discovery).
- **Key files**: `app/modules/projects/routes.py`, `app/modules/servers/routes.py`, `app/modules/servers/checks.py`, `app/models/project.py`, `app/models/server.py`.

---

## Monitoring

### Health

- **Purpose**: fast, per-server up/down + resource-pressure check, dashboard-card pattern.
- **Frontend**: `app/templates/health/`, `app/static/js/health.js`.
- **Backend**: `app/modules/health/checks.py`, `routes.py`.
- **Engines**: MySQL/MariaDB, PostgreSQL, MongoDB — each with a distinct metric set (connection pressure 75/90% shared threshold helper; MySQL additionally checks buffer-pool hit ratio, tmp-disk-table %, QPS; PG is purely connection-pressure-based with no replication folded in; MongoDB adds WiredTiger cache %, queued ops, and a 30-second replica-lag escalation that is inconsistent with MySQL's 60/300-second thresholds for the conceptually same check).
- **Important queries**: `SHOW GLOBAL STATUS`-family (MySQL), `pg_stat_activity` counts (PG), `serverStatus`/`replSetGetStatus` (Mongo).
- **Background processing**: none — pure click-to-check; optional **client-side** auto-refresh via `setInterval` (no server-side polling).
- **Never-raises contract**: confirmed at two layers — every engine function has its own try/except/finally, and the route wraps the whole dispatcher in a second try/except as defense-in-depth.
- **Known limitations**: **the frontend (`health.js`) reads response JSON fields (`d.qps`, `d.buffer_pool_hit`, `d.warnings`, `d.criticals`, etc.) that the backend never actually produces** — a real, verified schema mismatch. The rendered health cards silently show "—" placeholders for these metrics and never surface the real per-engine `extras` array where the computed values actually live. This looks like a stale front end left over from an earlier JSON contract, not a design choice.
- **Historical health**: none — every result is ephemeral, discarded once the check completes.
- **Production usefulness**: high for the underlying check logic (well-designed threshold rules, e.g. never letting connection-pressure and replication-lag downgrade each other, always taking the worse verdict); undermined for the operator by the stale frontend gap above.
- **Implementation status**: Implemented but limited.
- **Key files**: `app/modules/health/checks.py`, `app/modules/health/routes.py`, `app/static/js/health.js`.

### Replication

- **Purpose**: dedicated topology/lag/slot health page, deeper than Health's connection-pressure view.
- **Backend**: `app/modules/replication/checks.py`.
- **Engines**:
  - **MySQL/MariaDB**: `SHOW REPLICA STATUS` with fallback to `SHOW SLAVE STATUS`; handles both old and new column names (`Seconds_Behind_Master`/`_Source`, `Replica_IO_Running`/`Slave_IO_Running`).
  - **PostgreSQL**: `pg_stat_replication` (per-replica lag via `replay_lag`), `pg_replication_slots` with byte-level `pg_wal_lsn_diff` for retained-WAL sizing on inactive slots (explicitly commented as a "silent killer" check), replica-side lag via `pg_last_xact_replay_timestamp()` diff plus a byte-level replay-gap (`pg_last_wal_receive_lsn` vs `pg_last_wal_replay_lsn`).
  - **MongoDB**: `replSetGetStatus` + `replSetGetConfig`, `directConnection=True` so the exact clicked node is queried while still reporting the whole member topology.
- **Patroni**: not present anywhere in the codebase (confirmed by grep).
- **Topology detection**: hybrid — MySQL/PG role is **manually set** in the inventory (`Server.role`), MongoDB role is **live-detected** every check (unaffected by a stale inventory field).
- **Alert thresholds**: MySQL/PG lag — ≥300s critical, ≥60s warning, `None` treated as warning (not silently "ok"). MongoDB — ≥300s critical, ≥30s warning (secondaries only), plus a separate oplog-window escalation (<4h critical, <24h warning). **The 30s vs 60s warning-threshold inconsistency between Mongo and MySQL/PG for the same underlying concept is a real, verified inconsistency.**
- **Cross-module duplication**: three separate code paths (`health/checks.py`, `replication/checks.py`, `servers/checks.py`) each independently re-derive primary/replica state and lag with slightly different thresholds — a DBA can see different lag verdicts for the same server depending which page they're on (e.g. `servers/checks.py`'s MySQL "ok" cutoff is <30s vs the dedicated module's 60s).
- **Failover/timeline awareness**: absent — no Postgres timeline-ID tracking, no Mongo election-event diffing; every read is a point-in-time snapshot.
- **Historical lag tracking**: none, same as Health.
- **Implementation status**: Implemented but limited — rich, correct per-engine coverage with genuinely valuable DBA-domain logic, but no persistence, no Patroni, no failover-timeline awareness, and threshold inconsistency across the three modules computing overlapping data.
- **Key files**: `app/modules/replication/checks.py`, `app/modules/health/checks.py`, `app/modules/servers/checks.py`.

### Storage & Growth

- **Purpose**: per-engine database/table/index size reporting plus fragmentation and datatype-ceiling warnings.
- **Backend**: `app/modules/storage/checks.py` (summary card), `app/modules/storage/drilldown.py` (unbounded drill-down pages, explicitly documented as exempt from the "never raise" rule).
- **Engines** — database-level size: MySQL (`information_schema.tables` sum of data+index length), PostgreSQL (`pg_database_size()`), MongoDB (`dbStats` — `storageSize`/`indexSize`).
- **Table-level**: distinguishes data vs index vs total for all three; MySQL fragmentation heuristic (`data_free / total`), Postgres dead-tuple ratio, MongoDB compression ratio (logical vs storage size) — all genuinely useful, well-established DBA signals.
- **Index-level (per-index, not per-table-total)**: implemented, but **only in the drill-down pages, not the summary card**.
- **Confirmed absent**: OS/host disk usage (no SSH `df`/`statvfs` anywhere in this module — host disk % comes from a *different* module, `servers/checks.py`, via PMM node-exporter metrics, not from Storage & Growth itself); Postgres schema-level rollup (goes straight from whole-database to per-table with no `pg_namespace` grouping); Postgres tablespace size (`pg_tablespace` never queried anywhere in the codebase).
- **Growth rate / historical persistence / forecasting**: **entirely absent.** No `StorageHistory` model, no scheduled sampling job, no stored growth-rate field, no "days until full" projection logic anywhere. Every number is computed live on click and discarded. The word "Growth" in the module name is misleading — the only "exhaustion" concept implemented is auto-increment/sequence-overflow detection (a fixed schema-datatype ceiling), not disk-growth-over-time.
- **Notable correctness caveat found**: both the summary check and the drill-down connect Postgres with a hardcoded `dbname="postgres"` regardless of which `db_name` was requested — every subsequent query only ever sees the literal `postgres` database's objects, a likely wrong-database bug for any customer whose real data lives elsewhere.
- **Known limitations**: no history/forecasting (see above); a Postgres comment about a lower dead-tuple threshold (5%) for PG bloat is not actually implemented — the code silently reuses MySQL's 30/50% thresholds.
- **Implementation status**: (a) current-size reporting: Fully implemented at database/table/collection level; Not implemented at schema/tablespace/host-OS-disk level. (b) historical growth tracking: Not implemented. (c) forecasting: Not implemented.
- **Key files**: `app/modules/storage/checks.py`, `app/modules/storage/drilldown.py`.

### Slow Queries

- **Purpose**: live, in-memory-state slow-query snapshot (distinct from the log-file-based tooling below).
- **Backend**: `app/modules/slow_queries/checks.py`.
- **Sources**: MySQL `performance_schema.events_statements_summary_by_digest` (normalized `DIGEST_TEXT` patterns) + `information_schema.processlist` (raw currently-running text); PostgreSQL `pg_stat_statements` (normalized `$1,$2` patterns, gracefully degraded with an actionable message if the extension is missing) + `pg_stat_activity` (raw running-query text); MongoDB `system.profile` (the profiler collection, not `currentOp` — requires profiling enabled, degrades with an instructional warning if not).
- **Thresholds**: running-query threshold is user-configurable (`?threshold=`, default 5s); the "top pattern worth investigating" floor (1 second) is hardcoded per a comment describing it as "a universally accepted DBA definition," consistent for MySQL/PG but **not applied to MongoDB's top-patterns list**, which shows whatever's in the profiler regardless of duration.
- **Historical trend**: none — same ephemeral-per-click pattern as Health/Replication.
- **Never-raises contract**: confirmed, with the same two-layer defense as Health.
- **Implementation status**: Fully implemented and internally consistent with the click-to-check contract; no gaps found relative to its own stated design (the Mongo top-patterns threshold inconsistency is minor).
- **Key files**: `app/modules/slow_queries/checks.py`.

### Runtime Queries (Query Monitor)

- **Purpose**: active sessions, blocking/locking detection, and destructive kill/EXPLAIN actions.
- **Backend**: `app/modules/query_monitor/checks.py`, `killer.py`, `explainer.py`.
- **Listing**: MySQL — long-running via `processlist` joined to `performance_schema.events_statements_current`, blocking via `data_lock_waits` (MySQL 8, modern) with a fallback to the deprecated `INNODB_LOCK_WAITS`. PostgreSQL — long-running via `pg_stat_activity` filtered to `state='active'` (does **not** surface idle-in-transaction sessions despite that being a classic thing this kind of page should show), blocking via a `pg_locks` self-join. MongoDB — `$currentOp` classified by `waitingForLock` (simpler than MySQL/PG — no blocker/waiter graph resolution, just "this op is waiting").
- **Kill actions**: soft (cancel: MySQL `KILL QUERY`, PG `pg_cancel_backend`) vs hard (drop connection: MySQL `KILL`, PG `pg_terminate_backend`; Mongo has only one mode via `killOp`) — confirmed exactly as documented. Bulk kill (MySQL/MariaDB only) loops individually, catches per-thread failures, continues — confirmed.
- **EXPLAIN**: plain `EXPLAIN` by default; `EXPLAIN ANALYZE` (which genuinely executes the query) only in an explicit analyze mode, gated to SELECT-only for MySQL server-side (no equivalent guard confirmed for the PostgreSQL path — only client-side). Index suggestions are generated by **regex-parsing the raw query text** for WHERE/ORDER BY columns (not catalog-based) — flagged as capable of misfiring on complex queries (JSON extraction, qualified `table.column` references, function calls) despite being presented as a ready-to-copy `CREATE INDEX` command. MongoDB op-reconstruction from `currentOp`'s `command_doc` correctly refuses `getMore` ops with a clear error.
- **Safety controls**: client-side JS `confirm()` dialogs exist before every kill and before EXPLAIN ANALYZE — but these are **UX safeguards only**, not access controls; a direct API call bypasses them completely.
- **RBAC — critical finding**: `routes.py` imports `min_role_required`/`ToolRole` but never applies them anywhere in the file. Every route (index, check, explain, kill, bulk-preview, bulk-kill) is gated only by `@login_required`. **Any authenticated user, including the lowest-privilege `viewer` role (documented as "dashboard only"), can kill arbitrary connections/queries and run EXPLAIN/EXPLAIN ANALYZE against any inventoried production server.** See DBA_TOOL_SECURITY_REVIEW.md for full severity analysis.
- **Implementation status**: Functionally complete, security-incomplete — the mechanics are well-engineered (graceful fallbacks, bulk-continue-on-failure, getMore guard) but the missing RBAC gate on genuinely destructive actions is the single most actionable production-blocking finding in this module.
- **Key files**: `app/modules/query_monitor/checks.py`, `killer.py`, `explainer.py`, `routes.py`.

---

## Management

### Log Analyzer / Slow Log Insights (push-based, blueprint name ≠ folder name)

- **Purpose**: passive receiver — a cron job on each monitored server gzips its log and `POST`s it to `/api/push`; the tool never initiates a connection for this path.
- **Auth**: shared `X-Token` header checked against `LOG_PUSH_TOKEN`, compared with plain `!=` (not constant-time) — no per-user auth on this endpoint by design.
- **Engines**: all four — reuses `slow_log`'s MySQL/Mongo parsers, has its own `pg_parser.py` (regex-matches one specific `log_line_prefix` shape; a mismatched customer config silently returns zero results with no error, rather than failing loudly).
- **Critical finding**: `/api/push`'s `server` and `date` form fields are used **unsanitized** to build the on-disk write path, with no traversal check — a path-traversal / arbitrary-file-write vulnerability gated only by the one static shared token. See DBA_TOOL_SECURITY_REVIEW.md.
- **Retention gap**: the module has its own `run_nightly_cleanup()` function but it is never actually called from `app/scheduler.py` or anywhere else except a manual UI button — pushed raw `.gz` logs accumulate under `LOG_STORE_PATH` indefinitely unless a DBA manually clicks "Cleanup."
- **AI/LLM integration**: none anywhere in the log-tooling triad (confirmed by grep).
- **Implementation status**: Functional, but carries the single most severe security defect found in this entire review.
- **Key files**: `app/modules/log_analyzer/routes.py`, `app/modules/log_analyzer/pg_parser.py`.

### Slow Log (SSH-pull wizard)

- **Purpose**: interactive, per-request SSH-pull for MySQL/MariaDB and MongoDB only — **PostgreSQL confirmed unsupported**, the route explicitly rejects it with an error message.
- **Flow**: SSH creds live only in the request (never persisted) → `log_detector.py` finds the log path via a normal DB connection (not SSH) → a filter script is exec'd remotely and the result SFTP'd down → local parse/fingerprint.
- **Credential handling**: confirmed never written to disk/DB anywhere outside the per-request flow.
- **Command construction**: the filter-script embedding is safe (Python `repr()`-escaped inside a quoted heredoc). However, **two real command-injection surfaces were found**: the `estimate()` route's grep-preview commands interpolate a user-editable `log_file` value unescaped into a double-quoted shell command, and a client-controlled `db_type` value is spliced unescaped into a remote temp filename that is later reused in further unescaped shell commands. Both require the attacker to already be a logged-in tool user (any role — this module has no role gating beyond `@login_required` either).
- **Job model**: in-memory-only `_jobs` dict — confirmed not durable across a restart, and the frontend's polling loop has no fallback for a "not_found" status, so a lost job silently polls forever until the page is reloaded.
- **Cleanup gap**: remote temp file deletion is not guaranteed if the SFTP download step itself fails — the exception handler records an error but never issues the `rm -f`, leaving a filtered slow-log extract on the customer's server.
- **Implementation status**: Functional but with real, verified security holes (see DBA_TOOL_SECURITY_REVIEW.md).
- **Key files**: `app/modules/slow_log/routes.py`, `ssh_service.py`, `log_detector.py`, `mysql_parser.py`, `mongo_parser.py`.

### Log Insight Manually (log_manual)

- **Purpose**: on-demand browse/diagnose over whatever `log_analyzer`'s push endpoint has already deposited — no SSH, no push trigger of its own. The most recently and heavily developed module in the repo per commit history.
- **Output**: aggregated patterns (masked fingerprints, with worst-case examples, duration-bucket histograms, and per-pattern percentiles), a raw "Top 100 individual queries" tab with real values, a fully paginated/filterable/sortable all-individual-queries browser (`/api/individual`), CSV export in three shapes (patterns/individual/suggestions), and ready-to-copy index-suggestion commands built from per-engine filter-field extraction.
- **Job model — a genuine architectural improvement over the other two log paths**: uses an atomic, file-based job store (`LOG_STORE_PATH/.jobs/<id>.json`, write-to-temp + `Path.replace()`) explicitly designed to be readable by any gunicorn worker process, not just the one that created the job — durable across restarts and correct under a multi-worker deployment, unlike `slow_log`'s and `log_analyzer`'s in-memory dicts.
- **Known limitation**: the `filename` parameter in the diagnose-start route is joined into a filesystem path with no traversal check — a lower-severity variant of `log_analyzer`'s push-endpoint bug, but requiring authentication first.
- **Sensitive-data handling**: **no redaction anywhere in the triad.** Raw query literal values (potential customer PII — emails, phone numbers, names in WHERE/filter clauses) are displayed and exported as-is in both this module and log_analyzer's raw-value paths. No configuration flag or opt-out exists.
- **Implementation status**: Fully implemented — the most mature and complete of the three log-tooling paths, functionally and architecturally.
- **Key files**: `app/modules/log_manual/routes.py`.

### Schema Diff

See dedicated `DBA_TOOL_SCHEMA_DIFF_REVIEW.md` for full depth. Summary: snapshot-vs-snapshot only (never live), explicit per-project database selection (deliberately not name-matched, after two earlier approaches failed in production), rich object coverage for MySQL/PostgreSQL (tables/columns/keys/indexes/constraints; views/functions/triggers/sequences/partitions/extensions Postgres-only), MongoDB limited to collections+indexes by design. **Critical correctness bug**: composite index/constraint column-order differences are silently masked as a match because the comparison normalizer sorts list values before comparing them — this defeats one of the most operationally important things a schema-diff tool exists to catch. **MariaDB is completely unreachable** through this module despite being one of the tool's four core engines and despite the extractor script's own docstring implying support. No migration-SQL generation, no destructive-change flagging (a DROP-equivalent is scored identically to a cosmetic difference). No automated test coverage at all.

### Service Management

- **Purpose, as named, would suggest**: daemon/process control (start/stop/restart) for PostgreSQL/MySQL/MongoDB/Patroni/PgBouncer/HAProxy/ProxySQL.
- **What it actually is**: a pure CRUD catalog for a `Service` label (name + engine + description) used only to let Schema Diff align "the same" logical instance across projects. **No route in this module ever contacts a monitored server, opens SSH, or calls `systemctl`/Docker/anything else — confirmed by grep across the whole module (zero hits for subprocess/paramiko/ssh/systemctl/docker/patroni/pgbouncer/haproxy/proxysql).** The only "status" concept is a manually-toggled boolean flag (`is_active`), not a live reachability check.
- **RBAC**: the one module in the codebase with fully consistent gating — every mutating route requires ADMIN, read-only listing requires just being logged in.
- **Safety controls**: moot, since no destructive service-control action exists to gate. The one real destructive action (deleting a catalog row) is ADMIN-gated with a client-side confirm dialog.
- **Implementation status**: Fully implemented as a Service-catalog CRUD feature; Not implemented as the daemon/process-control capability its name suggests. This is a naming/expectation gap worth flagging explicitly for anyone reading the module list without reading the code.
- **Key files**: `app/modules/service_management/routes.py`, `app/models/service.py`.

---

## Other modules found during full-repository sweep (not in the user's initial visible-area list)

### Index Impact Tester (`index_tester`) — newest module, highest operational risk in the codebase

- **Purpose**: measure the real-world impact of adding an index by running a benchmark before/after.
- **What it actually does — not simulated**: runs real DML (INSERT/UPDATE/DELETE/SELECT, up to 200 concurrent worker threads) against a target server for a configurable duration, then executes the actual `CREATE INDEX`/`createIndex` DDL for real, then re-benchmarks.
- **No rollback**: confirmed — grep for `DROP INDEX`/`drop_index` anywhere in the module returns nothing. An index created during a "rejected" test run is never removed automatically.
- **No content validation**: the DDL and the four DML query fields are free text, executed verbatim with no syntax/scope check.
- **No RBAC**: every route gated only by `@login_required` — the same class of gap as Query Monitor, but for a strictly more destructive action set (permanent schema changes + bulk writes vs. kill/explain).
- **Mitigating, but human-enforced-only, control**: targets a separate `LoadTestServer` model, whose docstring states it should never be a production server — but nothing technical prevents a user from registering a real production host's credentials as a `LoadTestServer` row.
- **Implementation status**: Fully implemented, functionally — and the highest-risk module in the entire codebase given the combination of real destructive DDL/DML, zero rollback, zero content validation, and zero RBAC.
- **Key files**: `app/modules/index_tester/routes.py`, `load_runner.py`, `data_generator.py`, `schema_reader.py`, `report_builder.py`.

### PMM Integration

Confirmed exactly as internally documented: wraps VictoriaMetrics PromQL, Bearer-token auth, `pmm_node_name` join key, 60-second flat cache with a manual clear-cache endpoint that also resets the lazily-created singleton. A byte-identical stale copy of `pmm_service.py` exists at the repo root and is confirmed dead (no imports from outside the real module).

### Settings

Per-`ToolUser` theme/contrast preference, `@login_required` only (appropriately, since it's purely cosmetic).

### Admin (RBAC CRUD for ToolUser)

Every route properly gated by `role_required(ToolRole.ADMIN)`. Additional safeguards confirmed: cannot demote or delete the last remaining active Admin, cannot delete your own account.

### Users (monitoring module — DB account/privilege scanner)

Confirmed genuinely unrelated to `ToolUser` despite the name collision. Reads real database accounts on monitored servers (`SHOW GRANTS`, `pg_roles`, Mongo `usersInfo`) and flags risky grants per engine (SUPER/FILE/GRANT OPTION-class privileges for MySQL, `root`/`__system`/cluster-admin roles for Mongo, `rolsuper`/`rolcreaterole` for Postgres), plus anonymous users, wildcard-host access, empty/expired passwords.
