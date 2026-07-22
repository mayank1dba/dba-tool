/**
 * Log Insight Manually — frontend JS
 * Select server → select file → run diagnosis → view results
 */

let lmServers   = [];
let lmSelected  = { server_id: null, server_name: null, engine: null, filename: null };
let lmAllQueries = [];
let lmTopIndividual = [];
let lmCurrentJobId = null;
let lmPollTimer = null;
let lmEngFilter = '';

// ── init ──────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', lmLoadServers);

function lmLoadServers() {
    fetch('/log-manual/api/servers')
        .then(r => r.json())
        .then(data => { lmServers = data; lmRenderServerList(data); })
        .catch(() => {
            document.getElementById('lm-server-list').innerHTML =
                '<div style="font-size:12px;color:var(--dba-text-4)">Could not load servers.</div>';
        });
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
    document.getElementById('lm-results').style.display = 'none';
    document.getElementById('lm-selected-summary').style.display = 'none';

    fetch(`/log-manual/api/scan/${id}`)
        .then(r => r.json())
        .then(data => lmRenderFileList(data));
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

// ── view latest results for a file (no re-run) ───────────────────────────
function lmViewLatest(serverId, filename) {
    const url = `/log-manual/api/latest/${serverId}/${encodeURIComponent(filename)}`;
    fetch(url)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(data => {
            document.getElementById('lm-results').style.display = 'block';
            document.getElementById('lm-export-btn').href = '#';
            lmRenderResults(data);
            document.getElementById('lm-results').scrollIntoView({behavior:'smooth'});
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
                    // Job not found (yet) — leave the bar as-is and just show a
                    // status line instead of writing an invalid width/undefined text.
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

// ── load and render results ───────────────────────────────────────────────
function lmLoadResults(jobId) {
    fetch(`/log-manual/api/results/${jobId}`)
        .then(r => r.json())
        .then(data => {
            document.getElementById('lm-results').style.display = 'block';
            document.getElementById('lm-export-btn').href = `/log-manual/api/export/${jobId}`;
            lmRenderResults(data);
            document.getElementById('lm-results').scrollIntoView({behavior:'smooth'});
        })
        .catch(e => {
            console.error('Load results failed:', e);
            const pMsg = document.getElementById('lm-progress-msg');
            if (pMsg) pMsg.innerHTML = `Results ready — <a href="#"
                onclick="lmViewLatest(${lmSelected.server_id},'${lmSelected.filename}');return false"
                style="color:var(--dba-blue)">click here to load</a>`;
        });
}

// ── render results ────────────────────────────────────────────────────────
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

function lmFormatTs(ts) {
    return ts ? ts.toString().slice(0,19).replace('T',' ') : '—';
}

function lmRenderResults(data) {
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

    // Clear any stale 0ms display first
    document.getElementById('lm-chips').innerHTML = '';

    // Summary chips
    const chips = [
        {label:'Slow Queries Found', term:'Slow ops', val:lmN(s.total_slow_ops),
         color:s.total_slow_ops>10000?'var(--dba-red)':'var(--dba-text-1)',
         help:`How many times a query ran slower than your threshold of ${data.threshold_ms}ms. Each repeat of the same query counts separately.`},
        {label:'Worst Case', term:'P99', val:lmMs(s.p99_ms),
         color:s.p99_ms>5000?'var(--dba-red)':s.p99_ms>1000?'var(--dba-amber)':'var(--dba-text-1)',
         help:'99 out of 100 slow queries finished faster than this — close to the worst experience a real user felt.'},
        {label:'Typical Slow Case', term:'P95', val:lmMs(s.p95_ms),
         color:s.p95_ms>1000?'var(--dba-amber)':'var(--dba-text-1)',
         help:'95 out of 100 slow queries finished faster than this.'},
        {label:'Average Time', term:null, val:lmMs(s.avg_ms), color:'var(--dba-text-1)',
         help:'The average time these slow queries took to complete.'},
        {label:'No Index Used', term:'COLLSCAN', val:lmN(s.collscans),
         color:s.collscans>0?'var(--dba-red)':'var(--dba-green)',
         help:'Queries that had to check every single record because no index could jump straight to the right ones — the #1 fixable cause of a slow database.'},
        {label:'No Limit Set', term:'no limit()', val:lmN(s.no_limit),
         color:s.no_limit>0?'var(--dba-amber)':'var(--dba-green)',
         help:"Queries that didn't cap how many results to return — these can pull back far more data than needed and slow the whole system down."},
        {label:'Unique Query Types', term:'Patterns', val:lmN(s.unique_patterns), color:'var(--dba-text-1)',
         help:'The number of distinct kinds of queries found — the same query run 1,000 times with different values still counts once.'},
        {label:'Log Lines Scanned', term:null, val:lmN(s.log_lines_scanned), color:'var(--dba-text-1)',
         help:'Total lines read from the log file to produce this report.'},
    ];
    document.getElementById('lm-chips').innerHTML = chips.map(c =>
        `<div style="background:var(--dba-bg-card);border:0.5px solid var(--dba-border);
                     border-radius:8px;padding:8px 14px;min-width:95px">
            <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">
                ${c.label}${c.term ? ` (${c.term})` : ''} ${lmHelp(c.help)}
            </div>
            <div style="font-size:18px;font-weight:500;color:${c.color}">${c.val}</div>
         </div>`
    ).join('');
    lmInitTooltips(document.getElementById('lm-chips'));

    // Findings
    lmRenderInsights(data.insights || []);

    // Queries
    lmAllQueries = data.top_queries || [];
    lmAllQueries.forEach((q, i) => q._idx = i);
    lmRenderQueryTable(lmAllQueries);
    lmInitTooltips(document.getElementById('tab-queries'));

    // Top 100 individual slow queries (real values, not grouped by pattern)
    lmTopIndividual = data.top_individual_queries || [];
    lmTopIndividual.forEach((q, i) => q._idx = i);
    lmRenderTopIndividual(lmTopIndividual);
    lmInitTooltips(document.getElementById('tab-top-individual'));

    // Timeline
    lmRenderTimeline(data.timeline || {});

    // Suggestions
    lmRenderSuggestions(data.index_suggestions || []);

    // Patterns
    lmRenderPatterns(lmAllQueries);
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
            </div>
         </div>`
    ).join('');
}

// ── query table ───────────────────────────────────────────────────────────
function lmFilterOp(op) { lmRenderQueryTable(lmAllQueries, op, ''); }
function lmSearchQuery(q) {
    const op = document.getElementById('lm-op-filter')?.value || '';
    lmRenderQueryTable(lmAllQueries, op, q);
}

function lmRenderQueryTable(queries, opFilter='', search='') {
    let filtered = queries;
    if (opFilter) filtered = filtered.filter(q =>
        (q.op||'').toLowerCase() === opFilter.toLowerCase());
    if (search) filtered = filtered.filter(q =>
        (q.pattern||q.query_shape||'').toLowerCase().includes(search.toLowerCase()));

    document.getElementById('lm-q-count').textContent = `${filtered.length} patterns`;
    const tbody = document.getElementById('lm-query-tbody');
    if (!filtered.length) {
        tbody.innerHTML = '<tr><td colspan="10" class="text-center text-muted py-3">No matching queries</td></tr>';
        return;
    }

    tbody.innerHTML = filtered.slice(0,100).map((q, i) => {
        const avgC  = q.avg_ms > 5000 ? 'var(--dba-red)' : q.avg_ms > 1000 ? 'var(--dba-amber)' : '';
        const idxB  = q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN'
            ? 'danger' : q.plan_summary === 'IXSCAN' || q.index_used === 'IXSCAN' ? 'success' : 'secondary';
        const idxL  = q.index_used || q.plan_summary || '—';
        const pat   = (q.pattern||q.query_shape||'').slice(0,55);
        const exam  = q.docs_examined
            ? (q.docs_returned
                ? `${lmN(q.docs_examined)} &rarr; ${lmN(q.docs_returned)}`
                : lmN(q.docs_examined))
            : '—';
        return `<tr style="cursor:pointer" onclick="lmShowDetail(${q._idx})">
            <td style="color:var(--dba-text-4)">${i+1}</td>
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
            <td><span class="badge bg-${idxB}" style="font-size:9px">${idxL}</span></td>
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
    if (opFilter) filtered = filtered.filter(q =>
        (q.op||'').toLowerCase() === opFilter.toLowerCase());
    if (search) filtered = filtered.filter(q =>
        (q.pattern||'').toLowerCase().includes(search.toLowerCase()));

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
        const idxB = q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN'
            ? 'danger' : q.plan_summary === 'IXSCAN' || q.index_used === 'IXSCAN' ? 'success' : 'secondary';
        const idxL = q.index_used || q.plan_summary || '—';
        const pat  = (q.pattern||'').slice(0,70);
        const exam = q.docs_examined
            ? (q.docs_returned
                ? `${lmN(q.docs_examined)} &rarr; ${lmN(q.docs_returned)}`
                : lmN(q.docs_examined))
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
            <td><span class="badge bg-${idxB}" style="font-size:9px">${idxL}</span></td>
            <td style="font-size:10px;color:var(--dba-text-4);font-family:monospace">${lmFormatTs(q.timestamp)}</td>
        </tr>`;
    }).join('');
}

// ── query detail ──────────────────────────────────────────────────────────
function lmShowDetail(idx, source='pattern') {
    const q = (source === 'individual' ? lmTopIndividual : lmAllQueries)[idx];
    if (!q) return;
    const isCollscan = q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN';
    const efficiency = q.docs_examined && q.docs_returned && q.docs_returned > 0
        ? ((q.docs_returned / q.docs_examined) * 100).toFixed(4) + '%' : '—';

    document.getElementById('lm-detail').style.display = 'block';

    const planBadge = q.plan_summary === 'COLLSCAN' ? 'danger'
                    : (q.plan_summary||'').startsWith('IXSCAN') ? 'success' : 'secondary';
    const planLabel = q.plan_summary || q.index_used || 'Unknown';
    const noIdxMsg  = q.no_index || q.plan_summary === 'COLLSCAN';
    const firstSeen = q.first_seen ? q.first_seen.toString().slice(0,19).replace('T',' ') : '—';
    const lastSeen  = q.last_seen  ? q.last_seen.toString().slice(0,19).replace('T',' ')  : '—';

    document.getElementById('lm-detail-body').innerHTML = `
        <!-- header badges -->
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">
            <span class="badge bg-${planBadge}">${planLabel}</span>
            <span class="badge bg-info">${q.op||'command'}</span>
            <span class="badge bg-secondary" style="font-size:10px">${q.namespace||'—'}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--dba-text-4)">
                ${lmN(q.count)} occurrences · ${lmMs(q.total_ms)} total
            </span>
        </div>

        <!-- full query pattern -->
        <div style="font-size:10px;font-weight:500;color:var(--dba-text-4);
                    text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">
            Query pattern (normalized)
        </div>
        <pre style="font-size:11px;background:var(--dba-bg-hover);border-radius:6px;
                    padding:10px 12px;color:var(--dba-text-1);line-height:1.7;
                    white-space:pre-wrap;word-break:break-all;margin-bottom:12px;
                    max-height:200px;overflow-y:auto;font-family:monospace">${
            (q.pattern||q.query||'—').replace(/</g,'&lt;')
        }</pre>

        <!-- stats grid -->
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:12px">
            ${[
                ['Count',         lmN(q.count),          '', null],
                ['Avg latency',   lmMs(q.avg_ms),        q.avg_ms>5000?'var(--dba-red)':q.avg_ms>1000?'var(--dba-amber)':'', null],
                ['P99 latency',   lmMs(q.p99_ms),        q.p99_ms>5000?'var(--dba-red)':'var(--dba-amber)',
                 '99 out of 100 runs of this query were faster than this — close to its worst-case time.'],
                ['Min latency',   lmMs(q.min_ms),        '', 'The fastest this query pattern was ever seen to run.'],
                ['Total time',    lmMs(q.total_ms),      'var(--dba-amber)', null],
                ['Docs examined', lmN(q.docs_examined),  q.docs_examined>10000?'var(--dba-red)':'',
                 'How many records the database had to look through to answer this query.'],
                ['Docs returned', lmN(q.docs_returned),  '', 'How many records the query actually needed/returned.'],
                ['Efficiency',    efficiency,             efficiency==='—'||parseFloat(efficiency)<1?'var(--dba-red)':'',
                 'Returned records as a percentage of records examined. Low = the database did a lot of unnecessary work.'],
            ].map(([l,v,c,h])=>
                `<div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                    <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">${l}${h ? ' ' + lmHelp(h) : ''}</div>
                    <div style="font-size:13px;font-weight:500;color:${c||'var(--dba-text-1)'}">${v}</div>
                 </div>`
            ).join('')}
        </div>

        <!-- time range -->
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:12px">
            <div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">First seen</div>
                <div style="font-size:12px;font-family:monospace">${firstSeen}</div>
            </div>
            <div style="background:var(--dba-bg-hover);border-radius:6px;padding:8px 10px">
                <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">Last seen</div>
                <div style="font-size:12px;font-family:monospace">${lastSeen}</div>
            </div>
        </div>

        <!-- plain english explanation -->
        <div style="padding:10px 12px;background:${noIdxMsg?'var(--dba-red-bg)':'var(--dba-bg-hover)'};
                    border-radius:6px;font-size:11px;
                    color:${noIdxMsg?'var(--dba-red)':'var(--dba-text-2)'};line-height:1.7">
            ${noIdxMsg ? `
            <strong>No index used (COLLSCAN):</strong> MongoDB scanned the entire collection for every one of these
            ${lmN(q.count)} queries. For every ${lmN(q.docs_returned)||1} document(s) returned, 
            ${lmN(q.docs_examined)} were examined. 
            Creating an index on the query filter fields would reduce latency from 
            <strong>${lmMs(q.avg_ms)}</strong> to under 10ms — a potential 
            <strong>${q.avg_ms > 0 ? Math.round(q.avg_ms/10).toLocaleString() : '?'}× speedup</strong>.
            ` : `
            <strong>Index used:</strong> ${planLabel}. 
            This query is using an index but still running slowly. 
            Check if the index is selective enough, or if query results could be cached.
            ${q.docs_examined > q.docs_returned * 100 ? '<br><strong>High scan ratio</strong> — index may not be optimal for this query shape.' : ''}
            `}
        </div>`;

    lmInitTooltips(document.getElementById('lm-detail-body'));
    document.getElementById('lm-detail').scrollIntoView({behavior:'smooth'});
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

    // Labels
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

// ── patterns ──────────────────────────────────────────────────────────────
function lmRenderPatterns(queries) {
    const el = document.getElementById('lm-patterns');
    el.innerHTML = queries.slice(0,20).map(q => {
        const isC = q.plan_summary==='COLLSCAN'||q.index_used==='COLLSCAN';
        const dot = isC?'var(--dba-red)':q.avg_ms>1000?'var(--dba-amber)':'var(--dba-green)';
        return `<div style="display:flex;align-items:center;gap:8px;padding:7px 0;
                            border-bottom:0.5px solid var(--dba-border)">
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

// ── tabs ──────────────────────────────────────────────────────────────────
function lmTab(name, btn) {
    document.querySelectorAll('.lm-tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.lm-panel').forEach(p => p.style.display = 'none');
    btn.classList.add('active');
    document.getElementById(`tab-${name}`).style.display = 'block';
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
