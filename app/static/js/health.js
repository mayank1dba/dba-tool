/**
 * Health module JS
 * - Multi-select with checkboxes
 * - Auto-refresh slider (1–10s)
 * - Drag-to-reorder cards
 * - Check single / check selected / check all
 * - Incident view navigation
 */

let hSelected  = new Set();
let hTimer     = null;
let hDragSrc   = null;

// ── selection ────────────────────────────────────────────────────────
function hToggleSelect(id) {
    if (hSelected.has(id)) { hSelected.delete(id); } else { hSelected.add(id); }
    _hUpdateCardSelected(id);
    _hUpdateUI();
}
function hSelectAll() {
    document.querySelectorAll('.h-card').forEach(c => {
        const id = parseInt(c.dataset.serverId);
        hSelected.add(id);
        _hUpdateCardSelected(id);
    });
    _hUpdateUI();
}
function hClearAll() {
    hSelected.forEach(id => _hUpdateCardSelected(id, false));
    hSelected.clear();
    _hUpdateUI();
}
function hSelectEngine(eng) {
    document.querySelectorAll(`.h-card[data-engine="${eng}"]`).forEach(c => {
        const id = parseInt(c.dataset.serverId);
        hSelected.add(id);
        _hUpdateCardSelected(id);
    });
    _hUpdateUI();
}
function _hUpdateCardSelected(id, force) {
    const card = document.getElementById(`hcard-${id}`);
    const chk  = document.getElementById(`hchk-${id}`);
    if (!card) return;
    const sel = force !== undefined ? force : hSelected.has(id);
    card.classList.toggle('h-card-selected', sel);
    if (chk) chk.classList.toggle('h-chk-on', sel);
}
function _hUpdateUI() {
    const n = hSelected.size;
    document.querySelectorAll('#h-sel-count').forEach(el => el.textContent = n);
    const lbl = document.getElementById('h-sel-label');
    if (lbl) lbl.textContent = n === 0 ? '0 selected' : `${n} selected`;
    const incBtn = document.getElementById('h-incident-btn');
    if (incBtn) incBtn.disabled = n < 1;
}

// ── auto-refresh ─────────────────────────────────────────────────────
function hToggleAutoRefresh(on) {
    clearInterval(hTimer); hTimer = null;
    if (on) {
        const secs = parseInt(document.getElementById('h-refresh-range')?.value || 5);
        hTimer = setInterval(() => {
            if (hSelected.size > 0) hCheckSelected();
            else hCheckAll();
        }, secs * 1000);
    }
}

// ── check functions ──────────────────────────────────────────────────
function hCheckOne(id) {
    const btn = document.getElementById(`hbtn-${id}`);
    const res = document.getElementById(`hresult-${id}`);
    if (btn) btn.disabled = true;
    if (res) res.innerHTML = '<div class="h-checking"><i class="ti ti-loader-2" style="animation:spin 1s linear infinite" aria-hidden="true"></i> Checking…</div>';
    fetch(`/health/check/${id}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(d => _hRenderResult(id, d))
        .catch(e => { if (res) res.innerHTML = `<div class="h-status-dn">Error: ${e.message}</div>`; })
        .finally(() => { if (btn) btn.disabled = false; });
}
function hCheckSelected() {
    if (hSelected.size === 0) return;
    hSelected.forEach(id => hCheckOne(id));
}
function hCheckAll() {
    document.querySelectorAll('.h-card').forEach(c => hCheckOne(parseInt(c.dataset.serverId)));
}

// ── incident navigation ───────────────────────────────────────────────
function hOpenIncident() {
    if (hSelected.size === 0) return;
    const ids = Array.from(hSelected).join(',');
    window.location.href = `/health/incident?servers=${ids}`;
}

// ── result renderer ──────────────────────────────────────────────────
function _hRenderResult(id, d) {
    const wrap = document.getElementById(`hresult-${id}`);
    if (!wrap) return;

    const statusClass = d.status === 'ok' ? 'ok' : d.status === 'warning' ? 'wn' : 'dn';
    const statusText  = d.status === 'ok' ? 'Healthy' : d.status === 'warning' ? 'Warning' : 'Critical';
    const dot = `<span class="h-status-dot h-dot-${statusClass}"></span>`;

    // Update card border
    const card = document.getElementById(`hcard-${id}`);
    if (card) {
        card.classList.remove('h-card-ok','h-card-wn','h-card-dn');
        card.classList.add(`h-card-${statusClass}`);
    }

    if (!d.connected) {
        wrap.innerHTML = `<div class="h-status-row">${dot}<span class="h-status-txt h-txt-dn">Connection failed</span><span class="h-resp">${d.response_ms||'—'}ms</span></div>
            <div class="h-alert h-alert-dn">${d.message || 'Could not connect'}</div>`;
        return;
    }

    const engine = d.engine || '';
    const isMongo = engine === 'mongodb';

    // build metrics
    let metrics = '';
    if (isMongo) {
        const wt   = d.wt_cache_pct !== undefined ? d.wt_cache_pct : null;
        const wtC  = wt !== null ? (wt > 90 ? 'dn' : wt > 80 ? 'wn' : 'ok') : '';
        const lag  = d.replication_lag_seconds;
        const lagC = lag !== null && lag !== undefined ? (lag > 30 ? 'dn' : lag > 5 ? 'wn' : 'ok') : '';
        metrics = `
            <div class="h-metrics">
                <div class="h-metric"><div class="h-metric-l">Connections</div><div class="h-metric-v">${_n(d.current_connections)}</div></div>
                <div class="h-metric"><div class="h-metric-l">Ops/s</div><div class="h-metric-v">${_n(d.ops_per_sec)}</div></div>
                <div class="h-metric"><div class="h-metric-l">WT cache</div><div class="h-metric-v h-mv-${wtC}">${wt !== null ? wt+'%' : '—'}</div></div>
                <div class="h-metric"><div class="h-metric-l">Lag</div><div class="h-metric-v h-mv-${lagC}">${lag !== null && lag !== undefined ? lag+'s' : d.replication_role || '—'}</div></div>
            </div>`;
    } else {
        const connPct = d.max_connections ? Math.round(d.current_connections / d.max_connections * 100) : 0;
        const connC   = connPct > 80 ? 'dn' : connPct > 60 ? 'wn' : 'ok';
        const bpC     = d.buffer_pool_hit >= 95 ? 'ok' : d.buffer_pool_hit >= 85 ? 'wn' : 'dn';
        const lagC    = d.replication_lag_seconds > 30 ? 'dn' : d.replication_lag_seconds > 5 ? 'wn' : 'ok';
        metrics = `
            <div class="h-metrics">
                <div class="h-metric"><div class="h-metric-l">Conn</div><div class="h-metric-v h-mv-${connC}">${_n(d.current_connections)}</div></div>
                <div class="h-metric"><div class="h-metric-l">QPS</div><div class="h-metric-v">${_n(d.qps)}</div></div>
                <div class="h-metric"><div class="h-metric-l">BP hit</div><div class="h-metric-v h-mv-${bpC}">${d.buffer_pool_hit !== undefined ? d.buffer_pool_hit+'%' : '—'}</div></div>
                <div class="h-metric"><div class="h-metric-l">Lag</div><div class="h-metric-v h-mv-${lagC}">${d.is_replica ? (d.replication_lag_seconds !== null ? d.replication_lag_seconds+'s' : '—') : 'Primary'}</div></div>
            </div>`;
    }

    // alerts
    let alerts = '';
    if (d.warnings && d.warnings.length) {
        alerts = d.warnings.slice(0,2).map(w =>
            `<div class="h-alert h-alert-wn"><i class="ti ti-alert-triangle" aria-hidden="true"></i> ${w}</div>`
        ).join('');
    }
    if (d.criticals && d.criticals.length) {
        alerts = d.criticals.slice(0,2).map(c =>
            `<div class="h-alert h-alert-dn"><i class="ti ti-alert-circle" aria-hidden="true"></i> ${c}</div>`
        ).join('') + alerts;
    }

    wrap.innerHTML = `
        <div class="h-status-row">${dot}
            <span class="h-status-txt h-txt-${statusClass}">${statusText}</span>
            <span class="h-resp">${d.response_ms||'—'}ms</span>
        </div>
        ${metrics}
        ${alerts}`;
}

function _n(v) { return v !== null && v !== undefined ? Number(v).toLocaleString() : '—'; }

// ── drag to reorder ──────────────────────────────────────────────────
function hDragStart(e) {
    hDragSrc = e.currentTarget;
    e.currentTarget.classList.add('h-dragging');
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', e.currentTarget.dataset.serverId);
}
function hDragOver(e) {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    const target = e.currentTarget;
    if (target === hDragSrc || !target.classList.contains('h-card')) return;
    target.classList.add('h-drag-over');
}
function hDrop(e) {
    e.preventDefault();
    const target = e.currentTarget;
    if (!target.classList.contains('h-card') || target === hDragSrc) return;
    const grid = target.parentNode;
    const cards = [...grid.querySelectorAll('.h-card')];
    const srcIdx = cards.indexOf(hDragSrc);
    const tgtIdx = cards.indexOf(target);
    if (srcIdx < tgtIdx) grid.insertBefore(hDragSrc, target.nextSibling);
    else grid.insertBefore(hDragSrc, target);
    target.classList.remove('h-drag-over');
}
function hDragEnd(e) {
    e.currentTarget.classList.remove('h-dragging');
    document.querySelectorAll('.h-card').forEach(c => c.classList.remove('h-drag-over'));
    hDragSrc = null;
}
