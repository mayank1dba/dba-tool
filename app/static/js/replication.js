/**
 * Replication module — Phase C2 redesign.
 *
 * Compact server table + a Bootstrap Offcanvas detail drawer (native
 * Close/Escape/backdrop/focus-trap behavior — nothing custom built for
 * that part) replacing the old in-card expanding results. All existing
 * diagnostic content/explanations are unchanged, just reorganized into
 * engine-specific tabs (Overview/Topology/Metrics/Diagnostics) inside
 * the drawer instead of one long inline flow.
 *
 * State is in-memory only (_replState), keyed by server id — lost on
 * page reload by design (per Phase C2 requirement: never imply
 * persistence across reloads). Opening this page makes zero customer-
 * database connections; every check is still an explicit user click.
 */

// ── state ───────────────────────────────────────────────────────────
// _replState[serverId] = { result, checkedAt (ms epoch), engine, role }
const _replState = {};
const STALE_MS = 5 * 60 * 1000; // results older than this get a visual "stale" hint, never a status change

function _rowMeta(serverId) {
    const row = document.getElementById(`repl-row-${serverId}`);
    if (!row) return null;
    return {
        engine: row.dataset.engine,
        role: row.dataset.role,
        name: row.dataset.name,
        project: row.dataset.project,
    };
}

// ── health classification (pure, testable without the DOM) ─────────
// "Not checked" / "healthy" / "warning" / "critical" / "failed" are the
// only five values any row or the KPI bar ever use. "failed" means the
// check itself could not connect/complete (result.connected === false);
// "critical"/"warning"/"healthy" all require connected === true, i.e.
// a status is NEVER classified healthy merely because the connection
// attempt succeeded -- see classifyRowHealth() below, which only ever
// reads result.status (already engine-computed from thread state /
// lag / member health in checks.py) for a connected result.
function classifyRowHealth(result) {
    if (!result) return 'not_checked';
    if (!result.connected) return 'failed';
    if (result.status === 'critical') return 'critical';
    if (result.status === 'warning') return 'warning';
    if (result.status === 'ok') return 'healthy';
    return 'warning'; // unknown status from an engine dispatch gap -- never silently "healthy"
}

// ── error categorization (pure, testable) ──────────────────────────
// Frontend-only, built from the SAME result.message the old UI already
// displayed verbatim -- no new backend field, no API contract change.
// Never invents detail beyond what the backend already sent.
function categorizeReplicationError(message) {
    if (!message) return { category: 'unknown', label: 'Unknown error' };
    const m = message.toLowerCase();

    // Order matters: timeout is checked first since a timed-out auth
    // handshake could otherwise look auth-related; authentication (wrong
    // credentials) is checked before permission (right credentials,
    // missing privilege) specifically because MySQL's two error families
    // share the phrase "Access denied" -- 1045 ("Access denied for user
    // 'x'@'y' (using password: YES)") always includes "using password",
    // while 1142/1227 ("Access denied; you need ... privilege(s)" /
    // "command denied to user") never do. That's the only reliable way
    // to tell them apart from message text alone.
    if (m.includes('timed out') || m.includes('timeout')) {
        return { category: 'timeout', label: 'Timeout' };
    }
    if (m.includes('using password') || m.includes('password authentication failed') || m.includes('authentication failed')) {
        return { category: 'authentication', label: 'Authentication failed' };
    }
    if (m.includes('command denied') || m.includes('access denied')) {
        return { category: 'permission', label: 'Permission denied' };
    }
    if (m.includes('you have an error in your sql syntax') || m.includes('unknown command') || m.includes('not supported')) {
        return { category: 'unsupported_command', label: 'Unsupported command' };
    }
    if (m.includes('connection refused') || m.includes("can't connect") || m.includes('could not connect') || m.includes('name or service not known') || m.includes('no route to host')) {
        return { category: 'connectivity', label: 'Connectivity failure' };
    }
    if (m.includes('error') || m.includes('syntax')) {
        return { category: 'query_error', label: 'Query error' };
    }
    return { category: 'unknown', label: 'Connection failed' };
}

// ── entry points ────────────────────────────────────────────────────
//
// checkReplication() returns its fetch promise (always resolves,
// success or failure) so checkAllReplication()'s bounded-concurrency
// queue, and the per-row "Check" button's drawer-open chain, can both
// rely on "this check is done now" regardless of outcome.
function checkReplication(serverId) {
    const btn = document.getElementById(`repl-btn-${serverId}`);
    const dot = document.getElementById(`repl-dot-${serverId}`);
    const summary = document.getElementById(`repl-summary-${serverId}`);
    if (btn) btn.disabled = true;
    if (summary) summary.textContent = 'Checking…';
    if (dot) dot.style.background = MUTE;

    return fetch(`/replication/check/${serverId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(result => {
            _replState[serverId] = { result, checkedAt: Date.now(), ..._rowMeta(serverId) };
        })
        .catch(err => {
            _replState[serverId] = {
                result: { connected: false, status: 'critical', message: `Request failed: ${err.message}` },
                checkedAt: Date.now(), ..._rowMeta(serverId),
            };
        })
        .finally(() => {
            if (btn) btn.disabled = false;
            _renderRowSummary(serverId);
            _updateKPIs();
        });
}

function _renderRowSummary(serverId) {
    const state = _replState[serverId];
    const dot = document.getElementById(`repl-dot-${serverId}`);
    const summary = document.getElementById(`repl-summary-${serverId}`);
    const lastChecked = document.getElementById(`repl-lastchecked-${serverId}`);
    if (!dot || !summary || !lastChecked) return;

    if (!state) {
        dot.style.background = MUTE; dot.title = 'Not checked yet';
        summary.textContent = 'Not checked yet.';
        lastChecked.textContent = '—';
        return;
    }

    const health = classifyRowHealth(state.result);
    const colorMap = { healthy: OK, warning: WARN, critical: CRIT, failed: CRIT, not_checked: MUTE };
    dot.style.background = colorMap[health];
    dot.title = health;
    summary.textContent = _oneLineSummary(state.result, health);

    const ageMs = Date.now() - state.checkedAt;
    const ageLabel = ageMs < 10000 ? 'just now' : ageMs < 60000 ? `${Math.round(ageMs/1000)}s ago` : `${Math.round(ageMs/60000)}m ago`;
    lastChecked.textContent = ageLabel;
    lastChecked.style.color = ageMs > STALE_MS ? WARN : 'var(--dba-text-4)';
    lastChecked.title = ageMs > STALE_MS ? 'Stale — consider re-checking' : 'Fresh';
}

function _oneLineSummary(r, health) {
    if (health === 'failed') {
        return categorizeReplicationError(r.message).label;
    }
    if (r.view === 'primary') {
        const n = (r.connected_replicas || []).length;
        return `${n} replica${n === 1 ? '' : 's'} connected`;
    }
    if (r.view === 'replica') {
        const lag = r.lag_seconds;
        return lag === null || lag === undefined ? 'Lag unknown' : `${lag}s behind source`;
    }
    if (r.view === 'replicaset') {
        const members = (r.rs_members || []).length;
        const worst = Math.max(0, ...(r.rs_members || []).filter(m => m.state === 'SECONDARY' && m.lag_seconds != null).map(m => m.lag_seconds));
        return `${members} member${members === 1 ? '' : 's'}, worst lag ${worst}s`;
    }
    return r.message || '—';
}

// ── Check All — bounded concurrency, cancellable, per-server results ──
//
// At most MAX_CONCURRENT_CHECKS run at once; the rest sit in a queue and
// start only as an earlier one finishes. "Cancel remaining" drops
// everything still queued (never started, nothing to abort) but never
// touches checks already in flight -- those always run to completion
// and render their own result normally.
const MAX_CONCURRENT_CHECKS = 3;
let _checkAllState = null;

function _updateCheckAllUI() {
    const btn      = document.getElementById('repl-check-all-btn');
    const cancel   = document.getElementById('repl-cancel-all-btn');
    const progress = document.getElementById('repl-check-all-progress');
    const state = _checkAllState;
    if (!btn || !cancel || !progress) return;

    if (!state || !state.active) {
        btn.disabled = false;
        cancel.style.display = 'none';
        progress.textContent = '';
        return;
    }
    btn.disabled = true;
    cancel.style.display = state.queue.length > 0 ? 'inline-flex' : 'none';
    const label = state.cancelled ? 'Cancelling — finishing in-flight checks…'
        : `Checking ${state.done}/${state.total} (${state.inFlight} in flight, ${state.queue.length} queued)`;
    progress.textContent = label;
}

function _visibleServerIds() {
    return Array.from(document.querySelectorAll('#repl-table-body tr[data-server-id]'))
        .filter(tr => tr.style.display !== 'none')
        .map(tr => parseInt(tr.dataset.serverId, 10));
}

function checkAllReplication() {
    if (_checkAllState && _checkAllState.active) return; // already running
    const ids = _visibleServerIds(); // only the currently filtered/visible set
    if (!ids.length) return;

    _checkAllState = { queue: ids.slice(), total: ids.length, done: 0, inFlight: 0, cancelled: false, active: true };
    _updateCheckAllUI();
    _pumpCheckAllQueue();
}

function cancelCheckAllReplication() {
    const state = _checkAllState;
    if (!state || !state.active) return;
    state.cancelled = true;
    state.queue = []; // drop everything not yet started; in-flight checks are untouched
    _updateCheckAllUI();
}

function _pumpCheckAllQueue() {
    const state = _checkAllState;
    if (!state || !state.active) return;

    while (state.inFlight < MAX_CONCURRENT_CHECKS && state.queue.length > 0) {
        const id = state.queue.shift();
        state.inFlight++;
        checkReplication(id).finally(() => {
            state.inFlight--;
            state.done++;
            if (state.queue.length === 0 && state.inFlight === 0) {
                state.active = false;
                _updateCheckAllUI();
            } else {
                _updateCheckAllUI();
                _pumpCheckAllQueue();
            }
        });
    }
    _updateCheckAllUI();
}

// ── tiny DOM helpers ────────────────────────────────────────────────
function el(tag, opts={}, children=[]) {
    const n = document.createElement(tag);
    if (opts.cls)   n.className    = opts.cls;
    if (opts.style) n.style.cssText= opts.style;
    if (opts.text !== undefined) n.textContent = opts.text;
    if (opts.html !== undefined) n.innerHTML   = opts.html;
    children.forEach(c => c && n.appendChild(c));
    return n;
}
function fmtBytes(b) {
    if (b === null || b === undefined) return '—';
    if (b >= 1073741824) return `${(b/1073741824).toFixed(1)} GB`;
    if (b >= 1048576)    return `${(b/1048576).toFixed(1)} MB`;
    if (b >= 1024)       return `${(b/1024).toFixed(1)} KB`;
    return `${b} B`;
}
function num(v, suffix='') {
    if (v === null || v === undefined) return '—';
    return Number(v).toLocaleString() + suffix;
}

// ── colour helpers ───────────────────────────────────────────────────
const OK   = 'var(--dba-green)';
const WARN = 'var(--dba-amber)';
const CRIT = 'var(--dba-red)';
const MUTE = 'var(--dba-text-4)';
const PRI  = 'var(--dba-text-1)';
function lagColor(s) { return s >= 300 ? CRIT : s >= 30 ? WARN : OK; }

// ── section header ──────────────────────────────────────────────────
function sec(icon, text) {
    return el('div', {cls:'dba-repl-sec'}, [
        el('i',    {cls:`ti ti-${icon}`, style:'font-size:12px;color:var(--dba-text-4);flex-shrink:0'}),
        el('span', {text, style:'font-size:9px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--dba-text-4)'}),
        el('div',  {style:'flex:1;height:0.5px;background:var(--dba-border)'}),
    ]);
}

// ── hover row ────────────────────────────────────────────────────────
function hrow(label, valueEl, panel) {
    const row = el('div', {cls:'dba-hrow'});
    const lbl = el('div', {cls:'dba-hrow-l'}, [
        el('span', {style:`width:5px;height:5px;border-radius:50%;background:var(--dba-text-4);flex-shrink:0;display:inline-block`}),
        el('span', {text:label}),
    ]);
    row.appendChild(lbl);
    row.appendChild(valueEl);
    if (panel) {
        const p = buildPanel(panel);
        row.appendChild(p);
        row.classList.add('has-panel');
    }
    return row;
}
function rv(text, color) {
    return el('span', {text, style:`font-size:12px;font-weight:500;text-align:right;color:${color||PRI}`});
}

// ── info panel ───────────────────────────────────────────────────────
function buildPanel(p) {
    const panel = el('div', {cls:'dba-info-panel' + (p.left ? ' left' : '')});
    panel.appendChild(el('div', {text: p.title, cls:'dba-panel-title'}));
    panel.appendChild(el('div', {text: p.body,  cls:'dba-panel-body'}));
    if (p.src)    panel.appendChild(el('div', {text: p.src, cls:'dba-panel-src'}));
    if (p.thresh) {
        const t = el('div', {cls:'dba-panel-thresh dba-panel-thresh--' + (p.threshColor||'ok')});
        t.textContent = p.thresh;
        panel.appendChild(t);
    }
    return panel;
}

// ── progress bar row ─────────────────────────────────────────────────
function progRow(label, pct, color, valText, panel) {
    const row = el('div', {cls:'dba-prog-row'});
    row.appendChild(el('span', {text:label, cls:'dba-prog-label'}));
    const track = el('div', {cls:'dba-prog-track'});
    const fill  = el('div', {cls:'dba-prog-fill', style:`width:${Math.min(pct||0,100)}%;background:${color}`});
    track.appendChild(fill);
    row.appendChild(track);
    row.appendChild(el('span', {text:valText, style:`font-size:11px;font-weight:500;min-width:50px;text-align:right;color:${color}`}));
    if (panel) {
        row.appendChild(buildPanel({...panel, left:true}));
        row.classList.add('has-panel');
    }
    return row;
}

// ── KPI grid ─────────────────────────────────────────────────────────
function kpiGrid(items, cols) {
    const grid = el('div', {style:`display:grid;grid-template-columns:repeat(${cols||2},1fr);gap:6px;margin:4px 0 6px`});
    items.forEach(k => {
        const card = el('div', {cls:'dba-kpi-card' + (k.panel ? ' has-panel' : '')});
        card.appendChild(el('div', {text:k.label, cls:'dba-kpi-label'}));
        card.appendChild(el('div', {text:k.value, cls:'dba-kpi-val', style:`color:${k.color||PRI}`}));
        if (k.sub) card.appendChild(el('div', {text:k.sub, cls:'dba-kpi-sub'}));
        if (k.panel) card.appendChild(buildPanel({...k.panel, left: true}));
        grid.appendChild(card);
    });
    return grid;
}

// ── pos block ────────────────────────────────────────────────────────
function posBlock(r) {
    const wrap = el('div', {cls:'dba-pos-card'});

    const desc = el('div', {cls:'dba-pos-desc-bar',
        text:'IO thread reads from source binlog → relay log. SQL thread reads relay log → applies to DB. Gap between Read and Exec positions = apply backlog.'});
    wrap.appendChild(desc);

    const src = el('div', {cls:'dba-pos-section'});
    src.appendChild(el('div', {text:'Source binlog (IO thread)', cls:'dba-pos-head'}));
    const g1 = el('div', {cls:'dba-pos-grid'});
    g1.appendChild(posItem('Master log file (IO reading)', r.master_log_file || '—'));
    g1.appendChild(posItem('Read position', r.read_master_log_pos ? num(r.read_master_log_pos) : '—'));
    src.appendChild(g1);
    wrap.appendChild(src);

    const rml = el('div', {cls:'dba-pos-section'});
    rml.appendChild(el('div', {text:'Relay master log (SQL thread)', cls:'dba-pos-head'}));
    const g2 = el('div', {cls:'dba-pos-grid'});
    g2.appendChild(posItem('Relay master log file (SQL applying)', r.relay_master_log_file || '—'));
    g2.appendChild(posItem('Exec position', r.exec_master_log_pos ? num(r.exec_master_log_pos) : '—'));
    rml.appendChild(g2);
    wrap.appendChild(rml);

    const ab = r.apply_backlog_bytes;
    let abText = '0 bytes — fully caught up';
    let abColor = OK;
    if (ab === null || ab === undefined) {
        abText = r.apply_backlog_same_file === false ? 'Different binlog file — SQL thread many files behind' : '—';
        abColor = WARN;
    } else if (ab > 100_000_000) { abText = `${num(ab)} bytes — critical`; abColor = CRIT; }
    else if (ab > 10_000_000)    { abText = `${num(ab)} bytes — warning`;  abColor = WARN; }
    else if (ab > 0)             { abText = `${num(ab)} bytes`; }

    const abRow = el('div', {cls:'dba-pos-backlog', style:`background:${ab===0||ab===null?'var(--dba-green-bg)':'var(--dba-amber-bg)'}`});
    abRow.appendChild(el('span', {text:'Apply backlog', style:`font-size:11px;color:${abColor};font-weight:600`}));
    abRow.appendChild(el('span', {text:abText, style:`font-size:11px;font-weight:600;color:${abColor}`}));
    wrap.appendChild(abRow);

    const rl = el('div', {cls:'dba-pos-section'});
    rl.appendChild(el('div', {text:'Local relay log', cls:'dba-pos-head'}));
    const g3 = el('div', {cls:'dba-pos-grid'});
    g3.appendChild(posItem('Relay log file', r.relay_log_file || '—'));
    g3.appendChild(posItem('Relay log position', r.relay_log_pos ? num(r.relay_log_pos) : '—'));
    rl.appendChild(g3);
    const relaySpace = r.relay_log_space;
    const rsRow = el('div', {cls:'dba-pos-full'});
    rsRow.appendChild(el('span', {text:'Relay log space used', style:'font-size:11px;color:var(--dba-text-3)'}));
    rsRow.appendChild(el('span', {
        text: relaySpace ? `${relaySpace} MB${relaySpace > 1024 ? ' — warn: >1 GB' : ''}` : '—',
        style:`font-size:11px;font-weight:500;color:${relaySpace > 1024 ? WARN : PRI}`}));
    rl.appendChild(rsRow);
    wrap.appendChild(rl);

    return wrap;
}
function posItem(label, value) {
    const d = el('div', {cls:'dba-pos-item'});
    d.appendChild(el('div', {text:label, cls:'dba-pos-lbl'}));
    d.appendChild(el('div', {text:value, cls:'dba-pos-val'}));
    return d;
}

// ── lag checklist (MySQL) ────────────────────────────────────────────
function mysqlLagChecklist(r) {
    const items = [
        {ok: r.apply_backlog_bytes === 0,
         title:'Apply backlog = 0',
         body:'SQL thread is fully caught up. If this grows: check CPU and disk I/O on this replica. Growing backlog with lag means SQL thread is the bottleneck.'},
        {ok: (r.relay_log_space||0) < 1024,
         title:`Relay log space: ${r.relay_log_space||0} MB`,
         body:'Growing relay log with lag = IO thread ahead, SQL thread bottlenecked. Warn >1 GB.'},
        {ok: !r.gtid_in_sync || r.gtid_in_sync,
         title:`GTID in-sync: ${r.gtid_in_sync ? 'Yes' : (r.gtid_in_sync === false ? 'No' : '—')}`,
         body:'Retrieved = Executed means no transaction gap. A divergence here even with lag=0 means a transaction is in transit. Verify before any failover.'},
        {ok: (parseInt(r.parallel_workers||0)) > 0,
         title:`Parallel workers: ${r.parallel_workers||0} (${r.parallel_type||'—'})`,
         body:'0 workers = single-threaded apply (bottleneck). LOGICAL_CLOCK mode allows transactions that overlapped on primary to apply in parallel — best throughput.'},
    ];
    const wrap = el('div', {style:'display:flex;flex-direction:column;gap:3px;margin-top:4px'});
    items.forEach(item => {
        const d = el('div', {cls:`dba-cli ${item.ok ? '' : 'dba-cli-warn'}`});
        d.appendChild(el('i', {cls:`ti ti-${item.ok?'check':'alert-triangle'}`,
            style:`font-size:12px;flex-shrink:0;margin-top:1px;color:${item.ok?OK:WARN}`}));
        const bd = el('div');
        bd.appendChild(el('strong', {text:item.title, style:`display:block;color:${item.ok?PRI:WARN};font-size:11px`}));
        bd.appendChild(el('span', {text:item.body, style:'font-size:10px;color:var(--dba-text-3)'}));
        d.appendChild(bd);
        wrap.appendChild(d);
    });
    return wrap;
}

// ── member table (MongoDB) — replaces the old stacked memberCard() ───
// Compact table row per member; a toggle reveals the same per-member
// diagnostic detail (heartbeat message, sync-source chain, member id)
// the old card always showed inline. All underlying data/thresholds are
// unchanged from the previous memberCard() implementation.
function memberTable(members, worstLag) {
    const wrap = el('div');
    const table = el('table', {cls:'table table-sm table-hover mb-0', style:'font-size:11px'});
    const thead = el('thead');
    thead.innerHTML = `<tr style="font-size:9px;text-transform:uppercase;letter-spacing:.04em;color:var(--dba-text-4)">
        <th>State</th><th>Name</th><th>Lag</th><th>Priority/Votes</th><th>Ping</th><th></th></tr>`;
    table.appendChild(thead);
    const tbody = el('tbody');

    members.forEach((m, i) => {
        const state = m.state || '';
        const isPri = state === 'PRIMARY';
        const isArb = state === 'ARBITER';
        const lag = m.lag_seconds;
        // ARBITER deliberately does NOT use MUTE (--dba-text-4) as a badge
        // foreground -- that token is calibrated for de-emphasized plain
        // text, not for text-on-tinted-background legibility, and reads
        // as washed-out at the 9-10px badge size. --dba-text-3 is the
        // same "neutral, not a health color" intent with real contrast.
        const stateColors = {PRIMARY:'var(--dba-blue)',SECONDARY:lag>=30?WARN:OK,ARBITER:'var(--dba-text-3)'};
        const stateBg     = {PRIMARY:'var(--dba-blue-bg)',SECONDARY:lag>=30?'var(--dba-amber-bg)':'var(--dba-green-bg)',ARBITER:'var(--dba-bg-hover)'};

        const row = el('tr', {cls:'dba-member-row', style: isPri ? 'background:var(--dba-blue-bg)' : (lag >= 30 ? 'background:var(--dba-amber-bg)' : '')});
        const stateTd = el('td');
        const badgeColor = stateColors[state] || 'var(--dba-text-3)';
        stateTd.appendChild(el('span', {text:state, style:
            `font-size:10px;padding:2px 8px;border-radius:4px;font-weight:600;background:${stateBg[state]||'var(--dba-bg-hover)'};color:${badgeColor};border:1px solid ${badgeColor}`}));
        row.appendChild(stateTd);

        const nameTd = el('td', {style:'font-family:monospace;font-weight:600;color:var(--dba-text-1)'});
        nameTd.textContent = m.name;
        if (m.is_self) nameTd.appendChild(el('span', {text:' this node', cls:'dba-tag', style:'margin-left:4px'}));
        if (m.hidden) nameTd.appendChild(el('span', {text:' hidden', cls:'dba-tag dba-tag-pu', style:'margin-left:4px'}));
        row.appendChild(nameTd);

        const lagTd = el('td');
        if (!isArb && !isPri && lag !== null && lag !== undefined) {
            lagTd.appendChild(el('span', {text:`${lag}s`, style:`color:${lag>=30?WARN:lag===0?OK:PRI};font-weight:500`}));
        } else {
            lagTd.textContent = '—';
        }
        row.appendChild(lagTd);

        const pvTd = el('td', {style:'color:var(--dba-text-4)'});
        const pv = [];
        if (m.priority !== null && m.priority !== undefined) pv.push(`${m.priority}${m.priority===0?' (never primary)':''}`);
        if (m.votes !== null && m.votes !== undefined) pv.push(`${m.votes}v${m.votes===0?' (non-voting)':''}`);
        pvTd.textContent = pv.join(' / ') || '—';
        row.appendChild(pvTd);

        const pingTd = el('td', {style:'color:var(--dba-text-4)'});
        pingTd.textContent = (m.ping_ms !== null && m.ping_ms !== undefined) ? `${m.ping_ms}ms` : '—';
        row.appendChild(pingTd);

        const toggleTd = el('td');
        const toggleBtn = el('button', {cls:'btn btn-sm btn-link p-0', style:'font-size:10px'});
        toggleBtn.textContent = 'Details';
        toggleTd.appendChild(toggleBtn);
        row.appendChild(toggleTd);
        tbody.appendChild(row);

        const detailRow = el('tr', {style:'display:none'});
        const detailTd = el('td', {cls:'dba-member-detail', style:'padding:8px 10px;background:var(--dba-bg-hover)'});
        detailTd.colSpan = 6;
        const detailParts = [];
        if (m.member_id !== null && m.member_id !== undefined) detailParts.push(`member id ${m.member_id}`);
        if (m.uptime_days) detailParts.push(`up ${m.uptime_days}d`);
        if (m.sync_source) {
            const chained = m.sync_source && worstLag && !m.sync_source.includes(worstLag.name || '');
            detailParts.push(`sync ← ${m.sync_source}${chained && !isPri ? ' (chained ⚠)' : ''}`);
        }
        if (m.heartbeat_msg) detailParts.push(`heartbeat: "${m.heartbeat_msg}"`);
        detailTd.appendChild(el('div', {text: detailParts.join(' · ') || 'No additional detail.', style:'font-size:10px;color:var(--dba-text-3)'}));
        if (!isArb && !isPri && lag >= 30) {
            const diag = el('div', {style:'margin-top:4px;font-size:10px;color:' + WARN});
            diag.textContent = `Lag ${lag}s. Check apply batch time, buffer fill, and WiredTiger cache — see Diagnostics tab.`;
            detailTd.appendChild(diag);
        }
        detailRow.appendChild(detailTd);
        tbody.appendChild(detailRow);

        toggleBtn.addEventListener('click', () => {
            const showing = detailRow.style.display !== 'none';
            detailRow.style.display = showing ? 'none' : 'table-row';
            toggleBtn.textContent = showing ? 'Details' : 'Hide';
        });
    });

    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
}

// ── lag checklist (MongoDB) ──────────────────────────────────────────
function mongoLagChecklist(r) {
    const wtWarn = (r.wt_cache_used_pct || 0) > 85;
    const items = [
        { warn: false,   n:'1', title:'Oplog window vs lag',
          body:`${r.oplog_window_hours||'—'}h window, ${r.rs_members?.find(m=>m.state==='SECONDARY')?.lag_seconds||0}s worst lag. If lag approaches the window, secondary needs full resync. Track the trend daily.` },
        { warn: (r.repl_buffer_used_pct||0) > 80, n:'2', title:'Replication buffer',
          body:`${r.repl_buffer_used_pct||0}% used. If buffer fills: secondaries can't drain oplog fast enough. Widen with replBatchLimitBytes or reduce write load.`,
          code:'db.serverStatus().repl.buffer' },
        { warn: (r.apply_avg_batch_ms||0) > 100, n:'3', title:'Apply throughput on secondary',
          body:`${r.apply_avg_batch_ms||0}ms avg batch time. If >100ms: disk I/O bottleneck on secondary. Run iostat -x 1 on that node.`,
          code:'metrics.repl.apply.batches' },
        { warn: (r.network_getmore_avg_ms||0) > 50, n:'4', title:'Network getmore time',
          body:`${r.network_getmore_avg_ms||0}ms avg. If rising: bandwidth or latency between primary and secondary.`,
          code:'repl.network.getmores' },
        { warn: wtWarn, n:'5', title:`WiredTiger cache: ${r.wt_cache_used_pct||'—'}%`,
          body:`${r.wt_pages_evicted||0} pages evicted. If cache reaches 95%, secondary replication slows. Increase wiredTigerCacheSizeGB.`,
          code:'wiredTiger.cache' },
        { warn: false, n:'6', title:'Write concern on primary',
          body:"If using w:majority, heavy writes block until secondaries acknowledge. Check db.serverStatus().repl.buffer on primary for sustained backpressure.",
          code:'db.serverStatus().repl.buffer' },
        { warn: r.rs_members?.some(m=>m.sync_source && m.state==='SECONDARY' && !m.is_self), n:'7',
          title:'Chained replication',
          body:"A secondary syncs from another secondary, not the primary. Its effective lag = source lag + own lag. Fix: rs.reconfig() to set settings.chainingAllowed: false.",
          code:'rs.reconfig()' },
    ];
    const wrap = el('div', {style:'display:flex;flex-direction:column;gap:3px;margin-top:4px'});
    items.forEach(item => {
        const d = el('div', {cls:`dba-cli ${item.warn ? 'dba-cli-warn' : ''}`});
        const left = el('div', {style:'display:flex;gap:8px;align-items:flex-start'});
        left.appendChild(el('span', {text:item.n, style:'font-family:monospace;font-size:10px;color:var(--dba-text-4);min-width:16px;flex-shrink:0;margin-top:2px'}));
        const bd = el('div');
        bd.appendChild(el('strong', {text:item.title, style:`display:block;font-size:11px;margin-bottom:2px;color:${item.warn?WARN:PRI}`}));
        bd.appendChild(el('span', {text:item.body, style:'font-size:10px;color:var(--dba-text-3)'}));
        if (item.code) {
            const c = el('code', {text:item.code, style:'display:block;margin-top:3px;font-size:10px;background:var(--dba-bg-hover);padding:1px 5px;border-radius:3px;color:var(--dba-blue)'});
            bd.appendChild(c);
        }
        left.appendChild(bd);
        d.appendChild(left);
        wrap.appendChild(d);
    });
    return wrap;
}

// ── collapsible section wrapper (item: organize long explanations) ──
function collapsibleSection(title, buildBodyFn, startOpen) {
    const wrap = el('div', {cls:'dba-collapse-sec', style:'margin-bottom:6px'});
    const header = el('button', {cls:'btn btn-sm w-100 d-flex justify-content-between align-items-center',
        style:'background:var(--dba-bg-hover);border:0.5px solid var(--dba-border);font-size:11px;padding:6px 10px'});
    header.appendChild(el('span', {text:title, style:'font-weight:600;color:var(--dba-text-2)'}));
    const chevron = el('i', {cls:`ti ti-chevron-${startOpen ? 'up' : 'down'}`, style:'font-size:12px'});
    header.appendChild(chevron);
    const body = el('div', {style:`padding:6px 2px;${startOpen ? '' : 'display:none'}`});
    body.appendChild(buildBodyFn());
    header.addEventListener('click', () => {
        const open = body.style.display !== 'none';
        body.style.display = open ? 'none' : 'block';
        chevron.className = `ti ti-chevron-${open ? 'down' : 'up'}`;
    });
    wrap.appendChild(header);
    wrap.appendChild(body);
    return wrap;
}

// ── KPI bar ──────────────────────────────────────────────────────────
function _updateKPIs() {
    const rows = Array.from(document.querySelectorAll('#repl-table-body tr[data-server-id]'));
    const counts = { total: rows.length, checked: 0, healthy: 0, warning: 0, critical: 0, failed: 0, not_checked: 0 };
    rows.forEach(row => {
        const id = parseInt(row.dataset.serverId, 10);
        const state = _replState[id];
        const health = classifyRowHealth(state ? state.result : null);
        counts[health]++;
        if (health !== 'not_checked') counts.checked++;
    });
    Object.keys(counts).forEach(key => {
        const val = document.getElementById(`repl-kpi-${key}-val`);
        if (val) val.textContent = String(counts[key]);
    });
}

// ── filters / search / sort ──────────────────────────────────────────
function _severityRank(health) {
    return { critical: 0, failed: 1, warning: 2, healthy: 3, not_checked: 4 }[health] ?? 5;
}

function applyReplicationFilters() {
    const search = (document.getElementById('repl-filter-search').value || '').toLowerCase().trim();
    const engine = document.getElementById('repl-filter-engine').value;
    const role = document.getElementById('repl-filter-role').value;
    const status = document.getElementById('repl-filter-status').value;
    const sortBy = document.getElementById('repl-filter-sort').value;

    const tbody = document.getElementById('repl-table-body');
    const rows = Array.from(tbody.querySelectorAll('tr[data-server-id]'));
    let visibleCount = 0;

    rows.forEach(row => {
        const id = parseInt(row.dataset.serverId, 10);
        const state = _replState[id];
        const health = classifyRowHealth(state ? state.result : null);

        let visible = true;
        if (search && !row.dataset.name.includes(search) && !row.dataset.host.includes(search)) visible = false;
        if (engine && row.dataset.engine !== engine) visible = false;
        if (role && row.dataset.role !== role) visible = false;
        if (status && health !== status) visible = false;

        row.style.display = visible ? '' : 'none';
        if (visible) visibleCount++;
    });

    // Sort: reorder the visible+hidden rows together so DOM order matches,
    // hidden rows don't matter for layout since display:none removes them
    // from flow, but keeping them in a stable, predictable order avoids
    // jumpy re-filtering later.
    const sorted = rows.slice().sort((a, b) => {
        if (sortBy === 'name') return a.dataset.name.localeCompare(b.dataset.name);
        if (sortBy === 'severity') {
            const ha = classifyRowHealth((_replState[parseInt(a.dataset.serverId,10)]||{}).result);
            const hb = classifyRowHealth((_replState[parseInt(b.dataset.serverId,10)]||{}).result);
            return _severityRank(ha) - _severityRank(hb);
        }
        if (sortBy === 'lag') {
            const la = (_replState[parseInt(a.dataset.serverId,10)]||{}).result?.lag_seconds ?? -1;
            const lb = (_replState[parseInt(b.dataset.serverId,10)]||{}).result?.lag_seconds ?? -1;
            return lb - la;
        }
        return 0;
    });
    sorted.forEach(row => tbody.appendChild(row));

    document.getElementById('repl-filter-count').textContent = `${visibleCount} of ${rows.length} shown`;
    const emptyEl = document.getElementById('repl-empty-filtered');
    const table = document.getElementById('repl-table');
    if (emptyEl && table) {
        emptyEl.style.display = visibleCount === 0 ? 'block' : 'none';
        table.style.display = visibleCount === 0 ? 'none' : '';
    }
}

function _wireFilterListeners() {
    ['repl-filter-search'].forEach(id => {
        const elNode = document.getElementById(id);
        if (elNode) elNode.addEventListener('input', applyReplicationFilters);
    });
    ['repl-filter-engine', 'repl-filter-role', 'repl-filter-status', 'repl-filter-sort'].forEach(id => {
        const elNode = document.getElementById(id);
        if (elNode) elNode.addEventListener('change', applyReplicationFilters);
    });
}

// ── drawer: tab building per engine/view ────────────────────────────
//
// engine is passed explicitly from the row's own static data-engine
// attribute (known before any check runs), never guessed from the
// result dict -- the backend response has no engine field of its own
// (same shape for MySQL/MariaDB/PostgreSQL's "primary"/"replica" views),
// and the API contract is not being changed to add one.
const DRAWER_TABS = ['overview', 'topology', 'metrics', 'diagnostics'];

function _makeTabPane(id, active) {
    return el('div', {cls:`tab-pane fade${active ? ' show active' : ''}`, style:'font-size:12px'});
}

function _buildDrawerTabs(container, tabContentContainer, tabs) {
    container.innerHTML = '';
    tabContentContainer.innerHTML = '';
    const present = DRAWER_TABS.filter(t => tabs[t]);
    present.forEach((key, i) => {
        const li = el('li', {cls:'nav-item'});
        const link = el('button', {cls:`nav-link${i===0?' active':''}`, style:'font-size:11px'});
        link.textContent = key.charAt(0).toUpperCase() + key.slice(1);
        link.type = 'button';
        link.dataset.bsToggle = 'tab';
        link.dataset.bsTarget = `#repl-tab-${key}`;
        li.appendChild(link);
        container.appendChild(li);

        const pane = _makeTabPane(`repl-tab-${key}`, i === 0);
        pane.id = `repl-tab-${key}`;
        pane.appendChild(tabs[key]());
        tabContentContainer.appendChild(pane);
    });
}

function openReplicationDrawer(serverId) {
    const row = document.getElementById(`repl-row-${serverId}`);
    if (!row) return;
    const state = _replState[serverId]; // may be undefined -- "not checked yet" is a real, valid drawer state

    document.getElementById('repl-drawer-title').textContent = row.querySelector('td:nth-child(2) div').textContent;
    document.getElementById('repl-drawer-subtitle').textContent = `${row.dataset.engine} · ${row.dataset.role} · ${row.dataset.project}`;

    const badge = document.getElementById('repl-drawer-status-badge');
    const health = classifyRowHealth(state ? state.result : null);
    // "not_checked" uses --dba-text-3, not MUTE (--dba-text-4) -- same
    // contrast reasoning as the member-table state badges above: MUTE is
    // calibrated for de-emphasized plain text, not a readable badge
    // foreground against a tinted background.
    const badgeStyle = {
        healthy: ['Healthy', 'rgba(63,185,80,.15)', OK],
        warning: ['Warning', 'rgba(227,179,65,.15)', WARN],
        critical: ['Critical', 'rgba(248,81,73,.15)', CRIT],
        failed: ['Failed', 'rgba(248,81,73,.15)', CRIT],
        not_checked: ['Not checked', 'var(--dba-bg-hover)', 'var(--dba-text-3)'],
    }[health];
    badge.textContent = badgeStyle[0];
    badge.style.background = badgeStyle[1];
    badge.style.color = badgeStyle[2];
    badge.style.border = `1px solid ${badgeStyle[2]}`;

    const retryBtn = document.getElementById('repl-drawer-retry-btn');
    if (!state) {
        document.getElementById('repl-drawer-timestamp').textContent = 'Never checked this session';
        document.getElementById('repl-drawer-timestamp').style.color = 'var(--dba-text-4)';
        retryBtn.innerHTML = '<i class="ti ti-player-play" aria-hidden="true"></i> Check now';
        retryBtn.onclick = () => checkReplication(serverId).then(() => openReplicationDrawer(serverId));

        const tabsContainer = document.getElementById('repl-drawer-tabs');
        const tabContent = document.getElementById('repl-drawer-tab-content');
        _buildDrawerTabs(tabsContainer, tabContent, {
            overview: () => el('div', {text: 'This server has not been checked yet in this session. Click "Check now" above to run a live replication check.', style:'font-size:12px;color:var(--dba-text-4);padding:8px 0'}),
        });

        const drawerEl = document.getElementById('repl-drawer');
        bootstrap.Offcanvas.getOrCreateInstance(drawerEl).show();
        return;
    }

    const r = state.result;
    const ageMs = Date.now() - state.checkedAt;
    const stale = ageMs > STALE_MS;
    const tsEl = document.getElementById('repl-drawer-timestamp');
    tsEl.textContent = `Checked ${new Date(state.checkedAt).toLocaleTimeString()}${stale ? ' — stale, consider re-checking' : ''}`;
    tsEl.style.color = stale ? WARN : 'var(--dba-text-4)';

    retryBtn.innerHTML = '<i class="ti ti-refresh" aria-hidden="true"></i> Retry';
    retryBtn.onclick = () => checkReplication(serverId).then(() => openReplicationDrawer(serverId));

    const tabsContainer = document.getElementById('repl-drawer-tabs');
    const tabContent = document.getElementById('repl-drawer-tab-content');

    if (!r.connected) {
        _buildDrawerTabs(tabsContainer, tabContent, {
            overview: () => _renderFailurePane(r),
        });
    } else if (r.view === 'primary' || r.view === 'replica') {
        if (row.dataset.engine === 'postgresql') {
            _buildDrawerTabs(tabsContainer, tabContent, _postgresqlTabs(r));
        } else {
            _buildDrawerTabs(tabsContainer, tabContent, _mysqlTabs(r));
        }
    } else if (r.view === 'replicaset') {
        _buildDrawerTabs(tabsContainer, tabContent, _mongoTabs(r));
    } else {
        _buildDrawerTabs(tabsContainer, tabContent, {
            overview: () => el('div', {text: r.message || 'No data.', style:'color:var(--dba-text-4);padding:8px 0'}),
        });
    }

    const drawerEl = document.getElementById('repl-drawer');
    const instance = bootstrap.Offcanvas.getOrCreateInstance(drawerEl);
    instance.show();
}

function _renderFailurePane(r) {
    const wrap = el('div');
    const cat = categorizeReplicationError(r.message);
    wrap.appendChild(el('div', {text: cat.label, style:`font-size:14px;font-weight:600;color:${CRIT};margin-bottom:6px`}));
    wrap.appendChild(collapsibleSection('Technical detail', () =>
        el('div', {text: r.message || 'No further detail.', style:'font-size:11px;font-family:monospace;color:var(--dba-text-3);word-break:break-word'})
    , false));
    return wrap;
}

// ── MySQL/MariaDB tab builders ───────────────────────────────────────
function _mysqlTabs(r) {
    if (r.view === 'primary') return _mysqlPrimaryTabs(r);
    return _mysqlReplicaTabs(r);
}

function _mysqlReplicaTabs(r) {
    return {
        overview: () => {
            const wrap = el('div');
            wrap.appendChild(sec('git-branch', 'Replication threads'));
            wrap.appendChild(hrow('Source host',
                rv(`${r.source_host||'—'}${r.source_port?':'+r.source_port:''}`, 'var(--dba-blue)'),
                {title:'Master_Host / Master_Port', body:'The MySQL primary this replica replicates from. If IO thread stops: check network, firewall, and REPLICATION SLAVE privilege on the replication user.'}));
            const lagSec = r.lag_seconds;
            wrap.appendChild(hrow('Seconds behind source',
                rv(lagSec !== null && lagSec !== undefined ? `${lagSec}s` : '—', lagSec!==null?lagColor(lagSec):WARN),
                {title:'Seconds_Behind_Master', body:'Estimated lag. Can show 0 while a large transaction is still applying — never fully reliable. Use apply backlog for accuracy.',
                 thresh:'0–5s healthy · Warn 30s · Critical 300s', threshColor: lagSec>=300?'dn':lagSec>=30?'wn':'ok',
                 src:'SHOW REPLICA STATUS'}));
            wrap.appendChild(hrow('IO thread',
                rv(r.io_running||'—', r.io_running==='Yes'?OK:CRIT),
                {title:'Replica_IO_Running', body:'Reads binlog events from primary and writes to local relay log. If No: check Last_IO_Error for the exact cause.', thresh:r.io_running==='Yes'?'✓ Running':'🔴 Stopped — check Last_IO_Error', threshColor:r.io_running==='Yes'?'ok':'dn'}));
            wrap.appendChild(hrow('SQL thread',
                rv(r.sql_running||'—', r.sql_running==='Yes'?OK:CRIT),
                {title:'Replica_SQL_Running', body:'Reads relay log and applies events to the local database. If No: check Last_SQL_Error. Common: duplicate key, row not found, DDL mismatch.', thresh:r.sql_running==='Yes'?'✓ Running':'🔴 Stopped — check Last_SQL_Error', threshColor:r.sql_running==='Yes'?'ok':'dn'}));
            if (r.last_io_error || r.last_sql_error) {
                wrap.appendChild(sec('alert-circle', 'Errors'));
                if (r.last_io_error)  wrap.appendChild(hrow('Last IO error',  rv(r.last_io_error,  CRIT)));
                if (r.last_sql_error) wrap.appendChild(hrow('Last SQL error', rv(r.last_sql_error, CRIT)));
            }
            return wrap;
        },
        topology: () => {
            const wrap = el('div');
            wrap.appendChild(sec('git-branch', 'Source'));
            wrap.appendChild(hrow('Source host', rv(`${r.source_host||'—'}${r.source_port?':'+r.source_port:''}`, 'var(--dba-blue)')));
            if (r.channel) wrap.appendChild(hrow('Channel', rv(r.channel), {title:'Channel_Name', body:'Multi-source replication channel. Named channels = this replica pulls from multiple primaries simultaneously.'}));
            return wrap;
        },
        metrics: () => {
            const wrap = el('div');
            wrap.appendChild(sec('map-pin', 'Binlog positions (read vs applied)'));
            wrap.appendChild(posBlock(r));
            wrap.appendChild(sec('tag', 'GTID consistency'));
            wrap.appendChild(hrow('GTID mode', rv(r.gtid_mode||'—'),
                {title:'gtid_mode', body:'When ON each transaction has a unique global ID. Enables safer failover and parallel replication.', src:'SHOW VARIABLES LIKE \'gtid_mode\''}));
            if (r.retrieved_gtid_set !== null && r.retrieved_gtid_set !== undefined) {
                wrap.appendChild(hrow('Retrieved GTID set', rv(r.retrieved_gtid_set, 'var(--dba-text-3)'),
                    {title:'Retrieved_Gtid_Set', body:'GTIDs received by the IO thread and stored in relay log. In transit — received but may not yet be applied by SQL thread.'}));
                wrap.appendChild(hrow('Executed GTID set', rv(r.executed_gtid_set || '—', 'var(--dba-text-3)'),
                    {title:'Executed_Gtid_Set', body:'GTIDs fully applied to this replica. If behind Retrieved set: SQL thread has a backlog. Identical sets = fully in sync.'}));
                const gs = r.gtid_in_sync;
                wrap.appendChild(hrow('GTID in-sync', rv(gs===true?'Yes — sets identical':gs===false?'No — gap detected':'—', gs===true?OK:gs===false?CRIT:MUTE),
                    {title:'GTID convergence', body:'Retrieved = Executed means no transaction gap. Critical to verify before any failover.', thresh:gs===true?'✓ Safe to promote':'🔴 Do not promote — gap exists', threshColor:gs===true?'ok':'dn'}));
            }
            wrap.appendChild(sec('cpu', 'Parallel replication'));
            const pw = r.parallel_workers;
            wrap.appendChild(hrow('Workers', rv(pw !== null ? String(pw) : '—', pw > 0 ? OK : WARN),
                {title:'slave_parallel_workers', body:'Parallel SQL threads applying transactions. 0 = single-threaded (bottleneck). Increase to 8–16 if lag appears under heavy write load.',
                 thresh:pw>0?`✓ ${pw} workers active`:'⚠ 0 = single-threaded — consider increasing', threshColor:pw>0?'ok':'wn'}));
            wrap.appendChild(hrow('Apply mode', rv(r.parallel_type||'—'),
                {title:'slave_parallel_type', body:'LOGICAL_CLOCK: transactions that overlapped on primary apply in parallel — best throughput. DATABASE: parallelises only across different schemas.', thresh:r.parallel_type==='LOGICAL_CLOCK'?'✓ LOGICAL_CLOCK optimal':'ⓘ DATABASE = limited parallelism', threshColor:r.parallel_type==='LOGICAL_CLOCK'?'ok':'wn'}));
            if (r.worker_util_pct !== null && r.worker_util_pct !== undefined) {
                const wc = r.worker_util_pct > 90 ? CRIT : r.worker_util_pct > 70 ? WARN : OK;
                wrap.appendChild(progRow('Worker utilisation', r.worker_util_pct, wc, `${r.worker_util_pct}%`,
                    {title:'Worker utilisation', body:'% of parallel workers actively applying. Low% + growing lag = large serial transactions starving workers. High% + growing lag = add more workers or check disk I/O.', thresh:r.worker_util_pct>90?'🔴 Saturated':r.worker_util_pct>70?'⚠ High':'✓ Headroom available', threshColor:r.worker_util_pct>90?'dn':r.worker_util_pct>70?'wn':'ok'}));
            }
            if (r.binlog_events_applied) {
                wrap.appendChild(hrow('Binlog events applied', rv(num(r.binlog_events_applied)),
                    {title:'Total events applied', body:'Binlog events applied since replica started. Useful for estimating apply throughput.'}));
            }
            wrap.appendChild(hrow('Retried transactions', rv(String(r.retried_transactions||0), r.retried_transactions>100?WARN:MUTE),
                {title:'Slave_retried_transactions', body:'Transactions re-tried due to deadlocks during apply. Small count normal. Rapidly growing = conflicts between replication apply and local reads.', thresh:'Under 100 lifetime is normal', threshColor:'ok'}));
            return wrap;
        },
        diagnostics: () => {
            const wrap = el('div');
            wrap.appendChild(sec('shield', 'Safety flags'));
            const ro = r.read_only; const sro = r.super_read_only;
            wrap.appendChild(hrow('read_only', rv(ro||'—', ro==='ON'?OK:CRIT),
                {title:'read_only', body:'When ON, non-SUPER users cannot write to this replica. If OFF: application writes can bypass replication causing silent data divergence.', thresh:ro==='ON'?'✓ Protected':'🔴 OFF = data drift risk — must be ON', threshColor:ro==='ON'?'ok':'dn'}));
            wrap.appendChild(hrow('super_read_only', rv(sro||'—', sro==='ON'?OK:sro==='OFF'?WARN:MUTE),
                {title:'super_read_only', body:'Extends read_only to block even SUPER users. Strongest protection. When ON only replication threads can write.', thresh:sro==='ON'?'✓ Strongest guard':'⚠ OFF = SUPER users can still write', threshColor:sro==='ON'?'ok':'wn'}));
            const sd = r.sql_delay;
            wrap.appendChild(hrow('SQL delay (intentional)', rv(sd ? `${sd}s` : '0s — none', sd > 0 ? 'var(--dba-blue)' : MUTE),
                {title:'SQL_Delay', body:'Seconds the SQL thread intentionally waits before applying. Used for delayed replicas — gives recovery window if someone drops a table.'}));
            const sse = r.slave_skip_errors;
            wrap.appendChild(hrow('slave_skip_errors', rv(sse && sse !== 'OFF' ? sse : 'OFF — none suppressed', sse && sse !== 'OFF' ? CRIT : OK),
                {title:'slave_skip_errors', body:'Error codes silently ignored by the SQL thread. OFF is the only safe value. Any other value means the replica is skipping errors and has silently diverged.', thresh:sse&&sse!=='OFF'?`🔴 Suppressing errors — replica may be diverged`:'✓ OFF = all errors surfaced', threshColor:sse&&sse!=='OFF'?'dn':'ok'}));
            const sc = r.sql_skip_counter;
            wrap.appendChild(hrow('SQL skip counter', rv(sc > 0 ? String(sc) : '0 — none skipped', sc > 0 ? CRIT : OK),
                {title:'SQL_Slave_Skip_Counter', body:'Non-zero = someone ran SET GLOBAL SQL_SLAVE_SKIP_COUNTER to skip a transaction. This permanently creates a data gap.', thresh:sc>0?'🔴 Permanent data gap created — investigate':'✓ No skips', threshColor:sc>0?'dn':'ok'}));
            wrap.appendChild(sec('list-check', 'Lag diagnostics'));
            wrap.appendChild(collapsibleSection('Troubleshooting checklist', () => mysqlLagChecklist(r), true));
            return wrap;
        },
    };
}

function _mysqlPrimaryTabs(r) {
    return {
        overview: () => {
            const wrap = el('div');
            wrap.appendChild(sec('git-branch', 'Primary — binlog status'));
            wrap.appendChild(hrow('Binlog file', rv(r.binlog_file||'—')));
            wrap.appendChild(hrow('Binlog position', rv(r.binlog_position ? num(r.binlog_position) : '—')));
            wrap.appendChild(hrow('Connected replicas', rv(String((r.connected_replicas||[]).length))));
            return wrap;
        },
        topology: () => {
            const wrap = el('div');
            const connected = r.connected_replicas || [];
            wrap.appendChild(sec('users', `Connected replicas (${connected.length})`));
            if (!connected.length) {
                wrap.appendChild(el('div', {text:'No replicas currently connected.', style:'font-size:12px;color:var(--dba-text-4);padding:4px 8px'}));
            } else {
                connected.forEach(rep => {
                    const row = el('div', {cls:'dba-hrow'});
                    row.appendChild(el('span', {text:`${rep.host}:${rep.port||'—'}`, style:'font-size:12px;font-family:monospace;color:var(--dba-text-1)'}));
                    row.appendChild(el('span', {text:`server_id: ${rep.server_id||'—'}`, style:'font-size:11px;color:var(--dba-text-4)'}));
                    wrap.appendChild(row);
                });
            }
            return wrap;
        },
        metrics: () => {
            const wrap = el('div');
            (r.extras||[]).forEach(e => wrap.appendChild(hrow(e.label, rv(e.value, e.warn ? WARN : PRI))));
            return wrap;
        },
        diagnostics: () => el('div', {text:'A primary’s own health is reflected by its replicas — see the Topology tab for each replica’s connection state.', style:'font-size:11px;color:var(--dba-text-4);padding:8px 0'}),
    };
}

// ── PostgreSQL tab builders (never rendered via the MySQL path — the
// two engines never share a `view` meaning by accident of matching
// string, even though both use "primary"/"replica" view values) ──────
function _postgresqlTabs(r) {
    if (r.view === 'primary') return _postgresqlPrimaryTabs(r);
    return _postgresqlReplicaTabs(r);
}

function _postgresqlPrimaryTabs(r) {
    return {
        overview: () => {
            const wrap = el('div');
            wrap.appendChild(sec('git-branch', 'Primary — connected replicas'));
            wrap.appendChild(hrow('Connected replicas', rv(String((r.connected_replicas||[]).length))));
            return wrap;
        },
        topology: () => {
            const wrap = el('div');
            const connected = r.connected_replicas || [];
            wrap.appendChild(sec('users', `Connected replicas (${connected.length})`));
            if (!connected.length) {
                wrap.appendChild(el('div', {text:'No replicas currently connected.', style:'font-size:12px;color:var(--dba-text-4);padding:4px 8px'}));
            } else {
                connected.forEach(rep => {
                    const row = el('div', {cls:'dba-hrow'});
                    row.appendChild(el('span', {text:rep.host||'—', style:'font-size:12px;font-family:monospace;color:var(--dba-text-1)'}));
                    row.appendChild(el('span', {text:`${rep.state||'—'}${rep.lag_seconds!==null&&rep.lag_seconds!==undefined?' · '+rep.lag_seconds+'s':''}`, style:`font-size:11px;color:${rep.lag_seconds>=30?WARN:'var(--dba-text-4)'}`}));
                    wrap.appendChild(row);
                });
            }
            return wrap;
        },
        metrics: () => {
            const wrap = el('div');
            (r.extras||[]).forEach(e => wrap.appendChild(hrow(e.label, rv(e.value, e.warn ? WARN : PRI))));
            return wrap;
        },
        diagnostics: () => {
            const wrap = el('div');
            const inactiveSlots = (r.extras || []).filter(e => e.label.startsWith('Slot ') && e.warn);
            if (inactiveSlots.length) {
                wrap.appendChild(sec('alert-circle', 'Inactive replication slots'));
                inactiveSlots.forEach(e => wrap.appendChild(hrow(e.label, rv(e.value, WARN))));
            } else {
                wrap.appendChild(el('div', {text:'No inactive replication slots.', style:'font-size:11px;color:var(--dba-text-4);padding:8px 0'}));
            }
            return wrap;
        },
    };
}

function _postgresqlReplicaTabs(r) {
    return {
        overview: () => {
            const wrap = el('div');
            const lag = r.lag_seconds;
            wrap.appendChild(sec('git-branch', 'Standby status'));
            wrap.appendChild(hrow('Replay lag', rv(lag !== null && lag !== undefined ? `${lag}s` : '—', lag!==null?lagColor(lag):WARN),
                {title:'pg_last_xact_replay_timestamp', body:'Seconds since the last transaction was replayed on this standby.', thresh:'0–5s healthy · Warn 30s · Critical 300s', threshColor: lag>=300?'dn':lag>=30?'wn':'ok'}));
            return wrap;
        },
        topology: () => el('div', {text:'PostgreSQL standby topology is reflected from the primary’s own view (see that server’s Topology tab).', style:'font-size:11px;color:var(--dba-text-4);padding:8px 0'}),
        metrics: () => {
            const wrap = el('div');
            (r.extras||[]).forEach(e => wrap.appendChild(hrow(e.label, rv(e.value, e.warn ? WARN : PRI))));
            return wrap;
        },
        diagnostics: () => el('div', {text: r.message && r.message !== 'Reachable' ? r.message : 'No standby-specific issues detected.', style:'font-size:11px;color:var(--dba-text-4);padding:8px 0'}),
    };
}

// ── MongoDB tab builders ─────────────────────────────────────────────
function _mongoTabs(r) {
    const worstLag = Math.max(0, ...(r.rs_members||[]).filter(m=>m.state==='SECONDARY'&&m.lag_seconds!==null).map(m=>m.lag_seconds));
    return {
        overview: () => {
            const wrap = el('div');
            wrap.appendChild(sec('heart-rate-monitor', 'Oplog health'));
            const wHours = r.oplog_window_hours;
            wrap.appendChild(kpiGrid([
                { label:'Oplog window', value: wHours!==null?`${wHours} h`:'—',
                  color: wHours<4?CRIT:wHours<24?WARN:OK, sub:'warn <24h',
                  panel:{title:'Oplog window', body:'How far back the oplog reaches. If a secondary is offline longer than this, it cannot catch up and needs a full resync (hours of downtime). Most important MongoDB replication metric.', thresh:wHours<4?'🔴 Critical — resync imminent':wHours<24?'⚠ Warn — increase oplog size':'✓ Healthy', threshColor:wHours<4?'dn':wHours<24?'wn':'ok', src:'local.oplog.rs first/last ts diff'}},
                { label:'Worst lag', value: worstLag !== null ? `${worstLag}s` : '—',
                  color: lagColor(worstLag), sub:`across ${(r.rs_members||[]).filter(m=>m.state==='SECONDARY').length} secondaries`,
                  panel:{title:'Replication lag', body:'primary.optimeDate − member.optimeDate in seconds. Growing lag + shrinking oplog window = approaching forced resync.', thresh:worstLag>=300?'🔴 Critical':worstLag>=30?'⚠ Warning':'✓ Healthy', threshColor:worstLag>=300?'dn':worstLag>=30?'wn':'ok', src:'replSetGetStatus.members[].optimeDate'}},
                { label:'Oplog used', value: r.oplog_used_pct!==null?`${r.oplog_used_pct}%`:'—',
                  sub: r.oplog_used_mb ? `${num(r.oplog_used_mb)} / ${num(r.oplog_max_mb)} MB` : '—',
                  panel:{title:'Oplog fill level', body:'When full, oldest entries are overwritten shrinking the window. If fill % is growing fast, increase with replSetResizeOplog.', src:'local.db.runCommand({collStats:"oplog.rs"})'}},
                { label:'Oplog write rate', value: r.oplog_rate_ops!==null?`${num(r.oplog_rate_ops)} ops/s`:'—',
                  sub:'primary write throughput',
                  panel:{title:'Oplog throughput', body:'Ops/sec written to primary oplog. High rate means secondaries must apply fast. If rate > secondary apply capacity, lag is inevitable.', src:'db.serverStatus().opcounters / uptime'}},
            ], 2));
            return wrap;
        },
        topology: () => {
            const wrap = el('div');
            wrap.appendChild(sec('users', `Replica set members (${(r.rs_members||[]).length})`));
            wrap.appendChild(memberTable(r.rs_members||[], (r.rs_members||[]).find(m=>m.name && worstLag && m.lag_seconds===worstLag)));
            return wrap;
        },
        metrics: () => {
            const wrap = el('div');
            wrap.appendChild(sec('database-import', 'Replication buffer'));
            wrap.appendChild(hrow('Buffer size (max)', rv(r.repl_buffer_size_mb!==null?`${r.repl_buffer_size_mb} MB`:'—'),
                {title:'repl.buffer.sizeBytes', body:'Maximum bytes the replication buffer can hold. If buffer fills, secondaries block waiting to drain it — lag spikes. Increase with replBatchLimitBytes.', src:'db.serverStatus().repl.buffer.sizeBytes'}));
            wrap.appendChild(hrow('Buffered ops (count)', rv(r.repl_buffer_count!==null?num(r.repl_buffer_count):'—'),
                {title:'repl.buffer.count', body:'Oplog entries in buffer waiting to be applied. A spike means secondaries are temporarily slower than the primary is writing.', src:'db.serverStatus().repl.buffer.count'}));
            if (r.repl_buffer_used_pct !== null && r.repl_buffer_used_pct !== undefined) {
                const bc = r.repl_buffer_used_pct > 80 ? CRIT : r.repl_buffer_used_pct > 50 ? WARN : OK;
                wrap.appendChild(progRow('Buffer fill', r.repl_buffer_used_pct, bc, `${r.repl_buffer_used_pct}%`,
                    {title:'Buffer fill %', body:'Under 50% = healthy. Over 80% = risk. 100% = replication stalls until buffer drains.', thresh:r.repl_buffer_used_pct>80?'🔴 Near full':r.repl_buffer_used_pct>50?'⚠ Filling':'✓ Healthy', threshColor:r.repl_buffer_used_pct>80?'dn':r.repl_buffer_used_pct>50?'wn':'ok'}));
            }
            wrap.appendChild(sec('settings', 'Replication executor'));
            wrap.appendChild(kpiGrid([
                { label:'Queued work items', value:r.executor_queued!==null?String(r.executor_queued):'—',
                  panel:{title:'repl.executor.queues', body:'Tasks queued in the replication executor thread pool. Small values normal. Sustained high queue = threads blocked on I/O or locks.', src:'db.serverStatus().repl.executor'}},
                { label:'Unsignaled events', value:r.executor_unsignaled!==null?String(r.executor_unsignaled):'—',
                  color:r.executor_unsignaled>0?WARN:OK,
                  panel:{title:'repl.executor.unsignaledEvents', body:'Events waiting for a signal. Non-zero under sustained load = replication threads experiencing backpressure. Run db.currentOp() to see what is blocking.', thresh:r.executor_unsignaled>0?'⚠ Backpressure detected':'✓ No backpressure', threshColor:r.executor_unsignaled>0?'wn':'ok'}},
            ], 2));
            wrap.appendChild(sec('network', 'Network delay'));
            wrap.appendChild(kpiGrid([
                { label:'Bytes received (total)', value:r.network_bytes_total!==null?fmtBytes(r.network_bytes_total):'—',
                  sub:'repl.network.bytes',
                  panel:{title:'repl.network.bytes', body:'Total bytes secondaries received from primary via oplog replication. Sudden drop in the rate of increase indicates a network issue.', src:'db.serverStatus().repl.network.bytes'}},
                { label:'Oplog getmores', value:r.network_getmores_num!==null?num(r.network_getmores_num):'—',
                  sub:'repl.network.getmores',
                  panel:{title:'repl.network.getmores.num', body:'Number of getMore calls secondaries made to pull oplog batches. More calls with smaller bytes/call = network latency causing smaller batches.', src:'db.serverStatus().repl.network.getmores'}},
            ], 2));
            const gma = r.network_getmore_avg_ms;
            wrap.appendChild(hrow('Avg getmore time', rv(gma!==null?`${gma}ms`:'—', gma>200?CRIT:gma>50?WARN:OK),
                {title:'Avg getmore latency', body:'totalMillis / num. Rising = network latency or bandwidth saturation between primary and secondaries. Verify with ping and iftop.', thresh:gma>200?'🔴 Critical':gma>50?'⚠ Warning':'✓ Under 10ms healthy', threshColor:gma>200?'dn':gma>50?'wn':'ok'}));
            wrap.appendChild(sec('trending-up', 'Replication apply rate'));
            wrap.appendChild(kpiGrid([
                { label:'Batches applied', value:r.apply_batches_num!==null?num(r.apply_batches_num):'—',
                  sub:'apply.batches.num',
                  panel:{title:'metrics.repl.apply.batches.num', body:'Total apply batches processed. One batch = multiple oplog entries applied atomically.', src:'db.serverStatus().metrics.repl.apply.batches'}},
                { label:'Ops per batch', value:r.apply_ops_per_batch!==null?`~${num(r.apply_ops_per_batch)}`:'—',
                  panel:{title:'Average batch size', body:'Larger batches = more efficient apply. Very small batches (<10) with high lag = bottlenecked on commit overhead rather than I/O.'}},
                { label:'Avg batch time', value:r.apply_avg_batch_ms!==null?`${r.apply_avg_batch_ms}ms`:'—',
                  color:r.apply_avg_batch_ms>100?CRIT:r.apply_avg_batch_ms>50?WARN:OK,
                  sub:'warn >100ms',
                  panel:{title:'apply.batches totalMillis / num', body:'Time to apply one batch on secondaries. Rising above 100ms = disk I/O bottleneck on secondary. Run iostat -x 1 on that node.', thresh:r.apply_avg_batch_ms>100?'🔴 Disk I/O bottleneck':r.apply_avg_batch_ms>50?'⚠ Elevated':'✓ Healthy', threshColor:r.apply_avg_batch_ms>100?'dn':r.apply_avg_batch_ms>50?'wn':'ok'}},
            ], 3));
            wrap.appendChild(sec('database', 'WiredTiger cache'));
            const wtp = r.wt_cache_used_pct;
            if (wtp !== null && wtp !== undefined) {
                const wc = wtp > 95 ? CRIT : wtp > 85 ? WARN : OK;
                wrap.appendChild(progRow('Cache used', wtp, wc, `${wtp}%`,
                    {title:'WiredTiger cache fill', body:'When cache fills, WiredTiger evicts pages to disk — increasing I/O during replication apply, causing lag. Fix: increase wiredTigerCacheSizeGB in mongod.conf (max ~60% of total RAM).', thresh:wtp>95?'🔴 Critical — evictions spiking':wtp>85?'⚠ Approaching pressure (95%)':'✓ Healthy', threshColor:wtp>95?'dn':wtp>85?'wn':'ok', src:'db.serverStatus().wiredTiger.cache'}));
            }
            wrap.appendChild(kpiGrid([
                { label:'Bytes in cache', value:r.wt_cache_used_gb!==null?`${r.wt_cache_used_gb} GB`:'—',
                  panel:{title:'cache bytes currently in cache', body:'Actual data in RAM. Source: wiredTiger.cache["bytes currently in the cache"].'}},
                { label:'Max configured', value:r.wt_cache_max_gb!==null?`${r.wt_cache_max_gb} GB`:'—',
                  panel:{title:'maximum bytes configured', body:'Set via wiredTigerCacheSizeGB. Default = 50% of RAM minus 1GB. Recommend 60% of RAM for DB-dedicated servers.'}},
                { label:'Pages evicted', value:r.wt_pages_evicted!==null?num(r.wt_pages_evicted):'—',
                  color:r.wt_pages_evicted>0?WARN:OK,
                  sub:'warn >0 under load',
                  panel:{title:'Eviction count', body:'Pages forced from RAM to disk. Evictions under heavy load = memory pressure. High eviction rate during replication apply = I/O amplification = lag increase.', thresh:r.wt_pages_evicted>0?'⚠ Evictions active — monitor':'✓ No evictions', threshColor:r.wt_pages_evicted>0?'wn':'ok'}},
                { label:'Dirty pages %', value:r.wt_dirty_pct!==null?`${r.wt_dirty_pct}%`:'—',
                  color:r.wt_dirty_pct>20?CRIT:r.wt_dirty_pct>5?WARN:OK,
                  sub:'warn >5%',
                  panel:{title:'Dirty bytes ratio', body:'Modified pages not yet written to disk. Over 5% = checkpoint pressure. Over 20% = WiredTiger starts aggressive eviction impacting all operations including replication apply.', thresh:r.wt_dirty_pct>20?'🔴 Aggressive eviction mode':r.wt_dirty_pct>5?'⚠ Checkpoint pressure':'✓ Healthy', threshColor:r.wt_dirty_pct>20?'dn':r.wt_dirty_pct>5?'wn':'ok'}},
            ], 2));
            return wrap;
        },
        diagnostics: () => {
            const wrap = el('div');
            wrap.appendChild(sec('list-check', 'Lag increase — what to check'));
            wrap.appendChild(collapsibleSection('Troubleshooting checklist', () => mongoLagChecklist(r), true));
            return wrap;
        },
    };
}

// ── init ─────────────────────────────────────────────────────────────
if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => {
        _wireFilterListeners();
        applyReplicationFilters();
        _updateKPIs();
    });
}

// Exposes the pure, DOM-independent functions to Node for direct unit
// testing (tests/js/test_replication_logic.js) without duplicating this
// logic into a second copy that could drift from the real one. Inert in
// the browser -- `module` is undefined there, so this block never runs.
if (typeof module !== 'undefined' && module.exports) {
    module.exports = { classifyRowHealth, categorizeReplicationError, _severityRank };
}
