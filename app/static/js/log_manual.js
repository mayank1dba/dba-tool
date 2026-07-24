/**
 * Log Insight Manually — frontend JS
 *
 * 3 pages, switched via lmShowPage() (no Flask routes involved):
 *   main    — server picker / file picker / options (unchanged from before)
 *   results — summary chips + 6 tabs (findings/queries/top-individual/timeline/indexes/patterns)
 *   all     — every individual slow-query log entry, server-paginated via /api/individual
 */

let lmServers   = [];
let lmSelected  = { server_id: null, server_name: null, engine: null, filename: null };
let lmCurrentJobId = null;
let lmPollTimer = null;
let lmEngFilter = '';

let lmResultData = null;       // full /api/results (or /api/latest) payload
let lmPatterns   = [];         // data.top_queries, each tagged with _idx
let lmTopIndividual = [];      // data.top_individual_queries, each tagged with _idx

// Slow-queries (patterns) tab state — all client-side, ≤100 rows total
let lmPatSort   = 'total_desc';
let lmPatPage   = 1;
let lmPatPageSize = 25;

// Page 3 (all individual queries) state — server-side via /api/individual
let lmAllFilters = { op:'', ns:'', idx:'', dur:'0', sort:'duration_desc', search:'' };
let lmAllPage     = 1;
let lmAllPageSize = 25;
let lmAllPageRows = [];        // current page's rows, for the detail panel lookup
let lmAllTotal    = 0;

// ── init ──────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
    lmLoadServers();
    lmOpenJobFromUrl();
});

// If arriving via a completion-notification "View results" link (?job=<id>),
// open that specific report directly instead of showing the picker.
function lmOpenJobFromUrl() {
    const jobId = new URLSearchParams(window.location.search).get('job');
    if (jobId) lmOpenHistoryReport(jobId);
}

function lmLoadServers() {
    fetch('/log-manual/api/servers')
        .then(r => r.json())
        .then(data => { lmServers = data; lmRenderServerList(data); })
        .catch(() => {
            document.getElementById('lm-server-list').innerHTML =
                '<div style="font-size:12px;color:var(--dba-text-4)">Could not load servers.</div>';
        });
}

// ── recent diagnostic history for the selected server ─────────────────────
// Reports already live on disk (logs/.meta/*) once run. Rather than jumping
// straight to a result on page load, selecting a server shows every report
// run for it in the last 7 days as a clickable list — you choose which one
// (if any) to open.
function lmLoadHistory(serverId, serverName) {
    const section = document.getElementById('lm-history-section');
    const nameEl  = document.getElementById('lm-history-server-name');
    const listEl  = document.getElementById('lm-history-list');
    if (!section) return;
    section.style.display = 'block';
    if (nameEl) nameEl.textContent = serverName;
    listEl.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">Loading…</div>';

    fetch(`/log-manual/api/history/${serverId}`)
        .then(r => r.json())
        .then(reports => lmRenderHistory(reports))
        .catch(() => {
            listEl.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">Could not load history.</div>';
        });
}

function lmRenderHistory(reports) {
    const listEl = document.getElementById('lm-history-list');
    if (!listEl) return;
    if (!reports.length) {
        listEl.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">No diagnostics run for this server in the last 7 days.</div>';
        return;
    }
    listEl.innerHTML = reports.map(r => {
        const collscanBadge = r.collscans > 0
            ? `<span class="badge bg-danger" style="font-size:9px">${lmN(r.collscans)} COLLSCAN</span>` : '';
        return `<div class="lm-file-item" onclick="lmOpenHistoryReport('${r.job_id}')" style="margin-bottom:6px">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
                <span style="font-size:12px;font-weight:500;color:var(--dba-text-1)">${r.filename||'—'}</span>
                <span style="display:flex;align-items:center;gap:6px">
                    <span class="badge bg-secondary" style="font-size:9px">threshold ${lmN(r.threshold_ms)}ms</span>
                    ${collscanBadge}
                    <span style="font-size:11px;color:var(--dba-blue)">View report →</span>
                </span>
            </div>
            <div style="font-size:10px;color:var(--dba-text-4);margin-top:2px">
                ${lmN(r.total_slow_ops)} slow queries · worst ${lmMs(r.p99_ms)} · generated ${lmFormatTs(r.generated_at)}
            </div>
        </div>`;
    }).join('');
}

function lmOpenHistoryReport(jobId) {
    fetch(`/log-manual/api/results/${jobId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(data => {
            lmCurrentJobId = jobId;
            lmRenderResults(data);
            lmShowPage('results');
        })
        .catch(e => alert(`Could not load report: ${e.message}`));
}

// ── page switching ─────────────────────────────────────────────────────────
function lmShowPage(name) {
    ['main', 'results', 'all'].forEach(p => {
        const el = document.getElementById(`lm-page-${p}`);
        if (el) el.style.display = (p === name) ? 'block' : 'none';
    });
    window.scrollTo({top: 0, behavior: 'smooth'});
}

// ── server list ───────────────────────────────────────────────────────────
function lmFilterEng(eng, btn) {
    lmEngFilter = eng;
    document.querySelectorAll('#lm-eng-filter .btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    lmRenderServerList(lmServers);
}

function lmSearchServer(q) {
    const filtered = lmServers.filter(s =>
        s.name.toLowerCase().includes(q.toLowerCase())
    );
    lmRenderServerList(filtered);
}

function lmRenderServerList(servers) {
    const el = document.getElementById('lm-server-list');
    let filtered = servers;
    if (lmEngFilter) {
        filtered = servers.filter(s =>
            s.engine.toLowerCase() === lmEngFilter.toLowerCase()
        );
    }
    if (!filtered.length) {
        el.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">No servers found.</div>';
        return;
    }

    const engColor = {
        mongodb: 'var(--dba-green)', mysql: 'var(--dba-blue)',
        mariadb: '#7c3aed', postgresql: '#0f766e',
    };

    el.innerHTML = filtered.map(s => {
        const c   = engColor[s.engine] || 'var(--dba-text-4)';
        const sel = lmSelected.server_id === s.id;
        const hasLog = s.has_logs
            ? '<span style="font-size:9px;background:var(--dba-green-bg);color:var(--dba-green);padding:1px 5px;border-radius:3px;margin-left:4px">has logs</span>'
            : '<span style="font-size:9px;background:var(--dba-amber-bg);color:var(--dba-amber);padding:1px 5px;border-radius:3px;margin-left:4px">no logs</span>';
        return `<div class="lm-srv-item ${sel?'selected':''}"
                     onclick="lmSelectServer(${s.id},'${s.name}','${s.engine}')">
            <div style="display:flex;align-items:center;gap:6px">
                <span style="width:8px;height:8px;border-radius:50%;background:${c};flex-shrink:0"></span>
                <span style="font-size:12px;font-weight:500;color:var(--dba-text-1)">${s.name}</span>
                ${hasLog}
            </div>
            <div style="font-size:10px;color:var(--dba-text-4);margin-top:2px;padding-left:14px">
                ${s.engine} · ${s.role} · ${s.project}
            </div>
        </div>`;
    }).join('');
}

// ── select server → load files ────────────────────────────────────────────
function lmSelectServer(id, name, engine) {
    lmSelected.server_id   = id;
    lmSelected.server_name = name;
    lmSelected.engine      = engine;
    lmSelected.filename    = null;
    lmRenderServerList(lmServers);

    const tag = document.getElementById('lm-server-tag');
    if (tag) tag.textContent = `— ${name}`;

    document.getElementById('lm-file-list').innerHTML =
        '<div style="font-size:12px;color:var(--dba-text-4)">Scanning log directory…</div>';
    document.getElementById('lm-no-files-help').style.display = 'none';
    document.getElementById('lm-run-btn').disabled = true;
    document.getElementById('lm-selected-summary').style.display = 'none';

    fetch(`/log-manual/api/scan/${id}`)
        .then(r => r.json())
        .then(data => lmRenderFileList(data));

    lmLoadHistory(id, name);
}

// ── file list ─────────────────────────────────────────────────────────────
function lmRenderFileList(data) {
    const el   = document.getElementById('lm-file-list');
    const help = document.getElementById('lm-no-files-help');

    if (!data.files || !data.files.length) {
        el.innerHTML = `<div style="font-size:12px;color:var(--dba-text-4)">No log files found.</div>`;
        help.style.display = 'block';
        help.innerHTML = `<strong>Log directory:</strong> ${data.log_dir}<br><br>
            ${data.hint || 'Place compressed (.gz) log files in this directory, or run the push script on the DB server.'}<br><br>
            <strong>Manual copy:</strong><br>
            <code style="font-size:10px">gzip -c /var/log/mongodb/mongod.log > /tmp/today.log.gz</code><br>
            <code style="font-size:10px">scp /tmp/today.log.gz user@central:${data.log_dir}/</code>`;
        return;
    }

    help.style.display = 'none';
    el.innerHTML = data.files.map(f => {
        const sel = lmSelected.filename === f.filename;
        const diag = f.diagnosed
            ? `<span style="font-size:9px;background:var(--dba-green-bg);color:var(--dba-green);padding:1px 5px;border-radius:3px">diagnosed</span>`
            : '';
        const viewBtn = f.diagnosed
            ? `<button onclick="event.stopPropagation();lmViewLatest(${lmSelected.server_id},'${f.filename}')"
                       style="font-size:10px;padding:2px 8px;border-radius:4px;
                              border:0.5px solid var(--dba-blue);background:transparent;
                              cursor:pointer;color:var(--dba-blue);margin-left:6px">
                 View results
               </button>`
            : '';
        return `<div class="lm-file-item ${sel?'selected':''}"
                     onclick="lmSelectFile('${f.filename}','${f.date}','${f.size_mb}')">
            <div style="display:flex;justify-content:space-between;align-items:center">
                <span style="font-size:12px;font-weight:500;color:var(--dba-text-1)">${f.date}</span>
                <span style="display:flex;align-items:center;gap:4px">${diag}${viewBtn}</span>
            </div>
            <div style="font-size:10px;color:var(--dba-text-4);margin-top:2px">
                ${f.filename} · ${f.size_mb} MB · ${f.modified}
            </div>
        </div>`;
    }).join('');
}

// ── select file ───────────────────────────────────────────────────────────
function lmSelectFile(filename, date, size_mb) {
    lmSelected.filename = filename;
    // Re-render to show selection
    fetch(`/log-manual/api/scan/${lmSelected.server_id}`)
        .then(r => r.json())
        .then(data => lmRenderFileList(data));

    // Update summary
    const sumEl = document.getElementById('lm-selected-summary');
    sumEl.style.display = 'block';
    sumEl.innerHTML = `
        <div><strong>Server:</strong> ${lmSelected.server_name}</div>
        <div><strong>Engine:</strong> ${lmSelected.engine}</div>
        <div><strong>File:</strong> ${filename} (${size_mb} MB)</div>
        <div><strong>Date:</strong> ${date}</div>`;

    document.getElementById('lm-run-btn').disabled = false;
}

// ── threshold slider + quick buttons ─────────────────────────────────────
function lmSetThreshold(ms) {
    const range = document.getElementById('lm-threshold-range');
    if (range) range.value = ms;
    lmSyncThresholdLabel(ms);
}
function lmSyncThresholdLabel(ms) {
    const label = document.getElementById('lm-threshold-label');
    if (label) label.textContent = lmMs(Number(ms));
}

// ── view latest results for a file (no re-run) ───────────────────────────
function lmViewLatest(serverId, filename) {
    const url = `/log-manual/api/latest/${serverId}/${encodeURIComponent(filename)}`;
    fetch(url)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(data => {
            lmRenderResults(data);
            lmShowPage('results');
        })
        .catch(e => alert(`Could not load results: ${e.message}`));
}

// ── run diagnosis ─────────────────────────────────────────────────────────
function lmRunDiagnosis() {
    if (!lmSelected.server_id || !lmSelected.filename) return;

    const threshold = parseInt(document.getElementById('lm-threshold-range').value || 100);
    const btn  = document.getElementById('lm-run-btn');
    const prog = document.getElementById('lm-progress');

    btn.disabled = true;
    prog.style.display = 'block';
    prog.style.marginTop = '10px';
    document.getElementById('lm-pbar').style.width = '5%';
    document.getElementById('lm-progress-msg').textContent = 'Submitting job…';
    document.getElementById('lm-progress-msg').style.color = 'var(--dba-text-4)';

    fetch('/log-manual/api/diagnose', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({
            server_id:    lmSelected.server_id,
            filename:     lmSelected.filename,
            threshold_ms: threshold,
        }),
    })
    .then(r => r.json())
    .then(d => {
        if (d.job_id) {
            lmCurrentJobId = d.job_id;
            lmPollJob(d.job_id);
        } else {
            alert(d.error || 'Failed to start diagnosis');
            btn.disabled = false;
        }
    })
    .catch(() => { alert('Request failed'); btn.disabled = false; });
}

function lmPollJob(jobId) {
    clearInterval(lmPollTimer);
    lmPollTimer = setInterval(() => {
        fetch(`/log-manual/api/status/${jobId}`)
            .then(r => r.json().then(body => ({ ok: r.ok, body })))
            .then(({ ok, body }) => {
                if (!ok) {
                    document.getElementById('lm-progress-msg').textContent =
                        body.error || 'Waiting for job status…';
                    return;
                }
                const job = body;
                document.getElementById('lm-pbar').style.width = `${job.progress}%`;
                document.getElementById('lm-progress-msg').textContent = job.message || '';

                if (job.status === 'done') {
                    clearInterval(lmPollTimer);
                    document.getElementById('lm-run-btn').disabled = false;
                    const pMsg = document.getElementById('lm-progress-msg');
                    if (pMsg) {
                        pMsg.innerHTML = `${job.message} &nbsp;
                            <a href="#" onclick="lmViewLatest(${lmSelected.server_id},'${lmSelected.filename}');return false"
                               style="color:var(--dba-blue);font-weight:500">
                               View results →</a>`;
                    }
                    setTimeout(() => lmViewLatest(lmSelected.server_id, lmSelected.filename), 600);
                } else if (job.status === 'error') {
                    clearInterval(lmPollTimer);
                    document.getElementById('lm-run-btn').disabled = false;
                    document.getElementById('lm-progress-msg').textContent =
                        `❌ Error: ${job.message}`;
                    document.getElementById('lm-progress-msg').style.color = 'var(--dba-red)';
                }
            })
            .catch(() => {
                document.getElementById('lm-progress-msg').textContent =
                    'Lost connection while checking progress — retrying…';
            });
    }, 1500);
}

// ── helpers ───────────────────────────────────────────────────────────────
function lmN(v)  { return v != null ? Number(v).toLocaleString() : '—'; }
function lmMs(v) {
    if (!v) return '0ms';
    if (v >= 3600000) return `${(v/3600000).toFixed(1)}h`;
    if (v >= 60000)   return `${(v/60000).toFixed(1)}m`;
    if (v >= 1000)    return `${(v/1000).toFixed(1)}s`;
    return `${Math.round(v)}ms`;
}
function lmFormatTs(ts) {
    return ts ? ts.toString().slice(0,19).replace('T',' ') : '—';
}
function lmHelp(text) {
    return `<i class="ti ti-help-circle lm-help" data-bs-toggle="tooltip" title="${text.replace(/"/g,'&quot;')}"></i>`;
}
function lmInitTooltips(root) {
    // Bootstrap's JS (tooltip support) loads from a CDN — if it's blocked or
    // slow on this network, never let that break the rest of the results
    // rendering/tab-switching below this call.
    if (!root || typeof bootstrap === 'undefined' || !bootstrap.Tooltip) return;
    try {
        root.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(el => {
            bootstrap.Tooltip.getInstance(el)?.dispose();
            new bootstrap.Tooltip(el);
        });
    } catch (e) {
        console.error('Tooltip init failed:', e);
    }
}
function lmIndexBadge(planSummary) {
    if (!planSummary) return {cls:'secondary', label:'—'};
    if (planSummary.includes('COLLSCAN')) return {cls:'danger', label:planSummary};
    return {cls:'success', label:planSummary};
}
function lmActivePeriod(first, last) {
    if (!first || !last) return '—';
    const a = new Date(first), b = new Date(last);
    if (isNaN(a) || isNaN(b)) return '—';
    const ms = Math.abs(b - a);
    if (ms < 60000) return `${Math.round(ms/1000)}s`;
    if (ms < 3600000) return `${Math.round(ms/60000)}m`;
    if (ms < 86400000) return `${(ms/3600000).toFixed(1)}h`;
    return `${(ms/86400000).toFixed(1)}d`;
}
// Guess filter field names from a displayed query pattern, for client-side
// "Fix it" suggestions on rows/patterns the backend didn't already cover.
function lmGuessFields(patternText, engine) {
    if (!patternText) return [];
    if (engine === 'mongodb') {
        const m = patternText.match(/\{([^}]*)\}/);
        if (!m) return [];
        return Array.from(m[1].matchAll(/"?([a-zA-Z_][a-zA-Z0-9_]*)"?\s*:/g)).map(x => x[1]).slice(0,4);
    }
    const m = patternText.match(/WHERE\s+(.+?)(?:ORDER|GROUP|LIMIT|$)/i);
    if (!m) return [];
    const clause = m[1].replace(/'[^']*'/g, "''");
    return Array.from(clause.matchAll(/\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|<>|<=|>=|<|>|\bLIKE\b|\bIN\b)/gi))
        .map(x => x[1]).slice(0,4);
}
function lmBuildFixCommands(namespace, fields, engine) {
    if (!fields.length) {
        return {
            index: '-- Not enough information to suggest an index (no filter fields detected).',
            verify: '',
        };
    }
    const collection = (namespace || '').includes('.') ? namespace.split('.').pop() : (namespace || 'table');
    if (engine === 'mongodb') {
        const idx = fields.slice(0,3).map(f => `"${f}": 1`).join(', ');
        return {
            index: `db.${collection}.createIndex(\n  { ${idx} },\n  { name: "${collection}_idx", background: true }\n)`,
            verify: `db.${collection}.find({ /* your filter here */ }).explain("executionStats")`,
        };
    }
    if (engine === 'mysql' || engine === 'mariadb') {
        const cols = fields.slice(0,3).join(', ');
        return {
            index: `ALTER TABLE ${collection}\n  ADD INDEX idx_${collection}_${fields[0]} (${cols});`,
            verify: `EXPLAIN SELECT * FROM ${collection} WHERE ${fields[0]} = ?;`,
        };
    }
    const cols = fields.slice(0,3).join(', ');
    return {
        index: `CREATE INDEX CONCURRENTLY idx_${collection}_${fields[0]}\n  ON ${collection} (${cols});`,
        verify: `EXPLAIN ANALYZE SELECT * FROM ${collection} WHERE ${fields[0]} = ?;`,
    };
}

// ── render results (Page 2) ───────────────────────────────────────────────
function lmRenderResults(data) {
    lmResultData = data;
    if (data.job_id) lmCurrentJobId = data.job_id;
    const s = data.summary || {};

    // Plain-English headline
    const pctNoIndex = s.total_slow_ops ? Math.round(s.collscans / s.total_slow_ops * 100) : 0;
    const headline = `We found <strong>${lmN(s.total_slow_ops)}</strong> slow queries in this log` +
        (s.collscans > 0
            ? `, and <strong>${pctNoIndex}%</strong> of them (${lmN(s.collscans)}) had no index to help — ` +
              `the most common, most fixable cause of a slow database.`
            : `. Good news — every one of them was able to use an index.`) +
        ` The worst one took <strong>${lmMs(s.p99_ms)}</strong> to run.`;
    const headlineEl = document.getElementById('lm-headline');
    if (headlineEl) headlineEl.innerHTML = headline;

    // Meta line — plain sentence with time period + generation timestamp
    const entries = Object.entries(data.timeline || {}).sort((a,b) => a[0].localeCompare(b[0]));
    const period = entries.length
        ? `covering ${entries[0][0]} &rarr; ${entries[entries.length-1][0]}`
        : '';
    const meta = document.getElementById('lm-result-meta');
    if (meta) meta.innerHTML =
        `Analyzed <strong>${data.filename}</strong> from <strong>${data.server}</strong> (${data.engine}) &middot; ` +
        `queries slower than ${data.threshold_ms}ms ${period ? '&middot; ' + period : ''} &middot; ` +
        `report generated ${lmFormatTs(data.generated_at)}`;

    // Summary chips — some are clickable, jumping to a tab or to Page 3
    const chips = [
        {label:'Slow Queries Found', term:'Slow ops', val:lmN(s.total_slow_ops),
         color:s.total_slow_ops>10000?'var(--dba-red)':'var(--dba-text-1)',
         help:`How many times a query ran slower than your threshold of ${data.threshold_ms}ms. Each repeat of the same query counts separately. Click to see every individual entry.`,
         onclick:"lmGoAllQueries('')"},
        {label:'Worst Case', term:'P99', val:lmMs(s.p99_ms),
         color:s.p99_ms>5000?'var(--dba-red)':s.p99_ms>1000?'var(--dba-amber)':'var(--dba-text-1)',
         help:'99 out of 100 slow queries finished faster than this — close to the worst experience a real user felt. Click to see the top 100 slowest.',
         onclick:"lmGoTab('top-individual')"},
        {label:'Typical Slow Case', term:'P95', val:lmMs(s.p95_ms),
         color:s.p95_ms>1000?'var(--dba-amber)':'var(--dba-text-1)',
         help:'95 out of 100 slow queries finished faster than this. Click to see the Slow queries tab.',
         onclick:"lmGoTab('queries')"},
        {label:'Average Time', term:null, val:lmMs(s.avg_ms), color:'var(--dba-text-1)',
         help:'The average time these slow queries took to complete.'},
        {label:'No Index Used', term:'COLLSCAN', val:lmN(s.collscans),
         color:s.collscans>0?'var(--dba-red)':'var(--dba-green)',
         help:'Queries that had to check every single record because no index could jump straight to the right ones — the #1 fixable cause of a slow database. Click to see just these.',
         onclick:"lmGoAllQueries('collscan')"},
        {label:'No Limit Set', term:'no limit()', val:lmN(s.no_limit),
         color:s.no_limit>0?'var(--dba-amber)':'var(--dba-green)',
         help:"Queries that didn't cap how many results to return — these can pull back far more data than needed and slow the whole system down."},
        {label:'Unique Query Types', term:'Patterns', val:lmN(s.unique_patterns), color:'var(--dba-text-1)',
         help:'The number of distinct kinds of queries found — the same query run 1,000 times with different values still counts once. Click to see the Patterns tab.',
         onclick:"lmGoTab('patterns')"},
        {label:'Log Lines Scanned', term:null, val:lmN(s.log_lines_scanned), color:'var(--dba-text-1)',
         help:'Total lines read from the log file to produce this report.'},
    ];
    document.getElementById('lm-chips').innerHTML = chips.map(c =>
        `<div style="background:var(--dba-bg-card);border:0.5px solid var(--dba-border);
                     border-radius:8px;padding:8px 14px;min-width:95px;${c.onclick?'cursor:pointer':''}"
              ${c.onclick ? `onclick="${c.onclick}"` : ''}>
            <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">
                ${c.label}${c.term ? ` (${c.term})` : ''} ${lmHelp(c.help)}
            </div>
            <div style="font-size:18px;font-weight:500;color:${c.color}">${c.val}</div>
         </div>`
    ).join('');
    lmInitTooltips(document.getElementById('lm-chips'));

    // Findings
    lmRenderInsights(data.insights || []);

    // Slow queries (patterns table) — reset paging/sort on a fresh result set
    lmPatterns = data.top_queries || [];
    lmPatterns.forEach((q, i) => q._idx = i);
    lmPatSort = 'total_desc';
    lmPatPage = 1;
    lmRenderPatternTable();

    // Top 100 individual slow queries (real values, not grouped by pattern)
    lmTopIndividual = data.top_individual_queries || [];
    lmTopIndividual.forEach((q, i) => q._idx = i);
    lmRenderTopIndividual(lmTopIndividual);
    lmInitTooltips(document.getElementById('tab-top-individual'));

    // Timeline
    lmRenderTimeline(data.timeline || {});

    // Suggestions
    lmRenderSuggestions(data.index_suggestions || []);

    // Patterns (compact list)
    lmRenderPatterns(lmPatterns);

    // Export CSV buttons, one per tab
    const jobId = lmCurrentJobId;
    if (jobId) {
        ['patterns','individual','suggestions'].forEach(() => {});
        const setHref = (id, type) => {
            const el = document.getElementById(id);
            if (el) el.href = `/log-manual/api/export/${jobId}?type=${type}`;
        };
        setHref('lm-export-findings', 'patterns');
        setHref('lm-export-queries', 'patterns');
        setHref('lm-export-top-individual', 'individual');
        setHref('lm-export-timeline', 'patterns');
        setHref('lm-export-indexes', 'suggestions');
        setHref('lm-export-patterns', 'patterns');
    }
}

// ── insights ──────────────────────────────────────────────────────────────
function lmRenderInsights(insights) {
    const colors = {critical:'var(--dba-red)',warning:'var(--dba-amber)',ok:'var(--dba-green)'};
    const bgs    = {critical:'var(--dba-red-bg)',warning:'var(--dba-amber-bg)',ok:'var(--dba-green-bg)'};
    const icons  = {critical:'ti-alert-circle',warning:'ti-alert-triangle',ok:'ti-circle-check'};
    document.getElementById('lm-insights').innerHTML = insights.map(ins =>
        `<div style="display:flex;gap:8px;padding:12px 14px;border-radius:8px;
                     background:${bgs[ins.level]||'var(--dba-bg-hover)'};
                     border:0.5px solid ${colors[ins.level]||'var(--dba-border)'};margin-bottom:8px">
            <i class="ti ${icons[ins.level]||'ti-info-circle'}"
               style="font-size:15px;color:${colors[ins.level]};flex-shrink:0;margin-top:2px" aria-hidden="true"></i>
            <div>
                <div style="font-size:13px;font-weight:500;color:${colors[ins.level]};margin-bottom:3px">${ins.title}</div>
                <div style="font-size:12px;color:var(--dba-text-2);line-height:1.6">${ins.body}</div>
                <div style="margin-top:6px;display:flex;gap:10px">
                    <a href="#" onclick="lmGoTab('queries');return false" style="font-size:11px;color:var(--dba-blue)">See slow queries →</a>
                    <a href="#" onclick="lmGoTab('indexes');return false" style="font-size:11px;color:var(--dba-blue)">See index suggestions →</a>
                </div>
            </div>
         </div>`
    ).join('');
}

// ── tabs / chip navigation ─────────────────────────────────────────────────
function lmTab(name, btn) {
    document.querySelectorAll('.lm-tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.lm-panel').forEach(p => p.style.display = 'none');
    btn.classList.add('active');
    document.getElementById(`tab-${name}`).style.display = 'block';
}
function lmGoTab(name) {
    lmShowPage('results');
    const btn = document.querySelector(`.lm-tab[data-tab="${name}"]`);
    if (btn) lmTab(name, btn);
}
function lmGoAllQueries(idxFilter) {
    lmShowPage('all');
    lmAllFilters = { op:'', ns:'', idx: idxFilter || '', dur:'0', sort:'duration_desc', search:'' };
    const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
    setVal('lm-all-op', ''); setVal('lm-all-ns', ''); setVal('lm-all-idx', idxFilter || '');
    setVal('lm-all-dur', '0'); setVal('lm-all-sort', 'duration_desc'); setVal('lm-all-search', '');
    lmPopulateAllNamespaces();
    lmAllPage = 1;
    lmLoadAllQueries();
}

// ── slow queries (patterns) tab: client-side sort + pagination + filter ──
function lmFilterOp(op) { lmRenderPatternTable(op, document.getElementById('lm-q-search')?.value || ''); }
function lmSearchQuery(q) { lmRenderPatternTable(document.getElementById('lm-op-filter')?.value || '', q); }
function lmSortPatterns(sort) { lmPatSort = sort; lmPatPage = 1; lmRenderPatternTable(); }
function lmSetPatPageSize(size) { lmPatPageSize = parseInt(size); lmPatPage = 1; lmRenderPatternTable(); }
function lmPatPrevPage() { if (lmPatPage > 1) { lmPatPage--; lmRenderPatternTable(); } }
function lmPatNextPage() { lmPatPage++; lmRenderPatternTable(); }

const LM_PAT_SORTS = {
    total_desc:  q => -(q.total_ms||0),
    avg_desc:    q => -(q.avg_ms||0),
    p99_desc:    q => -(q.p99_ms||0),
    count_desc:  q => -(q.count||0),
};

function lmRenderPatternTable(opFilter='', search='') {
    let filtered = lmPatterns;
    if (opFilter) filtered = filtered.filter(q => (q.op||'').toLowerCase() === opFilter.toLowerCase());
    if (search) filtered = filtered.filter(q => (q.pattern||'').toLowerCase().includes(search.toLowerCase()));

    const sortFn = LM_PAT_SORTS[lmPatSort] || LM_PAT_SORTS.total_desc;
    filtered = [...filtered].sort((a,b) => sortFn(a) - sortFn(b));

    const total = filtered.length;
    const totalPages = Math.max(1, Math.ceil(total / lmPatPageSize));
    if (lmPatPage > totalPages) lmPatPage = totalPages;
    const start = (lmPatPage - 1) * lmPatPageSize;
    const pageRows = filtered.slice(start, start + lmPatPageSize);

    const countEl = document.getElementById('lm-q-count');
    if (countEl) countEl.textContent = `${total} patterns`;
    const pageEl = document.getElementById('lm-q-page-info');
    if (pageEl) pageEl.textContent = `Page ${lmPatPage} of ${totalPages}`;

    const tbody = document.getElementById('lm-query-tbody');
    if (!pageRows.length) {
        tbody.innerHTML = '<tr><td colspan="10" class="text-center text-muted py-3">No matching queries</td></tr>';
        return;
    }

    tbody.innerHTML = pageRows.map((q, i) => {
        const avgC  = q.avg_ms > 5000 ? 'var(--dba-red)' : q.avg_ms > 1000 ? 'var(--dba-amber)' : '';
        const idx   = lmIndexBadge(q.plan_summary || q.index_used);
        const pat   = (q.pattern||'').slice(0,55);
        const exam  = q.docs_examined
            ? (q.docs_returned ? `${lmN(q.docs_examined)} &rarr; ${lmN(q.docs_returned)}` : lmN(q.docs_examined))
            : '—';
        return `<tr style="cursor:pointer" onclick="lmShowPatternDetail(${q._idx})">
            <td style="color:var(--dba-text-4)">${start+i+1}</td>
            <td><div style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                            max-width:200px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                     title="${(q.pattern||'').replace(/"/g,'')}">${pat}</div></td>
            <td><span class="badge bg-secondary" style="font-size:9px">${q.namespace||'—'}</span></td>
            <td><span class="badge bg-info" style="font-size:9px">${q.op||'—'}</span></td>
            <td>${lmN(q.count)}</td>
            <td style="font-weight:500;color:${avgC}">${lmMs(q.avg_ms)}</td>
            <td>${lmMs(q.p99_ms)}</td>
            <td style="font-weight:500">${lmMs(q.total_ms)}</td>
            <td style="font-size:10px">${exam}</td>
            <td><span class="badge bg-${idx.cls}" style="font-size:9px">${idx.label}</span></td>
        </tr>`;
    }).join('');
}

// ── top 100 individual slow queries (real values, no pattern grouping) ────
function lmFilterIndOp(op) { lmRenderTopIndividual(lmTopIndividual, op, ''); }
function lmSearchIndQuery(q) {
    const op = document.getElementById('lm-ind-op-filter')?.value || '';
    lmRenderTopIndividual(lmTopIndividual, op, q);
}

function lmRenderTopIndividual(queries, opFilter='', search='') {
    let filtered = queries;
    if (opFilter) filtered = filtered.filter(q => (q.op||'').toLowerCase() === opFilter.toLowerCase());
    if (search) filtered = filtered.filter(q => (q.pattern||'').toLowerCase().includes(search.toLowerCase()));

    const countEl = document.getElementById('lm-ind-count');
    if (countEl) countEl.textContent = `${filtered.length} queries`;
    const tbody = document.getElementById('lm-ind-tbody');
    if (!tbody) return;
    if (!filtered.length) {
        tbody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-3">No matching queries</td></tr>';
        return;
    }

    tbody.innerHTML = filtered.slice(0,100).map((q, i) => {
        const durC = q.duration_ms > 5000 ? 'var(--dba-red)' : q.duration_ms > 1000 ? 'var(--dba-amber)' : '';
        const idx  = lmIndexBadge(q.plan_summary || q.index_used);
        const pat  = (q.pattern||'').slice(0,70);
        const exam = q.docs_examined
            ? (q.docs_returned ? `${lmN(q.docs_examined)} &rarr; ${lmN(q.docs_returned)}` : lmN(q.docs_examined))
            : '—';
        return `<tr style="cursor:pointer" onclick="lmShowDetail(${q._idx},'individual')">
            <td style="color:var(--dba-text-4)">${i+1}</td>
            <td><div style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                            max-width:280px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                     title="${(q.pattern||'').replace(/"/g,'')}">${pat}</div></td>
            <td><span class="badge bg-secondary" style="font-size:9px">${q.namespace||'—'}</span></td>
            <td><span class="badge bg-info" style="font-size:9px">${q.op||'—'}</span></td>
            <td style="font-weight:500;color:${durC}">${lmMs(q.duration_ms)}</td>
            <td style="font-size:10px">${exam}</td>
            <td><span class="badge bg-${idx.cls}" style="font-size:9px">${idx.label}</span></td>
            <td style="font-size:10px;color:var(--dba-text-4);font-family:monospace">${lmFormatTs(q.timestamp)}</td>
        </tr>`;
    }).join('');
}

// ── simple detail popup, reused by the Top-100 tab (single execution) ────
function lmShowDetail(idx, source='individual') {
    const q = lmTopIndividual[idx];
    if (!q) return;
    const idx_ = lmIndexBadge(q.plan_summary || q.index_used);
    const noIdxMsg = (q.plan_summary||'').includes('COLLSCAN');

    document.getElementById('lm-detail').style.display = 'block';
    document.getElementById('lm-detail-body').innerHTML = `
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
            <span class="badge bg-${idx_.cls}">${idx_.label}</span>
            <span class="badge bg-info">${q.op||'command'}</span>
            <span class="badge bg-secondary" style="font-size:10px">${q.namespace||'—'}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--dba-text-4)">${lmFormatTs(q.timestamp)}</span>
        </div>
        <div style="font-size:10px;font-weight:500;color:var(--dba-text-4);
                    text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">Query (real values)</div>
        <pre style="font-size:11px;background:var(--dba-bg-hover);border-radius:6px;
                    padding:10px 12px;color:var(--dba-text-1);line-height:1.7;
                    white-space:pre-wrap;word-break:break-all;margin-bottom:12px;
                    max-height:200px;overflow-y:auto;font-family:monospace">${(q.pattern||'—').replace(/</g,'&lt;')}</pre>
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px">
            ${[['Duration', lmMs(q.duration_ms)], ['Docs examined', lmN(q.docs_examined)],
               ['Docs returned', lmN(q.docs_returned)], ['Plan', idx_.label]].map(([l,v]) =>
                `<div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                    <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">${l}</div>
                    <div style="font-size:13px;font-weight:500">${v}</div>
                 </div>`).join('')}
        </div>`;
    lmInitTooltips(document.getElementById('lm-detail-body'));
    document.getElementById('lm-detail').scrollIntoView({behavior:'smooth'});
}

// ── pattern detail panel (Slow queries tab) ───────────────────────────────
function lmShowPatternDetail(idx) {
    const q = lmPatterns[idx];
    if (!q) return;
    const engine = lmResultData?.engine || 'mongodb';
    const idxB = lmIndexBadge(q.plan_summary || q.index_used);
    const noIdxMsg = q.no_index || (q.plan_summary||'').includes('COLLSCAN');
    const efficiency = q.docs_examined && q.docs_returned && q.docs_returned > 0
        ? ((q.docs_returned / q.docs_examined) * 100).toFixed(4) + '%' : '—';

    const panel = document.getElementById('lm-detail');
    panel.style.display = 'block';

    const statGrid = [
        ['Count', lmN(q.count), '', null],
        ['Avg', lmMs(q.avg_ms), q.avg_ms>5000?'var(--dba-red)':q.avg_ms>1000?'var(--dba-amber)':'', null],
        ['P99', lmMs(q.p99_ms), q.p99_ms>5000?'var(--dba-red)':'var(--dba-amber)', null],
        ['Min', lmMs(q.min_ms), '', null],
        ['Total time', lmMs(q.total_ms), 'var(--dba-amber)', null],
        ['Docs examined', lmN(q.docs_examined), q.docs_examined>10000?'var(--dba-red)':'', null],
        ['Docs returned', lmN(q.docs_returned), '', null],
        ['Efficiency', efficiency, efficiency==='—'||parseFloat(efficiency)<1?'var(--dba-red)':'',
         'Returned records as a percentage of records examined. Low = the database did a lot of unnecessary work.'],
    ].map(([l,v,c,h]) =>
        `<div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
            <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">${l}${h?' '+lmHelp(h):''}</div>
            <div style="font-size:13px;font-weight:500;color:${c||'var(--dba-text-1)'}">${v}</div>
         </div>`).join('');

    document.getElementById('lm-detail-body').innerHTML = `
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
            <span class="badge bg-${idxB.cls}">${idxB.label}</span>
            <span class="badge bg-info">${q.op||'query'}</span>
            <span class="badge bg-secondary" style="font-size:10px">${q.namespace||'—'}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--dba-text-4)">
                ${lmN(q.count)} occurrences · ${lmMs(q.total_ms)} total
            </span>
        </div>

        <div style="font-size:10px;font-weight:500;color:var(--dba-text-4);
                    text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">Query pattern</div>
        <pre style="font-size:11px;background:var(--dba-bg-hover);border-radius:6px;
                    padding:10px 12px;color:var(--dba-text-1);line-height:1.7;
                    white-space:pre-wrap;word-break:break-all;margin-bottom:12px;
                    max-height:200px;overflow-y:auto;font-family:monospace">${(q.pattern||'—').replace(/</g,'&lt;')}</pre>

        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:12px">${statGrid}</div>

        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-bottom:14px">
            <div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">First seen</div>
                <div style="font-size:12px;font-family:monospace">${lmFormatTs(q.first_seen)}</div>
            </div>
            <div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">Last seen</div>
                <div style="font-size:12px;font-family:monospace">${lmFormatTs(q.last_seen)}</div>
            </div>
            <div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">Active period</div>
                <div style="font-size:12px;font-family:monospace">${lmActivePeriod(q.first_seen, q.last_seen)}</div>
            </div>
        </div>

        <div class="d-flex border-bottom mb-2" style="gap:0" id="lm-pd-tabs">
            <button class="lm-tab active" style="font-size:11px" onclick="lmPdTab('worst',this)">Worst cases</button>
            <button class="lm-tab" style="font-size:11px" onclick="lmPdTab('typical',this)">Typical cases</button>
            <button class="lm-tab" style="font-size:11px" onclick="lmPdTab('meaning',this)">What this means</button>
            <button class="lm-tab" style="font-size:11px" onclick="lmPdTab('fix',this)">Fix it</button>
        </div>
        <div id="pd-worst" class="lm-pd-panel">${lmPdWorstCasesHtml(q)}</div>
        <div id="pd-typical" class="lm-pd-panel" style="display:none">${lmPdTypicalCasesHtml(q)}</div>
        <div id="pd-meaning" class="lm-pd-panel" style="display:none">${lmPdMeaningHtml(q, idxB, noIdxMsg)}</div>
        <div id="pd-fix" class="lm-pd-panel" style="display:none">${lmPdFixHtml(q, engine)}</div>
    `;
    lmInitTooltips(document.getElementById('lm-detail-body'));
    document.getElementById('lm-detail').scrollIntoView({behavior:'smooth'});
}

function lmPdTab(name, btn) {
    document.querySelectorAll('#lm-pd-tabs .lm-tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.lm-pd-panel').forEach(p => p.style.display = 'none');
    btn.classList.add('active');
    document.getElementById(`pd-${name}`).style.display = 'block';
}

function lmPdWorstCasesHtml(q) {
    const cases = q.worst_cases || [];
    if (!cases.length) return '<div style="font-size:12px;color:var(--dba-text-4)">No individual examples recorded.</div>';
    const rows = cases.map(c => `<tr>
        <td style="font-family:monospace;font-size:10px">${lmFormatTs(c.timestamp)}</td>
        <td style="font-weight:500">${lmMs(c.duration_ms)}</td>
        <td>${lmN(c.docs_examined)}</td>
        <td>${lmN(c.docs_returned)}</td>
    </tr>`).join('');
    return `<table class="table table-sm" style="font-size:11px">
        <thead><tr><th>Timestamp</th><th>Duration</th><th>Docs scanned</th><th>Docs returned</th></tr></thead>
        <tbody>${rows}</tbody>
    </table>`;
}

function lmPdTypicalCasesHtml(q) {
    const p = q.percentiles || {};
    const pctRow = ['p50','p75','p90','p95','p99'].map(k =>
        `<div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px;text-align:center;flex:1">
            <div style="font-size:10px;color:var(--dba-text-4);text-transform:uppercase">${k}</div>
            <div style="font-size:13px;font-weight:500">${lmMs(p[k])}</div>
         </div>`).join('');
    const buckets = q.duration_buckets || {lt1s:0,s1to5:0,s5to30:0,gt30s:0};
    const maxB = Math.max(1, ...Object.values(buckets));
    const bucketLabels = [['lt1s','Under 1s','var(--dba-blue)'],['s1to5','1–5s','var(--dba-amber)'],
                           ['s5to30','5–30s','var(--dba-red)'],['gt30s','Over 30s','var(--dba-red)']];
    const bars = bucketLabels.map(([k,l,c]) =>
        `<div class="d-flex align-items-center gap-2 mb-1">
            <div style="width:70px;font-size:10px;color:var(--dba-text-4)">${l}</div>
            <div style="flex:1;background:var(--dba-bg-hover);border-radius:3px;height:14px;position:relative">
                <div style="width:${Math.round((buckets[k]||0)/maxB*100)}%;height:100%;background:${c};border-radius:3px"></div>
            </div>
            <div style="width:40px;font-size:10px;text-align:right">${lmN(buckets[k]||0)}</div>
         </div>`).join('');
    return `
        <div style="font-size:11px;color:var(--dba-text-3);margin-bottom:8px">Percentile durations across all ${lmN(q.count)} occurrences of this pattern:</div>
        <div class="d-flex gap-2 mb-3">${pctRow}</div>
        <div style="font-size:11px;color:var(--dba-text-3);margin-bottom:6px">How many executions fell into each duration bucket:</div>
        ${bars}`;
}

function lmPdMeaningHtml(q, idxB, noIdxMsg) {
    const scanRatio = q.docs_examined && q.docs_returned
        ? (q.docs_examined / Math.max(1, q.docs_returned)).toFixed(1) : '—';
    const efficiency = q.docs_examined && q.docs_returned && q.docs_returned > 0
        ? ((q.docs_returned / q.docs_examined) * 100).toFixed(2) + '%' : '—';
    const cpuTime = lmMs(q.total_ms);
    const speedup = q.avg_ms > 0 ? Math.round(q.avg_ms/10).toLocaleString() : '?';
    return `<div style="padding:10px 12px;background:${noIdxMsg?'var(--dba-red-bg)':'var(--dba-bg-hover)'};
                border-radius:6px;font-size:12px;color:${noIdxMsg?'var(--dba-red)':'var(--dba-text-2)'};line-height:1.8">
        ${noIdxMsg ? `
            <strong>No index used (${idxB.label}):</strong> the database scanned the entire collection/table for every
            one of these ${lmN(q.count)} executions. For every document/row returned, roughly <strong>${scanRatio}</strong>
            were examined and discarded — an efficiency of just <strong>${efficiency}</strong>.
            <br><br>
            This pattern alone consumed approximately <strong>${cpuTime}</strong> of total database time across
            all its executions. Adding a targeted index would let the database jump straight to matching rows
            instead of scanning everything — an estimated <strong>${speedup}&times; speedup</strong>, bringing
            typical runs down to well under 10ms.
        ` : `
            <strong>Index used:</strong> ${idxB.label}. This pattern is already using an index but is still running
            slowly (avg ${lmMs(q.avg_ms)}). Common causes: the index isn't selective enough (too many rows still
            match), the query returns a large result set, or there's lock contention from concurrent writes.
            ${q.docs_examined > q.docs_returned * 100 ? '<br><br><strong>High scan ratio</strong> (' + scanRatio + '&times;) — the index may not be a great fit for this exact query shape; consider a compound index matching the actual filter fields.' : ''}
        `}
    </div>`;
}

function lmPdFixHtml(q, engine) {
    const fields = (q.filter_fields && q.filter_fields.length) ? q.filter_fields : lmGuessFields(q.pattern, engine);
    const cmds = lmBuildFixCommands(q.namespace, fields, engine);
    return `
        <div style="font-size:10px;font-weight:500;color:var(--dba-text-4);text-transform:uppercase;margin-bottom:4px">Ready-to-run index command</div>
        <pre style="font-size:11px;background:var(--dba-bg-hover);border-radius:6px;padding:10px 12px;
                    color:var(--dba-green);margin-bottom:10px;white-space:pre-wrap;font-family:monospace">${cmds.index}</pre>
        ${cmds.verify ? `
        <div style="font-size:10px;font-weight:500;color:var(--dba-text-4);text-transform:uppercase;margin-bottom:4px">Verify it worked</div>
        <pre style="font-size:11px;background:var(--dba-bg-hover);border-radius:6px;padding:10px 12px;
                    color:var(--dba-blue);white-space:pre-wrap;font-family:monospace">${cmds.verify}</pre>
        <div style="font-size:11px;color:var(--dba-text-3);margin-top:6px">
            Run this before and after adding the index — the plan should change from a full scan to an index scan,
            and the execution time should drop sharply.
        </div>` : ''}
        <div style="font-size:11px;color:var(--dba-amber);margin-top:10px">
            <i class="ti ti-alert-triangle" aria-hidden="true"></i>
            Always test index changes on a staging copy first, and build large indexes in the background /
            during a low-traffic window.
        </div>`;
}

// ── timeline ──────────────────────────────────────────────────────────────
function lmRenderTimeline(timeline) {
    const wrap = document.getElementById('lm-timeline');
    wrap.innerHTML = '';
    const entries = Object.entries(timeline).sort((a,b) => a[0].localeCompare(b[0]));
    if (!entries.length) {
        wrap.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4);padding:20px 0">No timeline data</div>';
        return;
    }
    const maxTotal = Math.max(...entries.map(([,v]) =>
        (v.gte5s||0)+(v['1to5s']||0)+(v.lt1s||0)), 1);
    const H  = 80;
    const W  = wrap.offsetWidth || 600;
    const bw = Math.max(3, Math.floor(W / entries.length) - 1);

    entries.forEach(([hour, v], i) => {
        const h1 = Math.round((v.lt1s||0)   / maxTotal * H);
        const h2 = Math.round((v['1to5s']||0) / maxTotal * H);
        const h3 = Math.round((v.gte5s||0)  / maxTotal * H);
        [[h1,'var(--dba-blue)',0],[h2,'var(--dba-amber)',h1],[h3,'var(--dba-red)',h1+h2]].forEach(([h,col,bot]) => {
            if (!h) return;
            const b = document.createElement('div');
            b.style.cssText = `position:absolute;left:${i*(bw+1)}px;width:${bw}px;height:${h}px;bottom:${bot}px;background:${col};border-radius:1px 1px 0 0`;
            b.title = hour;
            wrap.appendChild(b);
        });
    });

    const labels = document.getElementById('lm-timeline-labels');
    if (labels && entries.length) {
        const first = entries[0][0];
        const last  = entries[entries.length-1][0];
        labels.innerHTML = `<span>${first}</span><span>${last}</span>`;
    }
}

// ── suggestions ───────────────────────────────────────────────────────────
function lmRenderSuggestions(suggestions) {
    const el = document.getElementById('lm-suggestions');
    if (!suggestions.length) {
        el.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">No index suggestions — all slow queries appear to be using indexes.</div>';
        return;
    }
    el.innerHTML = suggestions.map(s => {
        const col   = s.impact === 'high' ? 'var(--dba-red)' : 'var(--dba-amber)';
        const emoji = s.impact === 'high' ? '🔥' : '⚠️';
        const label = s.impact === 'high' ? 'High impact' : 'Medium impact';
        return `<div style="background:var(--dba-bg-hover);border:0.5px solid ${col};
                            border-radius:8px;padding:12px 14px;margin-bottom:10px">
                    <div style="font-size:11px;color:${col};font-weight:500;margin-bottom:6px">
                        ${emoji} ${label} — fixes ${lmN(s.count)} slow queries (${s.note})
                    </div>
                    <pre style="font-size:10px;font-family:monospace;color:var(--dba-text-1);
                                margin:0;white-space:pre-wrap;line-height:1.6">${s.cmd}</pre>
                </div>`;
    }).join('');
}

// ── patterns (compact list) ─────────────────────────────────────────────────
function lmRenderPatterns(queries) {
    const el = document.getElementById('lm-patterns');
    el.innerHTML = queries.slice(0,20).map(q => {
        const isC = (q.plan_summary||q.index_used||'').includes('COLLSCAN');
        const dot = isC?'var(--dba-red)':q.avg_ms>1000?'var(--dba-amber)':'var(--dba-green)';
        return `<div style="display:flex;align-items:center;gap:8px;padding:7px 0;
                            border-bottom:0.5px solid var(--dba-border);cursor:pointer"
                     onclick="lmShowPatternDetail(${q._idx});lmGoTab('queries')">
                    <span style="font-size:11px;font-weight:500;min-width:55px;
                                 color:var(--dba-text-1)">${lmN(q.count)}×</span>
                    <span style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                                 flex:1;min-width:0;white-space:nowrap;overflow:hidden;
                                 text-overflow:ellipsis"
                          title="${(q.pattern||'').replace(/"/g,'')}">${(q.pattern||'').slice(0,80)}</span>
                    <span style="font-size:10px;color:var(--dba-text-4);min-width:50px;text-align:right">${lmMs(q.avg_ms)} avg</span>
                    <span style="width:8px;height:8px;border-radius:50%;background:${dot};flex-shrink:0"></span>
                </div>`;
    }).join('');
}

// ── Page 3: all individual slow queries (server-paginated) ────────────────
function lmPopulateAllNamespaces() {
    const sel = document.getElementById('lm-all-ns');
    if (!sel || !lmResultData) return;
    const namespaces = lmResultData.namespaces || [];
    sel.innerHTML = '<option value="">All namespaces</option>' +
        namespaces.map(ns => `<option value="${ns}">${ns}</option>`).join('');
}

function lmAllFilterChanged() {
    lmAllFilters.op     = document.getElementById('lm-all-op')?.value || '';
    lmAllFilters.ns     = document.getElementById('lm-all-ns')?.value || '';
    lmAllFilters.idx    = document.getElementById('lm-all-idx')?.value || '';
    lmAllFilters.dur    = document.getElementById('lm-all-dur')?.value || '0';
    lmAllFilters.sort   = document.getElementById('lm-all-sort')?.value || 'duration_desc';
    lmAllFilters.search = document.getElementById('lm-all-search')?.value || '';
    lmAllPage = 1;
    lmLoadAllQueries();
}
function lmAllSetPageSize(size) { lmAllPageSize = parseInt(size); lmAllPage = 1; lmLoadAllQueries(); }
function lmAllPrevPage() { if (lmAllPage > 1) { lmAllPage--; lmLoadAllQueries(); } }
function lmAllNextPage() {
    const totalPages = Math.max(1, Math.ceil(lmAllTotal / lmAllPageSize));
    if (lmAllPage < totalPages) { lmAllPage++; lmLoadAllQueries(); }
}

function lmLoadAllQueries() {
    if (!lmCurrentJobId) return;
    const exportBtn = document.getElementById('lm-export-all');
    if (exportBtn) exportBtn.href = `/log-manual/api/export/${lmCurrentJobId}?type=individual`;
    const params = new URLSearchParams({
        page: lmAllPage, page_size: lmAllPageSize, sort: lmAllFilters.sort,
    });
    if (lmAllFilters.op) params.set('op', lmAllFilters.op);
    if (lmAllFilters.ns) params.set('ns', lmAllFilters.ns);
    if (lmAllFilters.idx) params.set('idx', lmAllFilters.idx);
    if (lmAllFilters.dur && lmAllFilters.dur !== '0') params.set('dur_min', lmAllFilters.dur);
    if (lmAllFilters.search) params.set('search', lmAllFilters.search);

    const tbody = document.getElementById('lm-all-tbody');
    if (tbody) tbody.innerHTML = '<tr><td colspan="9" class="text-center text-muted py-3">Loading…</td></tr>';

    fetch(`/log-manual/api/individual/${lmCurrentJobId}?${params}`)
        .then(r => r.json())
        .then(data => {
            if (data.error) throw new Error(data.error);
            lmAllTotal = data.total;
            lmAllPageRows = data.rows || [];
            lmRenderAllTable();
        })
        .catch(e => {
            if (tbody) tbody.innerHTML = `<tr><td colspan="9" class="text-center text-muted py-3">Could not load: ${e.message}</td></tr>`;
        });
}

function lmRenderAllTable() {
    const s = lmResultData?.summary || {};
    const title = document.getElementById('lm-all-title');
    if (title) title.textContent = `All slow queries — ${lmN(s.total_slow_ops)} individual log entries`;

    const sumEl = document.getElementById('lm-all-summary');
    if (sumEl) sumEl.innerHTML = [
        ['Total', lmN(s.total_slow_ops)],
        ['No index (COLLSCAN)', lmN(s.collscans)],
        ['Worst duration', lmMs(s.p99_ms)],
        ['Average duration', lmMs(s.avg_ms)],
    ].map(([l,v]) => `<div style="background:var(--dba-bg-card);border:0.5px solid var(--dba-border);
            border-radius:8px;padding:8px 14px">
            <div style="font-size:10px;color:var(--dba-text-4)">${l}</div>
            <div style="font-size:15px;font-weight:500">${v}</div>
        </div>`).join('');

    const totalPages = Math.max(1, Math.ceil(lmAllTotal / lmAllPageSize));
    const countEl = document.getElementById('lm-all-count');
    if (countEl) countEl.textContent = `${lmAllTotal} matching entries`;
    const pageEl = document.getElementById('lm-all-page-info');
    if (pageEl) pageEl.textContent = `Page ${lmAllPage} of ${totalPages}`;

    const tbody = document.getElementById('lm-all-tbody');
    if (!lmAllPageRows.length) {
        tbody.innerHTML = '<tr><td colspan="9" class="text-center text-muted py-3">No matching entries</td></tr>';
        return;
    }
    const start = (lmAllPage - 1) * lmAllPageSize;
    tbody.innerHTML = lmAllPageRows.map((r, i) => {
        const durC = r.duration_ms > 5000 ? 'var(--dba-red)' : r.duration_ms > 1000 ? 'var(--dba-amber)' : '';
        const idx  = lmIndexBadge(r.plan_summary || r.index_used);
        const pat  = (r.pattern||'').slice(0,60);
        return `<tr style="cursor:pointer" onclick="lmShowAllDetail(${i})">
            <td style="color:var(--dba-text-4)">${start+i+1}</td>
            <td style="font-size:10px;font-family:monospace;color:var(--dba-text-4)">${lmFormatTs(r.timestamp)}</td>
            <td><span class="badge bg-secondary" style="font-size:9px">${r.namespace||'—'}</span></td>
            <td><span class="badge bg-info" style="font-size:9px">${r.op||'—'}</span></td>
            <td style="font-weight:500;color:${durC}">${lmMs(r.duration_ms)}</td>
            <td style="font-size:10px">${lmN(r.docs_examined)}</td>
            <td style="font-size:10px">${lmN(r.docs_returned)}</td>
            <td><span class="badge bg-${idx.cls}" style="font-size:9px">${idx.label}</span></td>
            <td><div style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                            max-width:220px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                     title="${(r.pattern||'').replace(/"/g,'')}">${pat}</div></td>
        </tr>`;
    }).join('');
}

function lmShowAllDetail(i) {
    const r = lmAllPageRows[i];
    if (!r) return;
    const engine = lmResultData?.engine || 'mongodb';
    const idx = lmIndexBadge(r.plan_summary || r.index_used);
    const noIdxMsg = (r.plan_summary||'').includes('COLLSCAN');

    let rawPretty = r.raw_line || '';
    try { rawPretty = JSON.stringify(JSON.parse(r.raw_line), null, 2); } catch (e) { /* not JSON, keep raw text */ }

    const panel = document.getElementById('lm-all-detail');
    panel.style.display = 'block';
    document.getElementById('lm-all-detail-body').innerHTML = `
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
            <span class="badge bg-${idx.cls}">${idx.label}</span>
            <span class="badge bg-info">${r.op||'command'}</span>
            <span class="badge bg-secondary" style="font-size:10px">${r.namespace||'—'}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--dba-text-4)">${lmFormatTs(r.timestamp)} · ${lmMs(r.duration_ms)}</span>
        </div>
        <div class="d-flex border-bottom mb-2" style="gap:0" id="lm-ad-tabs">
            <button class="lm-tab active" style="font-size:11px" onclick="lmAdTab('raw',this)">Raw log entry</button>
            <button class="lm-tab" style="font-size:11px" onclick="lmAdTab('meaning',this)">What this means</button>
            <button class="lm-tab" style="font-size:11px" onclick="lmAdTab('fix',this)">Fix it</button>
        </div>
        <div id="ad-raw" class="lm-ad-panel">
            <pre style="font-size:10px;background:var(--dba-bg-hover);border-radius:6px;padding:10px 12px;
                        color:var(--dba-text-1);white-space:pre-wrap;word-break:break-all;
                        max-height:320px;overflow-y:auto;font-family:monospace">${rawPretty.replace(/</g,'&lt;')}</pre>
        </div>
        <div id="ad-meaning" class="lm-ad-panel" style="display:none">
            ${lmAdMeaningHtml(r, idx, noIdxMsg)}
        </div>
        <div id="ad-fix" class="lm-ad-panel" style="display:none">
            ${lmPdFixHtml({namespace:r.namespace, pattern:r.pattern, filter_fields:[]}, engine)}
        </div>`;
    document.getElementById('lm-all-detail').scrollIntoView({behavior:'smooth'});
}

function lmAdTab(name, btn) {
    document.querySelectorAll('#lm-ad-tabs .lm-tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.lm-ad-panel').forEach(p => p.style.display = 'none');
    btn.classList.add('active');
    document.getElementById(`ad-${name}`).style.display = 'block';
}

function lmAdMeaningHtml(r, idx, noIdxMsg) {
    const scanRatio = r.docs_examined && r.docs_returned
        ? (r.docs_examined / Math.max(1, r.docs_returned)).toFixed(1) : '—';
    const efficiency = r.docs_examined && r.docs_returned && r.docs_returned > 0
        ? ((r.docs_returned / r.docs_examined) * 100).toFixed(2) + '%' : '—';
    return `<div style="padding:10px 12px;background:${noIdxMsg?'var(--dba-red-bg)':'var(--dba-bg-hover)'};
                border-radius:6px;font-size:12px;color:${noIdxMsg?'var(--dba-red)':'var(--dba-text-2)'};line-height:1.8">
        ${noIdxMsg ? `
            <strong>No index used (${idx.label}):</strong> this specific execution scanned the entire collection/table.
            For every document/row returned, roughly <strong>${scanRatio}</strong> were examined and discarded —
            an efficiency of just <strong>${efficiency}</strong>. It took <strong>${lmMs(r.duration_ms)}</strong> to run.
        ` : `
            <strong>Index used:</strong> ${idx.label}. This execution used an index but still took
            <strong>${lmMs(r.duration_ms)}</strong>. If this is unusually slow for its pattern, check whether an
            unusual parameter value (e.g. a wide date range, or an uncommon filter combination) is responsible —
            that's exactly what individual entries like this one can reveal that pattern-level averages can't.
        `}
    </div>`;
}
