/**
 * Replication module — renderer.
 * Hover any .hrow, .prog-row, or .kpi to see the info panel.
 * No ? buttons — info is always one hover away.
 */

// ── entry points ────────────────────────────────────────────────────
function checkReplication(serverId) {
    const target = document.getElementById(`repl-result-${serverId}`);
    const btn    = document.getElementById(`repl-btn-${serverId}`);
    if (!target) return;
    target.innerHTML = `<div style="color:var(--dba-text-4);font-size:12px;padding:8px 0">Checking…</div>`;
    if (btn) btn.disabled = true;
    fetch(`/replication/check/${serverId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(d => renderReplication(target, d))
        .catch(err => {
            target.innerHTML = `<div style="color:var(--dba-red);font-size:12px;padding:8px 0">
                Check failed: ${err.message}</div>`;
        })
        .finally(() => { if (btn) btn.disabled = false; });
}
function checkAllReplication() {
    document.querySelectorAll('[id^="repl-btn-"]').forEach(btn =>
        checkReplication(parseInt(btn.id.replace('repl-btn-', ''))));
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

    // description bar
    const desc = el('div', {cls:'dba-pos-desc-bar',
        text:'IO thread reads from source binlog → relay log. SQL thread reads relay log → applies to DB. Gap between Read and Exec positions = apply backlog.'});
    wrap.appendChild(desc);

    // Source binlog
    const src = el('div', {cls:'dba-pos-section'});
    src.appendChild(el('div', {text:'Source binlog (IO thread)', cls:'dba-pos-head'}));
    const g1 = el('div', {cls:'dba-pos-grid'});
    g1.appendChild(posItem('Master log file (IO reading)', r.master_log_file || '—'));
    g1.appendChild(posItem('Read position', r.read_master_log_pos ? num(r.read_master_log_pos) : '—'));
    src.appendChild(g1);
    wrap.appendChild(src);

    // Relay master log
    const rml = el('div', {cls:'dba-pos-section'});
    rml.appendChild(el('div', {text:'Relay master log (SQL thread)', cls:'dba-pos-head'}));
    const g2 = el('div', {cls:'dba-pos-grid'});
    g2.appendChild(posItem('Relay master log file (SQL applying)', r.relay_master_log_file || '—'));
    g2.appendChild(posItem('Exec position', r.exec_master_log_pos ? num(r.exec_master_log_pos) : '—'));
    rml.appendChild(g2);
    wrap.appendChild(rml);

    // Apply backlog highlight row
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

    // Relay log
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

// ── member card (MongoDB) ────────────────────────────────────────────
function memberCard(m, worstLag) {
    const state = m.state || '';
    const isPri = state === 'PRIMARY';
    const isArb = state === 'ARBITER';
    const lag   = m.lag_seconds;
    const lagOk = lag === null || lag === undefined || lag < 30;

    const card = el('div', {cls:`dba-member ${isPri ? 'dba-member-pri' : (lag >= 30 ? 'dba-member-warn' : '')}`});

    // Header row
    const head = el('div', {cls:'dba-member-head'});

    const stateColors = {PRIMARY:'var(--dba-blue)',SECONDARY:lag>=30?WARN:OK,ARBITER:MUTE};
    const stateBg     = {PRIMARY:'var(--dba-blue-bg)',SECONDARY:lag>=30?'var(--dba-amber-bg)':'var(--dba-green-bg)',ARBITER:'var(--dba-bg-hover)'};
    const badgeSt = el('span', {text:state, style:
        `font-size:10px;padding:2px 8px;border-radius:4px;font-weight:600;background:${stateBg[state]||'var(--dba-bg-hover)'};color:${stateColors[state]||MUTE}`});
    head.appendChild(badgeSt);
    head.appendChild(el('span', {text:m.name, style:'font-family:monospace;font-size:11px;font-weight:600;color:var(--dba-text-1)'}));

    if (m.is_self)   head.appendChild(el('span', {text:'this node', cls:'dba-tag'}));
    if (m.member_id !== null && m.member_id !== undefined)
        head.appendChild(el('span', {cls:'dba-mid', html:`<i class="ti ti-fingerprint" style="font-size:10px" aria-hidden="true"></i> id ${m.member_id}`}));
    if (m.hidden)    head.appendChild(el('span', {text:'hidden', cls:'dba-tag dba-tag-pu'}));
    if (!isArb && !isPri && lag !== null && lag !== undefined)
        head.appendChild(el('span', {text:`lag ${lag}s`, cls:`dba-tag ${lag>=30?'dba-tag-wn':lag===0?'dba-tag-ok':''}`}));

    card.appendChild(head);

    // Meta row
    const meta = el('div', {cls:'dba-member-meta'});
    const metaItems = [];
    if (m.priority !== null && m.priority !== undefined)
        metaItems.push(`priority ${m.priority}${m.priority===0?' — never primary':''}`);
    if (m.votes !== null && m.votes !== undefined)
        metaItems.push(`votes ${m.votes}${m.votes===0?' — non-voting':''}`);
    if (m.uptime_days) metaItems.push(`up ${m.uptime_days}d`);
    if (m.ping_ms !== null && m.ping_ms !== undefined) metaItems.push(`ping ${m.ping_ms}ms`);
    if (m.sync_source) {
        const chained = m.sync_source && !m.sync_source.includes(worstLag?.name);
        meta.appendChild(el('span', {
            text:`sync ← ${m.sync_source}${chained&&!isPri?' (chained ⚠)':''}`,
            style:`color:${chained&&!isPri?WARN:'var(--dba-text-4)'}`}));
    }
    metaItems.forEach(t => meta.appendChild(el('span', {text:t})));
    card.appendChild(meta);

    // Inline lag warning for lagging member
    if (!isArb && !isPri && lag >= 30) {
        const diag = el('div', {cls:'dba-member-diag'});
        diag.appendChild(el('i', {cls:'ti ti-alert-triangle', style:'font-size:12px;flex-shrink:0;margin-top:1px'}));
        diag.appendChild(el('span', {text:`Lag ${lag}s. Check apply batch time, buffer fill, and WiredTiger cache — see lag checklist below.`}));
        card.appendChild(diag);
    }
    return card;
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

// ── main render dispatcher ───────────────────────────────────────────
function renderReplication(target, r) {
    target.innerHTML = '';
    if (!r.connected) {
        target.innerHTML = `<div style="color:var(--dba-red);font-size:12px;padding:6px 0">
            ${r.message || 'Connection failed'}</div>`;
        return;
    }
    if (r.view === 'replica' || r.view === 'primary') renderMySQL(target, r);
    else if (r.view === 'replicaset')                  renderMongo(target, r);
    else target.innerHTML = `<div style="color:var(--dba-text-4);font-size:12px">${r.message}</div>`;
}

// ── MySQL render ─────────────────────────────────────────────────────
function renderMySQL(target, r) {
    if (r.view === 'primary') { renderMySQLPrimary(target, r); return; }

    const P = (info) => buildPanel(info);

    // threads
    target.appendChild(sec('git-branch', 'Replication threads'));
    target.appendChild(hrow('Source host',
        rv(`${r.source_host||'—'}${r.source_port?':'+r.source_port:''}`, 'var(--dba-blue)'),
        {title:'Master_Host / Master_Port', body:'The MySQL primary this replica replicates from. If IO thread stops: check network, firewall, and REPLICATION SLAVE privilege on the replication user.'}));
    const lagSec = r.lag_seconds;
    target.appendChild(hrow('Seconds behind source',
        rv(lagSec !== null && lagSec !== undefined ? `${lagSec}s` : '—', lagSec!==null?lagColor(lagSec):WARN),
        {title:'Seconds_Behind_Master', body:'Estimated lag. Can show 0 while a large transaction is still applying — never fully reliable. Use apply backlog for accuracy.',
         thresh:'0–5s healthy · Warn 30s · Critical 300s', threshColor: lagSec>=300?'dn':lagSec>=30?'wn':'ok',
         src:'SHOW REPLICA STATUS'}));
    target.appendChild(hrow('IO thread',
        rv(r.io_running||'—', r.io_running==='Yes'?OK:CRIT),
        {title:'Replica_IO_Running', body:'Reads binlog events from primary and writes to local relay log. If No: check Last_IO_Error for the exact cause.', thresh:r.io_running==='Yes'?'✓ Running':'🔴 Stopped — check Last_IO_Error', threshColor:r.io_running==='Yes'?'ok':'dn'}));
    target.appendChild(hrow('SQL thread',
        rv(r.sql_running||'—', r.sql_running==='Yes'?OK:CRIT),
        {title:'Replica_SQL_Running', body:'Reads relay log and applies events to the local database. If No: check Last_SQL_Error. Common: duplicate key, row not found, DDL mismatch.', thresh:r.sql_running==='Yes'?'✓ Running':'🔴 Stopped — check Last_SQL_Error', threshColor:r.sql_running==='Yes'?'ok':'dn'}));

    // positions
    target.appendChild(sec('map-pin', 'Binlog positions (read vs applied)'));
    target.appendChild(posBlock(r));

    // GTID
    target.appendChild(sec('tag', 'GTID consistency'));
    target.appendChild(hrow('GTID mode', rv(r.gtid_mode||'—'),
        {title:'gtid_mode', body:'When ON each transaction has a unique global ID. Enables safer failover and parallel replication.', src:'SHOW VARIABLES LIKE \'gtid_mode\''}));
    if (r.retrieved_gtid_set !== null && r.retrieved_gtid_set !== undefined) {
        target.appendChild(hrow('Retrieved GTID set',
            rv(r.retrieved_gtid_set, 'var(--dba-text-3)'),
            {title:'Retrieved_Gtid_Set', body:'GTIDs received by the IO thread and stored in relay log. In transit — received but may not yet be applied by SQL thread.'}));
        target.appendChild(hrow('Executed GTID set',
            rv(r.executed_gtid_set || '—', 'var(--dba-text-3)'),
            {title:'Executed_Gtid_Set', body:'GTIDs fully applied to this replica. If behind Retrieved set: SQL thread has a backlog. Identical sets = fully in sync.'}));
        const gs = r.gtid_in_sync;
        target.appendChild(hrow('GTID in-sync',
            rv(gs===true?'Yes — sets identical':gs===false?'No — gap detected':'—', gs===true?OK:gs===false?CRIT:MUTE),
            {title:'GTID convergence', body:'Retrieved = Executed means no transaction gap. Critical to verify before any failover.', thresh:gs===true?'✓ Safe to promote':'🔴 Do not promote — gap exists', threshColor:gs===true?'ok':'dn'}));
    }

    // Parallel replication
    target.appendChild(sec('cpu', 'Parallel replication'));
    const pw = r.parallel_workers;
    target.appendChild(hrow('Workers', rv(pw !== null ? String(pw) : '—', pw > 0 ? OK : WARN),
        {title:'slave_parallel_workers', body:'Parallel SQL threads applying transactions. 0 = single-threaded (bottleneck). Increase to 8–16 if lag appears under heavy write load.',
         thresh:pw>0?`✓ ${pw} workers active`:'⚠ 0 = single-threaded — consider increasing', threshColor:pw>0?'ok':'wn'}));
    target.appendChild(hrow('Apply mode', rv(r.parallel_type||'—'),
        {title:'slave_parallel_type', body:'LOGICAL_CLOCK: transactions that overlapped on primary apply in parallel — best throughput. DATABASE: parallelises only across different schemas.', thresh:r.parallel_type==='LOGICAL_CLOCK'?'✓ LOGICAL_CLOCK optimal':'ⓘ DATABASE = limited parallelism', threshColor:r.parallel_type==='LOGICAL_CLOCK'?'ok':'wn'}));

    if (r.worker_util_pct !== null && r.worker_util_pct !== undefined) {
        const wc = r.worker_util_pct > 90 ? CRIT : r.worker_util_pct > 70 ? WARN : OK;
        target.appendChild(progRow('Worker utilisation', r.worker_util_pct, wc, `${r.worker_util_pct}%`,
            {title:'Worker utilisation', body:'% of parallel workers actively applying. Low% + growing lag = large serial transactions starving workers. High% + growing lag = add more workers or check disk I/O.', thresh:r.worker_util_pct>90?'🔴 Saturated':r.worker_util_pct>70?'⚠ High':'✓ Headroom available', threshColor:r.worker_util_pct>90?'dn':r.worker_util_pct>70?'wn':'ok'}));
    }
    if (r.binlog_events_applied) {
        target.appendChild(hrow('Binlog events applied', rv(num(r.binlog_events_applied)),
            {title:'Total events applied', body:'Binlog events applied since replica started. Useful for estimating apply throughput.'}));
    }
    target.appendChild(hrow('Retried transactions', rv(String(r.retried_transactions||0), r.retried_transactions>100?WARN:MUTE),
        {title:'Slave_retried_transactions', body:'Transactions re-tried due to deadlocks during apply. Small count normal. Rapidly growing = conflicts between replication apply and local reads.', thresh:'Under 100 lifetime is normal', threshColor:'ok'}));

    // Safety flags
    target.appendChild(sec('shield', 'Safety flags'));
    const ro = r.read_only; const sro = r.super_read_only;
    target.appendChild(hrow('read_only',
        rv(ro||'—', ro==='ON'?OK:CRIT),
        {title:'read_only', body:'When ON, non-SUPER users cannot write to this replica. If OFF: application writes can bypass replication causing silent data divergence.', thresh:ro==='ON'?'✓ Protected':'🔴 OFF = data drift risk — must be ON', threshColor:ro==='ON'?'ok':'dn'}));
    target.appendChild(hrow('super_read_only',
        rv(sro||'—', sro==='ON'?OK:sro==='OFF'?WARN:MUTE),
        {title:'super_read_only', body:'Extends read_only to block even SUPER users. Strongest protection. When ON only replication threads can write.', thresh:sro==='ON'?'✓ Strongest guard':'⚠ OFF = SUPER users can still write', threshColor:sro==='ON'?'ok':'wn'}));
    const sd = r.sql_delay;
    target.appendChild(hrow('SQL delay (intentional)',
        rv(sd ? `${sd}s` : '0s — none', sd > 0 ? 'var(--dba-blue)' : MUTE),
        {title:'SQL_Delay', body:'Seconds the SQL thread intentionally waits before applying. Used for delayed replicas — gives recovery window if someone drops a table.'}));
    const sse = r.slave_skip_errors;
    target.appendChild(hrow('slave_skip_errors',
        rv(sse && sse !== 'OFF' ? sse : 'OFF — none suppressed', sse && sse !== 'OFF' ? CRIT : OK),
        {title:'slave_skip_errors', body:'Error codes silently ignored by the SQL thread. OFF is the only safe value. Any other value means the replica is skipping errors and has silently diverged.', thresh:sse&&sse!=='OFF'?`🔴 Suppressing errors — replica may be diverged`:'✓ OFF = all errors surfaced', threshColor:sse&&sse!=='OFF'?'dn':'ok'}));
    const sc = r.sql_skip_counter;
    target.appendChild(hrow('SQL skip counter',
        rv(sc > 0 ? String(sc) : '0 — none skipped', sc > 0 ? CRIT : OK),
        {title:'SQL_Slave_Skip_Counter', body:'Non-zero = someone ran SET GLOBAL SQL_SLAVE_SKIP_COUNTER to skip a transaction. This permanently creates a data gap.', thresh:sc>0?'🔴 Permanent data gap created — investigate':'✓ No skips', threshColor:sc>0?'dn':'ok'}));
    if (r.channel)
        target.appendChild(hrow('Channel', rv(r.channel), {title:'Channel_Name', body:'Multi-source replication channel. Named channels = this replica pulls from multiple primaries simultaneously.'}));

    // Lag diagnostics
    target.appendChild(sec('list-check', 'Lag diagnostics'));
    target.appendChild(mysqlLagChecklist(r));

    // Errors
    if (r.last_io_error || r.last_sql_error) {
        target.appendChild(sec('alert-circle', 'Errors'));
        if (r.last_io_error)  target.appendChild(hrow('Last IO error',  rv(r.last_io_error,  CRIT)));
        if (r.last_sql_error) target.appendChild(hrow('Last SQL error', rv(r.last_sql_error, CRIT)));
    }
}

function renderMySQLPrimary(target, r) {
    target.appendChild(sec('git-branch', 'Primary — binlog status'));
    target.appendChild(hrow('Binlog file',     rv(r.binlog_file||'—')));
    target.appendChild(hrow('Binlog position', rv(r.binlog_position ? num(r.binlog_position) : '—')));
    const connected = r.connected_replicas || [];
    target.appendChild(sec('users', `Connected replicas (${connected.length})`));
    if (!connected.length) {
        target.appendChild(el('div', {text:'No replicas currently connected.', style:'font-size:12px;color:var(--dba-text-4);padding:4px 8px'}));
    } else {
        connected.forEach(rep => {
            const row = el('div', {cls:'dba-hrow'});
            row.appendChild(el('span', {text:`${rep.host}:${rep.port||'—'}`, style:'font-size:12px;font-family:monospace;color:var(--dba-text-1)'}));
            row.appendChild(el('span', {text:`server_id: ${rep.server_id||'—'}`, style:'font-size:11px;color:var(--dba-text-4)'}));
            target.appendChild(row);
        });
    }
    (r.extras||[]).forEach(e => {
        target.appendChild(hrow(e.label, rv(e.value, e.warn ? WARN : PRI)));
    });
}

// ── MongoDB render ───────────────────────────────────────────────────
function renderMongo(target, r) {
    // Oplog health KPIs
    target.appendChild(sec('heart-rate-monitor', 'Oplog health'));
    const wHours = r.oplog_window_hours;
    const worstLag = Math.max(0, ...(r.rs_members||[]).filter(m=>m.state==='SECONDARY'&&m.lag_seconds!==null).map(m=>m.lag_seconds));
    target.appendChild(kpiGrid([
        { label:'Oplog window', value: wHours!==null?`${wHours} h`:'—',
          color: wHours<4?CRIT:wHours<24?WARN:OK,
          sub:'warn <24h',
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

    // Replication buffer
    target.appendChild(sec('database-import', 'Replication buffer'));
    target.appendChild(hrow('Buffer size (max)',
        rv(r.repl_buffer_size_mb!==null?`${r.repl_buffer_size_mb} MB`:'—'),
        {title:'repl.buffer.sizeBytes', body:'Maximum bytes the replication buffer can hold. If buffer fills, secondaries block waiting to drain it — lag spikes. Increase with replBatchLimitBytes.', src:'db.serverStatus().repl.buffer.sizeBytes'}));
    target.appendChild(hrow('Buffered ops (count)',
        rv(r.repl_buffer_count!==null?num(r.repl_buffer_count):'—'),
        {title:'repl.buffer.count', body:'Oplog entries in buffer waiting to be applied. A spike means secondaries are temporarily slower than the primary is writing.', src:'db.serverStatus().repl.buffer.count'}));
    if (r.repl_buffer_used_pct !== null && r.repl_buffer_used_pct !== undefined) {
        const bc = r.repl_buffer_used_pct > 80 ? CRIT : r.repl_buffer_used_pct > 50 ? WARN : OK;
        target.appendChild(progRow('Buffer fill', r.repl_buffer_used_pct, bc, `${r.repl_buffer_used_pct}%`,
            {title:'Buffer fill %', body:'Under 50% = healthy. Over 80% = risk. 100% = replication stalls until buffer drains.', thresh:r.repl_buffer_used_pct>80?'🔴 Near full':r.repl_buffer_used_pct>50?'⚠ Filling':'✓ Healthy', threshColor:r.repl_buffer_used_pct>80?'dn':r.repl_buffer_used_pct>50?'wn':'ok'}));
    }

    // Executor
    target.appendChild(sec('settings', 'Replication executor'));
    target.appendChild(kpiGrid([
        { label:'Queued work items', value:r.executor_queued!==null?String(r.executor_queued):'—',
          panel:{title:'repl.executor.queues', body:'Tasks queued in the replication executor thread pool. Small values normal. Sustained high queue = threads blocked on I/O or locks.', src:'db.serverStatus().repl.executor'}},
        { label:'Unsignaled events', value:r.executor_unsignaled!==null?String(r.executor_unsignaled):'—',
          color:r.executor_unsignaled>0?WARN:OK,
          panel:{title:'repl.executor.unsignaledEvents', body:'Events waiting for a signal. Non-zero under sustained load = replication threads experiencing backpressure. Run db.currentOp() to see what is blocking.', thresh:r.executor_unsignaled>0?'⚠ Backpressure detected':'✓ No backpressure', threshColor:r.executor_unsignaled>0?'wn':'ok'}},
    ], 2));

    // Network
    target.appendChild(sec('network', 'Network delay'));
    target.appendChild(kpiGrid([
        { label:'Bytes received (total)', value:r.network_bytes_total!==null?fmtBytes(r.network_bytes_total):'—',
          sub:'repl.network.bytes',
          panel:{title:'repl.network.bytes', body:'Total bytes secondaries received from primary via oplog replication. Sudden drop in the rate of increase indicates a network issue.', src:'db.serverStatus().repl.network.bytes'}},
        { label:'Oplog getmores', value:r.network_getmores_num!==null?num(r.network_getmores_num):'—',
          sub:'repl.network.getmores',
          panel:{title:'repl.network.getmores.num', body:'Number of getMore calls secondaries made to pull oplog batches. More calls with smaller bytes/call = network latency causing smaller batches.', src:'db.serverStatus().repl.network.getmores'}},
    ], 2));
    const gma = r.network_getmore_avg_ms;
    target.appendChild(hrow('Avg getmore time',
        rv(gma!==null?`${gma}ms`:'—', gma>200?CRIT:gma>50?WARN:OK),
        {title:'Avg getmore latency', body:'totalMillis / num. Rising = network latency or bandwidth saturation between primary and secondaries. Verify with ping and iftop.', thresh:gma>200?'🔴 Critical':gma>50?'⚠ Warning':'✓ Under 10ms healthy', threshColor:gma>200?'dn':gma>50?'wn':'ok'}));

    // Apply rate
    target.appendChild(sec('trending-up', 'Replication apply rate'));
    target.appendChild(kpiGrid([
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

    // WiredTiger cache
    target.appendChild(sec('database', 'WiredTiger cache'));
    const wtp = r.wt_cache_used_pct;
    if (wtp !== null && wtp !== undefined) {
        const wc = wtp > 95 ? CRIT : wtp > 85 ? WARN : OK;
        target.appendChild(progRow('Cache used', wtp, wc, `${wtp}%`,
            {title:'WiredTiger cache fill', body:'When cache fills, WiredTiger evicts pages to disk — increasing I/O during replication apply, causing lag. Fix: increase wiredTigerCacheSizeGB in mongod.conf (max ~60% of total RAM).', thresh:wtp>95?'🔴 Critical — evictions spiking':wtp>85?'⚠ Approaching pressure (95%)':'✓ Healthy', threshColor:wtp>95?'dn':wtp>85?'wn':'ok', src:'db.serverStatus().wiredTiger.cache'}));
    }
    target.appendChild(kpiGrid([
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

    // Members
    target.appendChild(sec('users', `Replica set members (${(r.rs_members||[]).length})`));
    (r.rs_members||[]).forEach(m => target.appendChild(memberCard(m, worstLag)));

    // Lag checklist
    target.appendChild(sec('list-check', 'Lag increase — what to check'));
    target.appendChild(mongoLagChecklist(r));
}
