# DBA Tool — Production Readiness Review

Covers: testing, historical data model, alerting reality-check, performance/scale ceiling, error handling/resiliency, observability, and code-quality/maintainability signals.

## Testing

7 test files, 50 test functions, all currently passing (`50 passed` at time of review). All unit-style: tests either point at an unused loopback port (proving the "never raise, always critical" contract over a real refused connection) or monkeypatch the driver (`pymysql.connect`, `pymongo.MongoClient`). **No test connects to a real MySQL/PostgreSQL/MongoDB server anywhere.** No frontend/JS tests, no E2E tests, no `package.json` at all.

**Modules with zero test coverage** (cross-referenced against the 7 test files, which cover only health/query_monitor/replication/settings/skeleton/slow_queries/storage):
- `admin` — the security-critical RBAC/account-management surface is completely untested.
- `index_tester` — the highest-operational-risk module in the codebase (real destructive DDL/DML) has zero tests.
- `log_analyzer` — the unauthenticated (token-only) `/api/push` ingestion endpoint, including the path-traversal-vulnerable code path, is untested.
- `log_manual` / `slow_log` — SSH exec, SFTP pull, and the manual diagnose pipeline are untested.
- `schema_diff` — the comparison engine, including the composite-index-order masking bug, has no test that would have caught it.
- `pmm`, `users`, `service_management` — untested.

## Historical / time-series data model

Confirmed: **zero** time-series/historical models exist anywhere in `app/models/` (six models total, none of them a history/sample table). Every "historical" view in the UI is sourced from one of two places: PMM's external VictoriaMetrics store (queried live, not cached beyond a 60-second in-process TTL), or flat files on disk (`log_manual`'s per-job result JSON). The inventory database itself holds zero time-series rows. This means health, replication-lag, storage-growth, and slow-query trends are **all ephemeral** — nothing persists between checks, and nothing can be queried "as of last Tuesday" for anything other than what PMM independently retains.

## Alerting — reality check

"Alerting" in this codebase is a visual status (ok/warning/critical) computed fresh on every check-button click, with exactly one place in the entire codebase where anything resembling an "alert" is actually appended to a list (`servers/checks.py`'s inactive-replication-slot check) — and even that list is per-request and discarded immediately after the response is sent. No `Alert` model, no rule-evaluation engine, no deduplication, no severity taxonomy beyond the existing status strings, no acknowledgement workflow, and no outbound notification channel (no Slack/webhook/PagerDuty integration exists anywhere; the two SMTP call sites that do exist are for password-reset email and an on-demand report email, unrelated to monitoring alerts). A DBA cannot be notified of anything by this tool without actively having the page open and looking at it.

## Performance / scale ceiling

**List pages are architecturally sound at any scale** — every module's index route (health, replication, storage, slow_queries, servers, query_monitor) does exactly two flat inventory-DB queries with zero connections to any monitored server, confirmed by direct code reading. This holds true regardless of fleet size.

**What breaks first, by scale tier:**

- **~100 servers**: nothing structural breaks. The one soft ceiling is Health's `/check-multiple` route, hard-capped to 20 servers per click (`server_ids[:20]`) — a "check everything" workflow needs manual re-clicking, not a crash.
- **~1,000 servers**: `servers`/`projects` list pages render a fully unbounded `.all()` result with no server-side pagination — a 1,000-row HTML table renders client-side, growing page weight/DOM size linearly with fleet size. Backend query cost stays low (indexed lookups), but browser responsiveness starts to degrade. Health's 20-server cap becomes materially more painful.
- **~10,000 DB instances / many concurrent users**: real risk appears. Schema Diff's unbounded comparison-result JSON (already 274KB for a real 3-project/~1,455-object comparison) could grow into multi-MB payloads with no size cap anywhere. The click-to-check design opens a fresh, unpooled connection per click with **no global concurrency throttle found anywhere in the codebase** — many DBAs clicking "Check" simultaneously across a large fleet could open a large number of simultaneous outbound sockets to customer servers with nothing to rate-limit it. APScheduler's default (unconfigured) executor pool is fine for today's two fixed local-only jobs, but would become a real ceiling if per-server periodic collection were ever added (there is currently no such job, and no code path scales the executor with server count).

**Multi-worker correctness risk, independent of raw scale**: with `gunicorn -w 2` (the documented production command), each worker starts its own independent `BackgroundScheduler` instance — both nightly cleanup jobs would run twice, once per worker, with no leader-election or lock to prevent it. `slow_log`'s and `log_analyzer`'s in-memory `_jobs` dicts are only visible to whichever single worker handled the original request — a job started on worker 1 is invisible to worker 2, meaning **a real production deployment with more than one worker can silently show "job not found" to a user whose request happens to land on the other worker**, independent of any restart. Notably, `log_manual` solved this correctly with an atomic file-based job store — the fix already exists in the codebase, just not applied to the two older modules.

## Error handling / resiliency

The "never raise, always return a safe result dict" contract is real and consistently implemented across health/replication/storage/slow_queries/query_monitor's `checks.py` files — verified directly by reading the except blocks, not inferred from a docstring claim. Each has (a) a per-engine try/except/finally that sets CRITICAL + error text on any failure, and (b) a second, outer try/except at the route layer as defense-in-depth. `storage/drilldown.py` is a deliberate, documented exception to this rule (allowed to raise, caught individually per-route instead) — this is intentional, not an oversight.

One provider/DB failure cannot cascade to the rest of the app under this design — confirmed structurally, since every check opens its own connection and closes it in a `finally` regardless of outcome.

## Observability

No correlation IDs, no distributed tracing, no structured (JSON) logging — logging is Python's standard `logging` module writing to a rotating file handler plus console, with `%`-style parameterized messages (safe from format-string injection, though still susceptible to cosmetic log-line forgery from embedded newlines in a few request-controlled fields — see Security Review). No metrics/telemetry pipeline exists. `get_job_status()` (intended to surface APScheduler job state to an admin panel) has zero callers anywhere — a real, if minor, operational blind spot: an admin has no in-app way to see whether the nightly cleanup jobs are actually running.

## Code quality / maintainability signals (observed, not fixed)

- No formal per-engine dispatch interface anywhere — every module re-implements its own `if/elif` on `Server.db_type`, independently. This is the most consequential maintainability finding in the whole review; see Lessons Learned.
- Confirmed duplicate, byte-identical `collect_server_detail()` function (and its PMM dispatcher) defined twice in `servers/checks.py`.
- A second, independent instance of the same duplication pattern found during this review: `storage/checks.py`'s `_evaluate_autoincrement()` has its entire body duplicated as unreachable dead code after an earlier `return`.
- An orphaned, unreachable copy of `_validate_server_form`'s logic sitting after a `return` statement inside `servers/routes.py::server_detail_api` — dead code, but a sign of an incomplete edit.
- Three cross-cutting nearly-identical checks (health/replication/servers all independently re-derive primary/replica state and lag) with drifted thresholds between them — a maintenance and DBA-trust risk, not just a style nit.
- Several genuinely undocumented environment variables (see Architecture Review §7) that an operator following only `.env.example` would never discover.
- Missing declared dependencies (`apscheduler`, `requests`, `gunicorn`) that a clean-room install would fail on — the single most concrete "this breaks on day one for a new deployer" finding in the review.

## Overall production-readiness assessment

This is a genuinely useful, actively-developed internal tool with sound core architectural instincts (agentless design, never-raise check contract, click-to-check performance discipline, Fernet credential encryption, a real and reasonably sophisticated RBAC model). It is **not** production-ready as a multi-tenant or externally-exposed system today, for three concrete, evidence-backed reasons: (1) a Critical SQL-injection finding and two High RBAC gaps on genuinely destructive actions (kill queries, run arbitrary DDL/DML) reachable by the lowest-privilege role; (2) a High path-traversal arbitrary-file-write vulnerability gated only by a static shared token; (3) zero historical persistence and zero real alerting, meaning the tool cannot notify anyone of anything without a human actively watching a browser tab. None of these are architectural rewrites — all are fixable within the existing design — but none should be treated as minor either, given the tool's stated purpose is operating against real production database fleets.
