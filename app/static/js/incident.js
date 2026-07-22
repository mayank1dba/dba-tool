/**
 * Incident view — tabular comparison renderer.
 * Fetches /health/api/incident/<id> for each server in parallel,
 * then builds a full comparison table with color-coded cells.
 */

let INC_DATA = {};

document.addEventListener('DOMContentLoaded', () => incRefreshAll());

// ── fetch all servers in parallel ─────────────────────────────────
function incRefreshAll() {
    document.getElementById('inc-loading').style.display = 'block';
    document.getElementById('inc-table-wrap').style.display = 'none';
    INC_DATA = {};
    const promises = INC_SERVERS.map(s =>
        fetch(`/health/api/incident/${s.id}`)
            .then(r => r.json())
            .then(d => { INC_DATA[s.id] = d; })
            .catch(e => { INC_DATA[s.id] = { error: e.message, ok: false,
                server_id: s.id, server_name: s.name, engine: s.engine,
                role: s.role, host: s.host }; })
    );
    Promise.all(promises).then(() => incBuildTable());
}

// ── helpers ───────────────────────────────────────────────────────
const OK = 'var(--dba-green)';
const WN = 'var(--dba-amber)';
const DN = 'var(--dba-red)';
const MU = 'var(--dba-text-4)';

function n(v, suffix='') {
    if (v === null || v === undefined) return '—';
    return Number(v).toLocaleString() + suffix;
}
function pct(v) { return v !== null && v !== undefined ? `${v}%` : '—'; }
function na(text='N/A') { return `<span class="inc-na">${text}</span>`; }

function badge(text, cls) {
    return `<span class="inc-bdg inc-bdg-${cls}">${text}</span>`;
}

// cell background class
function cellCls(status) {
    return status === 'ok' ? 'inc-cell-ok' : status === 'wn' ? 'inc-cell-wn' :
           status === 'dn' ? 'inc-cell-dn' : '';
}

// value cell builder
function vCell(num, sub, status, tags='') {
    const col = status === 'ok' ? OK : status === 'wn' ? WN : status === 'dn' ? DN : 'var(--dba-text-1)';
    const prog = (status !== '' && num !== '—' && !isNaN(parseFloat(num))) ?
        `<div class="inc-prog"><div class="inc-prog-f" style="width:${Math.min(parseFloat(num),100)}%;background:${col}"></div></div>` : '';
    return `<td class="inc-val ${cellCls(status)}">
        <div class="inc-val-inner">
            <div class="inc-num" style="color:${col}">${num}</div>
            ${prog}
            ${sub ? `<div class="inc-sub">${sub}</div>` : ''}
            ${tags}
        </div></td>`;
}

function alertCell(text, status) {
    return `<td class="inc-val ${cellCls(status)}"><div class="inc-alert-cell inc-alert-${status}">${text}</div></td>`;
}

function bestTag() { return `<span class="inc-tag inc-tag-best">Best</span>`; }
function worstTag() { return `<span class="inc-tag inc-tag-worst">Worst</span>`; }

function markExtremes(vals, higherIsBetter=true) {
    const nums = vals.map(v => parseFloat(v)).filter(v => !isNaN(v));
    if (nums.length < 2) return vals.map(() => '');
    const best  = higherIsBetter ? Math.max(...nums) : Math.min(...nums);
    const worst = higherIsBetter ? Math.min(...nums) : Math.max(...nums);
    return vals.map(v => {
        const n = parseFloat(v);
        if (isNaN(n)) return '';
        if (n === worst && n !== best) return worstTag();
        if (n === best  && n !== worst) return bestTag();
        return '';
    });
}

// ── section header ─────────────────────────────────────────────────
function secRow(icon, title, src, colCount) {
    return `<tr class="inc-sec-row">
        <td colspan="${colCount + 1}">
            <i class="ti ti-${icon}" aria-hidden="true"></i> ${title}
            <span class="inc-src-badge inc-src-${src}">${src.toUpperCase()}</span>
        </td></tr>`;
}

// ── metric label cell ───────────────────────────────────────────────
function labelCell(label, sub='') {
    return `<td class="inc-label">${label}${sub ? `<div class="inc-label-sub">${sub}</div>` : ''}</td>`;
}

// ── build the full table ────────────────────────────────────────────
function incBuildTable() {
    const servers = INC_SERVERS;
    const n_srv   = servers.length;
    const data    = servers.map(s => INC_DATA[s.id] || {});

    // ── THEAD ──────────────────────────────────────────────────────
    let thead = '<tr><th class="inc-th-label">Metric</th>';
    servers.forEach((s, i) => {
        const d = data[i];
        const eng = s.engine;
        const engAbbr = eng === 'mysql' ? 'My' : eng === 'mariadb' ? 'Ma' : eng === 'mongodb' ? 'Mo' : 'Pg';
        const engBg  = eng.includes('mysql')||eng==='mariadb' ? 'var(--dba-blue-bg)' : eng==='mongodb' ? 'var(--dba-green-bg)' : 'rgba(15,118,110,.1)';
        const engCol = eng.includes('mysql')||eng==='mariadb' ? 'var(--dba-blue)'    : eng==='mongodb' ? 'var(--dba-green)'    : '#0f766e';
        const verdict = d.verdict || {};
        const vStatus = verdict.status || 'unknown';
        const borderCol = vStatus === 'critical' ? 'var(--dba-red)' : vStatus === 'warning' ? 'var(--dba-amber)' : vStatus === 'healthy' ? 'var(--dba-green)' : 'var(--dba-border)';
        thead += `<th class="inc-th-server" style="border-top:3px solid ${borderCol}">
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:4px">
                <div class="inc-eng-dot" style="background:${engBg};color:${engCol}">${engAbbr}</div>
                <div class="inc-srv-name">${s.name}</div>
            </div>
            <div class="inc-srv-meta">${s.engine} · ${s.host}</div>
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:5px">
                ${badge(vStatus === 'healthy' ? 'Healthy' : vStatus === 'warning' ? 'Warning' : vStatus === 'critical' ? 'Critical' : 'Unknown',
                        vStatus === 'healthy' ? 'ok' : vStatus === 'warning' ? 'wn' : vStatus === 'critical' ? 'dn' : 'gray')}
                ${badge(s.role, 'gray')}
                ${badge(s.project, 'gray')}
            </div>
            <div class="inc-health-bar" style="background:${borderCol}"></div>
        </th>`;
    });
    thead += '</tr>';

    // ── TBODY ──────────────────────────────────────────────────────
    let rows = '';

    // ── SERVER RESOURCES ──────────────────────────────────────────
    rows += secRow('cpu', 'Server resources', 'pmm', n_srv);

    // CPU
    const cpuVals = data.map(d => d.system?.cpu_pct);
    const cpuExtr = markExtremes(cpuVals.map(v => v ?? ''), false);
    rows += `<tr>${labelCell('CPU usage','High = server overloaded')}`;
    cpuVals.forEach((v, i) => {
        if (v === null || v === undefined) { rows += `<td class="inc-val">${na('No PMM')}</td>`; return; }
        const s = v > 90 ? 'dn' : v > 70 ? 'wn' : 'ok';
        rows += vCell(pct(v), `${v > 80 ? 'Elevated' : 'Normal'}`, s, cpuExtr[i]);
    });
    rows += '</tr>';

    // Memory
    const memVals = data.map(d => d.system?.mem_pct);
    const memExtr = markExtremes(memVals.map(v => v ?? ''), false);
    rows += `<tr>${labelCell('Memory used','Above 90% = risk of OOM')}`;
    memVals.forEach((v, i) => {
        if (v === null || v === undefined) { rows += `<td class="inc-val">${na('No PMM')}</td>`; return; }
        const s = v > 90 ? 'dn' : v > 75 ? 'wn' : 'ok';
        rows += vCell(pct(v), '', s, memExtr[i]);
    });
    rows += '</tr>';

    // Load avg
    const loadVals = data.map(d => d.system?.load1);
    rows += `<tr>${labelCell('Load average','Should be below vCPU count')}`;
    loadVals.forEach(v => {
        if (v === null || v === undefined) { rows += `<td class="inc-val">${na('No PMM')}</td>`; return; }
        rows += vCell(v, '', 'ok');
    });
    rows += '</tr>';

    // Disk
    const diskMounts = data.map(d => (d.disk_mounts || []).find(m => m.mount === '/data' || m.mount === '/') );
    rows += `<tr>${labelCell('Disk /data (or /)','Above 85% = urgent')}`;
    diskMounts.forEach(m => {
        if (!m) { rows += `<td class="inc-val">${na('No PMM')}</td>`; return; }
        const s = m.pct > 90 ? 'dn' : m.pct > 80 ? 'wn' : 'ok';
        rows += vCell(pct(m.pct), `${m.used_gb} / ${m.total_gb} GB`, s);
    });
    rows += '</tr>';

    // ── CONNECTIONS ───────────────────────────────────────────────
    rows += secRow('plug-connected', 'Connections and throughput', 'db', n_srv);

    const connVals = data.map(d => d.connections?.pct);
    const connExtr = markExtremes(connVals.map(v => v ?? ''), false);
    rows += `<tr>${labelCell('Connections','% of server max limit')}`;
    data.forEach((d, i) => {
        const cn = d.connections || {};
        const pctV = cn.pct;
        if (pctV === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
        const s = pctV > 80 ? 'dn' : pctV > 60 ? 'wn' : 'ok';
        rows += vCell(`${n(cn.current)}`, `${pctV}% of ${n(cn.max)}`, s, connExtr[i]);
    });
    rows += '</tr>';

    rows += `<tr>${labelCell('Active threads / clients','Queries running right now')}`;
    const activeVals = data.map(d => d.connections?.active ?? d.connections?.active_clients);
    const activeExtr = markExtremes(activeVals.map(v => v ?? ''), false);
    data.forEach((d, i) => {
        const v = d.connections?.active ?? d.connections?.active_clients;
        if (v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
        const s = v > 100 ? 'dn' : v > 50 ? 'wn' : 'ok';
        rows += vCell(n(v), v > 50 ? 'High' : 'Normal', s, activeExtr[i]);
    });
    rows += '</tr>';

    rows += `<tr>${labelCell('Queries / ops per second','Throughput indicator')}`;
    data.forEach(d => {
        const v = d.connections?.qps ?? d.connections?.ops_per_sec;
        rows += vCell(v !== undefined ? n(v) : '—', '', '');
    });
    rows += '</tr>';

    // MongoDB: queued ops
    const hasQueued = data.some(d => d.connections?.queued_readers !== undefined);
    if (hasQueued) {
        rows += `<tr>${labelCell('Queued readers + writers','Above 0 = operations waiting')}`;
        data.forEach(d => {
            const qr = d.connections?.queued_readers;
            const qw = d.connections?.queued_writers;
            if (qr === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const total = (qr || 0) + (qw || 0);
            const s = total > 10 ? 'dn' : total > 0 ? 'wn' : 'ok';
            rows += vCell(n(total), total > 0 ? 'Operations waiting' : 'No queue', s);
        });
        rows += '</tr>';
    }

    // ── REPLICATION ───────────────────────────────────────────────
    rows += secRow('git-branch', 'Replication health', 'db', n_srv);

    rows += `<tr>${labelCell('Role')}`;
    data.forEach(d => {
        const role = d.replication?.role || '—';
        const isPri = role === 'primary' || role === 'PRIMARY';
        rows += `<td class="inc-val"><div class="inc-val-inner">${badge(role.toUpperCase(), isPri ? 'blue' : 'gray')}</div></td>`;
    });
    rows += '</tr>';

    const lagVals = data.map(d => d.replication?.lag_seconds);
    const lagExtr = markExtremes(lagVals.map(v => v !== null && v !== undefined ? v : ''), false);
    rows += `<tr>${labelCell('Replication lag','0s = perfect · 30s+ = problem')}`;
    data.forEach((d, i) => {
        const lag = d.replication?.lag_seconds;
        const role = d.replication?.role || '';
        if (role === 'primary' || role === 'PRIMARY') {
            rows += `<td class="inc-val inc-cell-na"><div class="inc-val-inner"><div class="inc-num" style="color:${MU}">—</div><div class="inc-sub">Primary — no lag</div></div></td>`;
            return;
        }
        if (lag === null || lag === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
        const s = lag > 30 ? 'dn' : lag > 5 ? 'wn' : 'ok';
        rows += vCell(`${lag}s`, lag > 30 ? 'Behind primary' : lag > 0 ? 'Slight lag' : 'Caught up', s, lagExtr[i]);
    });
    rows += '</tr>';

    // MySQL/MariaDB: skip errors
    const hasSkip = data.some(d => d.db_health?.slave_skip_errors !== undefined);
    if (hasSkip) {
        rows += `<tr>${labelCell('Skip errors','Should always be OFF')}`;
        data.forEach(d => {
            const skip = d.db_health?.slave_skip_errors;
            const eng  = d.engine || '';
            if (eng === 'mongodb' || eng === 'postgresql') { rows += `<td class="inc-val inc-cell-na">${na(`N/A — ${eng}`)}</td>`; return; }
            if (!skip) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const bad = skip !== 'OFF' && skip !== '0';
            rows += alertCell(bad ? `⚠ ${skip} — data may differ` : '✓ OFF — safe', bad ? 'dn' : 'ok');
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('read_only','Must be ON on replicas')}`;
        data.forEach(d => {
            const ro   = d.db_health?.read_only;
            const role = d.replication?.role || '';
            const eng  = d.engine || '';
            if (eng === 'mongodb' || eng === 'postgresql') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            if (role === 'primary') { rows += `<td class="inc-val inc-cell-na">${na('Primary — OFF is OK')}</td>`; return; }
            if (!ro) { rows += `<td class="inc-val">${na()}</td>`; return; }
            rows += alertCell(ro === 'ON' ? '✓ ON — protected' : `⚠ OFF — data drift risk`, ro === 'ON' ? 'ok' : 'dn');
        });
        rows += '</tr>';

        // Apply backlog
        rows += `<tr>${labelCell('Apply backlog','0 bytes = caught up')}`;
        data.forEach(d => {
            const ab  = d.replication?.apply_backlog_bytes;
            const role = d.replication?.role || '';
            const eng  = d.engine || '';
            if (eng === 'mongodb' || eng === 'postgresql') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            if (role === 'primary') { rows += `<td class="inc-val inc-cell-na">${na('Primary')}</td>`; return; }
            if (ab === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = ab > 100000000 ? 'dn' : ab > 10000000 ? 'wn' : 'ok';
            rows += vCell(ab === 0 ? '0 bytes' : `${(ab/1048576).toFixed(1)} MB`, ab === 0 ? 'Fully caught up' : 'Growing — check disk I/O', s);
        });
        rows += '</tr>';
    }

    // MongoDB: replica set members
    const hasMongo = data.some(d => d.engine === 'mongodb' && d.replication?.members);
    if (hasMongo) {
        rows += `<tr>${labelCell('Replica set members','All must be healthy')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na(`N/A — ${d.engine}`)}</td>`; return; }
            const members = d.replication?.members || [];
            if (!members.length) { rows += `<td class="inc-val">${na('No RS data')}</td>`; return; }
            const list = members.map(m => {
                const c = m.state === 'PRIMARY' ? 'var(--dba-blue)' : m.lag_sec > 30 ? DN : m.lag_sec > 0 ? WN : OK;
                const lag = m.lag_sec !== null && m.lag_sec !== undefined ? ` · ${m.lag_sec}s lag` : '';
                const self = m.is_self ? ' · <strong>this node</strong>' : '';
                return `<div style="font-size:10px;color:${c};line-height:1.6">● ${m.state}${self}${lag}</div>`;
            }).join('');
            rows += `<td class="inc-val"><div class="inc-val-inner" style="align-items:flex-start;text-align:left">${list}</div></td>`;
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('Sync source','Chained = double lag risk')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const self_m = (d.replication?.members || []).find(m => m.is_self);
            if (!self_m) { rows += `<td class="inc-val">${na()}</td>`; return; }
            if (self_m.state === 'PRIMARY') { rows += `<td class="inc-val inc-cell-na">${na('Primary')}</td>`; return; }
            const src = self_m.sync_src || '';
            const primary = (d.replication?.members || []).find(m => m.state === 'PRIMARY');
            const chained = primary && src && src !== primary.name;
            rows += alertCell(chained ? `⚠ Chained: ${src}` : src ? `✓ From primary` : '—', chained ? 'wn' : 'ok');
        });
        rows += '</tr>';
    }

    // ── OPLOG (MongoDB only) ────────────────────────────────────
    if (hasMongo) {
        rows += secRow('clock', 'Oplog health (MongoDB)', 'db', n_srv);

        rows += `<tr>${labelCell('Oplog window','Below 24h = resync risk')}`;
        const oplogVals = data.map(d => d.oplog?.window_hours);
        const oplogExtr = markExtremes(oplogVals.map(v => v !== undefined ? v : ''), true);
        data.forEach((d, i) => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na(`N/A — ${d.engine}`)}</td>`; return; }
            const w = d.oplog?.window_hours;
            if (w === undefined || w === null) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = w < 4 ? 'dn' : w < 24 ? 'wn' : 'ok';
            rows += vCell(`${w}h`, w < 24 ? 'Below 24h safe threshold' : 'Good buffer', s, oplogExtr[i]);
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('Oplog used %','When full, window shrinks')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const p = d.oplog?.used_pct;
            if (p === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = p > 90 ? 'dn' : p > 80 ? 'wn' : 'ok';
            rows += vCell(pct(p), `${n(d.oplog?.used_mb)} / ${n(d.oplog?.max_mb)} MB`, s);
        });
        rows += '</tr>';
    }

    // ── WIREDTIGER (MongoDB only) ──────────────────────────────
    if (hasMongo) {
        rows += secRow('database', 'WiredTiger cache (MongoDB)', 'db', n_srv);

        rows += `<tr>${labelCell('Cache used %','Above 95% = evictions spike')}`;
        const wtVals = data.map(d => d.db_health?.wt_cache_pct);
        const wtExtr = markExtremes(wtVals.map(v => v !== undefined ? v : ''), false);
        data.forEach((d, i) => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const v = d.db_health?.wt_cache_pct;
            if (v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = v > 95 ? 'dn' : v > 85 ? 'wn' : 'ok';
            rows += vCell(pct(v), `${d.db_health?.wt_cache_used_gb} / ${d.db_health?.wt_cache_max_gb} GB`, s, wtExtr[i]);
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('Pages evicted','Any eviction = cache pressure')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const v = d.db_health?.wt_evicted;
            if (v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            rows += vCell(n(v), v > 0 ? 'Cache pressure' : 'No evictions', v > 0 ? 'wn' : 'ok');
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('Replication buffer %','Full = secondaries stall')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const v = d.replication_internals?.buffer_pct;
            if (v === null || v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = v > 80 ? 'dn' : v > 50 ? 'wn' : 'ok';
            rows += vCell(pct(v), v > 80 ? 'Near full — apply stalling' : 'Normal', s);
        });
        rows += '</tr>';

        rows += `<tr>${labelCell('Apply batch time','Above 100ms = disk I/O bottleneck')}`;
        data.forEach(d => {
            if (d.engine !== 'mongodb') { rows += `<td class="inc-val inc-cell-na">${na()}</td>`; return; }
            const role = d.replication?.role || '';
            if (role === 'PRIMARY') { rows += `<td class="inc-val inc-cell-na">${na('Primary')}</td>`; return; }
            const v = d.replication_internals?.apply_avg_ms;
            if (v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
            const s = v > 100 ? 'dn' : v > 50 ? 'wn' : 'ok';
            rows += vCell(`${v}ms`, v > 100 ? 'Disk I/O bottleneck' : 'Normal', s);
        });
        rows += '</tr>';
    }

    // ── DB HEALTH ─────────────────────────────────────────────────
    rows += secRow('database', 'Database engine health', 'db', n_srv);

    rows += `<tr>${labelCell('Buffer / Cache hit %','Below 95% = reading from disk')}`;
    const bpVals = data.map(d => d.db_health?.buffer_pool_hit ?? d.db_health?.cache_hit_pct);
    const bpExtr = markExtremes(bpVals.map(v => v !== undefined ? v : ''), true);
    data.forEach((d, i) => {
        const v = d.db_health?.buffer_pool_hit ?? d.db_health?.cache_hit_pct;
        if (v === undefined) { rows += `<td class="inc-val">${na()}</td>`; return; }
        const s = v >= 95 ? 'ok' : v >= 85 ? 'wn' : 'dn';
        rows += vCell(pct(v), v >= 95 ? 'All reads from RAM' : 'Some reads from disk', s, bpExtr[i]);
    });
    rows += '</tr>';

    rows += `<tr>${labelCell('Uptime','Recent restart = investigate')}`;
    data.forEach(d => {
        const u = d.uptime_fmt || '—';
        const sec = d.uptime_sec || 0;
        const recent = sec > 0 && sec < 3600;
        rows += vCell(u, recent ? 'Very recent restart — check why' : '', recent ? 'wn' : '');
    });
    rows += '</tr>';

    // ── LRQ / BLOCKING ────────────────────────────────────────────
    rows += secRow('lock', 'Long running queries and locks', 'db', n_srv);

    rows += `<tr>${labelCell('Longest query/op','Above 60s needs attention')}`;
    const lrqVals = data.map(d => {
        const lrq = d.long_running || [];
        if (!lrq.length) return null;
        return Math.max(...lrq.map(q => q.time || q.secs || 0));
    });
    const lrqExtr = markExtremes(lrqVals.map(v => v !== null ? v : ''), false);
    data.forEach((d, i) => {
        const lrq = d.long_running || [];
        if (!lrq.length) { rows += `<td class="inc-val inc-cell-ok"><div class="inc-val-inner"><div class="inc-num" style="color:${OK}">None</div><div class="inc-sub">No slow queries</div>${bestTag()}</div></td>`; return; }
        const maxSec = Math.max(...lrq.map(q => q.time || q.secs || 0));
        const s = maxSec > 120 ? 'dn' : maxSec > 60 ? 'wn' : 'ok';
        rows += vCell(`${maxSec}s`, `${lrq.length} slow query/op(s)`, s, lrqExtr[i]);
    });
    rows += '</tr>';

    rows += `<tr>${labelCell('Lock waits / blocking','Blocking chains detected')}`;
    data.forEach(d => {
        const blk = d.blocking || [];
        if (!blk.length) { rows += alertCell('None detected', 'ok'); return; }
        rows += alertCell(`⚠ ${blk.length} chain(s) — ${blk.length} queries blocked`, blk.length > 2 ? 'dn' : 'wn');
    });
    rows += '</tr>';

    // ── VERDICT ───────────────────────────────────────────────────
    rows += `<tr class="inc-verdict-row">
        <td class="inc-label" style="font-weight:500;color:var(--dba-text-1)">Verdict<div class="inc-label-sub">Plain English — what to do now</div></td>`;
    data.forEach(d => {
        const v  = d.verdict || {};
        const st = v.status || 'unknown';
        const issues = (v.issues || ['No data available.']).slice(0,3);
        const bCls = st === 'healthy' ? 'ok' : st === 'warning' ? 'wn' : 'dn';
        const cellCl = st === 'healthy' ? 'inc-cell-ok' : st === 'warning' ? 'inc-cell-wn' : 'inc-cell-dn';
        rows += `<td class="inc-val ${cellCl}" style="vertical-align:top;padding:10px 12px">
            ${badge(st.charAt(0).toUpperCase() + st.slice(1), bCls)}
            <div style="margin-top:6px">
            ${issues.map(iss => `<div style="font-size:10px;color:var(--dba-text-2);line-height:1.55;margin-bottom:4px">• ${iss}</div>`).join('')}
            </div>
        </td>`;
    });
    rows += '</tr>';

    // ── RENDER ────────────────────────────────────────────────────
    document.getElementById('inc-thead').innerHTML = thead;
    document.getElementById('inc-tbody').innerHTML = rows;
    document.getElementById('inc-loading').style.display = 'none';
    document.getElementById('inc-table-wrap').style.display = 'block';
}
