# DBA Tool — Lessons Learned

Forward-looking synthesis for anyone designing a future DBA operations platform informed by this tool's real experience. Repository evidence is kept separate from engineering recommendation throughout — recommendations are explicitly labeled as such, not stated as fact.

---

## Top ideas worth preserving (domain/capability ideas — not implementation)

1. **Click-to-check, never poll-by-default.** List pages never touch a monitored server; every check is an explicit, short-lived, timeout-bounded, read-only connection triggered by a human action. This is the single most important scalability property in the whole tool and the reason it can plausibly grow toward hundreds of servers without a rewrite of its list-page architecture.
2. **"Never raise" as an enforced contract for anything touching a monitored server.** Every check function is designed so a hung, unreachable, or misconfigured customer server degrades to a CRITICAL status with the underlying error text — it can never hang or crash the check-runner itself. This should be treated as close to a hard requirement for any agentless multi-tenant monitoring tool, not a nice-to-have.
3. **Threshold logic that escalates but never downgrades across signals** — e.g. a server that is both near its connection limit and mildly lagging shows the worse of the two verdicts, never lets one signal silently overwrite a worse one.
4. **Trust an explicit state flag over a possibly-stale derived number** — MySQL replication health trusts `Replica_IO_Running=No` as an absolute CRITICAL regardless of what the lag column says, specifically because a renamed/missing lag column reporting `None` must never be read as "0 lag, fine."
5. **Inactive-replication-slot detection for Postgres** — proactively flags WAL-retention risk before it becomes a disk-full incident, rather than waiting for the downstream symptom.
6. **Auto-increment / sequence exhaustion detection** — a genuinely valuable "catch it before it's an outage" check against real MySQL integer-type ceilings and Postgres sequence limits, with a ready-to-copy remediation command.
7. **Document-shape query fingerprinting for MongoDB** (normalize by field name, not by regex-over-serialized-JSON) — a materially better approach for structured-query engines than trying to string-mask JSON, and correctly preserves operator semantics (e.g. `$gt`) in the fingerprint.
8. **WHERE/filter-field extraction feeding ready-to-copy index-suggestion commands** — a consistent, reusable heuristic (cap fields, dedupe by namespace+pattern, rank by hit count) across three independent parser implementations, turning raw slow-log data into an actionable suggestion rather than just a report.
9. **Explicit per-project database selection for schema comparison, abandoning automatic name-matching** — a hard-won lesson from two failed earlier approaches: don't try to auto-align "the same" database across independently-run customer environments by name; make a human confirm it.
10. **Separate credential domains by capability tier** — the Index Impact Tester deliberately uses a separate `LoadTestServer` model rather than the main `Server` inventory, specifically so a load-test feature can never accidentally target a production-tracked server. (The idea is sound; the enforcement of it is not — see "do not carry forward" below.)

## Implementation worth reusing (technique-level, separate from the above domain ideas)

- The literal-stripping SQL fingerprint regex pattern (string literals → `?`, numbers → `?`, collapse `IN (?, ?, ...)` runs) is a clean, portable grouping strategy.
- The atomic, multi-worker-safe file-based job store pattern used by `log_manual` (write-to-temp, then `Path.replace()`, one JSON file per job under a shared directory) — this is the correct fix for the in-memory-dict fragility present in the tool's two older log-handling modules, and should be the default pattern for any future durable-job-status mechanism, not an afterthought.
- The cross-parser schema-normalization adapter pattern in `log_manual` (`_normalise_query`/`_normalise_pattern`) that reconciles three differently-shaped parser outputs into one common shape before building unified insights — a clean integration-layer idea worth keeping even if the underlying parsers are rewritten.
- Definition hashing (SHA-256 of a whitespace-normalized function/procedure body) for fast equality checks on large text objects, while retaining the raw text for human review.

---

## Do not carry forward

1. **Per-engine `if/elif` dispatch repeated independently in every module.** There is no shared interface for "run this operation against whichever engine this server is" — health, replication, storage, servers, query_monitor, and schema_diff each maintain their own copy of essentially the same three-way (or four-way) branch. This is why the tool now has three separate, independently-drifted implementations of "compute replication lag" with three different threshold sets for the same underlying concept. Copying this pattern forward would reproduce the exact inconsistency problem observed here, at a larger scale.
2. **RBAC primitives imported but not applied.** Two modules (`query_monitor`, and — worse — `index_tester` with no attempt at all) demonstrate that RBAC intent expressed only in an import statement or a docstring is not RBAC. A future platform should make the destructive-action/role-gate binding either enforced by a shared decorator applied at route-registration time, or checked by an automated test/lint rule — not left to per-route developer discipline.
3. **In-memory-only job-status dicts for anything user-facing.** Two of the three log-handling modules use a plain module-level dict for background-job tracking, invisible across worker processes and wiped on any restart. The tool's own newest module (`log_manual`) already demonstrates the correct fix (durable, atomic, file- or DB-backed job records) — the older pattern should not be the template for a new platform's job system.
4. **Client-side-only confirmation as the sole safety control for destructive actions.** Every kill/bulk-kill/EXPLAIN-ANALYZE action has a JS `confirm()` dialog and nothing server-side beyond `@login_required`. A confirm dialog is a good UX safeguard against accidental clicks; it is not, and should never be treated as, an authorization control.
5. **Convention-only isolation for genuinely dangerous capability.** The Index Impact Tester's separation of `LoadTestServer` from `Server` is a sound idea undermined by having no technical enforcement — nothing stops a user from registering a live production host as a "load test server." A future platform should make dangerous-capability isolation structurally enforced (e.g. a distinct connection-scope/allowlist mechanism), not just a different table with a hopeful docstring.
6. **Scheduling background jobs without considering multi-worker deployment.** Registering an APScheduler instance unconditionally inside `create_app()` means every gunicorn worker runs its own independent scheduler — this tool's own documented production command (`-w 2`) causes its two cleanup jobs to run twice nightly. Any future scheduled-job system needs a single-writer/leader-election concept from day one, not as a retrofit.
7. **Un-gitignored credential and schema-dump output paths.** Feature code that writes real customer credentials or schema data to disk (extraction configs, snapshots) needs its output directory gitignored and permission-scoped as a first-class requirement of the feature, not an afterthought — this tool currently has both a live plaintext credential and several world-readable customer schema dumps sitting in an untracked-but-not-ignored state in the working tree.
8. **String-building shell/SQL commands from any request-controlled value without a parameterization or escaping discipline applied uniformly.** The overwhelming majority of this tool's SQL is correctly parameterized — the exceptions (the PostgreSQL EXPLAIN critical finding, the `slow_log` shell-command interpolations) are exactly the code paths that were added later, ad hoc, without going through whatever discipline produced the safe majority. A shared query/command-building helper that makes the unsafe pattern harder to write than the safe one would prevent this class of regression.
9. **A module name that promises more than the code delivers.** "Service Management" and "Storage & Growth" both suggest broader capability (daemon control; growth-over-time forecasting) than what's actually implemented (a label catalog; current-size-only reporting). This is a UX/trust issue independent of code quality — a DBA reasonably assumes a named capability works as named until they read the code, which most users of a tool never do.

---

## Missing DBA capabilities

### A. Missing according to evidence/unfinished intent already visible in dba_tool

- **Health.js reads response fields the backend never produces** (`qps`, `buffer_pool_hit`, `warnings`, `criticals`, etc.) — this is not a missing feature so much as a half-finished one: the backend computes richer per-engine `extras` data than the frontend currently surfaces at all.
- **`get_job_status()` exists with zero callers** — an admin-panel job-visibility feature was clearly planned (the function exists, is documented, does the right thing) but never wired into any route or template.
- **`log_analyzer`'s own `run_nightly_cleanup()` exists but is never scheduled** — the retention feature is implemented and reachable only by a manual button click, not the automatic nightly job its sibling functions suggest was intended.
- **`crypto_service.py`'s docstring references a `rotate_key()` function that was never written** — key-rotation tooling was clearly intended but not delivered.
- **MariaDB support in Schema Diff** — every other module treats MariaDB as "use the MySQL path," and the Schema Diff extractor script's own docstring calls itself the MySQL/MariaDB extractor, but the actual engine list excludes it — strong evidence this was meant to work and doesn't.

### B. Additional capabilities suggested by DBA-domain analysis (not claimed as evidenced intent in this repo)

- Persisted historical time-series for health/replication-lag/storage-growth/query-performance — needed for trend analysis, capacity planning, and any real alerting, none of which this tool can do today without it.
- A real alert/notification pipeline (rule persistence, deduplication, acknowledgement, an actual outbound channel) — today's "alerting" cannot notify anyone who isn't already looking at the page.
- Backup monitoring/verification, restore workflow, and configuration-drift tracking (beyond schema — e.g. `my.cnf`/`postgresql.conf` diffing) — none of these exist anywhere in this codebase.
- Failover/HA awareness (Patroni, timeline-change tracking, election-event history) — replication is monitored as a snapshot, never as an event stream.
- A destructive-change / migration-impact classification layer for Schema Diff, and optional migration-SQL generation.
- Query-value redaction/PII-masking options for the log-analysis and slow-query display/export paths, given raw literal values are shown and exported as-is today.
- A global concurrency throttle for simultaneous outbound checks against monitored servers, relevant once fleet size and concurrent-user count both grow.

---

## Early-architecture lessons

For each: the problem observed, why it matters, the evidence in this tool, the foundational concept that would prevent it, and an urgency rating.

### 1. Engine-neutral capability contract (per-engine dispatch abstraction)

- **Problem observed**: every module independently re-implements its own per-engine `if/elif` branch for "do X against whichever engine this server is."
- **Why it matters**: this is directly responsible for the tool's most concrete cross-module inconsistency — three separate, independently-thresholded implementations of "is this replica lagging" that can disagree with each other for the same server.
- **Evidence**: `health/checks.py`, `replication/checks.py`, and `servers/checks.py` each independently query `SHOW REPLICA STATUS`/`replSetGetStatus`/`pg_is_in_recovery()` and apply different lag thresholds (30s/60s/300s in different combinations across the three).
- **What would prevent it**: a single provider/adapter interface per engine, with shared threshold/status-escalation logic invoked once per operation type rather than reimplemented per module.
- **Urgency**: **Foundation-level.** This is the one item in this whole review most likely to compound in cost the longer it's deferred, because every new module built without it adds one more place the same divergence can happen again.

### 2. Historical/time-series metric model

- **Problem observed**: zero persistence of any check result, anywhere, ever. Every "trend" in the UI is either absent or borrowed from an external system (PMM) that the tool doesn't control the retention/shape of.
- **Why it matters**: capacity planning, real alerting, and any "compare now vs last week" workflow are all structurally impossible without this — not missing features so much as missing foundations for an entire category of feature.
- **Evidence**: confirmed zero time-series models across all 6 model classes in `app/models/`; storage module explicitly has no growth-rate/forecast logic despite "Growth" being in its name.
- **What would prevent it**: a generic time-series-sample storage concept (even a simple one) designed in before building the third or fourth check module that will eventually want history.
- **Urgency**: **Before related capability** — specifically, before building any alerting, capacity-planning, or trend-visualization feature. Does not block the check-and-display features this tool already has working well.

### 3. Destructive-action authorization as a structural guarantee, not a per-route decorator

- **Problem observed**: RBAC gating is applied inconsistently across modules with comparable risk profiles — some fully gated (`admin`, `service_management`), some importing the gate and never applying it (`query_monitor`), some never importing it at all (`index_tester`, arguably the most dangerous module in the codebase).
- **Why it matters**: the cost of this gap is not hypothetical — it currently allows the lowest-privilege role in the system to kill production connections and run arbitrary destructive DDL/DML.
- **Evidence**: direct code reading of `query_monitor/routes.py` and `index_tester/routes.py` decorator stacks, confirmed against the role hierarchy in `tool_user.py`.
- **What would prevent it**: making a route's minimum-required-role a declared, structurally-enforced property (e.g. checked by an automated test that fails CI if a route touching a "destructive" capability marker lacks a role floor above the default), rather than relying on each new route's author remembering to add the decorator.
- **Urgency**: **Foundation-level** for any platform that will eventually host destructive actions (kill/restart/DDL) — cheap to build in from the first destructive route, expensive to retrofit once a dozen modules each have their own inconsistent gating.

### 4. Credential/target-scope isolation for dangerous capability

- **Problem observed**: the one place in this tool that already anticipated needing isolation (Index Impact Tester's separate `LoadTestServer` model) implemented it as a naming convention, not a technical control.
- **Why it matters**: a future platform will likely have more than one capability that needs "never point this at a production system" — a design pattern for that needs to exist once, not be reinvented (and under-built) per feature.
- **Evidence**: `LoadTestServer`'s own docstring states its intent; nothing in the code enforces it.
- **What would prevent it**: a shared "scope" or "environment class" concept on connection targets that a capability can be restricted to at the framework level, rather than trusting a docstring.
- **Urgency**: **Before related capability** — i.e., before building a second feature that needs this kind of isolation, not before anything currently working.

### 5. Query/command-building discipline as a shared primitive

- **Problem observed**: the overwhelming majority of SQL in this codebase is correctly parameterized, but every injection finding in this review is in code that was added without going through whatever produced that safe majority.
- **Why it matters**: inconsistent-by-default is worse than consistently-unsafe, because it lulls reviewers into assuming a codebase-wide pattern that doesn't actually hold everywhere.
- **Evidence**: the PostgreSQL EXPLAIN critical finding and the `slow_log` shell-command interpolations, contrasted against the parameterized-and-safe norm found in `checks.py` files across most modules.
- **What would prevent it**: a shared, hard-to-misuse query/command-building helper (or a lint rule that flags f-string-built SQL/shell commands) that makes the safe pattern the path of least resistance.
- **Urgency**: **Foundation-level** for anything executing engine-specific commands built from any request-influenced value — cheap as a lint rule from day one, a live production risk once deferred past the first few modules.

### 6. Job-execution model (durability, multi-worker visibility)

- **Problem observed**: two of three log-handling modules use an in-memory job dict, invisible across gunicorn workers and lost on restart; the third module (built later) solved this correctly with an atomic file-based store.
- **Why it matters**: this tool's own documented production command (`-w 2`) means the older pattern is already latently broken in production today, not just a theoretical risk.
- **Evidence**: direct comparison of `slow_log`'s/`log_analyzer`'s in-memory `_jobs` dicts against `log_manual`'s file-based job store, plus the scheduler's own multi-worker duplication risk described in the Production Readiness review.
- **What would prevent it**: deciding on one durable, multi-worker-safe job-tracking primitive before building the first background-job feature, rather than discovering the need for one on the third attempt.
- **Urgency**: **Before related capability** — specifically before adding any new asynchronous/background-job feature. The existing gap is real but bounded (affects only the two older log modules).

### 7. Pagination/large-result handling as a default, not an add-on

- **Problem observed**: several list/result endpoints (Schema Diff's comparison result, the servers/projects index pages) return the full unbounded result with no server-side pagination — one module (`log_manual`) later retrofitted proper pagination onto a feature that initially lacked it.
- **Why it matters**: this is exactly the kind of thing that's cheap to design in and expensive to retrofit once a result shape and its consumers (frontend JS, CSV export, etc.) are already built around "the whole thing arrives at once."
- **Evidence**: Schema Diff's 274KB single-blob comparison result with client-side-only pagination; `log_manual`'s own commit history shows pagination being added after the fact to a feature that didn't have it initially.
- **What would prevent it**: treating pagination as a default shape for any list/result API from the start, rather than a feature added once a result set is observed to be large in practice.
- **Urgency**: **Can defer** for genuinely small, inherently-bounded result sets (e.g. a 4-item engine picker); **before related capability** for anything whose result size scales with fleet size, schema size, or log volume.
