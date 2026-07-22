/**
 * Log Analyzer — frontend JS
 */

let laSelected = { server: null, date: null, engine: null };
let laPollTimer = null;
let laResults   = null;

// ── init ──────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', laLoadServers);

function laLoadServers() {
    fetch('/slow-log-insights/api/servers')
        .then(r => r.json())
        .then(servers => laRenderServerList(servers))
        .catch(() => {
            document.getElementById('la-server-list').innerHTML =
                '<div style="font-size:12px;color:var(--dba-text-4)">No logs found yet. See push instructions below.</div>';
        });
}

// ── server list ───────────────────────────────────────────────────────────
function laRenderServerList(servers) {
    const el = document.getElementById('la-server-list');
    if (!servers.length) {
        el.innerHTML = `<div style="font-size:12px;color:var(--dba-text-4)">
            No log files received yet.<br><br>
            Configure DB servers to push logs nightly using the scripts below.
        </div>`;
        return;
    }
    // Group by engine
    const engines = {};
    servers.forEach(s => {
        const e = s.engine || 'unknown';
        (engines[e] = engines[e] || []).push(s);
    });
    let html = '';
    const engColors = {
        mongodb: 'var(--dba-green)', mysql: 'var(--dba-blue)',
        mariadb: '#7c3aed', postgresql: '#0f766e', unknown: 'var(--dba-text-4)',
    };
    Object.entries(engines).forEach(([eng, list]) => {
        const c = engColors[eng] || engColors.unknown;
        html += `<div style="font-size:10px;font-weight:600;text-transform:uppercase;
                    letter-spacing:.05em;color:var(--dba-text-4);margin:8px 0 4px;
                    display:flex;align-items:center;gap:5px">
                    <span style="width:8px;height:8px;border-radius:50%;background:${c};display:inline-block"></span>
                    ${eng} (${list.length})
                 </div>`;
        list.forEach(s => {
            const statusColor = s.status === 'parsed' ? 'var(--dba-green)' :
                                s.status === 'received' ? 'var(--dba-amber)' : 'var(--dba-text-4)';
            const active = laSelected.server === s.name ? 'background:var(--dba-bg-hover);' : '';
            html += `<div onclick="laSelectServer('${s.name}','${s.engine}')"
                         style="${active}cursor:pointer;padding:6px 8px;border-radius:6px;
                                margin-bottom:2px;border:0.5px solid transparent;
                                transition:background .1s"
                         class="la-srv-item"
                         onmouseover="this.style.background='var(--dba-bg-hover)'"
                         onmouseout="this.style.background='${laSelected.server===s.name?'var(--dba-bg-hover)':'transparent'}'">
                <div style="font-size:12px;font-weight:500;color:var(--dba-text-1)">${s.name}</div>
                <div style="font-size:10px;color:var(--dba-text-4);display:flex;gap:8px;margin-top:2px">
                    <span style="color:${statusColor}">● ${s.status || 'no files'}</span>
                    ${s.slow_ops ? `<span>${Number(s.slow_ops).toLocaleString()} slow ops</span>` : ''}
                    ${s.last_push ? `<span>${s.last_push.slice(0,10)}</span>` : ''}
                </div>
            </div>`;
        });
    });
    el.innerHTML = html;
}

// ── select server → show files ────────────────────────────────────────────
function laSelectServer(name, engine) {
    laSelected.server = name;
    laSelected.engine = engine;
    laSelected.date   = null;
    document.getElementById('la-results').style.display = 'none';

    const panel = document.getElementById('la-file-panel');
    panel.style.display = 'block';
    document.getElementById('la-file-title').textContent = name;
    document.getElementById('la-file-list').innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">Loading…</div>';
    document.getElementById('la-parse-btn').disabled = true;
    laLoadServers(); // refresh server list to highlight selection

    fetch(`/slow-log-insights/api/files/${encodeURIComponent(name)}`)
        .then(r => r.json())
        .then(files => laRenderFileList(files));
}

function laRenderFileList(files) {
    const el = document.getElementById('la-file-list');
    if (!files.length) {
        el.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">No log files found for this server.</div>';
        return;
    }
    let html = '<div style="display:grid;grid-template-columns:1fr 1fr;gap:6px">';
    files.forEach(f => {
        const statusBadge = f.parsed
            ? `<span style="font-size:9px;background:var(--dba-green-bg);color:var(--dba-green);padding:1px 6px;border-radius:3px">Parsed · ${Number(f.slow_ops).toLocaleString()} ops</span>`
            : `<span style="font-size:9px;background:var(--dba-amber-bg);color:var(--dba-amber);padding:1px 6px;border-radius:3px">Not parsed</span>`;
        const isSelected = laSelected.date === f.date;
        html += `<div onclick="laSelectFile('${f.date}','${f.filename}')"
                      style="padding:7px 10px;border-radius:7px;cursor:pointer;
                             border:1px solid ${isSelected?'var(--dba-blue)':'var(--dba-border)'};
                             background:${isSelected?'var(--dba-blue-bg)':'var(--dba-bg-card)'};
                             transition:all .1s">
                    <div style="font-size:12px;font-weight:500;color:var(--dba-text-1)">${f.date}</div>
                    <div style="font-size:10px;color:var(--dba-text-4);margin:2px 0">${f.size_mb} MB</div>
                    ${statusBadge}
                    ${f.parsed ? `<br><button onclick="event.stopPropagation();laViewResults('${f.date}')"
                        style="font-size:10px;margin-top:4px;padding:2px 8px;border-radius:4px;
                               border:0.5px solid var(--dba-border);background:transparent;cursor:pointer;
                               color:var(--dba-blue)">View results</button>` : ''}
                 </div>`;
    });
    html += '</div>';
    el.innerHTML = html;
}

function laSelectFile(date, filename) {
    laSelected.date     = date;
    laSelected.filename = filename;
    document.getElementById('la-parse-btn').disabled = false;
    laRenderFileList([]); // force re-render by calling select server
    document.querySelectorAll('.la-file-item').forEach(el => el.classList.remove('selected'));
    laSelectServer(laSelected.server, laSelected.engine);
}

// ── parse ─────────────────────────────────────────────────────────────────
function laParseSelected() {
    if (!laSelected.server || !laSelected.date) return;
    const prog = document.getElementById('la-parse-progress');
    prog.style.display = 'block';
    document.getElementById('la-parse-btn').disabled = true;

    fetch('/slow-log-insights/api/parse', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ server: laSelected.server, date: laSelected.date }),
    })
    .then(r => r.json())
    .then(d => {
        if (d.job_id) laPollJob(d.job_id);
        else alert(d.error || 'Failed to start parse');
    });
}

function laPollJob(jobId) {
    clearInterval(laPollTimer);
    laPollTimer = setInterval(() => {
        fetch(`/slow-log-insights/api/status/${jobId}`)
            .then(r => r.json())
            .then(job => {
                document.getElementById('la-pbar').style.width = `${job.progress}%`;
                document.getElementById('la-progress-msg').textContent = job.message || '';
                if (job.status === 'done') {
                    clearInterval(laPollTimer);
                    setTimeout(() => laViewResults(laSelected.date), 500);
                } else if (job.status === 'error') {
                    clearInterval(laPollTimer);
                    document.getElementById('la-progress-msg').textContent = `Error: ${job.message}`;
                    document.getElementById('la-progress-msg').style.color = 'var(--dba-red)';
                }
            });
    }, 1500);
}

// ── view results ──────────────────────────────────────────────────────────
function laViewResults(date) {
    laSelected.date = date;
    document.getElementById('la-parse-progress').style.display = 'none';
    document.getElementById('la-results').style.display = 'block';

    fetch(`/slow-log-insights/api/results/${encodeURIComponent(laSelected.server)}/${date}`)
        .then(r => r.json())
        .then(data => {
            laResults = data;
            laRenderResults(data);
            const exportBtn = document.getElementById('la-export-btn');
            exportBtn.href = `/slow-log-insights/api/export/${encodeURIComponent(laSelected.server)}/${date}`;
        })
        .catch(() => alert('Could not load results'));
}

// ── render results ────────────────────────────────────────────────────────
function laRenderResults(data) {
    const s = data.summary || {};

    // Summary chips
    const chips = [
        { label:'Slow ops',      val: Number(s.total_slow_ops||0).toLocaleString(), color: s.total_slow_ops > 10000 ? 'var(--dba-red)' : 'var(--dba-text-1)' },
        { label:'P99 latency',   val: laFmtMs(s.p99_ms),  color: s.p99_ms > 5000 ? 'var(--dba-red)' : s.p99_ms > 1000 ? 'var(--dba-amber)' : 'var(--dba-text-1)' },
        { label:'P95 latency',   val: laFmtMs(s.p95_ms),  color: s.p95_ms > 1000 ? 'var(--dba-amber)' : 'var(--dba-text-1)' },
        { label:'Avg latency',   val: laFmtMs(s.avg_ms),  color: 'var(--dba-text-1)' },
        { label:'COLLSCAN',      val: Number(s.collscans||0).toLocaleString(), color: s.collscans > 0 ? 'var(--dba-red)' : 'var(--dba-green)' },
        { label:'No limit()',    val: Number(s.no_limit||0).toLocaleString(), color: s.no_limit > 0 ? 'var(--dba-amber)' : 'var(--dba-green)' },
        { label:'Patterns',      val: Number(s.unique_patterns||0).toLocaleString(), color: 'var(--dba-text-1)' },
    ];
    document.getElementById('la-summary-chips').innerHTML = chips.map(c =>
        `<div style="background:var(--dba-bg-card);border:0.5px solid var(--dba-border);border-radius:8px;padding:8px 14px;min-width:90px">
            <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:3px">${c.label}</div>
            <div style="font-size:18px;font-weight:500;color:${c.color}">${c.val}</div>
         </div>`
    ).join('');

    // Insights
    const insightColors = { critical:'var(--dba-red)', warning:'var(--dba-amber)', ok:'var(--dba-green)' };
    const insightBg     = { critical:'var(--dba-red-bg)', warning:'var(--dba-amber-bg)', ok:'var(--dba-green-bg)' };
    const insightIcon   = { critical:'ti-alert-circle', warning:'ti-alert-triangle', ok:'ti-circle-check' };
    document.getElementById('la-insights').innerHTML = (data.insights || []).map(ins =>
        `<div style="display:flex;gap:8px;padding:10px 12px;border-radius:8px;
                     background:${insightBg[ins.level]||'var(--dba-bg-hover)'};
                     border:0.5px solid ${insightColors[ins.level]||'var(--dba-border)'};
                     margin-bottom:6px">
            <i class="ti ${insightIcon[ins.level]||'ti-info-circle'}" 
               style="font-size:14px;color:${insightColors[ins.level]};flex-shrink:0;margin-top:1px" aria-hidden="true"></i>
            <div>
                <div style="font-size:12px;font-weight:500;color:${insightColors[ins.level]};margin-bottom:2px">${ins.title}</div>
                <div style="font-size:11px;color:var(--dba-text-2);line-height:1.5">${ins.body}</div>
            </div>
         </div>`
    ).join('');

    // Timeline
    laRenderTimeline(data.timeline || {});

    // Query table
    laRenderQueryTable(data.top_queries || []);

    // Suggestions
    laRenderSuggestions(data.index_suggestions || []);

    // Patterns
    laRenderPatterns(data.top_queries || []);

    document.getElementById('la-results').scrollIntoView({ behavior:'smooth' });
}

function laFmtMs(ms) {
    if (!ms) return '0ms';
    if (ms >= 60000) return `${(ms/60000).toFixed(1)}m`;
    if (ms >= 1000)  return `${(ms/1000).toFixed(1)}s`;
    return `${Math.round(ms)}ms`;
}

// ── timeline ──────────────────────────────────────────────────────────────
function laRenderTimeline(timeline) {
    const wrap = document.getElementById('la-timeline');
    wrap.innerHTML = '';
    const entries = Object.entries(timeline).sort((a,b) => a[0].localeCompare(b[0]));
    if (!entries.length) return;

    const maxTotal = Math.max(...entries.map(([,v]) => (v.gte5s||0)+(v['1to5s']||0)+(v.lt1s||0)), 1);
    const H = 64;
    const bw = Math.max(4, Math.floor((wrap.offsetWidth || 600) / entries.length) - 1);

    entries.forEach(([hour, v], i) => {
        const total = (v.gte5s||0) + (v['1to5s']||0) + (v.lt1s||0);
        const h1 = Math.round((v.lt1s||0) / maxTotal * H);
        const h2 = Math.round((v['1to5s']||0) / maxTotal * H);
        const h3 = Math.round((v.gte5s||0) / maxTotal * H);
        [[h1,'var(--dba-blue)',0],[h2,'var(--dba-amber)',h1],[h3,'var(--dba-red)',h1+h2]].forEach(([h,col,bot]) => {
            if (!h) return;
            const b = document.createElement('div');
            b.style.cssText = `position:absolute;left:${i*(bw+1)}px;width:${bw}px;height:${h}px;bottom:${bot}px;background:${col};border-radius:1px 1px 0 0`;
            b.title = `${hour}: ${total} slow ops`;
            wrap.appendChild(b);
        });
    });
}

// ── query table ───────────────────────────────────────────────────────────
let laAllQueries = [];

function laRenderQueryTable(queries) {
    laAllQueries = queries;
    laFilterTable('');
}

function laFilterTable(opFilter) {
    const queries = opFilter
        ? laAllQueries.filter(q => (q.op||'').toLowerCase() === opFilter.toLowerCase())
        : laAllQueries;
    document.getElementById('la-q-count').textContent = `(${queries.length} patterns)`;
    const tbody = document.getElementById('la-query-tbody');
    if (!queries.length) { tbody.innerHTML = '<tr><td colspan="10" class="text-center text-muted">No queries</td></tr>'; return; }

    tbody.innerHTML = queries.slice(0,50).map((q, i) => {
        const avgColor   = q.avg_ms > 5000 ? 'var(--dba-red)' : q.avg_ms > 1000 ? 'var(--dba-amber)' : '';
        const idxClass   = q.index_used === 'COLLSCAN' || q.plan_summary === 'COLLSCAN'
            ? 'danger' : q.index_used === 'IXSCAN' ? 'success' : 'secondary';
        const idxLabel   = q.index_used || q.plan_summary || '—';
        const examRatio  = q.docs_examined && q.docs_returned
            ? Math.round(q.docs_examined / Math.max(q.docs_returned,1)).toLocaleString() + ':1'
            : q.docs_examined ? Number(q.docs_examined).toLocaleString() : '—';
        const totalFmt   = laFmtMs(q.total_ms);
        const pattern    = (q.pattern || q.query_shape || '').slice(0, 60);

        return `<tr style="cursor:pointer" onclick="laShowDetail(${i})">
            <td style="color:var(--dba-text-4)">${i+1}</td>
            <td>
                <div style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                            max-width:220px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                     title="${(q.pattern||q.query||'').replace(/"/g,'&quot;')}">${pattern}</div>
            </td>
            <td><span class="badge bg-secondary" style="font-size:9px">${q.namespace||'—'}</span></td>
            <td><span class="badge bg-info" style="font-size:9px">${q.op||'—'}</span></td>
            <td>${Number(q.count||0).toLocaleString()}</td>
            <td style="font-weight:500;color:${avgColor}">${laFmtMs(q.avg_ms)}</td>
            <td>${laFmtMs(q.p99_ms)}</td>
            <td style="font-weight:500">${totalFmt}</td>
            <td style="font-size:10px">${examRatio}</td>
            <td><span class="badge bg-${idxClass}" style="font-size:9px">${idxLabel}</span></td>
        </tr>`;
    }).join('');
}

// ── query detail ──────────────────────────────────────────────────────────
function laShowDetail(idx) {
    const q = laAllQueries[idx];
    if (!q) return;
    const panel = document.getElementById('la-detail-panel');
    const body  = document.getElementById('la-detail-body');
    panel.style.display = 'block';

    const idxColor = q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN'
        ? 'var(--dba-red)' : 'var(--dba-green)';
    const efficiency = q.docs_examined && q.docs_returned && q.docs_returned > 0
        ? ((q.docs_returned / q.docs_examined) * 100).toFixed(4) + '%' : '—';

    body.innerHTML = `
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
            <span class="badge bg-${q.plan_summary==='COLLSCAN'?'danger':'success'}">${q.plan_summary||q.index_used||'—'}</span>
            <span class="badge bg-info">${q.op||'—'}</span>
            <span class="badge bg-secondary">${q.namespace||'—'}</span>
            <span style="margin-left:auto;font-size:11px;color:var(--dba-text-4)">${Number(q.count||0).toLocaleString()} occurrences · ${laFmtMs(q.total_ms)} total time</span>
        </div>
        <div style="font-family:monospace;font-size:11px;background:var(--dba-bg-hover);
                    border-radius:6px;padding:10px;color:var(--dba-text-2);
                    margin-bottom:12px;line-height:1.7;word-break:break-all">
            ${(q.pattern||q.query||'—').replace(/</g,'&lt;')}
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
            ${[['Min',laFmtMs(q.min_ms)],['Avg',laFmtMs(q.avg_ms),'var(--dba-amber)'],
               ['P99',laFmtMs(q.p99_ms),'var(--dba-red)'],['Count',Number(q.count||0).toLocaleString()],
               ['Docs examined',Number(q.docs_examined||0).toLocaleString()],
               ['Efficiency',efficiency]].map(([l,v,c]) =>
                `<div style="background:var(--dba-bg-hover);border-radius:6px;padding:7px 10px">
                    <div style="font-size:10px;color:var(--dba-text-4);margin-bottom:2px">${l}</div>
                    <div style="font-size:14px;font-weight:500;color:${c||'var(--dba-text-1)'}">${v}</div>
                 </div>`).join('')}
        </div>
        ${q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN' ? `
        <div style="padding:10px 12px;background:var(--dba-red-bg);border-radius:6px;
                    font-size:11px;color:var(--dba-red);line-height:1.6">
            <strong>What this means:</strong> This query scanned the entire collection — 
            every document was read to find matches. Creating an index on the filter fields 
            would reduce document reads from ${Number(q.docs_examined||0).toLocaleString()} 
            to approximately ${Math.max(q.docs_returned||1, 1).toLocaleString()} per query, 
            bringing latency from ${laFmtMs(q.avg_ms)} to under 10ms.
        </div>` : ''}
    `;
    panel.scrollIntoView({ behavior:'smooth' });
}

// ── index suggestions ─────────────────────────────────────────────────────
function laRenderSuggestions(suggestions) {
    const el = document.getElementById('la-suggestions');
    if (!suggestions.length) {
        el.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4)">No index suggestions — all queries appear to be using indexes.</div>';
        return;
    }
    el.innerHTML = suggestions.map(s => {
        const borderCol = s.impact === 'high' ? 'var(--dba-red)' : 'var(--dba-amber)';
        const labelCol  = s.impact === 'high' ? 'var(--dba-red)' : 'var(--dba-amber)';
        return `<div style="background:var(--dba-bg-hover);border:0.5px solid ${borderCol};
                            border-radius:7px;padding:10px 12px;margin-bottom:8px">
                    <div style="font-size:10px;color:${labelCol};font-weight:500;margin-bottom:5px;text-transform:uppercase">
                        ${s.impact} impact · ${s.note}
                    </div>
                    <code style="font-size:10px;font-family:monospace;color:var(--dba-text-1);
                                 display:block;white-space:pre-wrap;line-height:1.5">${s.cmd}</code>
                </div>`;
    }).join('');
}

// ── patterns ──────────────────────────────────────────────────────────────
function laRenderPatterns(queries) {
    const el = document.getElementById('la-patterns');
    const top = queries.slice(0,10);
    el.innerHTML = top.map(q => {
        const isCollscan = q.plan_summary === 'COLLSCAN' || q.index_used === 'COLLSCAN';
        const dotColor   = isCollscan ? 'var(--dba-red)' : q.avg_ms > 1000 ? 'var(--dba-amber)' : 'var(--dba-green)';
        const pattern    = (q.pattern || q.query_shape || '').slice(0,70);
        return `<div style="display:flex;align-items:center;gap:8px;padding:6px 0;
                            border-bottom:0.5px solid var(--dba-border)">
                    <span style="font-size:10px;font-weight:500;min-width:50px;
                                 color:var(--dba-text-1)">${Number(q.count||0).toLocaleString()}×</span>
                    <span style="font-family:monospace;font-size:10px;color:var(--dba-text-2);
                                 flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                          title="${(q.pattern||'').replace(/"/g,'')}">${pattern}</span>
                    <span style="width:8px;height:8px;border-radius:50%;background:${dotColor};flex-shrink:0"></span>
                </div>`;
    }).join('');
}

// ── cleanup ───────────────────────────────────────────────────────────────
function laCleanup() {
    if (!confirm('Delete log files older than 7 days?')) return;
    fetch('/slow-log-insights/api/cleanup', { method:'POST' })
        .then(r => r.json())
        .then(d => alert(`Cleanup done: ${d.files_deleted} files deleted, ${d.freed_mb} MB freed`))
        .catch(() => alert('Cleanup failed'));
}
