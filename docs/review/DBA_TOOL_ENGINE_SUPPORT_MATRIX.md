# DBA Tool — Database Engine Support Matrix

FULL = complete, correct-looking coverage. PARTIAL = works but with real gaps. PLACEHOLDER = UI/model presence with no working logic. NONE = confirmed absent.

Engines actually referenced anywhere in the codebase: **MySQL, MariaDB, MongoDB, PostgreSQL** only. Oracle, SQL Server, Redis, Elasticsearch/OpenSearch, Cassandra, and Kafka were grepped for across the repository and have **zero references anywhere** — not even placeholder mentions. This is a 4-engine tool, full stop.

| Capability | MySQL | MariaDB | MongoDB | PostgreSQL |
|---|---|---|---|---|
| Server inventory / CRUD | FULL | FULL | FULL | FULL |
| Health check | FULL | FULL | FULL | PARTIAL — no replication lag folded into health status (lives only in the dedicated Replication module) |
| Replication topology/lag | FULL (old+new column names handled) | FULL (shares MySQL path) | FULL (live role detection) | FULL (incl. byte-level WAL/LSN, replication slots) |
| Patroni awareness | NONE | NONE | n/a | NONE |
| Storage size (database/table/index) | FULL | FULL (shares MySQL path) | FULL (incl. compression ratio) | PARTIAL — hardcoded `dbname="postgres"` bug means non-`postgres`-named databases are effectively unreachable; no schema-level or tablespace-level rollup |
| OS/host disk usage | NONE in Storage module (exists separately via PMM in the Servers module, all engines equally) | NONE (as MySQL) | NONE (as MySQL) | NONE (as MySQL) |
| Storage growth history / forecasting | NONE | NONE | NONE | NONE |
| Slow query — live source | `performance_schema` digest + processlist | shares MySQL path | `system.profile` (profiler must be enabled) | `pg_stat_statements` (extension) + `pg_stat_activity`, degrades gracefully if extension missing |
| Runtime active-session / lock monitoring | FULL (incl. modern `data_lock_waits` + legacy fallback) | shares MySQL path | PARTIAL — simpler `waitingForLock` classification, no blocker/waiter graph resolution | FULL (`pg_locks` self-join); does not surface idle-in-transaction sessions despite the page's purpose |
| Query kill — soft (cancel) | FULL | shares MySQL path | n/a (Mongo has only one kill mode) | FULL |
| Query kill — hard (terminate connection) | FULL | shares MySQL path | FULL (only mode, via `killOp`) | FULL |
| EXPLAIN | FULL | shares MySQL path | FULL, with 5 op types supported + explicit `getMore` refusal | FULL |
| EXPLAIN ANALYZE (executes the query) | FULL, SELECT-only guard enforced server-side | shares MySQL path | n/a (not offered for Mongo) | FULL, but the SELECT-only guard was **not confirmed enforced server-side** for this engine (client-side only) |
| Index-impact benchmarking | FULL (real DDL+DML) | assumed via MySQL path (not independently verified) | FULL (real `createIndex`) | FULL (real DDL+DML) |
| Slow-log SSH-pull | FULL | FULL (shares MySQL path) | FULL | **NONE — confirmed unsupported**, route explicitly rejects PostgreSQL |
| Slow-log push-based ingestion (log_analyzer) | FULL | FULL (shares MySQL path) | FULL | FULL (dedicated `pg_parser.py`, fragile to non-default `log_line_prefix`) |
| Manual log browse/diagnose (log_manual) | FULL | FULL (shares MySQL path) | FULL | FULL (via log_analyzer's pg_parser) |
| Schema Diff — object extraction | FULL for tables/columns/PK/FK/unique/indexes/engine-attrs; **NONE for views, triggers, check-constraints** | **NONE — confirmed completely unreachable in the UI/API today**, despite `extract_mysql.py`'s own docstring implying MariaDB support | PARTIAL — deliberately narrow, collections + indexes only (no document-shape inference, by design) | FULL — most complete coverage of any engine: adds views, sequences, functions/procedures (with definition hashing), triggers, partitions, extensions, check constraints on top of the MySQL-equivalent set |
| Schema Diff — composite index/constraint column order | Silently masked as a match (comparator sorts lists before comparing) — **this is an engine-agnostic bug, listed here per engine only because it affects every engine's composite indexes equally** | n/a (module unreachable) | Same masking bug applies to compound index key order | Same masking bug applies |
| DB-account / privilege risk scanning (`users` module) | FULL (SUPER/FILE/GRANT OPTION-class detection) | assumed via MySQL path (not independently verified) | FULL (root/__system/cluster-admin role detection) | FULL (`rolsuper`/`rolcreaterole`/`rolcreatedb`/`rolreplication` detection) |
| SSL/TLS on monitored-server connections | NONE confirmed for any engine — no `ssl=`/`sslmode=`/`tls=` parameter found on any `pymysql.connect`/`psycopg2.connect`/`MongoClient` call across `checks.py`, `killer.py`, `explainer.py` | same | same | same |

## Notes on MariaDB specifically

MariaDB is treated as "just use the MySQL code path" everywhere in live-check modules (health, replication, storage, slow queries, query monitor, slow_log, log_analyzer, log_manual, users) — this works because MariaDB's wire protocol and most `SHOW`/`information_schema` surfaces are MySQL-compatible, and the replication module explicitly handles both old (`Slave_...`) and new (`Replica_...`) status-column naming that spans the MySQL/MariaDB version split. This is a reasonable, low-risk simplification for those modules.

It is **not** a safe simplification in Schema Diff, where MariaDB is completely absent from the engine picker (`ENGINES = ("mysql", "mongodb", "postgresql")`) despite `Service`/`Server` models happily accepting a `MARIADB` engine value elsewhere in the app, and despite the MySQL extractor script's own docstring calling itself the "MySQL/MariaDB snapshot extractor." A DBA who creates a MariaDB Service, expecting Schema Diff to work the same way it does for the other MySQL-family module surfaces, hits a dead end with no explanation anywhere in the UI.

## Notes on MongoDB specifically

MongoDB is consistently treated as structurally different rather than forced into the same shape as the relational engines — this is a positive design choice, not a gap: `directConnection=True` for topology-aware checks, document-shape-based fingerprinting instead of regex-over-string, and a deliberately narrow Schema Diff scope (collections + indexes only, no field/type inference) rather than a misleading attempt to impose a rigid schema model on a schemaless engine.

## Engines with zero support (confirmed, not inferred)

Oracle, SQL Server, Redis, Elasticsearch/OpenSearch, Cassandra, Kafka — none appear anywhere in code, configuration, models, or UI strings.
