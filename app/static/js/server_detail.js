/**
 * Server detail page — PMM + DB direct renderer
 * Features: sparklines, CPU breakdown, time range selector, auto-refresh
 */

let sdData       = null;
let sdServerId   = null;
let sdEngine     = null;
let sdTimer      = null;
let sdCharts     = {};
let sdTimeRange  = 24;   // hours — default 24h
let sdTimeStep   = '1800'; // step string

const TIME_RANGES = [
    { label:'1h',  hours:1,   step:'60'   },
    { label:'6h',  hours:6,   step:'300'  },
    { label:'24h', hours:24,  step:'1800' },
    { label:'7d',  hours:168, step:'3600' },
    { label:'30d', hours:720, step:'14400'},
];

// ── init ─────────────────────────────────────────────────────────────
function sdInit(serverId, engine) {
    sdServerId = serverId;
    sdEngine   = engine;
    sdSetupTabs();
    sdSetupTimeRange();
    sdRefresh();
    sdSetupAutoRefresh();
}

// ── time range selector ───────────────────────────────────────────────
function sdSetupTimeRange() {
    const bar = document.getElementById('sd-time-range-bar');
    if (!bar) return;
    TIME_RANGES.forEach(tr => {
        const btn = document.createElement('button');
        btn.textContent = tr.label;
        btn.className = 'sd-tr-btn' + (tr.hours === 24 ? ' active' : '');
        btn.onclick = () => {
            sdTimeRange = tr.hours;
            sdTimeStep  = tr.step;
            bar.querySelectorAll('.sd-tr-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            if (sdData) sdRenderSparklines(sdData);
            else sdRefresh();
        };
        bar.appendChild(btn);
    });
}

// ── auto-refresh ──────────────────────────────────────────────────────
function sdSetupAutoRefresh() {
    const cb = document.getElementById('sd-auto-refresh');
    if (!cb) return;
    const start = () => { sdTimer = setInterval(sdRefresh, 15000); };
    const stop  = () => { clearInterval(sdTimer); sdTimer = null; };
    cb.addEventListener('change', () => cb.checked ? start() : stop());
    if (cb.checked) start();
}

// ── tabs ──────────────────────────────────────────────────────────────
function sdSetupTabs() {
    document.querySelectorAll('.sd-tab').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.sd-tab').forEach(b => b.classList.remove('active'));
            document.querySelectorAll('.sd-panel').forEach(p => p.style.display = 'none');
            btn.classList.add('active');
            const panel = document.getElementById('tab-' + btn.dataset.tab);
            if (panel) panel.style.display = 'block';
        });
    });
}

// ── fetch ─────────────────────────────────────────────────────────────
function sdRefresh() {
    const btn = document.getElementById('sd-refresh-btn');
    if (btn) btn.disabled = true;
    fetch(`/servers/${sdServerId}/detail/api?hours=${sdTimeRange}&step=${sdTimeStep}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(d => { sdData = d; sdRender(d); })
        .catch(err => sdShowError(err.message))
        .finally(() => {
            if (btn) btn.disabled = false;
            const el = document.getElementById('sd-last-check');
            if (el) el.textContent = 'Last check: ' + new Date().toLocaleTimeString();
        });
}

function sdShowError(msg) {
    const badge = document.getElementById('sd-health-badge');
    if (badge) { badge.textContent = '● Error'; badge.className = 'sd-health-badge sd-health-crit'; }
}

// ── helpers ───────────────────────────────────────────────────────────
const OK   = 'var(--dba-green)';
const WARN = 'var(--dba-amber)';
const CRIT = 'var(--dba-red)';
const MUTE = 'var(--dba-text-4)';
const PRI  = 'var(--dba-text-1)';

function set(id, text, color) {
    const e = document.getElementById(id);
    if (!e) return;
    if (text !== undefined) e.textContent = text;
    if (color) e.style.color = color;
}
function num(v, suffix='') {
    if (v === null || v === undefined) return '—';
    return Number(v).toLocaleString() + suffix;
}
function pct(v) { return v !== null && v !== undefined ? `${v}%` : '—'; }

// ── sparkline helpers ─────────────────────────────────────────────────
function _sparkStats(data) {
    if (!data || !data.length) return { min:'—', max:'—', avg:'—' };
    const nums = data.filter(v => v !== null && !isNaN(v));
    if (!nums.length) return { min:'—', max:'—', avg:'—' };
    return {
        min: Math.min(...nums).toFixed(1),
        max: Math.max(...nums).toFixed(1),
        avg: (nums.reduce((a,b) => a+b, 0) / nums.length).toFixed(1),
    };
}

function buildSparkline(canvasId, data, color, fill) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || !data || !data.length) return;
    // Ensure canvas has explicit dimensions
    if (!canvas.style.height) canvas.style.height = '44px';
    canvas.style.display = 'block';
    if (sdCharts[canvasId]) { try { sdCharts[canvasId].destroy(); } catch(e){} }
    sdCharts[canvasId] = new Chart(canvas, {
        type: 'line',
        data: {
            labels: data.map((_,i) => i),
            datasets: [{
                data, borderColor: color, borderWidth: 1.5,
                backgroundColor: fill || 'transparent',
                pointRadius: 0, tension: 0.4, fill: !!fill
            }]
        },
        options: {
            responsive: false,
            maintainAspectRatio: false,
            plugins: { legend:{display:false}, tooltip:{enabled:false} },
            scales: {
                x: { display:false },
                y: { display:false,
                     min: Math.max(0, Math.min(...data.filter(v=>v!=null)) - Math.max(Math.max(...data.filter(v=>v!=null)) - Math.min(...data.filter(v=>v!=null)), 1) * 0.3),
                     max: Math.max(...data.filter(v=>v!=null)) + Math.max(Math.max(...data.filter(v=>v!=null)) - Math.min(...data.filter(v=>v!=null)), 1) * 0.3
                   }
            },
            animation: false
        }
    });
    // Update min/max/avg stats
    const stats = _sparkStats(data);
    const statEl = document.getElementById(canvasId + '-stats');
    if (statEl) statEl.textContent = `min ${stats.min}  max ${stats.max}  avg ${stats.avg}`;
}

function buildMultiSparkline(canvasId, datasets) {
    // datasets = [{data, color, label}, ...]
    const canvas = document.getElementById(canvasId);
    if (!canvas || !datasets || !datasets.length) return;
    if (sdCharts[canvasId]) { try { sdCharts[canvasId].destroy(); } catch(e){} }
    sdCharts[canvasId] = new Chart(canvas, {
        type: 'line',
        data: {
            labels: (datasets[0].data||[]).map((_,i) => i),
            datasets: datasets.map(ds => ({
                data: ds.data || [],
                borderColor: ds.color,
                borderWidth: 1.5,
                backgroundColor: ds.fill || 'transparent',
                pointRadius: 0,
                tension: 0.4,
                fill: !!ds.fill,
                label: ds.label || ''
            }))
        },
    });
    // Fix Y axis after render using data bounds
    if (sdCharts[canvasId]) {
        const _allVals = datasets.flatMap(ds => (ds.data||[]).filter(v=>v!=null&&!isNaN(v)));
        if (_allVals.length) {
            const _mn = Math.min(..._allVals);
            const _mx = Math.max(..._allVals);
            const _pad = Math.max((_mx - _mn) * 0.25, 0.5);
            sdCharts[canvasId].options.scales.y.min = Math.max(0, _mn - _pad);
            sdCharts[canvasId].options.scales.y.max = _mx + _pad;
            sdCharts[canvasId].update('none');
        }
    }
}

function buildDonut(ok, warn, crit) {
    const canvas = document.getElementById('sd-donut');
    if (!canvas) return;
    const total = ok + warn + crit || 1;
    const score = Math.round((ok / total) * 100);
    if (sdCharts['sd-donut']) { try { sdCharts['sd-donut'].destroy(); } catch(e){} }
    sdCharts['sd-donut'] = new Chart(canvas, {
        type: 'doughnut',
        data: { datasets: [{ data:[ok, warn, crit],
            backgroundColor:['#16a34a','#d97706','#dc2626'],
            borderWidth:0, cutout:'75%' }]},
        options: {
            responsive:false, animation:false,
            plugins: { legend:{display:false}, tooltip:{enabled:false} }
        }
    });
    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.font = 'bold 20px system-ui';
    ctx.fillStyle = score >= 90 ? '#16a34a' : score >= 70 ? '#d97706' : '#dc2626';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(score, canvas.width/2, canvas.height/2);
    ctx.restore();
}

// ── sparkline render (called separately to support time range changes) ──
function sdRenderSparklines(r) {
    const sp       = r.sparklines || {};
    const sys      = r.system || {};
    const isService = sys.is_service || false;
    const isShared  = sys.shared_host || sys.is_service || false;

    // CPU — multi-line breakdown if available, else single line
    const cpuBreakdown = sp.cpu_user || sp.cpu_system;
    if (cpuBreakdown) {
        buildMultiSparkline('sd-cpu-spark', [
            { data: sp.cpu_user,    color: '#22c55e', fill: 'rgba(34,197,94,.08)',  label:'user'    },
            { data: sp.cpu_system,  color: '#f59e0b', fill: 'rgba(245,158,11,.06)', label:'system'  },
            { data: sp.cpu_iowait,  color: '#ef4444', fill: 'rgba(239,68,68,.05)',  label:'iowait'  },
        ].filter(d => d.data && d.data.length));
        // Update CPU breakdown legend
        const leg = document.getElementById('sd-cpu-breakdown-legend');
        if (leg) {
            const u = _sparkStats(sp.cpu_user);
            const s = _sparkStats(sp.cpu_system);
            const io = _sparkStats(sp.cpu_iowait);
            leg.innerHTML = `
                <span style="color:#22c55e">● user avg ${u.avg}%</span>
                <span style="color:#f59e0b">● sys avg ${s.avg}%</span>
                <span style="color:#ef4444">● iowait avg ${io.avg}%</span>`;
        }
    } else if (sp.cpu && sp.cpu.length) {
        buildSparkline('sd-cpu-spark', sp.cpu, 'var(--dba-blue)', 'rgba(37,99,235,.1)');
    }

    // Memory sparkline
    if (sp.memory && sp.memory.length) {
        buildSparkline('sd-mem-spark', sp.memory, 'var(--dba-amber)', 'rgba(217,119,6,.1)');
        const stats = _sparkStats(sp.memory);
        const memStEl = document.getElementById('sd-mem-spark-stats');
        if (memStEl) memStEl.textContent = `min ${stats.min}  max ${stats.max}  avg ${stats.avg}`;
    }

    // Load avg
    if (sp.load && sp.load.length) {
        buildSparkline('sd-load-spark', sp.load, 'var(--dba-green)', 'rgba(22,163,74,.1)');
        const ls = _sparkStats(sp.load);
        const loadStatEl = document.getElementById('sd-load-spark-stats');
        if (loadStatEl) loadStatEl.textContent = `min ${ls.min}  max ${ls.max}  avg ${ls.avg}`;
    }

    // IOPS dual
    // ── DB I/O — DB direct 2-reading measurement ──────────────────
    const dbio = r.db_io || {};
    const dbioChips = document.getElementById('sd-dbio-chips');
    if (dbioChips) {
        const isMongo = sdEngine === 'mongodb';
        const hasData = Object.keys(dbio).length > 0;
        if (!hasData) {
            dbioChips.innerHTML = '<div style="font-size:12px;color:var(--dba-text-4);padding:8px">Collecting I/O data...</div>';
        } else if (isMongo) {
            // MongoDB — 3 rows: ops, WT bytes, network
            dbioChips.innerHTML = `
            <div class="sd-io-row">
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-search" aria-hidden="true"></i> Read queries/s</div>
                    <div class="sd-io-val blue">${dbio.reads_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">query ops per second</div>
                </div>
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-pencil" aria-hidden="true"></i> Write ops/s</div>
                    <div class="sd-io-val amber">${dbio.writes_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">insert + update + delete</div>
                </div>
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-device-floppy" aria-hidden="true"></i> WT read MB/s</div>
                    <div class="sd-io-val green">${dbio.read_mb_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">WiredTiger block reads</div>
                </div>
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-device-floppy" aria-hidden="true"></i> WT write MB/s</div>
                    <div class="sd-io-val red">${dbio.write_mb_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">WiredTiger block writes</div>
                </div>
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-arrow-down" aria-hidden="true"></i> Net in MB/s</div>
                    <div class="sd-io-val green">${dbio.net_in_mb_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">network bytes received</div>
                </div>
                <div class="sd-io-item">
                    <div class="sd-io-label"><i class="ti ti-arrow-up" aria-hidden="true"></i> Net out MB/s</div>
                    <div class="sd-io-val purple">${dbio.net_out_mb_per_sec ?? '—'}</div>
                    <div class="sd-io-sub">network bytes sent</div>
                </div>`;
        } else {
            // MySQL/MariaDB — 4 metrics in a clean row
            const rwRatio = dbio.writes_per_sec > 0
                ? Math.round(dbio.reads_per_sec / (dbio.reads_per_sec + dbio.writes_per_sec) * 100)
                : 0;
            dbioChips.innerHTML = `
            <div class="sd-io-item">
                <div class="sd-io-label"><i class="ti ti-arrow-down" aria-hidden="true"></i> InnoDB reads/s</div>
                <div class="sd-io-val blue">${dbio.reads_per_sec ?? '—'}</div>
                <div class="sd-io-sub">read ops per second</div>
            </div>
            <div class="sd-io-item">
                <div class="sd-io-label"><i class="ti ti-arrow-up" aria-hidden="true"></i> InnoDB writes/s</div>
                <div class="sd-io-val amber">${dbio.writes_per_sec ?? '—'}</div>
                <div class="sd-io-sub">write ops per second</div>
            </div>
            <div class="sd-io-item">
                <div class="sd-io-label"><i class="ti ti-file-download" aria-hidden="true"></i> Read throughput</div>
                <div class="sd-io-val green">${dbio.read_mb_per_sec ?? '—'} <span style="font-size:12px">MB/s</span></div>
                <div class="sd-io-sub">data read from disk</div>
            </div>
            <div class="sd-io-item">
                <div class="sd-io-label"><i class="ti ti-file-upload" aria-hidden="true"></i> Write throughput</div>
                <div class="sd-io-val red">${dbio.write_mb_per_sec ?? '—'} <span style="font-size:12px">MB/s</span></div>
                <div class="sd-io-sub">data written to disk</div>
            </div>`;
        }
    }

    // ── Disable Storage I/O and Network I/O panels for shared hosts ──
    ['sd-iops-spark','sd-net-spark'].forEach(id => {
        const canvas = document.getElementById(id);
        const card = canvas?.closest('.sd-card');
        if (!card) return;
        if (isShared) {
            card.style.position = 'relative';
            if (!card.querySelector('.sd-disabled-overlay')) {
                const ov = document.createElement('div');
                ov.className = 'sd-disabled-overlay';
                ov.innerHTML = '<i class="ti ti-ban" style="font-size:14px"></i> Host-level metrics not available per service<br><span style="font-size:10px;opacity:.8">Future: agent-based collection</span>';
                card.appendChild(ov);
            }
        } else {
            const ov = card.querySelector('.sd-disabled-overlay');
            if (ov) ov.remove();
        }
    });

    // ── Node-level IOPS (render for physical servers only) ────────────────
    if ((sp.read_iops && sp.read_iops.length) || (sp.write_iops && sp.write_iops.length)) {
        buildMultiSparkline('sd-iops-spark', [
            { data: sp.read_iops  || [], color:'var(--dba-blue)',  label:'read'  },
            { data: sp.write_iops || [], color:'var(--dba-amber)', label:'write' },
        ]);
    }

    // Network dual
    if ((sp.net_in && sp.net_in.length) || (sp.net_out && sp.net_out.length)) {
        buildMultiSparkline('sd-net-spark', [
            { data: sp.net_in  || [], color:'var(--dba-green)',  label:'in'  },
            { data: sp.net_out || [], color:'#6d28d9',            label:'out' },
        ]);
    }
}

// ── main render ───────────────────────────────────────────────────────
function sdRender(r) {
    if (!r.ok) { sdShowError(r.message); return; }

    const sys = r.system || {};
    const db  = r.db     || {};
    const rep = r.replication || {};
    const hcs = r.health_checks || [];

    // Health badge
    const ok_c = hcs.filter(h=>h.status==='ok').length;
    const wn_c = hcs.filter(h=>h.status==='warn').length;
    const dn_c = hcs.filter(h=>h.status==='critical').length;
    const badge = document.getElementById('sd-health-badge');
    if (badge) {
        if (dn_c > 0)      { badge.textContent='● Critical'; badge.className='sd-health-badge sd-health-crit'; }
        else if (wn_c > 0) { badge.textContent='● Warning';  badge.className='sd-health-badge sd-health-warn'; }
        else               { badge.textContent='● Healthy';  badge.className='sd-health-badge sd-health-ok';   }
    }

    // Docker / shared host banner
    if (sys.shared_host && sys.hostname) {
        const note = document.getElementById('sd-shared-host-note');
        if (note) {
            note.querySelector('span') && (note.querySelector('span').textContent =
                `Host: ${sys.hostname} — OS metrics are shared across all services on this server`);
            note.style.display = 'flex';
        }
    }

    // Summary strip
    const isDocker = sys.is_docker || false;
    set('sd-s-uptime', db.uptime_fmt || '—');
    set('sd-s-cpu',    isDocker ? 'Docker' : (sys.cpu_model || '—'));
    set('sd-s-vcpus',  isDocker ? 'N/A'    : (sys.vcpus     || '—'));
    set('sd-s-ram',    isDocker ? 'N/A'    : (sys.total_ram  || '—'));
    set('sd-s-os',     isDocker ? 'Docker container' : (sys.os || '—'));
    set('sd-s-ver',    db.version || '—');
    set('sd-s-sid',    db.server_id || db.set_name || '—');
    set('sd-s-resp',   r.response_ms ? `${r.response_ms}ms` : '—');

    // OS tag in header
    const osTag = document.getElementById('sd-os-tag');
    if (osTag) osTag.textContent = isDocker ? 'Docker' : (sys.os && sys.os !== '—' ? sys.os : osTag.textContent);

    // Donut
    set('sd-hc-ok', ok_c);
    set('sd-hc-wn', wn_c);
    set('sd-hc-dn', dn_c);
    buildDonut(ok_c, wn_c, dn_c);

    // CPU value
    const cpuPct = sys.cpu_pct;
    set('sd-cpu-val',
        cpuPct != null ? `${cpuPct}%` : '—',
        cpuPct != null ? (cpuPct > 90 ? CRIT : cpuPct > 70 ? WARN : 'var(--dba-blue)') : MUTE);

    // CPU source note
    const cpuSrc = document.getElementById('sd-cpu-src');
    if (cpuSrc) cpuSrc.textContent = sys.is_service
        ? 'PMM · process_cpu_seconds_total (per service)'
        : 'PMM · node_cpu_seconds_total (host)';

    // Memory
    const memPct = sys.mem_pct;
    const memMb  = sys.mem_mb;
    const memLabel = sys.mem_label || 'proc';
    const memDisp = memPct != null ? `${memPct}%`
                  : memMb  != null ? (memMb >= 1024 ? `${(memMb/1024).toFixed(1)}GB (${memLabel})` : `${Math.round(memMb)}MB (${memLabel})`) : '—';
    const memColor = memPct != null ? (memPct > 90 ? CRIT : memPct > 70 ? WARN : 'var(--dba-amber)')
                   : memMb  != null ? 'var(--dba-amber)' : MUTE;
    set('sd-mem-val', memDisp, memColor);

    // Memory source note
    // Update memory chart title
    const memChartTitle = document.querySelector('[id="sd-mem-spark"]')?.closest('.sd-card')?.querySelector('.sd-chart-title');
    if (memChartTitle && sys.mem_label) {
        const label = sys.mem_label === 'InnoDB BP' ? 'InnoDB Buffer Pool' : sys.mem_label === 'resident' ? 'Memory (resident)' : 'Memory';
        memChartTitle.innerHTML = `<i class="ti ti-chart-area"></i> ${label}`;
    }
    const memSrc = document.getElementById('sd-mem-src');
    if (memSrc) memSrc.textContent = sys.is_service
        ? 'PMM · mongodb_memory / process_resident_memory (per service)'
        : 'PMM · node_memory_MemAvailable (host)';

    // Load avg
    const load1 = sys.load1;
    const loadDisp = load1 != null ? (sys.shared_host ? `${load1}` : `${load1}`) : '—';
    set('sd-load-val', loadDisp, load1 != null ? 'var(--dba-green)' : MUTE);
    // Update load title to indicate shared host
    const loadTitle = document.querySelector('[id="sd-load-spark"]')?.closest('.sd-card')?.querySelector('.sd-chart-title');
    if (loadTitle && sys.shared_host) loadTitle.innerHTML = '<i class="ti ti-activity"></i> Load avg <span style="font-size:9px;color:var(--dba-text-4)">(host)</span>';

    // Disable OS metric panels for shared hosts (service-mapped servers)
    const isSharedMain = sys.shared_host || sys.is_service || false;
    ['sd-cpu-spark','sd-mem-spark','sd-load-spark'].forEach(id => {
        const card = document.getElementById(id)?.closest('.sd-card');
        if (!card) return;
        if (isSharedMain) {
            card.style.position = 'relative';
            // Add overlay if not already present
            if (!card.querySelector('.sd-disabled-overlay')) {
                const overlay = document.createElement('div');
                overlay.className = 'sd-disabled-overlay';
                overlay.innerHTML = '<i class="ti ti-ban" style="font-size:14px"></i> Per-service OS metrics not available<br><span style="font-size:10px;opacity:.8">Future: agent-based collection</span>';
                card.appendChild(overlay);
            }
        } else {
            const overlay = card.querySelector('.sd-disabled-overlay');
            if (overlay) overlay.remove();
        }
    });

    // Build sparklines
    sdRenderSparklines(r);

    // IOPS / Network legends
    const iopsLeg = document.getElementById('sd-iops-legend');
    if (iopsLeg) iopsLeg.innerHTML = `<span style="color:var(--dba-blue)">● Read ${num(sys.read_iops)} IOPS</span><span style="color:var(--dba-amber)">● Write ${num(sys.write_iops)} IOPS</span>`;
    const netLeg = document.getElementById('sd-net-legend');
    if (netLeg) netLeg.innerHTML = `<span style="color:var(--dba-green)">● In ${sys.net_in_mbps||'—'} Mbps</span><span style="color:#6d28d9">● Out ${sys.net_out_mbps||'—'} Mbps</span>`;

    // KPI chips
    const isMySQL = sdEngine.includes('mysql') || sdEngine.includes('maria');
    const isMongo = sdEngine === 'mongodb';

    if (isMySQL) {
        const connPct = db.conn_pct || 0;
        set('kv-conn', num(db.threads_connected), connPct > 80 ? CRIT : connPct > 60 ? WARN : PRI);
        set('ks-conn', `${connPct}% of ${num(db.max_connections)} max`);
        set('kv-qps', db.qps || '—');
        set('kv-threads', num(db.threads_running));
        set('ks-threads', 'threads running');
        const bp = db.buffer_pool_hit;
        set('kv-bp', bp != null ? `${bp}%` : '—', bp >= 95 ? OK : bp >= 85 ? WARN : CRIT);
        set('kl-bp', 'Buffer pool hit');
    } else if (isMongo) {
        set('kv-conn', num(db.connections_current));
        set('ks-conn', `${num(db.connections_available)} available`);
        set('kv-qps', db.ops_per_sec || '—');
        set('kv-threads', num(db.active_clients));
        set('ks-threads', 'active clients');
        const wt = db.wt_cache_pct;
        set('kv-bp', wt != null ? `${wt}%` : '—', wt < 85 ? OK : wt < 95 ? WARN : CRIT);
        set('kl-bp', 'WT cache used');
    } else {
        set('kv-conn', num(db.connections_total));
        set('ks-conn', `${db.conn_pct||0}% used`);
        set('kv-qps', '—');
        set('kv-threads', num(db.connections_active));
        set('ks-threads', 'active connections');
        const ch = db.cache_hit_pct;
        set('kv-bp', ch != null ? `${ch}%` : '—', ch >= 95 ? OK : ch >= 85 ? WARN : CRIT);
        set('kl-bp', 'Cache hit %');
    }

    // Lag chip
    const lag = rep.lag_seconds;
    if (rep.role === 'primary') {
        set('kv-lag', 'Primary', 'var(--dba-blue)');
        set('ks-lag', `${rep.connected_replicas||rep.members||0} replica(s)`);
    } else if (lag != null) {
        set('kv-lag', `${lag}s`, lag > 30 ? CRIT : lag > 5 ? WARN : OK);
        set('ks-lag', `${rep.io_running==='Yes'?'IO ✓':'IO ✗'} · ${rep.sql_running==='Yes'?'SQL ✓':'SQL ✗'}`);
    } else {
        set('kv-lag', rep.role || '—');
    }

    // Disk mounts
    renderDiskMounts(r.disk_mounts || []);
    renderDbHealth(db, sdEngine);
    renderReplSummary(rep, sdEngine);
    renderProcesses(r.processes || [], sdEngine);
    renderSysInfo(sys, db, sdEngine);
    renderHealthChecks(hcs);
    renderAlerts(r.alerts || []);
    renderVariables(db, sdEngine);
}

// ── disk mounts ───────────────────────────────────────────────────────
function renderDiskMounts(mounts) {
    const el_ = document.getElementById('sd-disk-content');
    if (!el_) return;
    if (!mounts || !mounts.length) {
        el_.innerHTML = '<div class="sd-loading">No PMM node mapped — configure in Servers → Edit</div>';
        const sf = document.getElementById('sd-storage-full');
        if (sf) sf.innerHTML = el_.innerHTML;
        return;
    }
    const tbl = `<table class="sd-tbl">
        <thead><tr><th>Mount</th><th>Total</th><th>Used</th><th>Free</th><th>Utilisation</th></tr></thead>
        <tbody>${mounts.map(m => {
            const c = m.pct > 90 ? CRIT : m.pct > 75 ? WARN : 'var(--dba-blue)';
            return `<tr>
                <td style="font-family:monospace;font-size:11px">${m.mount}</td>
                <td>${m.total_gb} GB</td><td style="color:${c}">${m.used_gb} GB</td><td>${m.free_gb} GB</td>
                <td><div class="sd-prog"><div class="sd-pt"><div class="sd-pf" style="width:${m.pct}%;background:${c}"></div></div>
                <span style="font-size:10px;min-width:32px;text-align:right;color:${c}">${m.pct}%</span></div></td>
            </tr>`;
        }).join('')}</tbody></table>`;
    el_.innerHTML = tbl;
    const sf = document.getElementById('sd-storage-full');
    if (sf) sf.innerHTML = tbl;
}

// ── DB health ─────────────────────────────────────────────────────────
function renderDbHealth(db, engine) {
    const wrap = document.getElementById('sd-dbhealth-content');
    if (!wrap) return;
    wrap.innerHTML = '';
    const isMySQL = engine.includes('mysql') || engine.includes('maria');
    const isMongo = engine === 'mongodb';
    const rows = [];
    if (isMySQL) {
        rows.push(['Connections', `${num(db.threads_connected)} / ${num(db.max_connections)}`, db.conn_pct > 80 ? WARN : OK]);
        rows.push(['Threads running', num(db.threads_running), PRI]);
        rows.push(['Questions / sec', db.qps, PRI]);
        rows.push(['InnoDB buffer pool hit', `${db.buffer_pool_hit}%`, db.buffer_pool_hit >= 95 ? OK : WARN]);
        rows.push(['Open tables', num(db.open_tables), PRI]);
        rows.push(['Slow queries (total)', num(db.slow_queries), db.slow_queries > 10000 ? WARN : PRI]);
        rows.push(['Sync binlog', db.sync_binlog, OK]);
        rows.push(['Local infile', db.local_infile, db.local_infile === 'ON' ? WARN : OK]);
    } else if (isMongo) {
        rows.push(['Connections current', num(db.connections_current), PRI]);
        rows.push(['Active clients', num(db.active_clients), PRI]);
        rows.push(['WT cache used', `${db.wt_cache_pct}%`, db.wt_cache_pct > 85 ? WARN : OK]);
        rows.push(['Queued ops', num((db.queued_readers||0)+(db.queued_writers||0)), (db.queued_readers||0)+(db.queued_writers||0)>0?WARN:OK]);
        rows.push(['Open cursors', num(db.cursors_open), PRI]);
        rows.push(['User asserts', num(db.user_asserts), PRI]);
    } else {
        rows.push(['Connections', num(db.connections_total), PRI]);
        rows.push(['Active', num(db.connections_active), PRI]);
        rows.push(['Cache hit %', `${db.cache_hit_pct}%`, db.cache_hit_pct >= 95 ? OK : WARN]);
    }
    rows.forEach(([label, value, color]) => {
        const dotColor = color===OK?'var(--dba-green)':color===WARN?'var(--dba-amber)':color===CRIT?'var(--dba-red)':'var(--dba-text-4)';
        wrap.innerHTML += `<div class="sd-row">
            <span class="sd-rl"><span class="sd-dot" style="background:${dotColor}"></span>${label}</span>
            <span class="sd-rr" style="color:${color||PRI}">${String(value||'—')}</span>
        </div>`;
    });
}

// ── replication summary ───────────────────────────────────────────────
function renderReplSummary(rep, engine) {
    ['sd-repl-content','sd-repl-full'].forEach(id => {
        const wrap = document.getElementById(id);
        if (!wrap) return;
        wrap.innerHTML = '';
        const rows = [
            ['Role', rep.role||'—', rep.role==='primary'||rep.role==='PRIMARY'?'var(--dba-blue)':PRI],
            ['State', rep.state||'—', rep.state==='Running'?OK:CRIT],
        ];
        if (rep.role==='replica') {
            const lag = rep.lag_seconds;
            rows.push(['Lag', lag!=null?`${lag}s`:'—', lag>30?CRIT:lag>5?WARN:OK]);
            rows.push(['IO thread', rep.io_running||'—', rep.io_running==='Yes'?OK:CRIT]);
            rows.push(['SQL thread', rep.sql_running||'—', rep.sql_running==='Yes'?OK:CRIT]);
        } else if (rep.role==='primary') {
            rows.push(['Connected replicas', num(rep.connected_replicas||rep.members), PRI]);
        }
        if (rep.binlog_file) rows.push(['Binlog file', rep.binlog_file, MUTE]);
        if (rep.binlog_pos)  rows.push(['Position', num(rep.binlog_pos), MUTE]);
        rows.push(['Last error', rep.last_error||'None', rep.last_error?CRIT:OK]);
        rows.forEach(([l,v,c]) => {
            wrap.innerHTML += `<div class="sd-row">
                <span class="sd-rl">${l}</span>
                <span class="sd-rr" style="color:${c||PRI};font-size:11px">${String(v)}</span>
            </div>`;
        });
    });
}

// ── processes ─────────────────────────────────────────────────────────
function renderProcesses(procs, engine) {
    const isMySQL = engine.includes('mysql') || engine.includes('maria');
    const html = !procs.length ? '<div class="sd-loading">No active processes.</div>'
        : isMySQL
        ? `<table class="sd-tbl"><thead><tr><th>ID</th><th>User</th><th>DB</th><th>Cmd</th><th>Time</th><th>State</th></tr></thead>
           <tbody>${procs.slice(0,10).map(p=>`<tr>
               <td>${p.id}</td><td>${p.user||'—'}</td>
               <td style="font-size:10px">${p.db||'NULL'}</td><td>${p.command||'—'}</td>
               <td style="color:${(p.time||0)>30?WARN:PRI}">${p.time||0}</td>
               <td style="font-size:10px;color:var(--dba-text-4)">${(p.state||'').slice(0,25)}</td>
           </tr>`).join('')}</tbody></table>`
        : `<table class="sd-tbl"><thead><tr><th>Op</th><th>User</th><th>Secs</th><th>Desc</th></tr></thead>
           <tbody>${procs.slice(0,8).map(p=>`<tr>
               <td>${p.command||p.op||'—'}</td><td>${p.user||'—'}</td>
               <td style="color:${(p.secs_running||0)>30?WARN:PRI}">${p.secs_running||'—'}</td>
               <td style="font-size:10px;color:var(--dba-text-4)">${(p.desc||'').slice(0,30)}</td>
           </tr>`).join('')}</tbody></table>`;
    ['sd-proc-content','sd-proc-full'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = html;
    });
}

// ── system info ───────────────────────────────────────────────────────
function renderSysInfo(sys, db, engine) {
    const isMySQL = engine.includes('mysql') || engine.includes('maria');
    const si = document.getElementById('sd-sysinfo-content');
    if (si) si.innerHTML = [
        ['Hostname', sys.hostname||'—'], ['IP', sys.ip||'—'],
        ['OS', sys.os||'—'], ['Kernel', sys.kernel||'—'],
    ].map(([l,v])=>`<div class="sd-row"><span class="sd-rl">${l}</span><span class="sd-rr" style="font-family:monospace;font-size:10px">${v}</span></div>`).join('');

    const di = document.getElementById('sd-dbinfo-content');
    if (di) di.innerHTML = [
        ['Version', db.version||'—'], ['Started', db.started_at||'—'],
        ['Server ID', db.server_id||db.set_name||'—'], ['Data dir', db.datadir||'—'],
    ].map(([l,v])=>`<div class="sd-row"><span class="sd-rl">${l}</span><span class="sd-rr" style="font-size:10px">${v}</span></div>`).join('');

    const li = document.getElementById('sd-limits-content');
    if (li && isMySQL) li.innerHTML = [
        ['Max connections', num(db.max_connections)],
        ['Max user conn.', num(db.max_user_connections)],
        ['Open files limit', num(db.open_files_limit)],
        ['Table open cache', num(db.table_open_cache)],
    ].map(([l,v])=>`<div class="sd-row"><span class="sd-rl">${l}</span><span class="sd-rr">${v}</span></div>`).join('');
}

// ── health checks ─────────────────────────────────────────────────────
function renderHealthChecks(hcs) {
    const wrap = document.getElementById('sd-hclist-content');
    if (!wrap) return;
    wrap.innerHTML = !hcs.length ? '<div class="sd-loading">No checks run.</div>'
        : hcs.map(h => {
            const c = h.status==='ok' ? OK : h.status==='warn' ? WARN : CRIT;
            return `<div class="sd-hc-row">
                <span style="font-size:11px;color:var(--dba-text-2)">${h.name}</span>
                <span style="font-size:11px;color:${c}">● ${h.status==='ok'?'Healthy':h.status==='warn'?'Warning':'Critical'} · ${h.value||''}</span>
            </div>`;
        }).join('');
}

// ── alerts ────────────────────────────────────────────────────────────
function renderAlerts(alerts) {
    const html = !alerts.length ? '<div class="sd-loading">No alerts.</div>'
        : alerts.map(a => {
            const c = a.level==='critical'?CRIT:a.level==='warning'?WARN:OK;
            return `<div class="sd-alert"><span class="sd-alert-dot" style="background:${c}"></span>
                <div><div style="font-size:11px;color:var(--dba-text-1)">${a.msg}</div>
                <div style="font-size:10px;color:var(--dba-text-4)">${a.time||''} · ${a.level||'info'}</div></div></div>`;
        }).join('');
    ['sd-alerts-content','sd-alerts-full'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = html;
    });
}

// ── variables ─────────────────────────────────────────────────────────
function renderVariables(db, engine) {
    const wrap = document.getElementById('sd-vars-content');
    if (!wrap) return;
    const isMySQL = engine.includes('mysql') || engine.includes('maria');
    const rows = isMySQL ? [
        ['version', db.version],
        ['max_connections', db.max_connections],
        ['innodb_buffer_pool_size', db.innodb_buffer_pool_size ? `${Math.round(db.innodb_buffer_pool_size/1073741824*10)/10} GB` : '—'],
        ['sync_binlog', db.sync_binlog], ['binlog_format', db.binlog_format],
        ['gtid_mode', db.gtid_mode], ['log_bin', db.log_bin],
        ['table_open_cache', db.table_open_cache],
    ] : [['version', db.version]];
    wrap.innerHTML = `<table class="sd-tbl"><thead><tr><th>Variable</th><th>Value</th></tr></thead>
        <tbody>${rows.map(([k,v])=>`<tr>
            <td style="font-family:monospace;font-size:11px">${k}</td>
            <td style="font-size:11px">${v!=null?v:'—'}</td>
        </tr>`).join('')}</tbody></table>`;
}
