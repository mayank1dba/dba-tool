/**
 * Index Impact Tester — frontend JS, all 6 pages.
 *
 * Per spec, app/templates/index_tester/index.html is a single empty
 * <div id="app">; every page's markup is built here and injected via
 * innerHTML, unlike schema_diff.js's static-divs-toggled-by-display
 * pattern. Each page is a load+render pair: itShowX() fetches whatever
 * data that page needs, then itRenderX(data) builds the HTML string.
 *
 * Flow: pgServers -> pgAddServer (back to pgServers on save)
 *       pgServers "Use this" -> pgSetup -> "Start test" -> pgRunning
 *       (polls /api/status/<id> every 3s) -> "View full results" -> pgResults
 *       pgHistory (from nav) -> click a row -> pgResults
 */

// ── RBAC V2 UI-consistency fix ───────────────────────────────────────────
// IT_CAPS (injected by index_tester/index.html from
// current_user.has_permission(...)) is the single source of truth every
// mutation control below checks before rendering itself. index_impact.view
// needs no entry here — reaching this page at all already required it.
// This is UX/defense-in-depth only: every corresponding backend endpoint
// independently re-checks the same permission regardless of itCan()'s
// answer, so manipulating this client-side can never grant real access.
function itCan(capability) {
    return !!(typeof IT_CAPS !== "undefined" && IT_CAPS[capability]);
}

// ── state ──────────────────────────────────────────────────────────────

let itServers = [];
let itSelectedServer = null;
let itSchemaColumns = [];
let itCurrentRunId = null;
let itCurrentRun = null;
let itStatusPollTimer = null;

function itStopPolling() {
    // Called on every page navigation away from Running — otherwise the
    // 3s status poll keeps hitting the server indefinitely after the
    // user leaves that page (only a terminal run status ever cleared it
    // otherwise), and throws once it tries to update DOM elements that
    // no longer exist.
    if (itStatusPollTimer) {
        clearInterval(itStatusPollTimer);
        itStatusPollTimer = null;
    }
}
let itHistoryPage = 1;
const itHistoryPageSize = 25;
let itResultsTab = "summary";
let itRawDataFilters = { op: "", phase: "" };
let itRawDataPage = 1;
let itRawDataPageSize = 25;
let itConnTestResult = null;

const IT_OP_TYPES = ["insert", "update", "delete", "select"];
const IT_OP_COLORS = { insert: "var(--dba-green)", update: "var(--dba-blue)", delete: "var(--dba-red)", select: "var(--dba-amber)" };
const IT_ENGINE_LABEL = { mysql: "MySQL", mariadb: "MariaDB", mongodb: "MongoDB", postgresql: "PostgreSQL" };
const IT_VERDICT_COLOR = { approved: "var(--dba-green)", conditional: "var(--dba-amber)", rejected: "var(--dba-red)" };
const IT_VERDICT_LABEL = { approved: "Approved", conditional: "Conditional", rejected: "Rejected" };

function itApp() { return document.getElementById("app"); }
function itEsc(s) { return (s ?? "").toString().replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function itFmtMs(v) { return (v === null || v === undefined) ? "—" : `${v.toFixed(2)}ms`; }
function itFmtPct(v) { return (v === null || v === undefined) ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(1)}%`; }
function itFmtTs(v) { return v ? v.toString().slice(0, 19).replace("T", " ") : "—"; }
function itChangeColor(pct) {
    if (pct === null || pct === undefined) return "var(--dba-text-4)";
    if (pct <= 0) return "var(--dba-green)";
    if (pct <= 15) return "var(--dba-amber)";
    return "var(--dba-red)";
}

function itFetchJson(url, opts) {
    return fetch(url, opts).then(r => r.json().then(body => ({ ok: r.ok, status: r.status, body })));
}

// ══════════════════════════ PAGE 1: Servers ══════════════════════════

function itShowServers() {
    itStopPolling();
    itApp().innerHTML = `<div class="dba-page-title">Index Impact Tester</div>
        <div class="dba-page-sub">Loading load test servers…</div>`;
    itFetchJson("/index-tester/api/servers").then(({ body }) => {
        itServers = body || [];
        itRenderServers();
    });
}

function itRenderServers() {
    const banner = `
        <div class="dba-metric-card mb-3" style="background:var(--dba-amber);color:#1c2333;font-size:12px;font-weight:500;padding:10px 14px">
            <i class="ti ti-shield-lock" aria-hidden="true"></i>
            Only dedicated load test servers are shown here — production servers are isolated and can never be selected for a load test.
        </div>`;

    const cards = itServers.map(s => `
        <div class="dba-metric-card mb-2" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
            <div style="display:flex;align-items:center;gap:12px;flex:1;min-width:260px">
                <div style="width:36px;height:36px;border-radius:9px;background:var(--dba-bg-hover);display:flex;align-items:center;justify-content:center">
                    <i class="ti ti-server-2" aria-hidden="true"></i>
                </div>
                <div>
                    <div style="font-weight:600">${itEsc(s.name)} <span class="dba-badge" style="font-size:9px;background:var(--dba-bg-hover);padding:2px 6px;border-radius:4px">${IT_ENGINE_LABEL[s.engine] || s.engine}</span></div>
                    <div style="font-size:11px;color:var(--dba-text-4)">${itEsc(s.hostname)}:${s.port} · ${itEsc(s.environment)} · max ${s.max_connections} conns</div>
                </div>
            </div>
            <div style="display:flex;gap:8px">
                ${itCan("manage_targets") ? `<button class="btn btn-sm btn-outline-danger" onclick="itDeleteServer(${s.id})"><i class="ti ti-trash" aria-hidden="true"></i></button>` : ""}
                <button class="btn btn-sm btn-primary" onclick="itUseServer(${s.id})">Use this <i class="ti ti-arrow-right" aria-hidden="true"></i></button>
            </div>
        </div>`).join("");

    const empty = `<div class="dba-metric-card text-center" style="color:var(--dba-text-4);padding:40px 20px">
        <i class="ti ti-server-off" style="font-size:32px" aria-hidden="true"></i>
        <div class="mt-2">No load test servers yet. Add a dedicated (non-production) server to get started.</div>
    </div>`;

    itApp().innerHTML = `
        <div class="d-flex justify-content-between align-items-start mb-3 flex-wrap gap-2">
            <div>
                <div class="dba-page-title"><i class="ti ti-test-pipe" aria-hidden="true"></i> Index Impact Tester</div>
                <div class="dba-page-sub">Load test servers</div>
            </div>
            <div class="d-flex gap-2">
                <button class="btn btn-sm btn-outline-secondary" onclick="itShowHistory(1)"><i class="ti ti-history" aria-hidden="true"></i> History</button>
                ${itCan("manage_targets") ? `<button class="btn btn-sm btn-primary" onclick="itShowAddServer()"><i class="ti ti-plus" aria-hidden="true"></i> Add server</button>` : ""}
            </div>
        </div>
        ${banner}
        ${itServers.length ? cards : empty}`;
}

function itUseServer(id) {
    itSelectedServer = itServers.find(s => s.id === id);
    if (!itSelectedServer) return;
    itShowSetup();
}

function itDeleteServer(id) {
    if (!itCan("manage_targets")) return;
    if (!confirm("Delete this load test server? Past runs against it stay in history.")) return;
    itFetchJson(`/index-tester/api/servers/${id}`, { method: "DELETE" }).then(() => itShowServers());
}

// ══════════════════════════ PAGE 2: Add Server ══════════════════════════

function itShowAddServer() {
    if (!itCan("manage_targets")) return;
    itStopPolling();
    itConnTestResult = null;
    itApp().innerHTML = itRenderAddServer();
}

function itRenderAddServer() {
    return `
        <button class="btn btn-sm btn-outline-secondary mb-3" onclick="itShowServers()"><i class="ti ti-arrow-left" aria-hidden="true"></i> Back</button>
        <div class="dba-page-title">Add load test server</div>
        <div class="dba-page-sub mb-3">A dedicated, non-production database instance — this tool will run real INSERT/UPDATE/DELETE/SELECT load against it.</div>

        <div class="dba-metric-card" style="max-width:640px">
            <div class="row g-3">
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Server name</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-name" placeholder="e.g. mysql-loadtest-01">
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Engine</label>
                    <select class="form-select form-select-sm" id="it-srv-engine">
                        <option value="mysql">MySQL</option>
                        <option value="mariadb">MariaDB</option>
                        <option value="mongodb">MongoDB</option>
                        <option value="postgresql">PostgreSQL</option>
                    </select>
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Hostname</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-host" placeholder="127.0.0.1">
                </div>
                <div class="col-md-3">
                    <label class="form-label" style="font-size:12px">Port</label>
                    <input type="number" class="form-control form-control-sm" id="it-srv-port" placeholder="3306">
                </div>
                <div class="col-md-3">
                    <label class="form-label" style="font-size:12px">Max connections</label>
                    <input type="number" class="form-control form-control-sm" id="it-srv-maxconn" value="1000">
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Username</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-user">
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Password</label>
                    <input type="password" class="form-control form-control-sm" id="it-srv-pass">
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Default database (optional)</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-db">
                </div>
                <div class="col-md-6">
                    <label class="form-label" style="font-size:12px">Environment</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-env" value="staging">
                </div>
                <div class="col-12">
                    <label class="form-label" style="font-size:12px">Notes (optional)</label>
                    <input type="text" class="form-control form-control-sm" id="it-srv-notes">
                </div>
            </div>

            ${itCan("test_connection") ? `
            <div class="mt-3 d-flex gap-2 align-items-center">
                <button class="btn btn-sm btn-outline-secondary" onclick="itTestServerConnection()">
                    <i class="ti ti-plug-connected" aria-hidden="true"></i> Test connection
                </button>
                <span id="it-srv-test-result" style="font-size:12px"></span>
            </div>` : ""}

            <div class="mt-3 d-flex gap-2">
                ${itCan("manage_targets") ? `<button class="btn btn-primary btn-sm" onclick="itSaveServer()">Save</button>` : ""}
                <button class="btn btn-outline-secondary btn-sm" onclick="itShowServers()">Cancel</button>
            </div>
        </div>`;
}

function itReadServerForm() {
    return {
        name: document.getElementById("it-srv-name").value.trim(),
        engine: document.getElementById("it-srv-engine").value,
        hostname: document.getElementById("it-srv-host").value.trim(),
        port: parseInt(document.getElementById("it-srv-port").value, 10),
        username: document.getElementById("it-srv-user").value.trim(),
        password: document.getElementById("it-srv-pass").value,
        database_name: document.getElementById("it-srv-db").value.trim(),
        max_connections: parseInt(document.getElementById("it-srv-maxconn").value, 10) || 1000,
        environment: document.getElementById("it-srv-env").value.trim() || "staging",
        notes: document.getElementById("it-srv-notes").value.trim(),
    };
}

function itTestServerConnection() {
    if (!itCan("test_connection")) return;
    const form = itReadServerForm();
    const el = document.getElementById("it-srv-test-result");
    el.style.color = "var(--dba-text-4)";
    el.textContent = "Testing…";

    // Test against an unsaved server by saving nothing yet — the API
    // needs a server_id, so this only works once the server exists.
    // Simplest honest UX: save first if not yet saved, then test.
    itSaveServer(true).then(id => {
        if (!id) return;
        itFetchJson(`/index-tester/api/servers/${id}/test-conn`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ database: form.database_name || null }),
        }).then(({ body }) => {
            el.style.color = body.success ? "var(--dba-green)" : "var(--dba-red)";
            el.innerHTML = `<i class="ti ${body.success ? "ti-circle-check" : "ti-circle-x"}" aria-hidden="true"></i> ${itEsc(body.message)}`;
        });
    });
}

function itSaveServer(silent) {
    if (!itCan("manage_targets")) return Promise.resolve(null);
    const form = itReadServerForm();
    if (!form.name || !form.hostname || !form.port || !form.username) {
        if (!silent) alert("Name, hostname, port, and username are required.");
        return Promise.resolve(null);
    }
    return itFetchJson("/index-tester/api/servers", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(form),
    }).then(({ ok, body }) => {
        if (!ok) {
            if (!silent) alert(body.error || "Could not save server.");
            return null;
        }
        if (!silent) itShowServers();
        return body.id;
    });
}

// ══════════════════════════ PAGE 3: Setup ══════════════════════════

const IT_STEPS = ["Configure", "Before load", "Create index", "After load", "Results"];

function itStepProgressHtml(activeIndex) {
    return `<div class="d-flex gap-2 mb-3" style="font-size:11px">
        ${IT_STEPS.map((label, i) => `
            <div style="flex:1;text-align:center;padding:6px 4px;border-radius:6px;
                background:${i === activeIndex ? "var(--dba-blue-bg,rgba(37,99,235,.1))" : "var(--dba-bg-hover)"};
                color:${i === activeIndex ? "var(--dba-blue)" : "var(--dba-text-4)"};font-weight:${i === activeIndex ? "600" : "400"}">
                ${i + 1}. ${label}
            </div>`).join("")}
    </div>`;
}

function itShowSetup() {
    itStopPolling();
    if (!itSelectedServer) { itShowServers(); return; }
    itSchemaColumns = [];
    itApp().innerHTML = itRenderSetup();
}

function itRenderSetup() {
    const s = itSelectedServer;
    return `
        <button class="btn btn-sm btn-outline-secondary mb-3" onclick="itShowServers()"><i class="ti ti-arrow-left" aria-hidden="true"></i> Back to servers</button>
        <div class="dba-page-title">Configure test</div>
        <div class="dba-metric-card mb-3" style="display:flex;align-items:center;gap:10px;font-size:12px">
            <span class="dba-badge" style="background:var(--dba-bg-hover);padding:3px 8px;border-radius:5px;font-weight:600">${itEsc(s.name)}</span>
            <span>${IT_ENGINE_LABEL[s.engine] || s.engine}</span> · <span>${itEsc(s.hostname)}</span> · <span>${itEsc(s.environment)}</span>
            <span style="color:var(--dba-green);font-weight:600;margin-left:auto"><i class="ti ti-shield-check" aria-hidden="true"></i> NOT production</span>
        </div>
        ${itStepProgressHtml(0)}

        <div class="row g-3">
          <div class="col-lg-6">
            <div class="dba-metric-card mb-3">
                <div class="dba-section-label mb-2">Target table</div>
                <div class="row g-2">
                    <div class="col-6"><input type="text" class="form-control form-control-sm" id="it-database" placeholder="Database"></div>
                    <div class="col-6"><input type="text" class="form-control form-control-sm" id="it-table" placeholder="Table / collection"></div>
                </div>
                <button class="btn btn-sm btn-outline-secondary mt-2" onclick="itLoadSchema()"><i class="ti ti-refresh" aria-hidden="true"></i> Load schema</button>
                <div id="it-schema-body" class="mt-3"></div>
            </div>

            <div class="dba-metric-card mb-3">
                <div class="dba-section-label mb-2">Index DDL</div>
                <textarea class="form-control form-control-sm" id="it-index-ddl" rows="2"
                    placeholder="${s.engine === 'mongodb' ? '{&quot;keys&quot;: [[&quot;field&quot;, 1]], &quot;unique&quot;: false}' : 'CREATE INDEX idx_name ON table (col)'}"></textarea>
                <div class="form-check mt-2">
                    <input class="form-check-input" type="checkbox" id="it-ack-index-creation">
                    <label class="form-check-label" style="font-size:11px;color:var(--dba-text-3)" for="it-ack-index-creation">
                        I understand this will create a real index on the target server, and it will not be automatically dropped afterward.
                    </label>
                </div>
            </div>

            <div class="dba-metric-card">
                <div class="dba-section-label mb-2">Benchmark query</div>
                <textarea class="form-control form-control-sm" id="it-benchmark-query" rows="2"
                    placeholder="${s.engine === 'mongodb' ? '{&quot;field&quot;: &quot;value&quot;}' : 'SELECT * FROM table WHERE ...'}"></textarea>
            </div>
          </div>

          <div class="col-lg-6">
            <div id="it-op-cards">${IT_OP_TYPES.map(op => itOpCardHtml(op)).join("")}</div>

            <div class="dba-metric-card mb-3">
                <div class="dba-section-label mb-2">Load tool</div>
                <select class="form-select form-select-sm mb-3" id="it-load-tool">
                    <option value="python">Custom Python (this tool)</option>
                    <option value="sysbench">sysbench</option>
                    <option value="mysqlslap">mysqlslap</option>
                    <option value="pgbench">pgbench</option>
                    <option value="mongo-loadgen">mongo-loadgen</option>
                </select>

                <div class="row g-2 mb-2">
                    <div class="col-6">
                        <label class="form-label" style="font-size:11px">Duration</label>
                        <select class="form-select form-select-sm" id="it-duration">
                            <option value="300">5 min</option><option value="600">10 min</option>
                            <option value="900" selected>15 min</option><option value="1200">20 min</option>
                            <option value="1500">25 min</option><option value="1800">30 min</option>
                            <option value="custom">Custom…</option>
                        </select>
                        <input type="number" class="form-control form-control-sm mt-1" id="it-duration-custom" placeholder="seconds" style="display:none">
                    </div>
                    <div class="col-6">
                        <label class="form-label" style="font-size:11px">Connections</label>
                        <select class="form-select form-select-sm" id="it-connections" onchange="itToggleCustomConn()">
                            <option value="100">100</option><option value="500">500</option>
                            <option value="1000">1,000</option><option value="2000" selected>2,000</option>
                            <option value="3000">3,000</option><option value="4000">4,000</option>
                            <option value="10000">10,000</option><option value="20000">20,000</option>
                            <option value="40000">40,000</option><option value="custom">Custom…</option>
                        </select>
                        <input type="number" class="form-control form-control-sm mt-1" id="it-connections-custom" placeholder="connections" style="display:none">
                    </div>
                </div>
                <div class="row g-2">
                    <div class="col-6">
                        <label class="form-label" style="font-size:11px">Warmup (s)</label>
                        <select class="form-select form-select-sm" id="it-warmup">
                            <option value="0">None</option><option value="30" selected>30s</option>
                            <option value="60">60s</option><option value="120">120s</option>
                        </select>
                    </div>
                    <div class="col-6">
                        <label class="form-label" style="font-size:11px">Ramp-up (s)</label>
                        <select class="form-select form-select-sm" id="it-rampup">
                            <option value="0" selected>None</option><option value="15">15s</option>
                            <option value="30">30s</option><option value="60">60s</option>
                        </select>
                    </div>
                </div>
            </div>

            <div class="dba-metric-card">
                <div class="dba-section-label mb-2">Report delivery</div>
                <input type="text" class="form-control form-control-sm mb-2" id="it-test-name" placeholder="Test name (optional)">
                <input type="email" class="form-control form-control-sm mb-2" id="it-email" placeholder="Email recipients (comma-separated, optional)">
                <input type="text" class="form-control form-control-sm mb-3" id="it-description" placeholder="Description (optional)">

                <div class="d-flex gap-2">
                    <button class="btn btn-outline-secondary btn-sm" onclick="itSaveConfigOnly()">Save config</button>
                    ${itCan("run") ? `<button class="btn btn-primary btn-sm flex-grow-1" onclick="itStartTest()">
                        <i class="ti ti-player-play" aria-hidden="true"></i> Start test
                    </button>` : ""}
                </div>
                <div id="it-start-error" class="mt-2" style="font-size:12px;color:var(--dba-red)"></div>
            </div>
          </div>
        </div>`;
}

const IT_OP_MODE_COLOR = { random: "var(--dba-green)", custom: "var(--dba-amber)", disabled: "var(--dba-text-4)" };

function itOpCardHtml(op) {
    const label = op.charAt(0).toUpperCase() + op.slice(1);
    return `
    <div class="dba-metric-card mb-2" id="it-op-card-${op}" data-mode="disabled" data-expanded="0">
        <div style="display:flex;align-items:center;gap:8px;cursor:pointer" onclick="itToggleOpCard('${op}')">
            <span style="width:8px;height:8px;border-radius:50%;background:${IT_OP_COLORS[op]};flex-shrink:0"></span>
            <span style="font-weight:600;flex:1">${label}</span>
            <div class="btn-group btn-group-sm" role="group" onclick="event.stopPropagation()">
                <button type="button" class="btn btn-outline-secondary py-0 px-2" style="font-size:10px" onclick="itSetOpMode('${op}','random')" id="it-op-${op}-btn-random">Random</button>
                <button type="button" class="btn btn-outline-secondary py-0 px-2" style="font-size:10px" onclick="itSetOpMode('${op}','custom')" id="it-op-${op}-btn-custom">Custom</button>
                <button type="button" class="btn btn-outline-secondary py-0 px-2" style="font-size:10px" onclick="itSetOpMode('${op}','disabled')" id="it-op-${op}-btn-disabled">Disabled</button>
            </div>
            <span id="it-op-${op}-weight-label" style="font-size:11px;color:var(--dba-text-4);min-width:38px;text-align:right">0%</span>
            <i class="ti ti-chevron-down" id="it-op-${op}-chevron" aria-hidden="true"></i>
        </div>
        <div id="it-op-${op}-body" style="display:none;margin-top:10px">
            <div id="it-op-${op}-info" style="font-size:11px;border-radius:6px;padding:8px 10px;margin-bottom:8px"></div>
            <textarea class="form-control form-control-sm mb-2" id="it-op-${op}-query" rows="2" placeholder="Custom query — use %s for generated values" style="display:none"></textarea>
            <label style="font-size:11px;color:var(--dba-text-3)">Weight: <span id="it-op-${op}-weight-value">0</span>%</label>
            <input type="range" class="form-range" min="0" max="100" value="0" id="it-op-${op}-weight" oninput="itOpWeightChanged('${op}')">
        </div>
    </div>`;
}

function itToggleOpCard(op) {
    const card = document.getElementById(`it-op-card-${op}`);
    const body = document.getElementById(`it-op-${op}-body`);
    const chevron = document.getElementById(`it-op-${op}-chevron`);
    const expanded = card.dataset.expanded === "1";
    card.dataset.expanded = expanded ? "0" : "1";
    body.style.display = expanded ? "none" : "block";
    chevron.className = expanded ? "ti ti-chevron-down" : "ti ti-chevron-up";
}

function itSetOpMode(op, mode) {
    const card = document.getElementById(`it-op-card-${op}`);
    card.dataset.mode = mode;
    ["random", "custom", "disabled"].forEach(m => {
        const btn = document.getElementById(`it-op-${op}-btn-${m}`);
        btn.classList.toggle("active", m === mode);
        btn.style.background = m === mode ? IT_OP_MODE_COLOR[m] : "";
        btn.style.color = m === mode ? "#fff" : "";
        btn.style.borderColor = m === mode ? IT_OP_MODE_COLOR[m] : "";
    });

    const info = document.getElementById(`it-op-${op}-info`);
    const queryBox = document.getElementById(`it-op-${op}-query`);
    if (mode === "random") {
        info.style.background = "var(--dba-green)"; info.style.color = "#0b2b16";
        info.innerHTML = itRandomPreviewHtml(op);
        queryBox.style.display = "none";
    } else if (mode === "custom") {
        info.style.background = "var(--dba-amber)"; info.style.color = "#2b1c02";
        info.innerHTML = `Write a raw query using <code>%s</code> for each generated value — placeholders are filled from the loaded schema's columns.`;
        queryBox.style.display = "block";
    } else {
        info.style.background = "var(--dba-bg-hover)"; info.style.color = "var(--dba-text-4)";
        info.textContent = "This operation is disabled — it will never run during the test.";
        queryBox.style.display = "none";
    }
    if (!card.dataset.expanded || card.dataset.expanded === "0") itToggleOpCard(op);

    const weightInput = document.getElementById(`it-op-${op}-weight`);
    if (mode === "disabled") {
        weightInput.value = 0;
        itOpWeightChanged(op);
    } else if (parseInt(weightInput.value, 10) === 0) {
        weightInput.value = 25;
        itOpWeightChanged(op);
    }
}

function itRandomPreviewHtml(op) {
    if (!itSchemaColumns.length) {
        return "Load the table's schema above to preview an auto-generated query.";
    }
    const cols = itSchemaColumns.map(c => c.name).slice(0, 4).join(", ");
    const previews = {
        insert: `Auto-generates realistic values per column (e.g. phone-like caller_id, names, emails) and inserts a new row: <code>INSERT INTO … (${itEsc(cols)}, …) VALUES (…)</code>`,
        update: `Sets one random non-key column to a new generated value, targeting the primary key: <code>UPDATE … SET col=… WHERE id=…</code>`,
        delete: `Deletes a bounded slice of older rows (never the whole table): <code>DELETE … WHERE created_at < … LIMIT 100</code>`,
        select: `Filters on 1-2 random columns with realistic operators: <code>SELECT * FROM … WHERE ${itEsc(cols.split(",")[0] || "col")} = … LIMIT 50</code>`,
    };
    return previews[op];
}

function itOpWeightChanged(op) {
    const val = document.getElementById(`it-op-${op}-weight`).value;
    document.getElementById(`it-op-${op}-weight-value`).textContent = val;
    document.getElementById(`it-op-${op}-weight-label`).textContent = `${val}%`;
}

function itToggleCustomConn() {
    const select = document.getElementById("it-connections");
    document.getElementById("it-connections-custom").style.display = select.value === "custom" ? "block" : "none";
}

function itLoadSchema() {
    const database = document.getElementById("it-database").value.trim();
    const table = document.getElementById("it-table").value.trim();
    const body = document.getElementById("it-schema-body");
    if (!database || !table) { body.innerHTML = '<div style="color:var(--dba-red);font-size:12px">Enter both a database and a table first.</div>'; return; }
    body.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">Loading…</div>';

    itFetchJson(`/index-tester/api/schema/${itSelectedServer.id}?database=${encodeURIComponent(database)}&table=${encodeURIComponent(table)}`)
        .then(({ ok, body: data }) => {
            if (!ok) { body.innerHTML = `<div style="color:var(--dba-red);font-size:12px">${itEsc(data.error)}</div>`; return; }
            itSchemaColumns = data.columns || [];
            if (!itSchemaColumns.length) {
                body.innerHTML = `<div style="font-size:12px;color:var(--dba-amber)">
                    <i class="ti ti-alert-triangle" aria-hidden="true"></i> No columns detected (empty collection, or read failed).
                    You can still configure custom queries manually.</div>`;
                return;
            }
            body.innerHTML = `
                <div style="border:1px solid var(--dba-border);border-radius:7px;overflow:hidden;max-height:220px;overflow-y:auto">
                    <table class="table table-sm mb-0" style="font-size:11px">
                        <thead style="background:var(--dba-bg-hover)"><tr><th>Column</th><th>Type</th><th>Range/Sample</th><th></th></tr></thead>
                        <tbody>${itSchemaColumns.map(c => `
                            <tr>
                                <td>${itEsc(c.name)}${c.is_primary_key ? ' <span style="color:var(--dba-blue)">PK</span>' : ""}${c.is_foreign_key ? ' <span style="color:var(--dba-amber)">FK</span>' : ""}</td>
                                <td>${itEsc(c.data_type)}${c.enum_values ? ` (${c.enum_values.length} values)` : ""}</td>
                                <td style="color:var(--dba-text-4)">${c.sample_min !== null && c.sample_min !== undefined ? `${itEsc(c.sample_min)} – ${itEsc(c.sample_max)}` : "—"}</td>
                                <td><input type="checkbox" checked title="Use in load"></td>
                            </tr>`).join("")}
                        </tbody>
                    </table>
                </div>`;
            // Refresh any op card currently in "random" mode so its preview reflects the loaded schema.
            IT_OP_TYPES.forEach(op => {
                const card = document.getElementById(`it-op-card-${op}`);
                if (card && card.dataset.mode === "random") {
                    document.getElementById(`it-op-${op}-info`).innerHTML = itRandomPreviewHtml(op);
                }
            });
        });
}

function itCollectRunConfig() {
    const durationSelect = document.getElementById("it-duration").value;
    const duration = durationSelect === "custom" ? parseInt(document.getElementById("it-duration-custom").value, 10) : parseInt(durationSelect, 10);
    const connSelect = document.getElementById("it-connections").value;
    const connections = connSelect === "custom" ? parseInt(document.getElementById("it-connections-custom").value, 10) : parseInt(connSelect, 10);

    const config = {
        server_id: itSelectedServer.id,
        database_name: document.getElementById("it-database").value.trim(),
        table_name: document.getElementById("it-table").value.trim(),
        test_name: document.getElementById("it-test-name").value.trim(),
        index_ddl: document.getElementById("it-index-ddl").value.trim(),
        acknowledge_index_creation: document.getElementById("it-ack-index-creation").checked,
        benchmark_query: document.getElementById("it-benchmark-query").value.trim(),
        load_tool: document.getElementById("it-load-tool").value,
        duration_seconds: duration, connections,
        warmup_seconds: parseInt(document.getElementById("it-warmup").value, 10),
        rampup_seconds: parseInt(document.getElementById("it-rampup").value, 10),
        email_recipients: document.getElementById("it-email").value.trim(),
    };
    IT_OP_TYPES.forEach(op => {
        const card = document.getElementById(`it-op-card-${op}`);
        config[`${op}_mode`] = card.dataset.mode;
        config[`${op}_query`] = document.getElementById(`it-op-${op}-query`).value.trim();
        config[`${op}_pct`] = parseInt(document.getElementById(`it-op-${op}-weight`).value, 10);
    });
    return config;
}

function itSaveConfigOnly() {
    // "Save config" persists nothing server-side on its own in this
    // version — a run IS the config (see LoadTestRun) — so this just
    // confirms the config is valid without starting anything.
    const config = itCollectRunConfig();
    if (!config.database_name || !config.table_name) {
        alert("Database and table are required.");
        return;
    }
    alert("Configuration looks valid. Click \"Start test\" to run it — configs aren't saved standalone in this version.");
}

function itStartTest() {
    if (!itCan("run")) return;
    const config = itCollectRunConfig();
    const errorEl = document.getElementById("it-start-error");
    errorEl.textContent = "";

    if (!config.database_name || !config.table_name) { errorEl.textContent = "Database and table are required."; return; }
    if (!config.duration_seconds || !config.connections) { errorEl.textContent = "Duration and connections are required."; return; }
    if (IT_OP_TYPES.every(op => config[`${op}_mode`] === "disabled")) { errorEl.textContent = "At least one operation must be enabled."; return; }
    // Client-side UX only — the server enforces this independently (see
    // _validate_start_payload in routes.py) and rejects the request either way.
    if (!config.acknowledge_index_creation) {
        errorEl.textContent = "Please confirm you understand a real index will be created and retained.";
        return;
    }

    itFetchJson("/index-tester/api/start", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(config),
    }).then(({ ok, body }) => {
        if (!ok) { errorEl.textContent = body.error || "Could not start test."; return; }
        itCurrentRunId = body.run_id;
        itShowRunning(body.run_id);
    });
}

// ══════════════════════════ PAGE 4: Running ══════════════════════════

const IT_PHASE_STEP_INDEX = { pending: 0, before: 1, creating_index: 2, after: 3, done: 4 };

function itShowRunning(runId) {
    itCurrentRunId = runId;
    itApp().innerHTML = itRenderRunningShell();
    itPollStatus();
}

function itRenderRunningShell() {
    return `
        <div class="dba-page-title">Running test</div>
        <div class="dba-page-sub mb-3">Run #${itCurrentRunId}</div>
        <div id="it-running-steps" class="mb-3"></div>
        <div class="dba-metric-card mb-3">
            <div class="d-flex justify-content-between align-items-center mb-2">
                <div class="dba-section-label mb-0" id="it-running-phase-label">Starting…</div>
                <div style="font-size:11px;color:var(--dba-text-4)" id="it-running-elapsed"></div>
            </div>
            <div class="progress" style="height:8px"><div class="progress-bar" id="it-running-progress-bar" style="width:0%"></div></div>
        </div>
        <div class="row g-2 mb-3" id="it-running-live-metrics"></div>
        <div class="dba-metric-card mb-3">
            <div class="dba-section-label mb-2">Partial comparison</div>
            <div id="it-running-partial"></div>
        </div>
        <div class="d-flex gap-2">
            ${itCan("run") ? `<button class="btn btn-outline-danger btn-sm" onclick="itAbortRun()"><i class="ti ti-player-stop" aria-hidden="true"></i> Abort</button>` : ""}
            <button class="btn btn-primary btn-sm" id="it-running-view-results" disabled onclick="itShowResults(itCurrentRunId)">
                View full results <i class="ti ti-arrow-right" aria-hidden="true"></i>
            </button>
        </div>`;
}

function itPollStatus() {
    if (itStatusPollTimer) clearInterval(itStatusPollTimer);
    const poll = () => {
        itFetchJson(`/index-tester/api/status/${itCurrentRunId}`).then(({ ok, body }) => {
            if (!ok) return;
            itRenderRunningUpdate(body);
            if (["done", "error", "aborted"].includes(body.status)) {
                clearInterval(itStatusPollTimer);
                document.getElementById("it-running-view-results").disabled = false;
            }
        });
    };
    poll();
    itStatusPollTimer = setInterval(poll, 3000);
}

function itRenderRunningUpdate(status) {
    const stepIndex = IT_PHASE_STEP_INDEX[status.current_phase] ?? 0;
    document.getElementById("it-running-steps").innerHTML = `<div class="d-flex gap-2" style="font-size:11px">
        ${IT_STEPS.map((label, i) => {
            let icon = "ti-circle", color = "var(--dba-text-4)";
            if (i < stepIndex) { icon = "ti-circle-check-filled"; color = "var(--dba-green)"; }
            else if (i === stepIndex && status.status === "running") { icon = "ti-loader-2 it-spin"; color = "var(--dba-blue)"; }
            else if (i === stepIndex && status.status !== "running") { icon = status.status === "error" ? "ti-circle-x" : "ti-circle-check"; color = status.status === "error" ? "var(--dba-red)" : "var(--dba-green)"; }
            return `<div style="flex:1;text-align:center;padding:6px 4px;border-radius:6px;background:var(--dba-bg-hover);color:${color}">
                <i class="ti ${icon}" aria-hidden="true"></i><br>${label}</div>`;
        }).join("")}
    </div>`;

    const phaseLabels = { pending: "Waiting to start…", before: "Running before-load benchmark", creating_index: "Creating index…", after: "Running after-load benchmark", done: "Complete" };
    document.getElementById("it-running-phase-label").textContent = phaseLabels[status.current_phase] || status.current_phase;
    document.getElementById("it-running-elapsed").textContent = status.phase_elapsed_seconds != null
        ? `${status.phase_elapsed_seconds}s / ${status.phase_total_seconds ?? "?"}s` : "";
    document.getElementById("it-running-progress-bar").style.width = `${status.phase_progress_pct ?? (status.status === "done" ? 100 : 0)}%`;

    const lm = status.live_metrics;
    document.getElementById("it-running-live-metrics").innerHTML = lm ? IT_OP_TYPES.map(op => `
        <div class="col-md-3 col-6"><div class="dba-summary-card" style="background:var(--dba-bg-card);border:1px solid var(--dba-border);border-radius:8px;padding:10px 14px">
            <div style="font-size:10px;color:var(--dba-text-4)">${op.toUpperCase()}</div>
            <div style="font-size:18px;font-weight:600">${lm[`${op}_ops_s`] ?? 0} ops/s</div>
            <div style="font-size:11px;color:var(--dba-text-4)">${itFmtMs(lm[`${op}_avg_ms`])} avg</div>
        </div></div>`).join("") : '<div class="col-12" style="font-size:12px;color:var(--dba-text-4)">No live data yet…</div>';

    const pc = status.partial_comparison;
    document.getElementById("it-running-partial").innerHTML = pc ? `
        <table class="table table-sm mb-0" style="font-size:11px">
            <thead><tr><th>Op</th><th>Before avg</th><th>After avg (so far)</th><th>Change</th></tr></thead>
            <tbody>${[...IT_OP_TYPES, "benchmark"].map(op => {
                const row = pc[op];
                if (!row) return `<tr><td>${op}</td><td colspan="3" style="color:var(--dba-text-4)">${op === "delete" ? "disabled" : "—"}</td></tr>`;
                return `<tr><td>${op}</td><td>${itFmtMs(row.before_avg)}</td><td>${itFmtMs(row.after_avg)}</td>
                    <td style="color:${itChangeColor(row.change_pct)}">${itFmtPct(row.change_pct)}</td></tr>`;
            }).join("")}</tbody>
        </table>` : '<div style="font-size:12px;color:var(--dba-text-4)">Comparison appears once the before-phase finishes.</div>';
}

function itAbortRun() {
    if (!itCan("run")) return;
    if (!confirm("Abort this running test? Partial results will still be saved.")) return;
    itFetchJson(`/index-tester/api/runs/${itCurrentRunId}/abort`, { method: "PATCH" }).then(({ ok, body }) => {
        if (!ok) alert(body.error || "Could not abort.");
    });
}

// ══════════════════════════ PAGE 5: Results ══════════════════════════

function itShowResults(runId) {
    itStopPolling();
    itCurrentRunId = runId;
    itResultsTab = "summary";
    itApp().innerHTML = `<div class="dba-page-title">Loading results…</div>`;
    itFetchJson(`/index-tester/api/runs/${runId}`).then(({ ok, body }) => {
        if (!ok) { itApp().innerHTML = `<div class="dba-page-title">Could not load run ${runId}</div>`; return; }
        itCurrentRun = body;
        itRenderResults();
    });
}

function itRenderResults() {
    const run = itCurrentRun;
    const before = run.before_results || {};
    const after = run.after_results || {};
    const verdict = run.verdict || "pending";

    const summaryCards = [
        ["Benchmark before", itFmtMs((before.benchmark || {}).avg_ms), "var(--dba-text-1)"],
        ["Benchmark after", itFmtMs((after.benchmark || {}).avg_ms), "var(--dba-text-1)"],
        ["Insert impact", itFmtPct(itChangePct(before.insert, after.insert)), itChangeColor(itChangePct(before.insert, after.insert))],
        ["Update impact", itFmtPct(itChangePct(before.update, after.update)), itChangeColor(itChangePct(before.update, after.update))],
        ["Index build time", run.index_build_seconds != null ? `${run.index_build_seconds}s` : "—", "var(--dba-text-1)"],
    ];

    itApp().innerHTML = `
        <button class="btn btn-sm btn-outline-secondary mb-3" onclick="itShowSetup()"><i class="ti ti-arrow-left" aria-hidden="true"></i> Back to setup</button>

        <div class="d-flex justify-content-between align-items-start mb-3 flex-wrap gap-2">
            <div>
                <div class="dba-page-title">${itEsc(run.test_name || `Run #${run.id}`)}</div>
                <div class="dba-page-sub">${itEsc(run.server_name)} · ${itEsc(run.database_name)}.${itEsc(run.table_name)} · ${itFmtTs(run.created_at)} ·
                    load mix: ${IT_OP_TYPES.map(op => `${op[0].toUpperCase()} ${run[`${op}_pct`]}%`).join(" / ")}</div>
            </div>
            <div class="d-flex gap-2">
                ${itCan("export") ? `<a class="btn btn-sm btn-outline-secondary" href="/index-tester/api/runs/${run.id}/export"><i class="ti ti-file-spreadsheet" aria-hidden="true"></i> Excel</a>` : ""}
                <button class="btn btn-sm btn-outline-secondary" onclick="alert('PDF export is not implemented in this version — use Excel or Email.')"><i class="ti ti-file-type-pdf" aria-hidden="true"></i> PDF</button>
                ${itCan("export") ? `<button class="btn btn-sm btn-outline-secondary" onclick="itShowEmailPrompt()"><i class="ti ti-mail" aria-hidden="true"></i> Email</button>` : ""}
            </div>
        </div>

        <div class="dba-metric-card mb-3" style="border-left:4px solid ${IT_VERDICT_COLOR[verdict] || "var(--dba-text-4)"}">
            <div style="font-weight:700;color:${IT_VERDICT_COLOR[verdict] || "var(--dba-text-4)"}">${(IT_VERDICT_LABEL[verdict] || "Pending").toUpperCase()}</div>
            <div style="font-size:12px;color:var(--dba-text-4)">${itVerdictExplanation(verdict)}</div>
        </div>

        <div class="row g-2 mb-3">${summaryCards.map(([label, val, color]) => `
            <div class="col-md-2 col-6"><div style="background:var(--dba-bg-card);border:1px solid var(--dba-border);border-radius:8px;padding:10px 12px">
                <div style="font-size:10px;color:var(--dba-text-4)">${label}</div>
                <div style="font-size:18px;font-weight:600;color:${color}">${val}</div>
            </div></div>`).join("")}
        </div>

        <div class="d-flex gap-1 mb-3" style="border-bottom:1px solid var(--dba-border)">
            ${["summary", "dml", "benchmark", "raw", "recommendation"].map(tab => `
                <button class="btn btn-sm ${itResultsTab === tab ? "btn-primary" : "btn-outline-secondary"}" style="border-radius:0;border-bottom:none"
                    onclick="itSwitchResultsTab('${tab}')">${{ summary: "Summary", dml: "DML Comparison", benchmark: "Query Benchmark", raw: "Raw Data", recommendation: "Recommendation" }[tab]}</button>`).join("")}
        </div>

        <div id="it-results-tab-body">${itRenderResultsTab()}</div>`;
}

function itChangePct(b, a) {
    if (!b || !a || !b.avg_ms) return null;
    return ((a.avg_ms - b.avg_ms) / b.avg_ms) * 100;
}

function itVerdictExplanation(verdict) {
    return {
        approved: "The benchmark query improved and no DML operation degraded by more than 15%. Safe to roll out.",
        conditional: "The benchmark query improved, but at least one DML operation degraded 15-50% — review before rolling out.",
        rejected: "Either the benchmark query did not improve, or a DML operation degraded by more than 50%. Not recommended.",
        pending: "This test has not completed yet.",
    }[verdict] || "";
}

function itSwitchResultsTab(tab) {
    itResultsTab = tab;
    itRawDataPage = 1;
    document.getElementById("it-results-tab-body").innerHTML = itRenderResultsTab();
    // Re-render the tab strip's active state without a full page rebuild.
    itRenderResults();
}

function itRenderResultsTab() {
    switch (itResultsTab) {
        case "dml": return itRenderDmlTab();
        case "benchmark": return itRenderBenchmarkTab();
        case "raw": return itRenderRawDataTab();
        case "recommendation": return itRenderRecommendationTab();
        default: return itRenderSummaryTab();
    }
}

function itRenderSummaryTab() {
    const run = itCurrentRun;
    const before = run.before_results || {};
    const after = run.after_results || {};
    return `
        <div class="row g-3">
            ${[...IT_OP_TYPES, "benchmark"].map(op => {
                const b = before[op], a = after[op];
                const mode = op === "benchmark" ? null : run[`${op}_mode`];
                if (mode === "disabled" || !b || !a) {
                    return `<div class="col-md-4"><div class="dba-metric-card"><div class="dba-section-label">${op.toUpperCase()}</div>
                        <div style="color:var(--dba-text-4);font-size:12px">${mode === "disabled" ? "Disabled" : "No data"}</div></div></div>`;
                }
                const change = itChangePct(b, a);
                return `<div class="col-md-4"><div class="dba-metric-card">
                    <div class="dba-section-label">${op.toUpperCase()}</div>
                    <div style="display:flex;justify-content:space-between;font-size:12px;margin-top:6px">
                        <span>Before: ${itFmtMs(b.avg_ms)}</span><span>After: ${itFmtMs(a.avg_ms)}</span>
                    </div>
                    <div style="color:${itChangeColor(change)};font-weight:600;margin-top:4px">${itFmtPct(change)}</div>
                </div></div>`;
            }).join("")}
        </div>`;
}

function itRenderDmlTab() {
    const run = itCurrentRun;
    const before = run.before_results || {};
    const after = run.after_results || {};
    return `
        <div style="border:1px solid var(--dba-border);border-radius:8px;overflow-x:auto">
            <table class="table table-sm mb-0" style="font-size:11px">
                <thead style="background:var(--dba-bg-hover)"><tr>
                    <th>Op</th><th>Mode</th><th>Before avg</th><th>Before p95</th><th>Before p99</th><th>Before ops/s</th>
                    <th>After avg</th><th>After p95</th><th>After p99</th><th>After ops/s</th><th>Change</th>
                </tr></thead>
                <tbody>${IT_OP_TYPES.map(op => {
                    const b = before[op], a = after[op], mode = run[`${op}_mode`];
                    if (mode === "disabled" || !b || !a) {
                        return `<tr><td>${op.toUpperCase()}</td><td>${mode}</td><td colspan="9" style="color:var(--dba-text-4)">—</td></tr>`;
                    }
                    const change = itChangePct(b, a);
                    return `<tr>
                        <td>${op.toUpperCase()}</td><td>${mode}</td>
                        <td>${itFmtMs(b.avg_ms)}</td><td>${itFmtMs(b.p95)}</td><td>${itFmtMs(b.p99)}</td><td>${b.ops_per_sec}</td>
                        <td>${itFmtMs(a.avg_ms)}</td><td>${itFmtMs(a.p95)}</td><td>${itFmtMs(a.p99)}</td><td>${a.ops_per_sec}</td>
                        <td style="background:${itChangeColor(change)};color:#000;font-weight:600">${itFmtPct(change)}</td>
                    </tr>`;
                }).join("")}</tbody>
            </table>
        </div>`;
}

function itRenderBenchmarkTab() {
    const run = itCurrentRun;
    const b = (run.before_results || {}).benchmark || {};
    const a = (run.after_results || {}).benchmark || {};
    return `
        <div class="row g-3 mb-3">
            <div class="col-md-6"><div class="dba-metric-card">
                <div class="dba-section-label mb-2">Latency — before vs after</div>
                <table class="table table-sm mb-0" style="font-size:12px">
                    <tr><td>Avg</td><td>${itFmtMs(b.avg_ms)}</td><td>${itFmtMs(a.avg_ms)}</td></tr>
                    <tr><td>p50</td><td>${itFmtMs(b.p50)}</td><td>${itFmtMs(a.p50)}</td></tr>
                    <tr><td>p95</td><td>${itFmtMs(b.p95)}</td><td>${itFmtMs(a.p95)}</td></tr>
                    <tr><td>p99</td><td>${itFmtMs(b.p99)}</td><td>${itFmtMs(a.p99)}</td></tr>
                    <tr><td>Rows/docs examined</td><td>${b.rows_examined ?? "—"}</td><td>${a.rows_examined ?? "—"}</td></tr>
                </table>
            </div></div>
            <div class="col-md-6"><div class="dba-metric-card">
                <div class="dba-section-label mb-2">Throughput</div>
                <table class="table table-sm mb-0" style="font-size:12px">
                    <tr><td>Ops total</td><td>${b.ops_total ?? "—"}</td><td>${a.ops_total ?? "—"}</td></tr>
                    <tr><td>Ops/s</td><td>${b.ops_per_sec ?? "—"}</td><td>${a.ops_per_sec ?? "—"}</td></tr>
                </table>
            </div></div>
        </div>
        <div class="row g-3">
            <div class="col-md-6"><div class="dba-metric-card">
                <div class="dba-section-label mb-2">Execution plan — before</div>
                <pre style="font-size:10px;max-height:300px;overflow:auto;white-space:pre-wrap">${itEsc(itPrettyJson(b.explain_plan))}</pre>
            </div></div>
            <div class="col-md-6"><div class="dba-metric-card">
                <div class="dba-section-label mb-2">Execution plan — after</div>
                <pre style="font-size:10px;max-height:300px;overflow:auto;white-space:pre-wrap">${itEsc(itPrettyJson(a.explain_plan))}</pre>
            </div></div>
        </div>`;
}

function itPrettyJson(text) {
    if (!text) return "(no explain plan captured)";
    try { return JSON.stringify(JSON.parse(text), null, 2); } catch (e) { return text; }
}

function itRenderRawDataTab() {
    const run = itCurrentRun;
    const rows = [];
    [["before", run.before_results], ["after", run.after_results]].forEach(([phase, data]) => {
        ((data || {}).timeline || []).forEach(snap => {
            IT_OP_TYPES.forEach(op => {
                if (itRawDataFilters.op && itRawDataFilters.op !== op) return;
                if (itRawDataFilters.phase && itRawDataFilters.phase !== phase) return;
                rows.push({ phase, op, timestamp: snap.timestamp, avg_ms: snap[`${op}_avg_ms`], ops: snap[`${op}_ops`] });
            });
        });
    });

    const total = rows.length;
    const totalPages = Math.max(1, Math.ceil(total / itRawDataPageSize));
    const start = (itRawDataPage - 1) * itRawDataPageSize;
    const pageRows = rows.slice(start, start + itRawDataPageSize);

    return `
        <div class="d-flex gap-2 mb-2 flex-wrap align-items-center">
            <select class="form-select form-select-sm" style="width:auto" onchange="itRawDataFilters.op=this.value; itRawDataPage=1; itRerenderTab()">
                <option value="">All ops</option>${IT_OP_TYPES.map(op => `<option value="${op}" ${itRawDataFilters.op === op ? "selected" : ""}>${op}</option>`).join("")}
            </select>
            <select class="form-select form-select-sm" style="width:auto" onchange="itRawDataFilters.phase=this.value; itRawDataPage=1; itRerenderTab()">
                <option value="">Both phases</option><option value="before" ${itRawDataFilters.phase === "before" ? "selected" : ""}>Before</option>
                <option value="after" ${itRawDataFilters.phase === "after" ? "selected" : ""}>After</option>
            </select>
            <select class="form-select form-select-sm" style="width:auto" onchange="itRawDataPageSize2(this.value)">
                <option value="25">25/page</option><option value="50">50/page</option><option value="100">100/page</option>
            </select>
            <a class="btn btn-sm btn-outline-secondary ms-auto" href="#" onclick="itExportRawCsv(); return false;"><i class="ti ti-download" aria-hidden="true"></i> Export CSV</a>
        </div>
        <div style="border:1px solid var(--dba-border);border-radius:8px;overflow-x:auto">
            <table class="table table-sm mb-0" style="font-size:11px">
                <thead style="background:var(--dba-bg-hover)"><tr><th>Timestamp</th><th>Phase</th><th>Op</th><th>Avg ms</th><th>Ops</th></tr></thead>
                <tbody>${pageRows.map(r => `<tr><td>${itFmtTs(r.timestamp)}</td><td>${r.phase}</td><td>${r.op}</td><td>${itFmtMs(r.avg_ms)}</td><td>${r.ops ?? 0}</td></tr>`).join("")
                    || '<tr><td colspan="5" class="text-center text-muted py-3">No data</td></tr>'}</tbody>
            </table>
        </div>
        <div class="d-flex justify-content-between align-items-center mt-2" style="font-size:11px;color:var(--dba-text-4)">
            <span>${total} rows</span>
            <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-secondary" onclick="itRawDataPage=Math.max(1,itRawDataPage-1); itRerenderTab()">‹ Prev</button>
                <span>Page ${itRawDataPage} of ${totalPages}</span>
                <button class="btn btn-sm btn-outline-secondary" onclick="itRawDataPage=Math.min(${totalPages},itRawDataPage+1); itRerenderTab()">Next ›</button>
            </div>
        </div>`;
}

function itRawDataPageSize2(val) { itRawDataPageSize = parseInt(val, 10); itRawDataPage = 1; itRerenderTab(); }
function itRerenderTab() { document.getElementById("it-results-tab-body").innerHTML = itRenderResultsTab(); }

function itExportRawCsv() {
    const run = itCurrentRun;
    const lines = ["timestamp,phase,op,avg_ms,ops"];
    [["before", run.before_results], ["after", run.after_results]].forEach(([phase, data]) => {
        ((data || {}).timeline || []).forEach(snap => {
            IT_OP_TYPES.forEach(op => {
                lines.push(`${snap.timestamp},${phase},${op},${snap[`${op}_avg_ms`] ?? ""},${snap[`${op}_ops`] ?? 0}`);
            });
        });
    });
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = `run_${run.id}_timeline.csv`;
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

function itRenderRecommendationTab() {
    const run = itCurrentRun;
    const verdict = run.verdict || "pending";
    const checklist = [
        [!!run.index_ddl, "Index DDL was defined and executed"],
        [run.index_build_seconds != null, "Index build completed and was timed"],
        [!!(run.before_results || {}).benchmark, "Benchmark query measured before the index"],
        [!!(run.after_results || {}).benchmark, "Benchmark query measured after the index"],
        [verdict !== "pending", "Verdict computed from before/after comparison"],
    ];
    return `
        <div class="row g-3">
            <div class="col-md-6"><div class="dba-metric-card">
                <div class="dba-section-label mb-2">Checklist</div>
                <ul class="list-unstyled" style="font-size:12px">
                    ${checklist.map(([ok, label]) => `<li><i class="ti ${ok ? "ti-circle-check" : "ti-circle-x"}" style="color:${ok ? "var(--dba-green)" : "var(--dba-text-4)"}" aria-hidden="true"></i> ${label}</li>`).join("")}
                </ul>
            </div></div>
            <div class="col-md-6"><div class="dba-metric-card" style="border-left:4px solid ${IT_VERDICT_COLOR[verdict] || "var(--dba-text-4)"}">
                <div class="dba-section-label mb-2">Email summary</div>
                <div style="font-weight:700;color:${IT_VERDICT_COLOR[verdict] || "var(--dba-text-4)"}">${(IT_VERDICT_LABEL[verdict] || "Pending").toUpperCase()}</div>
                <div style="font-size:12px;color:var(--dba-text-4);margin:6px 0">${itVerdictExplanation(verdict)}</div>
                <div class="d-flex gap-2 mt-2">
                    ${itCan("export") ? `<button class="btn btn-sm btn-primary" onclick="itShowEmailPrompt()"><i class="ti ti-mail" aria-hidden="true"></i> Send report</button>` : ""}
                    ${itCan("export") ? `<a class="btn btn-sm btn-outline-secondary" href="/index-tester/api/runs/${run.id}/export"><i class="ti ti-file-spreadsheet" aria-hidden="true"></i> Download Excel</a>` : ""}
                </div>
            </div></div>
        </div>`;
}

function itShowEmailPrompt() {
    if (!itCan("export")) return;
    const recipients = prompt("Send this report to (comma-separated emails):", itCurrentRun.email_recipients || "");
    if (!recipients) return;
    itFetchJson(`/index-tester/api/runs/${itCurrentRun.id}/email`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ recipients }),
    }).then(({ ok, body }) => {
        alert(ok ? "Report sent (or logged — check with your admin if MAIL_SERVER isn't configured)." : (body.error || "Could not send email."));
    });
}

// ══════════════════════════ PAGE 6: History ══════════════════════════

function itShowHistory(page) {
    itStopPolling();
    itHistoryPage = page || 1;
    itApp().innerHTML = `<div class="dba-page-title">Test history</div><div class="dba-page-sub">Loading…</div>`;
    itFetchJson(`/index-tester/api/runs?page=${itHistoryPage}&page_size=${itHistoryPageSize}`).then(({ body }) => {
        itRenderHistory(body);
    });
}

function itRenderHistory(data) {
    const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
    itApp().innerHTML = `
        <button class="btn btn-sm btn-outline-secondary mb-3" onclick="itShowServers()"><i class="ti ti-arrow-left" aria-hidden="true"></i> Back</button>
        <div class="dba-page-title">Test history</div>
        <div class="dba-page-sub mb-3">${data.total} run(s)</div>
        <div style="border:1px solid var(--dba-border);border-radius:8px;overflow-x:auto">
            <table class="table table-sm table-hover mb-0" style="font-size:11px">
                <thead style="background:var(--dba-bg-hover)"><tr>
                    <th>#</th><th>Test</th><th>Server</th><th>Table</th><th>Date</th><th>Duration</th><th>Conns</th><th>Status</th><th>Verdict</th><th></th>
                </tr></thead>
                <tbody>${(data.runs || []).map(r => `
                    <tr style="cursor:pointer" onclick="itShowResults(${r.id})">
                        <td>${r.id}</td><td>${itEsc(r.test_name || "—")}</td><td>${itEsc(r.server_name || "—")}</td>
                        <td>${itEsc(r.database_name)}.${itEsc(r.table_name)}</td><td>${itFmtTs(r.created_at)}</td>
                        <td>${r.duration_seconds}s</td><td>${r.connections}</td>
                        <td>${itEsc(r.status)}</td>
                        <td>${r.verdict ? `<span style="color:${IT_VERDICT_COLOR[r.verdict]};font-weight:600">${IT_VERDICT_LABEL[r.verdict]}</span>` : "—"}</td>
                        <td>
                            <button class="btn btn-sm btn-outline-secondary py-0 px-2" onclick="event.stopPropagation(); itShowResults(${r.id})" title="View"><i class="ti ti-eye" aria-hidden="true"></i></button>
                            ${itCan("export") ? `<a class="btn btn-sm btn-outline-secondary py-0 px-2" href="/index-tester/api/runs/${r.id}/export" onclick="event.stopPropagation()" title="Download"><i class="ti ti-download" aria-hidden="true"></i></a>` : ""}
                        </td>
                    </tr>`).join("") || '<tr><td colspan="10" class="text-center text-muted py-4">No runs yet.</td></tr>'}
                </tbody>
            </table>
        </div>
        <div class="d-flex justify-content-between align-items-center mt-2" style="font-size:11px;color:var(--dba-text-4)">
            <span>Page ${data.page} of ${totalPages}</span>
            <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-secondary" onclick="itShowHistory(Math.max(1,${data.page}-1))">‹ Prev</button>
                <button class="btn btn-sm btn-outline-secondary" onclick="itShowHistory(Math.min(${totalPages},${data.page}+1))">Next ›</button>
            </div>
        </div>`;
}

// ══════════════════════════ init ══════════════════════════

document.addEventListener("DOMContentLoaded", () => itShowServers());
