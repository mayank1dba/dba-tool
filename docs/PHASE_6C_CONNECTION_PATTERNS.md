# Phase 6c — Connection Pattern Detection

Status as of this document: **code-complete, fully tested, both feature flags disabled by default in every environment**. Nothing in this phase is currently running in production. See [Production activation readiness](#production-activation-readiness) for the distinction between "code complete" and "safe to turn on."

## 1. Architecture overview

Phase 6c monitors **Category B** data only: connections DBA_TOOL itself initiates to registered customer database servers (captured since Phase 6b as `db_connection.success` / `db_connection.failure` audit events). It never touches Category A (DBA_TOOL's own login history — see `auth_pattern_detection.py`, a completely separate module) and never claims to observe Category C (customer-database-native connection telemetry, which this tool has no way to see).

Three source files:

| File | Responsibility |
|---|---|
| `app/models/connection_pattern.py` | Two tables: `ConnectionHourlyStat` (the rollup), `ConnectionKnownOperationCategory` (per-server known-category state, doubling as the fingerprint for one detector) |
| `app/services/connection_rollup.py` | Hourly rollup job — the only thing that reads raw `audit_logs` rows for this phase |
| `app/services/connection_pattern_detection.py` | All three detectors — reads only `ConnectionHourlyStat`/`ConnectionKnownOperationCategory`/`audit_logs`, never raw customer-DB data |

Both services are registered as independent, independently-flagged APScheduler jobs (`app/scheduler.py`), each running every 15 minutes once enabled. Both jobs are **no-ops at import time** — importing either module has zero side effects (enforced by `test_importing_connection_rollup_module_has_zero_side_effects` / `test_importing_module_has_zero_side_effects`), and neither job is registered at all unless its own environment variable is explicitly set to `true`.

## 2. The three detection algorithms

### 2.1 `connection_pattern.new_operation_category`

Detects a genuinely new kind of operation (`health_check`, `query_kill`, etc.) appearing for a server that has never done it before.

- **Cold start**: on a server's first-ever run, every category already present in its history (scanned back `CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS`, default 15) is recorded silently — no alert — then a reserved sentinel row (`__baseline_initialized__`, asserted never to collide with a real category name) marks the server as initialized. This sentinel, not an empty category list, is what distinguishes "never checked" from "checked and genuinely has zero/some categories."
- **Incremental**: every later run scans a short window (`CONNECTION_PATTERN_LOOKBACK_MINUTES`, default 1440 = 24h) for categories not already known, and alerts once per genuinely new one.
- **Self-healing lookback**: the incremental window automatically extends backward to the sentinel's own `last_seen` timestamp (touched on every successful run) whenever that is older than the fixed window — closing a real gap where a scheduler outage longer than 24h could otherwise permanently miss a one-off category.
- **Idempotency**: database-enforced. The alert-worthy transition ("record this category for the first time") is the same `INSERT` protected by `ConnectionKnownOperationCategory`'s own `UNIQUE(server_id, operation_category)` constraint — a race produces a real `IntegrityError`, not just an app-level check.
- **Retention**: no purge exists for this table (deliberate — adding one risks the same cold-start regression Phase 6a's own `KnownSourceIP` purge has today, which was explicitly not touched).

### 2.2 `connection_pattern.repeated_failures`

Counts `db_connection.failure` events for one server within its **own** rolling window (`CONNECTION_PATTERN_FAILURE_WINDOW_MINUTES`, default 15) and alerts at an absolute threshold (`CONNECTION_PATTERN_FAILURE_THRESHOLD`, default 5). Grouped by `server_id` only — never conflates different servers, never counts successes.

- **Dedup**: a deterministic fingerprint keyed to a clock-aligned bucket of the configured window size (identical bucketing algorithm to Phase 6a's `auth_pattern.repeated_failures`).
- **Known, accepted limitation — fixed-window vs. true rolling cooldown**: the *count* is a genuine rolling window (always "the last N minutes from now"), but the *dedup fingerprint* is bucketed to clock-aligned windows. A single, continuously-persisting problem that straddles a bucket boundary can legitimately alert twice, using some overlapping underlying failures, even though a human would call it "one incident." This is an intentional, inherited tradeoff (over-alerting is the safer failure direction for a security detector than silently going quiet) — not something this phase attempted to fix, and not a defect.
- **Idempotency**: database-enforced via a partial unique index, `ux_audit_logs_connpattern_repfail_fingerprint`, on `audit_logs(target_id) WHERE event_type = 'connection_pattern.repeated_failures'`.

### 2.3 `connection_pattern.volume_spike`

For each server, compares the latest **fully completed** UTC hour's total connection count (`success_count + failure_count` from the rollup) against that server's own historical same-hour-of-day baseline.

- **Historical candidate set**: exactly `latest_complete_hour - N days` for N = 1..`CONNECTION_BASELINE_WINDOW_DAYS` (default 30) — plain datetime arithmetic, correct across month/year boundaries by construction (no special-casing needed, confirmed by a year-boundary test). The evaluated hour is never a member of its own baseline.
- **Cold start**: requires at least `CONNECTION_SPIKE_MIN_BASELINE_SAMPLES` (default 14) historical observations; fewer than that reports `insufficient_samples`, never an alert.
- **Hybrid threshold, both required**:
  1. `current_count > mean + k * stddev` (`CONNECTION_SPIKE_K`, default 3.0 — a float, not necessarily an integer)
  2. `current_count > CONNECTION_SPIKE_MIN_ABSOLUTE_COUNT` (default 20)
  Both conditions use strict `>`, verified with explicit boundary-equality tests. The absolute floor exists specifically so a near-zero or zero-variance baseline (common for this tool's irregular, click-to-check usage pattern) can never alert on its own — verified by a dedicated test (`test_statistical_baseline_near_zero_never_alerts_without_the_absolute_floor`).
- **Statistical choice, reviewed and documented**: **sample** standard deviation (`statistics.stdev`, Bessel's n-1 correction), not population stddev — the correct choice for using a limited historical sample to judge whether a new, out-of-sample observation is anomalous. Slightly more conservative than population stddev, biasing toward fewer false positives on thin data.
- **Known, accepted limitation — outlier sensitivity**: raw mean/stddev is not robust to historical outliers. A single genuinely extreme past hour (e.g. a real past incident) inflates the mean/stddev for every future comparison at that hour-of-day, reducing sensitivity to a repeat. This is the standard, known tradeoff of a simple parametric baseline versus a robust statistic (median/MAD) — explicitly not introduced here, per the requirement not to add a new baseline mechanism.
- **Performance**: one batched query across **all** servers per run (not one query per server) — `candidate_hours` is identical for every server at a given `now`, so this is computed once. Confirmed via `EXPLAIN ANALYZE` against real Postgres: a Bitmap Index Scan on `ix_connection_hourly_stats_hour_start`, 0.074ms execution time.
- **Idempotency**: database-enforced via `ux_audit_logs_connpattern_volspike_fingerprint`, same pattern as repeated_failures, its own distinct partial index.

All three detectors share **one** scheduled job, **one** correlation ID per run, and **one** PostgreSQL advisory lock (key `72_154_604`, distinct from `audit_log_cleanup`'s `72_154_601`, `auth_pattern_detection`'s `72_154_602`, and `connection_rollup`'s `72_154_603`). The advisory lock is a performance optimization only — correctness for all three detectors now comes from real database constraints, confirmed live with genuine `IntegrityError`s and real two-connection concurrency tests.

## 3. Configuration reference

All env vars are validated fresh on every run (never cached) with a fail-closed contract: an invalid value aborts the **entire** run with zero writes, never silently substitutes a default.

| Variable | Default | Used by |
|---|---|---|
| `CONNECTION_ROLLUP_ENABLED` | `false` | scheduler — registers the rollup job |
| `CONNECTION_ROLLUP_BACKFILL_HOURS` | `48` | rollup — automatic missed-hour recovery window |
| `CONNECTION_BASELINE_RETENTION_DAYS` | `45` | rollup — how long `connection_hourly_stats` rows survive |
| `CONNECTION_PATTERN_DETECTION_ENABLED` | `false` | scheduler — registers the detection job (all 3 detectors) |
| `CONNECTION_PATTERN_LOOKBACK_MINUTES` | `1440` | new_operation_category — incremental scan window |
| `CONNECTION_PATTERN_BASELINE_LOOKBACK_DAYS` | `15` | new_operation_category — one-time baseline scan window |
| `CONNECTION_PATTERN_FAILURE_WINDOW_MINUTES` | `15` | repeated_failures — rolling count window |
| `CONNECTION_PATTERN_FAILURE_THRESHOLD` | `5` | repeated_failures — absolute floor |
| `CONNECTION_BASELINE_WINDOW_DAYS` | `30` | volume_spike — historical baseline window |
| `CONNECTION_SPIKE_MIN_BASELINE_SAMPLES` | `14` | volume_spike — cold-start guard |
| `CONNECTION_SPIKE_K` | `3.0` | volume_spike — statistical multiplier (float) |
| `CONNECTION_SPIKE_MIN_ABSOLUTE_COUNT` | `20` | volume_spike — absolute floor |

**Configuration coupling to watch**: `CONNECTION_BASELINE_WINDOW_DAYS` (volume_spike's lookback) must stay ≤ `CONNECTION_BASELINE_RETENTION_DAYS` (how long rollup rows survive) or the window reaches into already-purged data — handled safely either way (fewer samples found, never a crash, never a fabricated zero), but keeping `WINDOW_DAYS` comfortably below `RETENTION_DAYS` (default 30 vs. 45, a 15-day buffer) avoids silently degraded baselines.

## 4. Database schema and index changes

All additive — `db.create_all()` for the two tables (Batch 1), two hand-written idempotent partial indexes added afterward (this repo has **no Alembic** — confirmed by inspection, not assumed; every schema change in this engagement used `db.create_all()` plus hand-written idempotent DDL functions, the same pattern `app/rbac_v2_seed.py`'s `_add_role_id_column_if_missing` already established).

```sql
-- app/models/connection_pattern.py (Batch 1)
CREATE TABLE connection_hourly_stats (
    id SERIAL PRIMARY KEY,
    server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    hour_start TIMESTAMP NOT NULL,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    rolled_up_at TIMESTAMP NOT NULL,
    UNIQUE (server_id, hour_start)
);
CREATE INDEX ix_connection_hourly_stats_hour_start ON connection_hourly_stats (hour_start);

CREATE TABLE connection_known_operation_categories (
    id SERIAL PRIMARY KEY,
    server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    operation_category VARCHAR(100) NOT NULL,
    first_seen TIMESTAMP NOT NULL,
    last_seen TIMESTAMP NOT NULL,
    UNIQUE (server_id, operation_category)
);

-- Idempotency hardening (post-Batch-3, post-Batch-4)
CREATE UNIQUE INDEX ux_audit_logs_connpattern_repfail_fingerprint
    ON audit_logs (target_id) WHERE event_type = 'connection_pattern.repeated_failures';
CREATE UNIQUE INDEX ux_audit_logs_connpattern_volspike_fingerprint
    ON audit_logs (target_id) WHERE event_type = 'connection_pattern.volume_spike';
```

**FK policy note**: both rollup tables use `ON DELETE CASCADE` (not the `SET NULL` that `audit_logs`/`auth_known_source_ips` use for user-identity FKs) — a deliberate, different policy: these are working baseline state, not an audit trail of record, and have no meaning once the server they describe is gone.

**Both partial indexes are scoped by their own `WHERE event_type = ...` clause** — confirmed by test and live verification that a duplicate `target_id` across different event types never collides; each detector's idempotency is fully independent of the others.

**Applying/rolling back** (manual, one-time, same convention as `init_rbac_v2.py` — never wired into `create_app()` to avoid 4 concurrent gunicorn workers racing DDL):

```python
from app.services.connection_pattern_detection import (
    ensure_repeated_failures_fingerprint_constraint,
    drop_repeated_failures_fingerprint_constraint,
    ensure_volume_spike_fingerprint_constraint,
    drop_volume_spike_fingerprint_constraint,
)
# apply (idempotent — safe to call repeatedly):
ensure_repeated_failures_fingerprint_constraint(db.engine)
ensure_volume_spike_fingerprint_constraint(db.engine)
# rollback (the entire rollback is dropping these two indexes — nothing
# else depends on them existing):
drop_repeated_failures_fingerprint_constraint(db.engine)
drop_volume_spike_fingerprint_constraint(db.engine)
```

## 5. Per-engine and per-server behavior

`DatabaseType` supports exactly four engines: MySQL, MariaDB, PostgreSQL, MongoDB — confirmed by reading the enum directly (`app/models/server.py`). No other engine (Oracle, SQL Server, Redis, Kafka, etc.) can even be registered. All four are instrumented at every connection entry point that exists today (confirmed via an exhaustive grep of every `pymysql.connect`/`psycopg2.connect`/`MongoClient(` call site in the codebase, cross-referenced against `audited_connection()` usage — two real gaps found during this phase's own review, `slow_log/log_detector.py` and `health/incident_checks.py`, both since closed).

**Neither `connection_hourly_stats` nor `connection_known_operation_categories` carries an engine column** — all three detectors are engine-agnostic by construction, never filtering or branching on engine. Verified with parametrized tests across all four engines for every detector. Each server's detection state (baseline, known categories, sentinel, cooldown buckets) is fully independent — verified with dedicated tests proving a quiet server and a busy server, or two servers with identical category sets, never cross-contaminate.

## 6. Deployment sequence — rollup first, then a 14-day wait, then detection

1. **Set `CONNECTION_ROLLUP_ENABLED=true`**, deploy, restart. This alone only populates `connection_hourly_stats` — no detection runs, no alerts possible yet.
2. **Wait.** `new_operation_category` and `repeated_failures` have no meaningful wait — they work correctly from day one (baseline/window-based, not sample-accumulation-based). `volume_spike` needs `CONNECTION_SPIKE_MIN_BASELINE_SAMPLES` (default 14) **calendar days** of continuous rollup operation before it can evaluate anything beyond `insufficient_samples`. Recommend a 20–25 day buffer in practice to absorb any rollup gaps (each missed day costs one sample toward that specific hour-of-day's baseline).
3. **Only then set `CONNECTION_PATTERN_DETECTION_ENABLED=true`.** Enabling it earlier is safe (fails closed, confirmed by test and live verification against the real fleet — zero false alerts, zero spurious writes) but provides no spike-detection value until the baseline exists.

**Do not artificially populate historical data to skip the wait** — every verification in this phase used disposable test servers for synthetic history; the real fleet's own baseline must accumulate from real activity.

## 7. Monitoring, operational checks, and troubleshooting

- **Is the rollup running?** `SELECT MAX(rolled_up_at) FROM connection_hourly_stats;` — no separate "last successful execution" field exists or is needed; this column (written on every real insert) already answers it.
- **Is detection running?** Check for recent `connection_pattern.*` events in the Audit History Viewer (`/admin/audit-log/`, filterable by event type — already populated automatically, see §9) or application logs for `"Connection pattern detection starting"` / `"finished"` lines (one INFO line per run, logged regardless of whether anything fired).
- **A server stuck on `missing_current_hour` forever** → the rollup job isn't running (check `CONNECTION_ROLLUP_ENABLED` and the scheduler log for `connection_rollup` job errors).
- **A server stuck on `insufficient_samples` past the expected wait** → check for rollup gaps (`pre_window_gap_recoverable`/`pre_window_gap_expired` in the rollup job's own INFO log) or an unexpectedly short `CONNECTION_BASELINE_WINDOW_DAYS`.
- **Unexpected `ERROR`-level log for a `connection_pattern.*` write** → check the very next line; a genuine race correctly caught by the database constraint is immediately followed by an INFO line explaining it ("...was already recorded by another worker/instance... the fingerprint uniqueness constraint correctly prevented a duplicate; this is not a failure"). An ERROR with no such follow-up INFO line is a real, unexplained failure worth investigating.
- **Advisory lock stuck held** → `SELECT pg_advisory_unlock(72154604);` from any Postgres session (releases on connection close regardless, so this should never actually be needed in practice).

## 8. Rollback

- **Disable detection only**: set `CONNECTION_PATTERN_DETECTION_ENABLED=false`, restart. Rollup keeps running if still enabled; no data is lost.
- **Disable rollup only**: set `CONNECTION_ROLLUP_ENABLED=false`, restart. Existing `connection_hourly_stats` rows are untouched (just stop accumulating); detection will degrade to `missing_current_hour` for any new hour.
- **Full rollback**: disable both flags, and optionally drop the two fingerprint indexes (§4) and/or the two tables (`connection_hourly_stats`, `connection_known_operation_categories`) — nothing else in the application reads or writes them.
- **No rollback step ever touches `audit_logs` itself** beyond the two scoped partial indexes — the underlying `db_connection.*` events Phase 6b already writes are completely unaffected by any of this.

## 9. Audit, RBAC, and retention interaction

All three detectors write to the existing `audit_logs` table (`security_critical` tier, 180-day retention) via the existing `record_standalone_security_event()` path. **No new permission, no new UI** — alerts are visible today, with zero additional code, through the existing `audit.view`-gated Audit History Viewer, because its event-type filter dropdown is generated from `audit_events.py`'s `ALL_EVENT_TYPES`, which already includes every `connection_pattern.*` type.

**Retention interaction, reviewed**: the rollup job runs every 15 minutes — far inside the 15-day `AUDIT_RETENTION_DETAIL_DAYS` window that raw `db_connection.*` rows live in — so every hour is always rolled up long before the nightly audit cleanup job could delete the rows it was computed from (enforced by a `_reconstructable_cutoff()` guard with a 1-day safety margin, which refuses to ever roll up — or fabricate a zero for — an hour whose source rows might already be gone). The rollup's own 45-day retention comfortably exceeds the 30-day baseline window detection needs. Alert rows' own 180-day retention never creates a re-alerting risk: detection never re-scans old alert history for anything other than the current window/bucket's own fingerprint, so an alert aging out after 180 days can never cause a stale bucket to be re-evaluated or re-alerted.

## 10. Capacity — measured vs. estimated

**Measured** (real dev Postgres, ~20-server fleet, this engagement's own live verification):

| Operation | Measured time |
|---|---|
| Volume-spike historical query (EXPLAIN ANALYZE, Bitmap Index Scan) | 0.074ms |
| Full detection run (all 3 detectors, 20-21 servers) | ~100–150ms |
| Rollup, cold run with heavy backfill (21 servers × up to 48h each) | 0.282s |
| Rollup, steady-state rerun (nothing to do) | 0.055s |

**Estimated** (linear extrapolation from the measured per-server cost — **not independently measured at these scales**, and explicitly flagged as assumptions, not guarantees):

| Servers | Rollup (steady-state, est.) | Detection (est.) |
|---|---|---|
| 20 (measured) | 0.055s | ~0.1–0.15s |
| 100 | ~0.26s | ~0.5–0.75s |
| 500 | ~1.3s | ~2.5–3.75s |
| 1,000 | ~2.6s | ~5–7.5s |

All estimates remain comfortably inside the 15-minute cycle even at 1,000 servers. The caveat: `connection_rollup.py`'s per-server existing-hours check and the `new_operation_category`/`repeated_failures` detectors each run roughly one query per server (**O(N)** query count), unlike `volume_spike`'s single batched query (**O(1)** regardless of server count). At very large fleet sizes, the O(N) paths are the first candidates to revisit for batching if real measurement at that scale shows it's warranted — not something this phase needed to address at today's fleet size, and not something to pre-optimize without real data.

## 11. Test evidence

- Batch 1 (rollup): 42 tests.
- Batch 2 (new_operation_category): 46 tests.
- Batch 3 (repeated_failures, including idempotency hardening): 37 tests.
- Batch 4 (volume_spike, including idempotency hardening): 47 tests.
- Phase 6b instrumentation-gap closure (`log_detector.py`, `incident_checks.py`): 11 tests.
- **Full application regression suite: 1,348 passed, 0 failed** (latest full run, after all of the above).
- Real PostgreSQL verification performed after every batch: fresh `pg_dump -Fc` backup taken and verified restorable before every schema change; disposable test identities used throughout; real advisory-lock contention proven across genuinely separate connections; real `IntegrityError`s proven for both hardened constraints; real fleet re-confirmed to produce zero false alerts at every stage.

## 12. Remaining risks and known limitations (complete list)

1. Fixed-window vs. true rolling cooldown for `repeated_failures` (§2.2) — accepted, documented, not a defect.
2. Outlier sensitivity of the `volume_spike` mean/stddev baseline (§2.3) — accepted, documented, explicitly not addressed per the instruction not to introduce a new baseline mechanism.
3. O(N) query count for rollup and two of the three detectors at very large fleet sizes (§10) — not yet a problem at today's scale, flagged for future attention if the fleet grows substantially.
4. `connection_known_operation_categories` has no retention/purge mechanism (deliberate — adding one risks reproducing Phase 6a's own documented cold-start-regression flaw). Table growth is bounded (servers × known categories, confirmed small: on the order of a few hundred rows for a 20-server fleet) and not expected to become a real problem even at 1,000 servers.
5. Nothing in Phase 6c is currently active in any environment — both feature flags are disabled by default everywhere, confirmed directly (not just in `.env.example`, but in the code's own fallback and the real `.env` file, which sets neither).

# Phase 6d — Connection Patterns Dashboard (Batches A–D)

Status as of this document: **code-complete, fully tested**. The dashboard is read-only and reuses the same `audit.view` permission as the Audit History Viewer — it introduces no new permission, no schema change, and no customer-database connection anywhere. It reads exclusively from the tables and rollup/detection logic documented in Phase 6c above, plus this app's own `Server`/`Project` inventory tables.

## 13. Architecture

One blueprint, `app/modules/connection_patterns/` (`connection_patterns_bp`, prefix `/admin/connection-patterns`), registered in `app/__init__.py` alongside `audit_viewer_bp`. Five routes:

| Route | Kind | Added in |
|---|---|---|
| `GET /` | HTML — fleet dashboard shell | Batch B |
| `GET /api/summary` | JSON — fleet/filtered KPIs | Batch A |
| `GET /api/servers/<id>/trend` | JSON — per-server hourly series + baseline | Batch A |
| `GET /servers/<id>` | HTML — per-server detail page | Batch C |
| `GET /api/servers/<id>/alerts` | JSON — paginated per-server alert history | Batch C |

Frontend: `app/static/js/connection_patterns_common.js` (shared chart/status/link/stale-guard helpers, Batch C/D), `connection_patterns.js` (dashboard, Batch B), `connection_patterns_detail.js` (detail page, Batch C). Chart.js 4.4.1 from the same CDN the main dashboard and server-detail pages already use — no new library. Templates: `app/templates/connection_patterns/index.html`, `server_detail.html`. Navigation: one entry under Administration (`app/navigation.py`), gated on `audit.view`, next to Audit History.

Every route calls `get_server_rollup_status()` (a public, `dry_run=True` wrapper the dashboard shares with the real scheduled detector — see §2.3) for per-server status classification, never a second, divergent implementation of "is this server's baseline trustworthy."

## 14. API contracts

**`GET /api/summary`** — query params `project_id`, `engine`, `server_id`, `hours` (default 24, max 720). Response:

```json
{
  "ok": true, "generated_at": "...", "window_hours": 24,
  "servers": {"total": 20, "by_engine": {"mysql": 12, ...}},
  "connection_volume": {"window_hours": 24, "success_count": 0, "failure_count": 0},
  "alerts": {"new_operation_category": 0, "repeated_failures": 0, "volume_spike": 0},
  "rollup": {"enabled": false, "last_rolled_up_at": null},
  "detection": {"enabled": false},
  "server_status_counts": {"missing_current_hour": 20},
  "servers_needing_attention": [{"server_id": 1, "server_name": "...", "status": "missing_current_hour"}],
  "servers_needing_attention_truncated": false
}
```

`rollup.last_rolled_up_at: null` (never `0`) is the same missing-vs-zero distinction Phase 6c's own rollup design is built around — a filtered set of servers with no rollup history at all must never be reported as "zero connections."

**`GET /api/servers/<id>/trend`** — query param `hours` (default 168, max 720). Response includes `server`, `time_range` (`hours`/`start`/`end`), `hourly_series` (list of `{hour_start, success_count, failure_count, total_count, is_alert}` — **sparse**, a missing hour is simply absent, never a zero-filled entry), `status`, `baseline` (`{mean, stddev, spike_threshold}` or `null`), `insufficient_data`, and `sample_count` when `status == "insufficient_samples"`.

**`GET /api/servers/<id>/alerts`** (Batch C, hardened in Batch D) — query params `alert_type` (one of the three `connection_pattern.*` event types, or omitted for all three; an unrecognized value matches nothing, never silently "all"), `hours` (default 720, max 4320 = 180 days, the security-critical retention ceiling), `page`, `per_page` (default 25, max 100). Response:

```json
{
  "ok": true, "server": {"id": 5, "name": "...", "engine": "mysql"},
  "alert_type": "", "window_hours": 720,
  "page": 1, "per_page": 25, "total": 3, "total_pages": 1,
  "scan_truncated": false, "scanned_back_to": null,
  "alerts": [
    {"event_type": "connection_pattern.volume_spike", "timestamp": "...",
     "outcome": "success", "correlation_id": "...",
     "hour_count": 500, "baseline_mean": 10.0, "baseline_stddev": 1.0, "bucket_hour": "..."}
  ]
}
```

`scan_truncated`/`scanned_back_to` (the Batch D addition) are the honest signal that a result may be incomplete — see §16.

All three endpoints share the same contract: never raise past the route (a `ConnectionPatternConfigError` from invalid `CONNECTION_SPIKE_*` config returns `ok: false` with a 200, same as every click-to-check module in this app), never expose a credential/connection-string/raw query, and apply every filter server-side before the response is built.

## 15. Dashboard, detail page, and security/RBAC model

Both pages are gated by `@permission_required("audit.view")` — **no new permission was introduced across Batches A–D**. `audit.view` is a **global** permission with no project-level scoping anywhere in this application (confirmed by inspection: no `ProjectAccess`/`ProjectMember` table, no project field on `ToolUser`). Any user holding it can already see every project's audit history through the existing Audit History Viewer; the dashboard's project/engine/server filters are query-narrowing conveniences for the UI, **never a second, narrower access-control boundary**. This is stated here explicitly, as it was in every batch's own report, because it is easy to misread a per-project filter dropdown as an authorization control when it is not one.

**IDOR**: `permission_required()` runs before any `get_or_404()` in both the dashboard and the per-server routes, so an unauthorized caller receives the identical denial (a redirect for the HTML routes, a JSON 403 for the `/api/` ones) whether the requested `server_id` exists or not — verified directly by test. A real server ID can never be distinguished from a fake one by an unauthorized caller.

**XSS**: every dynamic value that can originate from user-entered data (a server or project name) is written via `textContent`/`createElement` in JavaScript, and relies on Jinja's default autoescaping in templates — never `innerHTML` of an untrusted string. Verified against a real, disposable, XSS-payload-named server fed through the real app (see §19) at every batch.

**Secrets**: alert detail fields are drawn from an explicit, second allowlist (`_ALERT_DETAIL_FIELDS` in `routes.py`) on top of `audit_service.py`'s own `_DETAIL_ALLOWLISTS` — never a blind passthrough of a parsed JSON blob. No route in this module ever reads `Server.password`/`Server.ssh_password` or any connection field.

**Dashboard functionality**: fleet KPI row (total servers, per-engine breakdown, last rollup, alert counts, "needs attention" count), a monitoring-disabled banner (shown whenever rollup or detection is off, worded to make clear that zero alerts under those conditions is not evidence of health), three alert-type cards each linking to the Audit History Viewer, a trend chart for a selected server, and a bounded "servers needing attention" table with a per-row "View Details" link. A searchable filter box above the server dropdown appears only when the fleet exceeds 20 servers (plain client-side filtering of the already-rendered `<option>` list — no new library, no server round-trip).

**Detail page functionality**: server identity (name/ID/engine/project), a "Back to Dashboard" link that restores the referring project/engine/time-range context, the same trend chart, four status KPIs, and a paginated, detector-type-filterable alert-history table with a per-row link to the Audit History Viewer (via `event_type` + `target=<server name>` — the two parameters the Audit Viewer's own filter contract actually supports; it has no project/engine filter, and this dashboard never claims otherwise).

## 16. Alert-history pagination — current design and a proposed scalable fix (not implemented)

`connection_pattern.*` alert rows store a sha256 idempotency fingerprint as `target_id`, never the server's primary key (see §2) — the real `server_id` lives only inside each row's allowlisted `detail` JSON text column. There is no portable, indexed way to `WHERE server_id = X ORDER BY ... LIMIT/OFFSET` on a value inside a JSON text column, so `api_server_alerts` does one indexed SQL prefetch (`event_type` + a bounded time range, using `ix_audit_logs_event_type_timestamp`), filters to the requested server in Python, and paginates the filtered list in Python.

**Current hardening (Batch D, small and backward-compatible)**:
- A hard cap, `ALERT_HISTORY_SCAN_ROW_LIMIT = 20000`, on how many raw rows one request will ever pull into Python, regardless of time range.
- `scan_truncated: true` whenever that cap is hit — the response's own `total`/`alerts` reflect only what was actually scanned, and the API never claims completeness it cannot back up.
- `scanned_back_to`: the timestamp of the oldest row actually scanned when truncated, so a caller can tell exactly how far back a truncated result really reaches, rather than an unquantified "some results might be missing."
- Stable ordering (`timestamp DESC, id DESC`, the same tiebreaker convention the Audit Viewer itself uses) — confirmed deterministic under identical timestamps.

**Known, accepted limitation**: because the prefetch is ordered by `timestamp DESC` across the **whole fleet**, a single quiet server whose alerts are older than the most recent 20,000 fleet-wide events within the window would have those older alerts excluded from `matching` — correctly flagged via `scan_truncated`/`scanned_back_to`, but not retrievable without narrowing the time range. At today's alert volumes (anomaly alerts, not routine high-frequency events — the real fleet produced single digits of alerts over this engagement's entire test period) this is not a live problem, but it is a real architectural ceiling, not a cosmetic one.

**Proposed fix, requiring approval (not implemented in Batch D)**: add an indexed, nullable integer reference from each `audit_logs` row to the server it concerns — either (a) a new `server_ref_id` column on `audit_logs` with its own index, populated only for `connection_pattern.*`/`db_connection.*` events at write time, or (b) a small side table `audit_log_server_refs(audit_log_id PK/FK, server_id indexed)`. Either would let `api_server_alerts` issue a single indexed `WHERE server_id = X ORDER BY timestamp DESC LIMIT/OFFSET` query with no scan cap and no Python-side filtering at all. This is a genuine schema change (a new column or table, a backfill decision for existing rows, and a write-path change in `audit_service.py`/`connection_pattern_detection.py`) and was deliberately **not implemented** — it is scoped here for a future phase to approve and schedule.

## 17. Chart correctness (Batch D review)

- **Timezone**: every timestamp this app stores is UTC (see `audit_log.py`'s own `_utcnow()`). Before Batch D, the trend chart's x-axis labels were built with `Date.prototype.toLocaleString()`, which silently renders in the **viewer's browser-local timezone** — inconsistent with the Audit Viewer's own explicit "Timestamp (UTC)" column a user might have open side by side. Fixed: chart labels are now built explicitly in UTC (`connection_patterns_common.js::fmtHourLabelUTC`).
- **Missing-hour representation**: before Batch D, the chart plotted only the hours actually returned by the API, with no explicit indication of a gap — on a category axis, a missing hour simply compressed the x-axis rather than appearing as a gap. Fixed: `buildTrendChartConfig` now builds the **full** expected hourly grid from the API's own `time_range.start`/`time_range.end`, leaving any hour with no matching row as a `null` data point — which Chart.js renders as a genuine blank, never a zero-height bar. Verified with a dedicated Node unit check (a 5-hour range with the middle hour deliberately missing) and against real data.
- **No artificial zero baseline**: confirmed unchanged — the baseline mean/threshold lines are omitted entirely (not drawn at zero) whenever the backend reports `insufficient_samples`/`missing_current_hour`.
- **Chart destruction/recreation**: confirmed correct — `destroyChart()` is called before every `new Chart(...)`, on both the success and error render paths, on both pages; no duplicate-chart or duplicate-listener risk exists since each page's script runs exactly once per page load (no re-injection).
- **Stale API responses overwriting a newer selection — a real defect found and fixed**: neither page previously guarded against an older, slower-resolving request's response overwriting a newer one's render (e.g. two quick Refresh clicks, or an alert-type filter change before the previous fetch settled). Fixed with a small shared `createStaleGuard()` helper (`connection_patterns_common.js`) used by every loader (`loadSummary`/`loadTrend` on the dashboard; `loadServerSummary`/`loadTrend`/`loadAlerts` on the detail page) — each call gets a token, and a response is only rendered if no newer call for that same loader has started since. Verified with a jsdom integration test that deliberately makes an **older** request resolve **after** a newer one and confirms the newer result wins (see §19).
- **A genuine regression, found and fixed during this same review**: while adding the stale-guard, `connection_patterns.js`'s own destructuring of `window.CPCommon` was rewritten without `monitoringBannerMessage`, silently breaking the dashboard's monitoring-disabled banner (a `ReferenceError` swallowed by the `try/catch` around `loadSummary`). Caught by the jsdom real-data harness, not by pytest (which never executes the JS) — fixed, and re-verified.

## 18. Performance evidence (Batch D consolidated measurements)

All SQLite numbers below are **synthetic, in-process measurements** (fresh in-memory database per data point, not the real fleet) used to verify scaling behavior; the real-PostgreSQL numbers are separately measured against the actual dev inventory database with disposable fixture data, cleaned up and verified removed after each run. The two are never conflated.

**SQLite, summary/trend APIs** (`api_summary`/`api_server_trend`, query count via a SQLAlchemy `before_cursor_execute` hook):

| servers | summary ms | summary queries | trend ms | trend queries |
|---|---|---|---|---|
| 20 | 19.2 | 8 | 11.0 | 6 |
| 100 | 60.4 | 8 | 13.7 | 6 |
| 500 | 61.3 | 8 | 57.6 | 6 |
| 1,000 | 194.9 | 8 | 131.2 | 6 |

**SQLite, dashboard HTML route** (fresh database, exactly N total registered servers, not cumulative):

| servers | render ms | page bytes |
|---|---|---|
| 20 | 55.6 | 19,183 |
| 100 | 33.0 | 26,778 |
| 500 | 34.9 | 64,878 |
| 1,000 | 38.7 | 112,505 |

**SQLite, per-server alert-history API** (3 alerts seeded per server, so total fleet-wide alert volume scales from 60 to 3,000 — the real stress axis for this endpoint):

| servers | total alerts (fleet) | detail page ms | alerts API ms | alerts API queries |
|---|---|---|---|---|
| 20 | 60 | 52.7 | 6.5 | 4 |
| 100 | 300 | 29.6 | 5.1 | 4 |
| 500 | 1,500 | 29.8 | 12.7 | 4 |
| 1,000 | 3,000 | 49.1 | 38.1 | 4 |

Query count stays flat at every scale on every endpoint (no N+1 anywhere); the detail page's own render time does not scale with fleet size at all (it renders only the one server and its project, never a fleet-wide dropdown).

**Response sizes** (1,000-server synthetic fleet): `api_summary` ≈ 21.6KB (dominated by the bounded, 200-entry "servers needing attention" list); `api_server_trend` and `api_server_alerts` are a few hundred bytes to a few KB depending on series length/page size, both hard-bounded by `MAX_TREND_HOURS`/`per_page`.

**Real PostgreSQL** (disposable fixtures, seeded/measured/deleted, deletion verified every time): `ConnectionHourlyStat` aggregate and per-server trend queries use the existing `uq_connection_hourly_stats_server_hour` index, 0.018–0.159ms execution time (Batch A/B); the alert-history prefetch query executes in 0.075–0.285ms, correctly as a sequential scan at the real table's current size (~100 rows) rather than an index scan — expected, cost-based planner behavior, not a defect; the index exists and will be used as the table grows.

**No customer database connection is opened by any dashboard operation** — confirmed both by code review (zero `pymysql`/`psycopg2`/`MongoClient` imports anywhere in `app/modules/connection_patterns/`) and by construction (every query targets `Server`/`Project`/`ConnectionHourlyStat`/`AuditLog`, all inventory-side tables).

## 19. Browser/DOM verification — explicit limitation

**No headless browser (Chromium, Firefox, Selenium, Playwright) is available in this environment** — checked fresh in Batches B, C, and D; none are installed and none could be installed without a permanent new dependency this task's scope does not authorize. No pixel-level, real-browser screenshot verification has been performed for any part of Phase 6d, and none of the reports in this engagement claim otherwise.

As the strongest feasible substitute, every batch ran the real application (in-process, against the real dev PostgreSQL inventory database) end to end: logged in as a disposable admin user, seeded a disposable server with a deliberate XSS-payload name and real alert rows, fetched the actual rendered HTML and actual JSON from every endpoint, confirmed server-side HTML-escaping, then fed that real HTML and real JSON into a real jsdom DOM running the actual, unmodified production JavaScript (`connection_patterns_common.js`, `connection_patterns.js`, `connection_patterns_detail.js`) with only `fetch`/`Chart.js` mocked. All disposable fixtures were deleted afterward and the deletion verified. Batch D additionally used this harness to prove the stale-response-guard fix (deliberately resolving an older request after a newer one, confirming the newer result wins) and that the new last-updated/`role="alert"`/`aria-label` elements render correctly. A separate, throwaway Node script (never added to the repository — this app has no JS test framework and none was introduced) unit-verified the gap-aware chart-data builder and the stale-guard logic in isolation.

## 20. Operational readiness and production activation checklist

Confirmed, as of this document:

- [x] `CONNECTION_ROLLUP_ENABLED` is `false` by default in code and unset in the real `.env`.
- [x] `CONNECTION_PATTERN_DETECTION_ENABLED` is `false` by default in code and unset in the real `.env`.
- [x] Neither flag was touched by any Batch A–D work — the dashboard reads existing data; it does not activate anything.
- [x] Dashboard/API routes make zero database writes (confirmed by code review: no `db.session.add`/`commit`/`delete` anywhere in `app/modules/connection_patterns/`, and `get_server_rollup_status()`'s `dry_run=True` path only ever calls the read-only `_alert_already_recorded()`).
- [x] Cold-start / insufficient-baseline behavior degrades safely (`insufficient_samples`/`missing_current_hour`, never a fabricated zero or false alert) — unchanged from Phase 6c, re-verified through the dashboard's own rendering of those exact states.
- [x] Retention, advisory-lock, and audit-deduplication behavior are all Phase 6c properties, unmodified by the dashboard layer (see §9/§4) — the dashboard is a pure reader.

**Before enabling either flag in production**, follow the deployment sequence already documented in §6 (rollup first, a 14–25 day baseline wait, only then detection). **Before relying on the dashboard's alert-history list at scale**, be aware of the pagination ceiling in §16 and the proposed (not-yet-implemented) fix.

**Activation checklist** (unchanged from Phase 6c, repeated here for a single reference point):
1. Set `CONNECTION_ROLLUP_ENABLED=true`, deploy, restart. Verify `SELECT MAX(rolled_up_at) FROM connection_hourly_stats;` advances every 15 minutes.
2. Watch the dashboard's own "servers needing attention" count — every server should move from `missing_current_hour` to accumulating history, then to `insufficient_samples`, over the following days.
3. Wait at least `CONNECTION_SPIKE_MIN_BASELINE_SAMPLES` (14) days, 20–25 recommended in practice.
4. Confirm via the dashboard that most/all servers show `status: normal` (not `insufficient_samples`) for their most recent complete hour.
5. Set `CONNECTION_PATTERN_DETECTION_ENABLED=true`, deploy, restart.
6. Monitor the Audit History Viewer and the dashboard's three alert cards for the first few days; confirm no unexpected alert volume.

## 21. Rollback procedure (dashboard layer)

The dashboard is read-only and additive — rollback is simpler than Phase 6c's own (§8), since there is no schema or write-path to undo:

- **Disable the dashboard entirely**: remove the two `app.register_blueprint`/import lines for `connection_patterns_bp` from `app/__init__.py` and the one navigation entry from `app/navigation.py`. No data is affected; the underlying rollup/detection tables and jobs (if ever enabled) are completely untouched.
- **Partial rollback**: the four route functions in `app/modules/connection_patterns/routes.py` can be commented out independently if only one needs to be pulled (e.g. the alert-history API while keeping the dashboard/trend chart) — each is self-contained with no shared mutable state.
- **No data was ever written by any part of Phase 6d** — there is nothing to restore from backup.

## 22. Test evidence (Phase 6d)

- Batch A: 29 tests. Batch B: 17 tests. Batch C: 33 tests. Batch D: 9 pytest tests + an 11-check Node unit script + two jsdom real-data/DOM-integration harnesses (14 + 6 checks).
- **Full application regression suite: 1,436 passed, 0 failed** (latest full run, after all of Phase 6d).
- Real PostgreSQL verification performed in every batch: disposable projects/servers/alert rows seeded, measured (EXPLAIN ANALYZE and/or real HTTP requests), then deleted with the deletion explicitly verified — never left in the real ~20-server fleet's own data.

## 23. Remaining risks and known limitations (Phase 6d, complete list)

1. Alert-history pagination's 20,000-row fleet-wide scan cap (§16) — honestly surfaced via `scan_truncated`/`scanned_back_to`, not silently hidden, but a real ceiling; the scalable fix (an indexed server reference) is documented and not yet approved/implemented.
2. The Audit History Viewer's own filter contract has no project/engine filter — a dashboard link narrowed by project/engine (with no specific server selected) can only carry `event_type` into that view, never the narrower project/engine scope; this is a property of the Audit Viewer, not a Batch A–D defect.
3. The per-server trend chart's `status`/alert-marker logic reflects only the volume-spike detector (the one the shared `get_server_rollup_status()` wrapper covers); a server's new-category or repeated-failure alerts are visible via the fleet-wide alert cards and the per-server alert-history table, not as a distinct badge on the trend chart itself.
4. No real browser/pixel-level verification exists for any part of Phase 6d (§19) — none is available in this environment.
5. The server-selection dropdown lists every registered server unconditionally (search-filtered above 20 servers, but never paginated) — acceptable at today's and the tested 1,000-server scale, worth revisiting only if a future fleet grows an order of magnitude larger still.

## 24. Post-release incidents and live verification (after the initial push)

Two real runtime incidents were found via manual UAT against the actual deployed service and fixed after Phase 6d's code was first pushed. Both are operational/deployment issues, not application defects, and both were resolved with a **graceful gunicorn reload** (`systemctl kill -s HUP dba_tool.service` — sends SIGHUP to the master process only; the master is never killed or restarted, only its workers are replaced one at a time) rather than any code change to work around them.

**Incident 1 — stale worker causing intermittent 404s.** One of the service's 4 gunicorn workers had been running since before the Connection Patterns blueprint existed on disk (gunicorn workers import the app once at process startup and never reload on their own). Confirmed directly: 20 identical unauthenticated requests to `/admin/connection-patterns/api/summary` returned 15×`302` and 5×`404` — the `404`s were the app's own full styled error page from the stale worker's `url_map`, which had no route for the URL at all. The browser's `fetch(...).json()` call on that `404` HTML body threw `SyntaxError: Unexpected token < in JSON at position 0`, producing the "Could not load summary data" error originally reported. Fixed by a graceful reload (commit `45dce97` also hardened the frontend's own handling of this class of failure — see its own commit message). Verified post-reload: 80/80 sequential+concurrent requests returned `302` with zero `404`s, and a full authenticated round-trip against the live service returned `200`/`application/json` with valid data.

**Incident 2 — stale in-memory Jinja templates after a template-only commit.** Commit `5e727fb` (the trend-chart empty-state fix) changed two Jinja templates in addition to JavaScript. Static JS files are read fresh from disk on every request regardless of worker age, but **compiled Jinja templates are cached in memory for the lifetime of each worker process** when `TEMPLATES_AUTO_RELOAD` is off (the default outside Flask's debug mode) — so the already-fixed JavaScript was live immediately, while the dashboard/detail page HTML kept rendering the old template (missing the new `cp-trend-chart-wrap`/`cp-trend-empty` elements the new JS depends on) until the next reload. A second graceful reload (same mechanism) picked up the new templates. Verified by fetching the real live dashboard HTML and real live API data (a real server, `hours=24`, genuinely empty `hourly_series`, `rollup.enabled: false` — the exact scenario originally reported) through a real jsdom DOM running the actual live JavaScript: confirmed the chart is hidden, no `Chart.js` instance is created, and the correct message — "Connection rollup is disabled, so no historical data exists yet for this server." — is shown.

**Operational takeaway for future template-or-route changes**: a plain `git push` to this deployment is not sufficient on its own for a change that touches Python route code or Jinja templates (JS/CSS changes alone need no reload). A graceful reload of `dba_tool.service` is required afterward for the change to actually take effect on the running service, and should be treated as a standard step of any future release to this environment, not an exceptional one.
