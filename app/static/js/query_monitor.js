/**
 * Query Monitor — enhanced runtime queries UI.
 *
 * State per server:
 *   threshold, userFilter, dbFilter  — per-server check params
 *   history[]                        — last 5 check summaries (session only)
 *   explains{}                       — keyed by thread_id
 *
 * All DOM manipulation uses createElement (no HTML strings).
 */

const QM = { state: {}, checkedAt: {} };

function qmCan(capability) {
    return !!(typeof QM_CAPS !== "undefined" && QM_CAPS[capability]);
}

const DB_AV = {
    mysql:      { label: "M",  cls: "qm-av-mysql" },
    mariadb:    { label: "Ma", cls: "qm-av-mysql" },
    postgresql: { label: "Pg", cls: "qm-av-pg" },
    mongodb:    { label: "Mo", cls: "qm-av-mongo" },
};

/* ── Bootstrap ────────────────────────────────────────────────────── */

document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll(".qm-srv-row").forEach(w => {
        const sid = w.dataset.serverId;
        const defThr = parseInt(document.getElementById("qm-root")?.dataset.defaultThreshold || "5");
        QM.state[sid] = {
            expanded: false, checked: false, checking: false, data: null,
            activeTab: "lr", threshold: defThr, userFilter: "", dbFilter: "",
            history: [], explains: {},
        };
        renderServerRow(w);
    });
});

function qmRefreshAll() {
    document.querySelectorAll(".qm-srv-row").forEach(w => {
        const sid = w.dataset.serverId;
        if (QM.state[sid]?.checked) checkServer(sid);
    });
}

/* ── Server row renderer ──────────────────────────────────────────── */

function renderServerRow(w) {
    const sid  = w.dataset.serverId;
    const s    = QM.state[sid];
    const dbType = w.dataset.dbType;
    const av   = DB_AV[dbType] || { label: "?", cls: "qm-av-mysql" };

    w.innerHTML = "";
    w.className = "qm-srv-row" +
        (s.data?.summary?.blocking_count > 0 ? " qm-has-issues" : "");

    /* top row */
    const top = q("div", { cls: "qm-srv-top" });

    const info = q("div", { cls: "qm-srv-info" });
    info.onclick = () => toggleExpand(sid);
    info.appendChild(q("div", { cls: `qm-av ${av.cls}`, text: av.label }));
    const txt = q("div");
    const nl  = q("div", { cls: "qm-srv-name" });
    nl.appendChild(q("span", { text: w.dataset.serverName }));
    nl.appendChild(q("span", { cls: "qm-tag", text: w.dataset.role }));
    if (QM.checkedAt[sid])
        nl.appendChild(q("span", { cls: "qm-checked-time", text: `checked ${QM.checkedAt[sid]}` }));
    txt.appendChild(nl);
    txt.appendChild(q("div", { cls: "qm-srv-sub",
        text: `${w.dataset.project} · ${w.dataset.host} · ${dbType}` }));
    info.appendChild(txt);
    top.appendChild(info);

    /* signals */
    const sigs = q("div", { cls: "qm-signals" });
    if (s.checking) {
        sigs.appendChild(q("div", { cls: "qm-checking-text", text: "Checking…" }));
    } else if (!s.checked) {
        sigs.appendChild(makeSig(null, "check", sid, null, "ti-player-play"));
    } else {
        const d = s.data;
        sigs.appendChild(makeSig(d.summary.long_running_count, "running",  sid, "lr"));
        sigs.appendChild(makeSig(d.summary.blocking_count,     "blocking", sid, "bl"));
        sigs.appendChild(makeSig(d.summary.locking_count,      "locks",    sid, "lk"));
        sigs.appendChild(makeSig(null, "kill", sid, "kl", "ti-bolt"));
    }
    top.appendChild(sigs);

    const arrow = q("div", { cls: "qm-arrow",
        html: '<i class="ti ti-chevron-down" aria-hidden="true"></i>' });
    arrow.style.transform = s.expanded ? "rotate(180deg)" : "";
    arrow.onclick = (e) => { e.stopPropagation(); toggleExpand(sid); };
    top.appendChild(arrow);
    w.appendChild(top);

    /* per-server controls */
    w.appendChild(renderControls(sid, dbType));

    /* history strip */
    if (s.history.length > 0) w.appendChild(renderHistory(sid));

    /* detail */
    if (s.expanded) w.appendChild(renderDetail(sid, w));
}

function makeSig(count, label, sid, tab, icon) {
    const hasIssues = count !== null && count > 0;
    const cls = count === null ? "qm-signal qm-sig-gray"
        : (label === "blocking" && count > 0 ? "qm-signal qm-sig-amber"
           : count > 0 ? "qm-signal qm-sig-red"
           : "qm-signal qm-sig-gray");
    const el = q("div", { cls });
    el.title = label;
    el.onclick = (e) => { e.stopPropagation(); openTab(sid, tab || "lr"); };
    if (icon) {
        el.appendChild(q("div", { cls: "qm-signal-num",
            html: `<i class="ti ${icon}" aria-hidden="true"></i>` }));
    } else {
        const num = q("div", { cls: "qm-signal-num", text: count });
        if (!hasIssues) num.style.color = "var(--text-muted)";
        el.appendChild(num);
    }
    el.appendChild(q("div", { cls: "qm-signal-lbl", text: label }));
    return el;
}

/* ── Per-server controls bar ──────────────────────────────────────── */

function renderControls(sid, dbType) {
    const s   = QM.state[sid];
    const bar = q("div", { cls: "qm-srv-ctrl" });

    const tgrp = q("div", { cls: "qm-cgrp" });
    tgrp.appendChild(q("span", { cls: "qm-cl", text: "Threshold" }));
    const tInput = q("input");
    tInput.type = "number"; tInput.value = s.threshold; tInput.min = 1;
    tInput.style.cssText = "width:38px;border:none;background:transparent;font-size:12px;outline:none;color:var(--dba-text-1)";
    tInput.onchange = () => { s.threshold = parseInt(tInput.value) || 5; };
    tgrp.appendChild(tInput);
    tgrp.appendChild(q("span", { cls: "qm-cl", text: "sec" }));
    bar.appendChild(tgrp);

    const ugrp = q("div", { cls: "qm-cgrp" });
    ugrp.appendChild(q("div", { html: '<i class="ti ti-user" style="font-size:12px;color:var(--dba-text-3)" aria-hidden="true"></i>' }));
    ugrp.appendChild(q("span", { cls: "qm-cl", text: "User" }));
    const uInput = q("input");
    uInput.type = "text"; uInput.placeholder = "all users"; uInput.value = s.userFilter;
    uInput.style.cssText = "width:80px;border:none;background:transparent;font-size:11px;outline:none;color:var(--dba-text-1)";
    uInput.onchange = () => { s.userFilter = uInput.value.trim(); };
    ugrp.appendChild(uInput);
    bar.appendChild(ugrp);

    const dgrp = q("div", { cls: "qm-cgrp" });
    const dbLabel = dbType === "mongodb" ? "Collection" : "Database";
    dgrp.appendChild(q("span", { cls: "qm-cl", text: dbLabel }));
    const dInput = q("input");
    dInput.type = "text"; dInput.placeholder = "any"; dInput.value = s.dbFilter;
    dInput.style.cssText = "width:80px;border:none;background:transparent;font-size:11px;outline:none;color:var(--dba-text-1)";
    dInput.onchange = () => { s.dbFilter = dInput.value.trim(); };
    dgrp.appendChild(dInput);
    bar.appendChild(dgrp);

    const btn = q("div", { cls: "qm-check-btn",
        html: '<i class="ti ti-refresh" style="font-size:12px" aria-hidden="true"></i> Check' });
    btn.onclick = () => { s.threshold = parseInt(tInput.value) || 5;
                          s.userFilter = uInput.value.trim();
                          s.dbFilter   = dInput.value.trim();
                          s.checked    = false; checkServer(sid); };
    bar.appendChild(btn);
    return bar;
}

/* ── History strip ────────────────────────────────────────────────── */

function renderHistory(sid) {
    const s    = QM.state[sid];
    const strip = q("div", { cls: "qm-history-strip" });
    strip.appendChild(q("span", { cls: "qm-hs-label",
        html: '<i class="ti ti-history" style="font-size:12px" aria-hidden="true"></i> Session history' }));

    const max_lr = Math.max(...s.history.map(h => h.lr), 1);
    s.history.forEach(h => {
        const isBlocking = h.bl > 0;
        const isRunning  = h.lr > 0 && !isBlocking;
        const barCls     = isBlocking ? "var(--dba-red)" : isRunning ? "var(--dba-amber)" : "var(--dba-green)";
        const bgCls      = isBlocking ? "var(--dba-red-bg)" : isRunning ? "var(--dba-amber-bg)" : "var(--dba-green-bg)";
        const height     = isBlocking ? 20 : isRunning ? Math.max(6, Math.round(h.lr / max_lr * 16)) : 4;

        const item = q("div", { cls: "qm-hs-item" });
        item.title = `${h.time} — ${h.bl > 0 ? h.bl + " blocking" : h.lr > 0 ? h.lr + " running" : "clean"}`;
        const bar = q("div", { cls: "qm-hs-bar" });
        bar.style.background = bgCls;
        const fill = q("div");
        fill.style.cssText = `width:100%;height:${height}px;background:${barCls};border-radius:2px`;
        bar.appendChild(fill);
        item.appendChild(bar);
        item.appendChild(q("div", { cls: "qm-hs-time", text: h.time }));
        strip.appendChild(item);
    });

    // Trend label
    if (s.history.length >= 2) {
        const last = s.history[s.history.length - 1];
        const prev = s.history[s.history.length - 2];
        let trend = "";
        if (last.bl > 0 && prev.bl === 0)    trend = "⬆ blocking started";
        else if (last.bl > prev.bl)           trend = "⬆ blocking worsening";
        else if (last.lr > prev.lr)           trend = "⬆ more slow queries";
        else if (last.lr < prev.lr && prev.lr > 0) trend = "⬇ improving";
        else if (last.lr === 0 && prev.lr > 0)     trend = "✓ resolved";
        if (trend) {
            const tEl = q("span", { cls: "qm-hs-trend", text: trend });
            if (trend.startsWith("⬆")) tEl.style.color = "var(--dba-red)";
            else if (trend.startsWith("⬇") || trend.startsWith("✓")) tEl.style.color = "var(--dba-green)";
            strip.appendChild(tEl);
        }
    }
    return strip;
}

/* ── Expand / collapse / tab ─────────────────────────────────────── */

function toggleExpand(sid) {
    QM.state[sid].expanded = !QM.state[sid].expanded;
    renderServerRow(document.getElementById(`qmsrv-${sid}`));
}

function openTab(sid, tab) {
    const s = QM.state[sid];
    s.expanded  = true;
    s.activeTab = tab;
    if (!s.checked && !s.checking) { checkServer(sid); return; }
    renderServerRow(document.getElementById(`qmsrv-${sid}`));
}

/* ── Check ───────────────────────────────────────────────────────── */

function checkServer(sid) {
    const s = QM.state[sid];
    if (s.checking) return;
    s.checking = true;
    s.expanded = true;
    const w = document.getElementById(`qmsrv-${sid}`);
    renderServerRow(w);

    fetch(`/query-monitor/api/check/${sid}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            threshold:   s.threshold,
            user_filter: s.userFilter,
            db_filter:   s.dbFilter,
        }),
    })
        .then(r => r.json())
        .then(data => {
            s.checking = false;
            s.checked  = true;
            s.data     = data;
            s.explains = {};  // clear old explains on recheck
            QM.checkedAt[sid] = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
            s.history.push({
                time: QM.checkedAt[sid],
                lr: data.summary.long_running_count,
                bl: data.summary.blocking_count,
                lk: data.summary.locking_count,
            });
            if (s.history.length > 5) s.history.shift();
            if (data.summary.blocking_count > 0)      s.activeTab = "bl";
            else if (data.summary.long_running_count > 0) s.activeTab = "lr";
            renderServerRow(w);
        })
        .catch(err => {
            s.checking = false;
            s.data = { status: "critical", connected: false, message: err.message,
                       long_running: [], blocking: [], locking: [],
                       summary: { long_running_count: 0, blocking_count: 0, locking_count: 0 } };
            s.checked = true;
            renderServerRow(w);
        });
}

/* ── Detail panel ────────────────────────────────────────────────── */

function renderDetail(sid, w) {
    const s = QM.state[sid];
    const panel = q("div", { cls: "qm-detail" });

    if (!s.checked || !s.data) {
        panel.appendChild(q("div", { cls: "qm-empty p-3", text: "Loading…" }));
        return panel;
    }
    if (!s.data.connected) {
        panel.appendChild(q("div", { cls: "qm-error-panel" }));
        panel.lastChild.appendChild(q("div", { cls: "text-danger small p-3", text: s.data.message }));
        return panel;
    }

    // Tab bar
    const tabBar = q("div", { cls: "qm-tab-bar" });
    const tabs = [
        { id: "lr", label: "Long running", count: s.data.summary.long_running_count, icon: "ti-clock" },
        { id: "bl", label: "Blocking",     count: s.data.summary.blocking_count,     icon: "ti-barrier-block" },
        { id: "lk", label: "Locking",      count: s.data.summary.locking_count,      icon: "ti-lock" },
        { id: "kl", label: "Kill center",  count: null,                              icon: "ti-bolt" },
    ];
    tabs.forEach(t => {
        const btn = q("button", { cls: "qm-tab" + (s.activeTab === t.id ? " qm-tab-on" : "") });
        btn.innerHTML = `<i class="ti ${t.icon}" style="font-size:12px" aria-hidden="true"></i> ${t.label}`;
        if (t.count !== null) {
            const cls = t.count > 0 ? (t.id === "bl" ? " cnt-amber" : " cnt-red") : " cnt-gray";
            btn.appendChild(q("span", { cls: `qm-tab-cnt${cls}`, text: t.count }));
        }
        btn.onclick = () => { s.activeTab = t.id; renderServerRow(w); };
        tabBar.appendChild(btn);
    });
    const recheckBtn = q("button", { cls: "qm-tab-recheck",
        html: '<i class="ti ti-refresh" style="font-size:12px" aria-hidden="true"></i> Recheck' });
    recheckBtn.onclick = () => { s.checked = false; checkServer(sid); };
    tabBar.appendChild(recheckBtn);
    panel.appendChild(tabBar);

    const body = q("div");
    const dbType = w.dataset.dbType;
    if (s.activeTab === "lr")      body.appendChild(renderLongRunning(sid, s.data, dbType, w));
    else if (s.activeTab === "bl") body.appendChild(renderBlocking(sid, s.data));
    else if (s.activeTab === "lk") body.appendChild(renderLocking(s.data));
    else if (s.activeTab === "kl") body.appendChild(renderKillCenter(sid, s.data, dbType));
    panel.appendChild(body);
    return panel;
}

/* ── Long running tab ────────────────────────────────────────────── */

function renderLongRunning(sid, data, dbType, w) {
    const wrap = q("div");
    if (!data.long_running.length) {
        wrap.appendChild(q("div", { cls: "qm-empty", text: "No queries over threshold." }));
        return wrap;
    }
    data.long_running.forEach(row => {
        wrap.appendChild(makeQueryRow(sid, row, dbType, w));
        // Explain panel (if open)
        const expKey = String(row.id);
        if (QM.state[sid].explains[expKey]) {
            wrap.appendChild(renderExplainPanel(sid, row, expKey, dbType));
        }
    });
    return wrap;
}

function makeQueryRow(sid, row, dbType, w) {
    const rowEl = q("div", { cls: "qm-q-row" });

    // Duration badge
    rowEl.appendChild(q("span", {
        cls: "qm-dur " + (row.duration_sec >= 30 ? "dur-red" : "dur-amber"),
        text: `${row.duration_sec}s`,
    }));

    // Main content
    const main = q("div", { cls: "qm-q-main" });

    // SQL text
    main.appendChild(q("div", { cls: "qm-q-sql", text: row.query || "(no query text)" }));

    // MongoDB command display (green monospace) — uses pre-built summary string
    // command_doc_str is a human-readable one-liner built on the server
    // command_doc is the full dict, used only for explain
    if (row.command_doc_str) {
        const cmdDiv = q("div", { cls: "qm-q-cmd", text: row.command_doc_str });
        // "Show full" toggle to reveal the complete command JSON
        const toggle = q("span", { cls: "qm-cmd-toggle", text: "show full ▾" });
        let expanded = false;
        toggle.onclick = () => {
            expanded = !expanded;
            toggle.textContent = expanded ? "hide ▴" : "show full ▾";
            let fullDiv = cmdDiv.querySelector(".qm-cmd-full");
            if (expanded) {
                if (!fullDiv) {
                    fullDiv = q("div", { cls: "qm-cmd-full" });
                    try {
                        fullDiv.textContent = JSON.stringify(row.command_doc, null, 2);
                    } catch (e) {
                        fullDiv.textContent = String(row.command_doc);
                    }
                    cmdDiv.appendChild(fullDiv);
                }
                fullDiv.style.display = "";
            } else if (fullDiv) {
                fullDiv.style.display = "none";
            }
        };
        cmdDiv.appendChild(toggle);
        main.appendChild(cmdDiv);
    }

    // Stats row — rows examined/sent ratio, lock wait, memory
    const stats = buildStatsRow(row);
    if (stats) main.appendChild(stats);

    // Pills row
    const pills = q("div", { cls: "qm-q-pills" });
    const tidLabel = dbType === "mongodb" ? "opid" : dbType === "postgresql" ? "pid" : "Thread";
    pills.appendChild(q("span", { cls: "qm-pill qm-pill-tid", text: `${tidLabel} ${row.id}` }));
    if (row.user) pills.appendChild(q("span", { cls: "qm-pill", text: row.user }));
    if (row.host) pills.appendChild(q("span", { cls: "qm-pill", text: row.host }));
    if (row.db)   pills.appendChild(q("span", { cls: "qm-pill", text: row.db }));
    if (row.state) pills.appendChild(q("span", { cls: "qm-pill", text: row.state }));
    if (row.lock_wait_sec > 0) {
        const lp = q("span", { cls: "qm-pill qm-pill-lock" });
        lp.innerHTML = '<i class="ti ti-lock" style="font-size:10px" aria-hidden="true"></i> waiting for lock';
        pills.appendChild(lp);
    }
    main.appendChild(pills);
    rowEl.appendChild(main);

    // Action buttons
    const acts = q("div", { cls: "qm-q-actions" });

    if (qmCan("kill")) {
        if (dbType === "mongodb") {
            acts.appendChild(makeKillBtn(sid, row.id, "soft", `Kill op ${row.id}`));
        } else if (dbType === "postgresql") {
            acts.appendChild(makeKillBtn(sid, row.id, "soft", `Cancel ${row.id}`));
            acts.appendChild(makeKillBtn(sid, row.id, "hard", "Terminate", true));
        } else {
            acts.appendChild(makeKillBtn(sid, row.id, "soft", "Kill query"));
            acts.appendChild(makeKillBtn(sid, row.id, "hard", "Kill conn", true));
        }
    }

    // Explain button
    if (qmCan("explain")) {
        const expBtn = q("button", { cls: "qm-ebtn",
            html: '<i class="ti ti-zoom-in" style="font-size:11px" aria-hidden="true"></i> Explain' });
        expBtn.onclick = () => toggleExplain(sid, row, dbType, w);
        acts.appendChild(expBtn);
    }

    // Copy SQL / Copy command — label differs per engine
    const copyLabel = (row.command_doc && typeof row.command_doc === "object")
        ? "Copy command" : "Copy SQL";
    const copyBtn = q("button", { cls: "qm-cbtn",
        html: `<i class="ti ti-copy" style="font-size:11px" aria-hidden="true"></i> ${copyLabel}` });
    copyBtn.onclick = () => {
        let copyText = "";
        if (row.command_doc && typeof row.command_doc === "object") {
            try { copyText = JSON.stringify(row.command_doc, null, 2); }
            catch (e) { copyText = row.query || ""; }
        } else {
            copyText = row.query || "";
        }
        navigator.clipboard.writeText(copyText).then(() => {
            copyBtn.textContent = "Copied!";
            setTimeout(() => {
                copyBtn.innerHTML = `<i class="ti ti-copy" style="font-size:11px" aria-hidden="true"></i> ${copyLabel}`;
            }, 1500);
        }).catch(() => prompt("Copy this:", copyText));
    };
    acts.appendChild(copyBtn);
    rowEl.appendChild(acts);
    return rowEl;
}

function buildStatsRow(row) {
    const items = [];
    if (row.rows_examined > 0) {
        items.push({ label: "Examined", val: (row.rows_examined || 0).toLocaleString(), bad: row.rows_examined > 100000 });
        if (row.rows_sent !== null && row.rows_sent !== undefined)
            items.push({ label: "Sent", val: (row.rows_sent || 0).toLocaleString(), bad: false });
        if (row.examine_ratio)
            items.push({ label: "Ratio", val: row.examine_ratio, bad: true });
    }
    if (row.lock_wait_sec > 0)
        items.push({ label: "Lock wait", val: `${row.lock_wait_sec}s`, bad: row.lock_wait_sec > 5 });
    if (row.memory_mb > 0)
        items.push({ label: "Mem", val: `${row.memory_mb} MB`, bad: row.memory_mb > 512 });
    if (row.plan)
        items.push({ label: "Plan", val: row.plan, bad: row.plan.includes("COLLSCAN") || row.plan.includes("full") });

    if (!items.length) return null;

    const row_ = q("div", { cls: "qm-stats-row" });
    items.forEach((it, i) => {
        if (i > 0) {
            const sep = q("span"); sep.style.cssText = "color:var(--dba-border-muted);font-size:10px"; sep.textContent = "·";
            row_.appendChild(sep);
        }
        const span = q("span", { cls: "qm-stat" });
        span.appendChild(q("span", { cls: "qm-stat-lbl", text: it.label + " " }));
        span.appendChild(q("span", { cls: it.bad ? "qm-stat-val-bad" : "qm-stat-val", text: it.val }));
        row_.appendChild(span);
    });
    return row_;
}

function makeKillBtn(sid, threadId, mode, label, isHard) {
    const btn = q("button", { cls: "qm-kill-btn" + (isHard ? " qm-kill-hard" : ""), text: label });
    btn.onclick = () => confirmAndKill(sid, threadId, mode, label);
    return btn;
}

function confirmAndKill(sid, threadId, mode, label) {
    if (!confirm(`${label} — ${threadId}?\n\nThis cannot be undone.`)) return;
    fetch("/query-monitor/api/kill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ server_id: parseInt(sid), thread_id: threadId, kill_mode: mode }),
    })
        .then(r => r.json())
        .then(res => {
            if (res.ok) { QM.state[sid].checked = false; checkServer(sid); }
            else alert(`Kill failed: ${res.message}`);
        })
        .catch(err => alert(`Kill request failed: ${err.message}`));
}

/* ── Explain panel ───────────────────────────────────────────────── */

function toggleExplain(sid, row, dbType, w) {
    const key = String(row.id);
    const exp = QM.state[sid].explains[key];
    if (exp && exp.visible) {
        QM.state[sid].explains[key].visible = false;
    } else {
        QM.state[sid].explains[key] = { visible: true, loading: true, data: null, mode: "explain" };
        fetchExplain(sid, row, dbType, "explain");
    }
    renderServerRow(w);
}

function fetchExplain(sid, row, dbType, mode) {
    const key = String(row.id);
    let commandDoc = null;
    // command_doc comes from the server as a plain JS object (already parsed
    // by r.json()). No JSON.parse needed — that was causing the truncation bug.
    if (row.command_doc && typeof row.command_doc === "object") {
        commandDoc = row.command_doc;
    }

    fetch("/query-monitor/api/explain", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            server_id:    parseInt(sid),
            query:        row.query,
            db_name:      row.db,
            explain_mode: mode,
            command_doc:  commandDoc,
        }),
    })
        .then(r => r.json())
        .then(data => {
            if (QM.state[sid].explains[key]) {
                QM.state[sid].explains[key].loading = false;
                QM.state[sid].explains[key].data    = data;
                QM.state[sid].explains[key].mode    = mode;
            }
            const w = document.getElementById(`qmsrv-${sid}`);
            renderServerRow(w);
        })
        .catch(err => {
            if (QM.state[sid].explains[key]) {
                QM.state[sid].explains[key].loading = false;
                QM.state[sid].explains[key].data    = { ok: false, message: err.message };
            }
            const w = document.getElementById(`qmsrv-${sid}`);
            renderServerRow(w);
        });
}

function renderExplainPanel(sid, row, key, dbType) {
    const expState = QM.state[sid].explains[key];
    const panel    = q("div", { cls: "qm-exp-panel" });

    // Header
    const hdr = q("div", { cls: "qm-exp-hdr" });
    const isMongo = dbType === "mongodb";
    const title = isMongo
        ? `explain("executionStats") · opid ${row.id}`
        : `EXPLAIN · ${dbType === "postgresql" ? "pid" : "Thread"} ${row.id}`;
    hdr.appendChild(q("span", { cls: "qm-exp-title", text: title }));

    // Mode toggle
    const toggleWrap = q("div", { cls: "qm-exp-toggle" });
    const modes = isMongo
        ? [["explain", "executionStats"], ["explain_analyze", "allPlansExecution"]]
        : [["explain", "EXPLAIN"], ["explain_analyze", "EXPLAIN ANALYZE"]];

    modes.forEach(([modeVal, modeLabel]) => {
        const btn = q("button", { cls: "qm-exp-mode-btn" + (expState.mode === modeVal ? " on" : ""), text: modeLabel });
        if (modeVal === "explain_analyze" && !isMongo) btn.title = "Executes the query — use on SELECT only";
        btn.onclick = () => {
            if (modeVal === "explain_analyze" && !isMongo) {
                const isSelect = (row.query || "").trim().toUpperCase().startsWith("SELECT");
                if (!isSelect) { alert("EXPLAIN ANALYZE is only available for SELECT queries."); return; }
                if (!confirm("EXPLAIN ANALYZE executes the query against production. Proceed?")) return;
            }
            QM.state[sid].explains[key].loading = true;
            QM.state[sid].explains[key].mode    = modeVal;
            const w = document.getElementById(`qmsrv-${sid}`);
            renderServerRow(w);
            fetchExplain(sid, row, dbType, modeVal);
        };
        toggleWrap.appendChild(btn);
    });
    hdr.appendChild(toggleWrap);

    // Copy explain button
    const copyExpBtn = q("button", { cls: "qm-exp-copy-btn",
        html: '<i class="ti ti-copy" style="font-size:11px" aria-hidden="true"></i> Copy explain' });
    copyExpBtn.onclick = () => {
        const rawText = data?.raw || "";
        if (!rawText) return;
        navigator.clipboard.writeText(rawText).then(() => {
            copyExpBtn.textContent = "Copied!";
            setTimeout(() => {
                copyExpBtn.innerHTML = '<i class="ti ti-copy" style="font-size:11px" aria-hidden="true"></i> Copy explain';
            }, 1500);
        }).catch(() => prompt("Copy explain plan:", rawText));
    };
    hdr.appendChild(copyExpBtn);

    const closeBtn = q("button", { cls: "qm-exp-close",
        html: '<i class="ti ti-x" aria-hidden="true"></i>' });
    closeBtn.onclick = () => {
        QM.state[sid].explains[key].visible = false;
        renderServerRow(document.getElementById(`qmsrv-${sid}`));
    };
    hdr.appendChild(closeBtn);
    panel.appendChild(hdr);

    if (expState.loading) {
        panel.appendChild(q("div", { cls: "qm-exp-body", text: "Running EXPLAIN…" }));
        return panel;
    }

    const data = expState.data;
    if (!data || !data.ok) {
        panel.appendChild(q("div", { cls: "qm-exp-body text-danger",
            text: data?.message || "Explain failed." }));
        return panel;
    }

    // Cost summary bar
    if (data.summary && Object.keys(data.summary).length > 0) {
        const costBar = q("div", { cls: "qm-exp-cost" });
        const sumFields = isMongo
            ? [["Stage", "access_type"], ["Docs examined", "docs_examined"],
               ["Keys examined", "keys_examined"], ["Returned", "n_returned"],
               ["Time", "actual_time_ms", "ms"]]
            : [["Access type", "access_type"], ["Rows estimate", "rows_estimate"],
               ["Cost", "optimizer_cost"], ["Key used", "key_used"],
               ["Actual time", "actual_time_ms", "ms"]];
        sumFields.forEach(([label, key, suffix]) => {
            if (data.summary[key] === undefined || data.summary[key] === null) return;
            const item = q("div", { cls: "qm-exp-cost-item" });
            item.appendChild(q("span", { cls: "qm-exp-cost-lbl", text: label }));
            const val = data.summary[key];
            const formatted = typeof val === "number" ? val.toLocaleString() : String(val);
            const valEl = q("span", { cls: "qm-exp-cost-val",
                text: formatted + (suffix || "") });
            const isBad = (key === "access_type" && (val === "ALL" || val === "COLLSCAN" || val === "Seq Scan"))
                        || (key === "optimizer_cost" && val > 50000);
            if (isBad) valEl.style.color = "var(--dba-red)";
            item.appendChild(valEl);
            costBar.appendChild(item);
        });
        panel.appendChild(costBar);
    }

    // Raw output
    panel.appendChild(q("div", { cls: "qm-exp-body", text: data.raw || "" }));

    // Index recommendation
    if (data.index_command) {
        const idxDiv = q("div", { cls: "qm-exp-index" });
        const bulb = q("div", { html: '<i class="ti ti-bulb" style="font-size:13px" aria-hidden="true"></i>' });
        const txt  = q("div");
        txt.appendChild(q("strong", { text: "Recommended index — " }));
        if (data.index_recommendation) {
            txt.appendChild(q("span", { text: data.index_recommendation + ": " }));
        }
        const code = q("code", { cls: "qm-idx-code", text: data.index_command });
        const copyIdx = q("button", { cls: "qm-idx-copy",
            html: '<i class="ti ti-copy" style="font-size:10px" aria-hidden="true"></i>' });
        copyIdx.title = "Copy to clipboard";
        copyIdx.onclick = () => navigator.clipboard.writeText(data.index_command).then(() => {
            copyIdx.innerHTML = '<i class="ti ti-check" style="font-size:10px" aria-hidden="true"></i>';
            setTimeout(() => { copyIdx.innerHTML = '<i class="ti ti-copy" style="font-size:10px" aria-hidden="true"></i>'; }, 1500);
        });
        txt.appendChild(code);
        txt.appendChild(copyIdx);
        idxDiv.appendChild(bulb);
        idxDiv.appendChild(txt);
        panel.appendChild(idxDiv);
    }

    // Analysis / warnings
    if (data.warnings?.length || data.analysis) {
        const warnDiv = q("div", { cls: "qm-exp-warn" });
        const icon = q("div", { html: '<i class="ti ti-alert-triangle" style="font-size:13px;flex-shrink:0" aria-hidden="true"></i>' });
        const body = q("div");
        if (data.analysis) body.appendChild(q("div", { text: data.analysis }));
        (data.warnings || []).forEach(w_ => {
            body.appendChild(q("div", { cls: "qm-exp-warn-item", text: `• ${w_}` }));
        });
        warnDiv.appendChild(icon);
        warnDiv.appendChild(body);
        panel.appendChild(warnDiv);
    }

    return panel;
}

/* ── Blocking tab ────────────────────────────────────────────────── */

function renderBlocking(sid, data) {
    const wrap = q("div");
    if (!data.blocking.length) {
        wrap.appendChild(q("div", { cls: "qm-empty", text: "No blocking queries detected." }));
        return wrap;
    }
    data.blocking.forEach(b => {
        const card = q("div", { cls: "qm-block-card" });
        const hdr  = q("div", { cls: "qm-block-hdr" });
        hdr.appendChild(q("span", { cls: "qm-dur dur-red", text: `${b.blocking_sec}s` }));
        const src = q("div", { cls: "qm-block-src" });
        src.appendChild(q("span", { cls: "qm-pill qm-pill-tid", text: `Thread ${b.blocking_id}` }));
        src.appendChild(q("span", { cls: "qm-q-sql ms-2",
            text: (b.blocking_query || "(idle in transaction)").substring(0, 200) }));
        hdr.appendChild(src);
        card.appendChild(hdr);
        const meta = q("div", { cls: "qm-block-meta" });
        meta.appendChild(q("span", { text: `Blocking ${b.waiting_count} query(ies)` }));
        if (b.rows_locked > 0) meta.appendChild(q("span", { text: ` · ${b.rows_locked.toLocaleString()} rows locked` }));
        if (b.waiting_query) meta.appendChild(q("span", { cls: "text-muted", text: ` · waiting: ${b.waiting_query.substring(0, 100)}` }));
        card.appendChild(meta);
        const acts = q("div", { cls: "qm-block-actions" });
        if (qmCan("kill")) {
            acts.appendChild(makeKillBtn(sid, b.blocking_id, "soft", "Kill query"));
            acts.appendChild(makeKillBtn(sid, b.blocking_id, "hard", "Kill connection", true));
        }
        card.appendChild(acts);
        wrap.appendChild(card);
    });
    return wrap;
}

/* ── Locking tab ─────────────────────────────────────────────────── */

function renderLocking(data) {
    const wrap = q("div");
    if (!data.locking.length) {
        wrap.appendChild(q("div", { cls: "qm-empty", text: "No lock waits currently." }));
        return wrap;
    }
    const tbl = q("table", { cls: "table table-sm table-hover small mb-0 px-3" });
    const thead = tbl.createTHead();
    const hr = thead.insertRow();
    ["Thread", "DB", "Table", "Type", "Mode", "Status", "Query"].forEach(h => {
        const th = document.createElement("th"); th.textContent = h; hr.appendChild(th);
    });
    const tbody = tbl.createTBody();
    data.locking.forEach(r => {
        const tr = tbody.insertRow();
        [r.thread_id, r.db, r.table, r.lock_type, r.lock_mode,
         r.lock_status, (r.query || "").substring(0, 80)].forEach(v => {
            const td = tr.insertCell(); td.textContent = v || "—";
            if (v === "WAITING") td.className = "text-danger fw-medium";
        });
    });
    wrap.appendChild(tbl);
    return wrap;
}

/* ── Kill center tab ─────────────────────────────────────────────── */

function renderKillCenter(sid, data, dbType) {
    const wrap = q("div");
    if (dbType !== "mysql" && dbType !== "mariadb") {
        wrap.appendChild(q("div", { cls: "qm-empty",
            text: `Bulk kill is available for MySQL/MariaDB only. Use individual Kill buttons for ${dbType}.` }));
        return wrap;
    }
    const panel = q("div", { cls: "qm-bulk-panel" });
    panel.appendChild(q("div", { cls: "qm-bulk-title", text: "Bulk kill filters" }));
    const filters = q("div", { cls: "qm-bulk-filters" });
    filters.appendChild(makeFilter("State",    "bf-state",   "select", ["Sleep","Query","Connect","Any"], "Sleep"));
    filters.appendChild(makeFilter("Over",     "bf-time",    "number", null, "300", "sec", 50));
    filters.appendChild(makeFilter("User",     "bf-user",    "text",   null, "", null, 80, "all users"));
    filters.appendChild(makeFilter("Host/IP",  "bf-host",    "text",   null, "", null, 90, "any"));
    filters.appendChild(makeFilter("Database", "bf-db",      "text",   null, "", null, 90, "any"));
    panel.appendChild(filters);
    const previewBtn = q("button", { cls: "qm-preview-btn",
        html: '<i class="ti ti-eye" style="font-size:12px" aria-hidden="true"></i> Preview kill list' });
    previewBtn.onclick = () => runBulkPreview(sid, panel);
    panel.appendChild(previewBtn);
    panel.appendChild(q("div", { cls: "qm-preview-zone", id: `qm-pz-${sid}` }));
    wrap.appendChild(panel);
    return wrap;
}

function makeFilter(label, id, type, options, value, suffix, width, placeholder) {
    const grp = q("div", { cls: "qm-filter-grp" });
    grp.appendChild(q("span", { cls: "qm-filter-lbl", text: label }));
    let input;
    if (type === "select") {
        input = document.createElement("select");
        input.className = "qm-filter-select"; input.id = id;
        (options || []).forEach(o => {
            const opt = document.createElement("option");
            opt.value = o === "Any" ? "" : o; opt.textContent = o;
            input.appendChild(opt);
        });
        input.value = value || "";
    } else {
        input = document.createElement("input");
        input.type = type; input.className = "qm-filter-input"; input.id = id;
        input.value = value || "";
        if (width) input.style.width = width + "px";
        if (placeholder) input.placeholder = placeholder;
    }
    grp.appendChild(input);
    if (suffix) grp.appendChild(q("span", { cls: "qm-filter-lbl", text: suffix }));
    return grp;
}

function runBulkPreview(sid, panel) {
    const zone = panel.querySelector(`#qm-pz-${sid}`);
    zone.innerHTML = "";
    zone.appendChild(q("div", { cls: "qm-empty", text: "Loading preview…" }));
    const filters = {
        server_id: parseInt(sid),
        state:    document.getElementById("bf-state")?.value || "",
        min_time: parseInt(document.getElementById("bf-time")?.value || 0),
        user:     (document.getElementById("bf-user")?.value || "").trim(),
        host:     (document.getElementById("bf-host")?.value || "").trim(),
        db:       (document.getElementById("bf-db")?.value || "").trim(),
    };
    fetch("/query-monitor/api/bulk-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(filters),
    })
        .then(r => r.json())
        .then(result => renderBulkPreview(sid, zone, result));
}

function renderBulkPreview(sid, zone, result) {
    zone.innerHTML = "";
    if (!result.ok) { zone.appendChild(q("div", { cls: "text-danger small mt-2", text: result.message })); return; }
    const candidates = result.candidates || [];
    if (!candidates.length) { zone.appendChild(q("div", { cls: "qm-empty mt-2", text: "No threads match these filters." })); return; }
    zone.appendChild(q("div", { cls: "qm-preview-count", text: `${candidates.length} thread(s) will be killed:` }));
    const list = q("div", { cls: "qm-preview-list" });
    candidates.slice(0, 20).forEach(c => {
        const row = q("div", { cls: "qm-preview-row" });
        row.appendChild(q("span", { cls: "qm-pill qm-pill-tid", text: `Thread ${c.id}` }));
        row.appendChild(q("span", { cls: "qm-pill", text: `${c.duration_sec}s` }));
        row.appendChild(q("span", { cls: "qm-pill", text: c.user }));
        row.appendChild(q("span", { cls: "qm-q-sql ms-1", text: (c.query || "").substring(0, 120) }));
        list.appendChild(row);
    });
    if (candidates.length > 20)
        list.appendChild(q("div", { cls: "qm-empty", text: `…and ${candidates.length - 20} more` }));
    zone.appendChild(list);
    if (qmCan("kill")) {
        const execWrap = q("div", { cls: "d-flex gap-2 mt-2" });
        const execBtn  = q("button", { cls: "qm-kill-btn" });
        execBtn.innerHTML = `<i class="ti ti-bolt" style="font-size:11px" aria-hidden="true"></i> Kill all ${candidates.length} threads`;
        execBtn.onclick = () => {
            if (!confirm(`Kill ${candidates.length} thread(s)?\n\nThis cannot be undone.`)) return;
            fetch("/query-monitor/api/bulk-kill", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ server_id: parseInt(sid), thread_ids: candidates.map(c => c.id), kill_mode: "soft" }),
            })
                .then(r => r.json())
                .then(res => {
                    zone.innerHTML = "";
                    zone.appendChild(q("div", { cls: res.ok ? "text-success small mt-2" : "text-danger small mt-2", text: res.message }));
                    if (res.ok) setTimeout(() => { QM.state[sid].checked = false; checkServer(sid); }, 1500);
                });
        };
        execWrap.appendChild(execBtn);
        execWrap.appendChild(q("span", { cls: "small text-muted align-self-center", text: "Soft kill — query only, connection survives" }));
        zone.appendChild(execWrap);
    }
}

/* ── Utility ─────────────────────────────────────────────────────── */

function q(tag, opts, children) {
    const n = document.createElement(tag);
    if (opts?.cls)  n.className = opts.cls;
    if (opts?.text !== undefined) n.textContent = String(opts.text);
    if (opts?.html !== undefined) n.innerHTML   = opts.html;
    (children || []).forEach(c => n.appendChild(c));
    return n;
}
