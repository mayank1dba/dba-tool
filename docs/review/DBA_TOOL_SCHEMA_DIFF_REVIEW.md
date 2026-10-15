# DBA Tool — Schema Diff Deep Review

This is the most architecturally mature module in the codebase and the one this review was asked to weight most heavily. Full findings below; SCHEMA_DIFF_FINDINGS section at the end separates what's worth conceptually preserving from what would become a real problem at enterprise scale.

## 1. What can be compared

**Project-to-project, snapshot-vs-snapshot only — never live, never server-to-server, never name-matched.** Input: `engine` + `service_id` + a list of `{project_id, environment, database}` (2..N entries, one project used at most once) + an optional `baseline_project_id` + ignore-option flags. The module's own docstring states plainly that automatic name-based database alignment across projects was tried twice in earlier revisions and abandoned after breaking down on real customer naming divergence (`t1_DB` vs `t3_DB` vs `t6_DB`) — the human now explicitly picks which database represents "the same" application per project.

There is no live-connection compare path at all — the loader module is explicit that it is "the ONLY place in this module that touches the filesystem for snapshot data," and the route file never imports any DB driver.

## 2. Object coverage

| Object | MySQL/MariaDB | PostgreSQL | MongoDB |
|---|---|---|---|
| Tables | FULL | FULL | n/a (collections, FULL) |
| Columns (name/type/nullable/default) | FULL (length/precision folded into the raw type string, not broken out) | FULL (same caveat) | n/a |
| Primary keys | FULL | FULL | n/a |
| Foreign keys (incl. on delete/update) | FULL | FULL | n/a |
| Unique constraints | FULL | FULL (native) | n/a |
| Check constraints | **NONE** | FULL | n/a |
| Indexes | FULL | FULL (incl. method/predicate/included columns) | FULL |
| Views | **NONE** | FULL | n/a |
| Sequences | n/a | FULL | n/a |
| Functions/procedures | **NONE** | FULL, with a SHA-256 definition hash for fast equality plus the raw text for human diffing | n/a |
| Triggers | **NONE** | FULL | n/a |
| Partitions | n/a (not extracted) | FULL | n/a |
| Extensions | n/a | FULL | n/a |
| Users/roles/permissions/grants | **NONE, any engine** | **NONE** | **NONE** |
| Collations/charsets | FULL, captured, ignorable by default | FULL, captured, ignorable by default | n/a |
| Engine-specific attrs (storage engine, AUTO_INCREMENT) | FULL, captured, ignorable by default | n/a | n/a |

MongoDB's scope is deliberately narrow — collections + indexes only, no document field/type inference — an intentional design choice given MongoDB is schemaless, not a gap.

## 3. Normalization model

No shared engine-neutral dataclass/object model exists. Each engine's raw extraction JSON is flattened into a plain dict keyed by object name (`normalize.py`), with one flattener function per engine and one row-builder per object *type* in `compare.py`. Engine-specific field names leak straight through into comparison code, guarded ad hoc with `if "field" in sample` checks rather than a normalized common schema — workable at today's scale, a real constraint at a larger one (see Findings).

## 4. Comparison algorithm

Objects missing from any compared site are reported outright as missing. Present-everywhere objects are compared **by name-based alignment**, never by position. No fuzzy/similarity matching exists for renames — a rename always shows as one drop + one add.

**Verified correctness bug: composite-index/PK/FK/unique-constraint column-order differences are silently masked as a match.** The internal `_norm()` function — the one that decides whether two values differ — sorts every list value (including index/constraint `columns` lists) before serializing and comparing them. A composite index or constraint whose leading-column order differs between two sites (e.g. `(customer_id, order_id)` vs `(order_id, customer_id)`) is reported as identical, even though this is exactly the kind of structural difference that matters most for query performance (leading-column selectivity for B-tree indexes, ESR ordering for MongoDB compound indexes). The unsorted raw values are still shown in the detail UI, so a DBA who opens the object would see the values differ positionally while the summary row is tagged as a match — actively misleading, not merely incomplete.

## 5. Engine abstraction

No cross-engine comparison is possible (nor attempted) — the API rejects a project set unless every one belongs to a `Service` whose engine matches the single chosen comparison engine. Each engine has its own standalone extractor script; `compare.py` is engine-agnostic only because the normalizer erased the engine distinction before comparison logic runs.

**MariaDB is confirmed completely unreachable end-to-end** through this module, despite `DatabaseType` (shared by `Server`/`Service`) having a `MARIADB` member, despite Service Management letting an admin create a MariaDB `Service`, and despite the MySQL extractor script's own docstring calling itself the "MySQL/MariaDB snapshot extractor." The engine picker (`ENGINES = ("mysql", "mongodb", "postgresql")`), every API route's validation, and even the extractor script's own runtime guard (`if config.get("engine") != "mysql": raise ValueError`) all reject `"mariadb"` outright. A DBA onboarding a MariaDB fleet hits a silent dead end nowhere documented as a limitation.

## 6. Filtering / ignore rules

Category-level toggles only (`ignore_autoincrement`, `ignore_engine`, `ignore_charset`, `ignore_collation`, `ignore_storage_params`, `ignore_tablespace` — all default on), applied uniformly across every object of a comparison. No named per-table/per-column exclusion list exists. A free-text `search_object` substring filter exists but is a display-time filter, not a persisted/reusable ignore rule.

## 7. Output format

Two-level severity per diff row (`match`/`soft`/`hard`) — "soft" reserved for cosmetic/non-functional attributes, everything else "hard." Object-level rollup status is `match`/`differences`/`missing` with a hard/soft count. There is no third breaking-vs-informational tier beyond hard/soft, and (per §4) some genuinely breaking changes are mis-scored as `match` outright.

## 8. Migration SQL generation

**Absent entirely.** No `ALTER TABLE`/`CREATE INDEX`/DDL-generation code exists anywhere in the module — this is a report-only tool, never a reconciliation tool.

## 9. Destructive-change detection

No distinct signal exists for "this diff, if applied, would delete data." A missing column (drop-equivalent) is scored identically ("hard") to a merely-different default value or a narrowed-vs-widened column type — there is no directionality or severity distinction that would let a DBA immediately spot the dangerous subset of a diff.

## 10. Export / report functionality

CSV export (object-level summary only: object/type/status/projects-present/hard-diffs/soft-diffs counts) and JSON export both exist. **Verified doc/code drift**: the project's own `docs/schema_diff_snapshots.md` states the JSON export "includes every field-level detail row already computed" — in reality, checked directly against a real saved result file, the persisted `objects` array only ever contains summary-shape entries; field-level detail rows are computed on demand per object and are never written back into the exportable result. A DBA relying on the JSON export for an offline field-by-field record would be misled.

## 11. Snapshot model

Confirmed: a snapshot is a point-in-time JSON export, `{schema_version, engine, project, environment, services: [...]}`, produced entirely by standalone CLI scripts under `scripts/schema_diff/` with no Flask/live-DB dependency, written atomically (temp file + `os.replace`), and merged into an existing file rather than overwriting a sibling service's entry — verified against three real customer snapshot files under `snapshots/`. Triggered manually by a human running the extractor script; **nothing in this codebase schedules extraction automatically** (the app's only scheduled job is the unrelated nightly slow-log cleanup). Loader functions never raise on missing/corrupt snapshots, degrading the UI to a "no snapshot" state instead.

Config generation for the extractor is handled by `Servers` module's "Download extraction config" feature, which embeds the server's real decrypted password into a downloadable JSON file — correctly gated at DBA-role-or-above given the plaintext-credential exposure.

## 12. Scale concerns

The `compare_sites()` docstring explicitly claims detail-row computation is deferred until a user opens an object ("to keep this fast even with many objects") — **this claim does not hold**: the function actually computes full field-by-field diffing for every matching object during the initial synchronous `/api/compare` call (to produce hard/soft summary counts), and then **recomputes it a second time** when a user opens that object's detail page. Within one table's diff, column/index lookups are done via a linear scan per name per site (O(C²) per table) — negligible for normal tables, real work for the very wide (100-300+ column) legacy tables actually present in this tool's real snapshot data. The entire comparison result is built, saved, and re-served as one unpaginated JSON blob (already 274KB for a real 3-project, ~1,455-object MySQL comparison); pagination exists only client-side over an already-fully-downloaded array. There is no retention/cleanup policy for accumulated `.results/*.json` cache files (unlike `slow_log`'s nightly-cleanup job). **No automated test coverage exists for this module at all** — extractors, normalizer, and comparison engine are all untested.

## Data-handling finding (not reproduced verbatim per review rules)

Two untracked files under `scripts/schema_diff/` (`Tata-Production-Main_MySQL.json`, `Tata-Production-Main_Mongo.json`) are real "Download extraction config" outputs containing a live plaintext database password for a real customer, are **not covered by `.gitignore`** (only `snapshots/.results/` is excluded), and have world/group-readable file permissions. Separately, real customer schema-dump files under `snapshots/<project>/<env>/{mysql,mongo}.json` have inconsistent permissions across projects (`666` for some, `600` for others), and the entire `snapshots/` tree is likewise not gitignored. A routine `git add -A` in this repository would commit a live production credential.

---

# SCHEMA_DIFF_FINDINGS

## Worth conceptually preserving (well-designed, independent of implementation quality)

1. **Snapshot-not-live-connection architecture** — never opens a connection to a customer database from the Flask process for this feature; only ever reads pre-extracted JSON. Matches the tool's agentless philosophy while eliminating any risk of a diff feature becoming an unplanned live-query surface against production.
2. **Explicit per-project database choice over name-based alignment** — a mature, hard-won lesson from two earlier failed automatic-matching attempts: cross-environment identity matching by name is a trap once real customers have diverged naming conventions. Making a human confirm "these represent the same logical database" rather than guessing is the right call.
3. **Service as a pure logical label, decoupled from connection metadata** — reusing `Server`'s existing Fernet-encrypted credential storage rather than inventing a second, parallel credential store for this feature avoids a second place where DB passwords could leak or drift out of sync.
4. **Merge-not-overwrite snapshot files** — each extractor only ever replaces its own Service's entry in a shared per-environment file, letting independently-scheduled or independently-owned extraction jobs coexist safely.
5. **"Never raise" contract on the read path** — loader functions degrade to `None`/empty rather than raising on a missing or corrupt snapshot, letting the UI show "no snapshot" instead of a 500.
6. **Atomic writes everywhere data is persisted** — both extractors and the result-cache writer use temp-file-plus-replace, guarding against partial/corrupt files from a crash mid-write.
7. **Definition hashing for functions/procedures** — a SHA-256 of a whitespace-normalized function body gives fast, storage-cheap equality checks on large PL/pgSQL bodies while keeping the raw definition around for a human to actually diff.
8. **An explicit config-loading seam in each extractor**, documented as the intended extension point for swapping in a REST/agent-based config source later without touching extraction logic — a genuinely planned-ahead abstraction, not an accident.

## Would become problematic at enterprise scale (thousands of servers/databases)

1. **Composite-index/constraint column-order masking** — at real fleet scale this isn't a one-off a DBA would eyeball and catch; it's a systematic blind spot baked into the comparison engine that would misreport the single most operationally significant class of index difference, silently, on every comparison run.
2. **No destructive-change classification** — as diff volume grows with fleet size, an undifferentiated hard/soft severity makes triage slower exactly when there's more to review.
3. **Docstring-claimed-but-not-delivered laziness in detail-row computation, plus duplicate computation** — the first thing that would need to become a background job at real enterprise table/column counts (which this tool's own real snapshot data already approaches).
4. **No server-side pagination and no retention policy on cached results** — an already-274KB single comparison at 3-customer scale extrapolates to multi-MB payloads and unbounded disk growth in `.results/` at real enterprise scale.
5. **MariaDB completely unreachable** — invisible until a DBA with a MariaDB-heavy fleet hits it, exactly the kind of gap that doesn't show up in a demo with 3 sample projects.
6. **Ungitignored credentials/schema dumps with inconsistent file permissions** — this risk multiplies linearly with fleet size as more of these config-download and snapshot files accumulate across more customers.
7. **Zero automated test coverage** — at 3-customer scale a regression is eyeballable; at hundreds of customers depending on the match/differences/missing verdict, an untested change to the normalizer or severity classification could silently invalidate results fleet-wide with nothing to catch it.
