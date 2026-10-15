# DBA Tool — Security Review

Static analysis only. No exploitation attempted, no destructive commands run. Severity scale: Critical / High / Medium / Low / Informational. Each finding states which role tier (viewer/readonly/dba/admin, or unauthenticated) can trigger it today, per the code — not per documented intent.

## Findings, ranked by severity

### Critical

**PostgreSQL EXPLAIN endpoint allows stacked-statement SQL injection.**
`app/modules/query_monitor/explainer.py` builds `f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {query}"` / `f"EXPLAIN (FORMAT TEXT) {query}"` where `query` is taken verbatim (only `.strip()`ped) from the request JSON body in `app/modules/query_monitor/routes.py`. `psycopg2` executes this via PostgreSQL's simple-query protocol, which runs multiple `;`-separated statements in one call. A caller can submit `query = "SELECT 1; DROP TABLE foo; --"` and have the second statement execute on the monitored PostgreSQL server. Reachable by **any authenticated role, including viewer**, because this route has no role gate beyond `@login_required` (see the High finding below). This is the single most serious finding in the review — it converts a read-only-looking "explain a query" feature into an arbitrary-SQL-execution primitive against production PostgreSQL servers.

### High

**`query_monitor` kill/bulk-kill/explain routes import RBAC primitives but never apply them.**
`app/modules/query_monitor/routes.py` imports `min_role_required` and `ToolRole` but references them nowhere else in the file — confirmed by reading the file in full. Every action route (`kill_query`, `bulk_kill`, `explain_query`, `bulk_preview`, `check_server`) carries only `@login_required`. Per the role model (`viewer(0) < readonly(1) < dba(2) < admin(3)`), any logged-in account — including `viewer`, whose own model docstring says "dashboard only" — can kill arbitrary queries/connections and run EXPLAIN/EXPLAIN ANALYZE on any inventoried server. This directly contradicts the tool's own documented role intent and is the second most serious finding, closely tied to the Critical finding above (the injection is only reachable *because* of this gap).

**Index Impact Tester has zero role gating for a genuinely destructive capability.**
Every route in `app/modules/index_tester/routes.py` is gated only by `@login_required` — no role import at all, not even the partial-and-unused pattern seen in query_monitor. This module lets any logged-in user register a `LoadTestServer` pointing at any host/port/credentials, then execute free-text DDL (real `CREATE INDEX`) and free-text DML (real bulk INSERT/UPDATE/DELETE, up to 200 concurrent worker threads) against it, with no automatic rollback and no content validation. The only thing preventing this from targeting a real production server is a human-enforced naming convention in a model docstring, not a technical control.

**`/log-analyzer/api/push` path traversal → arbitrary file write, gated only by a shared static token.**
The `server` and `date` form fields are used directly to build the on-disk write path (`server_dir = _log_root() / server`, then a file save into it) with no character-set validation and no post-construction containment check. Because `pathlib.Path`'s `/` operator does not collapse `..` segments, a caller who knows the shared `LOG_PUSH_TOKEN` (not a per-user login — a single static secret meant for a cron job) can write an attacker-controlled file to any path the Flask process's OS user can write to. This is reachable by anyone possessing that one token, not gated by ToolUser role at all.

### Medium-High

**`log_manual`'s diagnose endpoint: unsanitized filename → arbitrary local file read.**
The `filename` field is joined into a filesystem path with no traversal check before being opened and parsed as a slow-query log; the only gate is a file-existence check, which any traversal-constructed path pointing at a real file will pass. Reachable by any authenticated role (viewer and up).

### Medium

- **MySQL/MariaDB `EXPLAIN ANALYZE` executes attacker-supplied SELECT text**, gated only by `@login_required` and a client-supplied-query SELECT-only guard (server-side for MySQL, not confirmed server-side for PostgreSQL). This lets any role run arbitrary read-side SQL (including timing side-channels) against a monitored server via a feature intended for dba+ users.
- **No CSRF protection exists anywhere in the application** — no `flask-wtf` dependency, no CSRF token on any state-changing route. The only incidental mitigation is the browser's default `SameSite=Lax` cookie behavior (not an app-level control), further weakened by `SESSION_COOKIE_SAMESITE` never being explicitly set anywhere in config.
- **Index Impact Tester's unrestricted `LoadTestServer` creation is an SSRF-shaped internal-network probe primitive** for the lowest-privilege role tier — a `viewer` account can register a connection to any internal or external host:port and have the app server (not the user's browser) originate a probing connection to it, with response timing/error differences revealing open/closed/auth-failed state.
- **No SSL/TLS parameters found on any monitored-server database connection**, any engine, any module — all inventory-to-monitored-server traffic (including credentials in transit) is unencrypted at the DB-protocol layer unless the monitored server itself enforces TLS server-side (which cannot be determined from this codebase).
- **`SECRET_KEY` has an insecure literal fallback** (`"change-me-in-.env"`) if the environment variable is unset — sessions would be signed with a publicly-known string in that misconfiguration case. Documented in `.env.example`, so likelihood is low, but the fallback itself is a real footgun.
- **`slow_log`'s `estimate()` route and remote-temp-filename construction** interpolate request-controlled `log_file`/`db_type` values unescaped into shell commands executed via SSH on the *monitored* server — a command-injection surface, downgraded from High because exploiting it requires the caller to already possess valid SSH credentials to the target (at which point they already have direct shell access and gain nothing new) — but this module also has no role gate, so any logged-in tool user can use the wizard as a generic "SSH to any host with any credentials" prober, independent of the injection itself.

### Low / Informational

- Password-reset link is logged in cleartext to `logs/dba_tool.log` at WARNING level when no SMTP server is configured — readable by anyone with log access, not a remote-attacker-exploitable path.
- `log_analyzer`'s push-token comparison uses plain `!=` rather than a constant-time comparison — a timing-attack surface, low real-world severity for an internal-network shared secret.
- `crypto_service.py`'s docstring references a `rotate_key()` function that does not exist anywhere in the file — a documentation/implementation mismatch; key rotation must currently be done by hand.
- Log-line-forgery via embedded newlines in a few request-controlled fields that get logged — cosmetic, no downstream automated log parsing exists in this codebase that a forged line could deceive.
- `ssh_key_path` column on `Server` exists in the schema but no code path reads it — SSH auth is password-only in practice; dead schema field, not a vulnerability.
- The `Server`/`LoadTestServer` model design inherently lets an authorized (per normal RBAC) user point the tool's outbound connections anywhere — this is the tool's stated purpose (agentless remote monitoring) and is Informational, not a finding, for properly-role-gated modules. It is elevated to Medium specifically for `index_tester` above because that module lacks the role gate the rest of the app applies to comparable capability.

## What was checked and found sound

- `ToolUser` password hashing (pbkdf2-sha256 via werkzeug, 256,000 iterations) — reasonable, not custom.
- Forgot-password flow: cryptographically strong tokens (`secrets.token_urlsafe(32)`), 1-hour expiry, per-account rate limiting (3/hour), enumeration-resistant responses (identical regardless of whether the email matched a real user).
- Parameterized SQL is used correctly and consistently in the large majority of query-building code across `checks.py` files (health, replication, storage, slow_queries, most of query_monitor) — the injection findings above are real exceptions, not the norm.
- SSH filter-script construction in `slow_log` uses Python `repr()` inside a quoted heredoc — correctly escaped, not injectable.
- `admin` blueprint's RBAC CRUD is properly and consistently gated at every route, with sound additional guards (cannot demote/delete the last admin, cannot delete yourself).
- `service_management` is the one module with fully consistent RBAC (ADMIN-gated mutations, login-gated reads) — notable specifically because it's the exception to the pattern found elsewhere.
- Credentials for monitored servers are Fernet-encrypted at rest, never logged, never round-tripped through any code path outside the model's own property getters/setters; SSH credentials for `slow_log` are confirmed never persisted anywhere.

## Severity summary table

| Severity | Finding | Reachable by |
|---|---|---|
| Critical | PostgreSQL EXPLAIN stacked-statement SQL injection | Any logged-in role (viewer+) |
| High | query_monitor kill/bulk-kill/explain missing RBAC | Any logged-in role (viewer+) |
| High | index_tester zero RBAC on destructive DDL/DML | Any logged-in role (viewer+) |
| High | log_analyzer push-endpoint path traversal / arbitrary write | Anyone holding the shared push token (no ToolUser login needed) |
| Medium-High | log_manual diagnose-endpoint path traversal / arbitrary read | Any logged-in role (viewer+) |
| Medium | MySQL EXPLAIN ANALYZE executes arbitrary SELECT | Any logged-in role (viewer+) |
| Medium | No CSRF protection anywhere | Any web attacker able to induce a cross-site request |
| Medium | index_tester SSRF-shaped probe primitive | Any logged-in role (viewer+) |
| Medium | No TLS on any monitored-server connection | Network position between app and monitored servers |
| Medium | `SECRET_KEY` insecure fallback if unset | Misconfiguration-dependent |
| Medium | slow_log command injection (requires prior SSH creds) + no RBAC on the wizard | Any logged-in role (viewer+) for the no-RBAC part |
| Low/Informational | Cleartext reset-link logging, non-constant-time token compare, dead `rotate_key` doc reference, log-line forgery, dead `ssh_key_path` field | Varies, all low real-world impact |
