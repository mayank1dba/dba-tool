/**
 * Storage & Growth — DBA-grade renderer.
 * Summary chips → danger sections (auto-inc, fragmentation, index hygiene,
 * each with copy-ready fix commands) → databases + largest tables bars.
 */

const ST_BADGE = {
    ok:       ["OK",       "dba-badge-g"],
    warning:  ["WARNING",  "dba-badge-a"],
    critical: ["CRITICAL", "dba-badge-r"],
    unknown:  ["UNKNOWN",  "badge text-bg-secondary"],
};

function checkStorage(serverId) {
    const target = document.getElementById(`storage-result-${serverId}`);
    const btn = document.getElementById(`storage-btn-${serverId}`);
    if (!target) return;
    target.textContent = "Checking… (scans information_schema, can take a few seconds)";
    target.style.color = "var(--dba-text-4)";
    if (btn) btn.disabled = true;

    fetch(`/storage/check/${serverId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(res => renderStorage(target, serverId, res))
        .catch(err => {
            target.textContent = `Check failed: ${err.message}`;
            target.style.color = "var(--dba-red)";
        })
        .finally(() => { if (btn) btn.disabled = false; });
}

function checkAllStorage() {
    document.querySelectorAll('[id^="storage-btn-"]').forEach(btn => {
        checkStorage(parseInt(btn.id.replace("storage-btn-", "")));
    });
}

function el(tag, opts = {}, children = []) {
    const n = document.createElement(tag);
    if (opts.className) n.className = opts.className;
    if (opts.style) n.style.cssText = opts.style;
    if (opts.text !== undefined) n.textContent = opts.text;
    if (opts.href !== undefined) n.href = opts.href;
    if (opts.title !== undefined) n.title = opts.title;
    children.forEach(c => n.appendChild(c));
    return n;
}

function fmtMb(mb) {
    if (mb === null || mb === undefined) return "—";
    if (mb >= 1048576) return (mb / 1048576).toFixed(2) + " TB";
    if (mb >= 1024) return (mb / 1024).toFixed(2) + " GB";
    return Math.round(mb).toLocaleString() + " MB";
}

function section(text, warnCount) {
    const s = el("div", { style:
        "display:flex;align-items:center;gap:6px;font-size:9px;font-weight:600;letter-spacing:.06em;" +
        "text-transform:uppercase;color:var(--dba-text-4);margin:12px 0 4px" });
    s.appendChild(el("span", { text }));
    if (warnCount) s.appendChild(el("span", { className: "dba-badge-r", text: warnCount }));
    return s;
}

function chip(label, value, warn) {
    const c = el("div", { style:
        "background:var(--dba-bg-hover);border:1px solid var(--dba-border);border-radius:7px;" +
        "padding:6px 10px;min-width:86px" });
    c.appendChild(el("div", { text: label, style: "font-size:9px;color:var(--dba-text-4)" }));
    c.appendChild(el("div", { text: String(value), style:
        `font-size:14px;font-weight:600;color:${warn ? "var(--dba-red)" : "var(--dba-text-1)"}` }));
    return c;
}

function copyBtn(command) {
    const b = el("button", { title: "Copy fix command", style:
        "border:1px solid var(--dba-border);background:transparent;border-radius:4px;" +
        "font-size:10px;padding:1px 6px;color:var(--dba-blue);cursor:pointer;flex-shrink:0" });
    b.innerHTML = '<i class="ti ti-copy" style="font-size:10px" aria-hidden="true"></i>';
    b.onclick = (e) => {
        e.stopPropagation();
        navigator.clipboard.writeText(command).then(() => {
            b.innerHTML = '<i class="ti ti-check" style="font-size:10px" aria-hidden="true"></i>';
            setTimeout(() => { b.innerHTML = '<i class="ti ti-copy" style="font-size:10px" aria-hidden="true"></i>'; }, 1400);
        }).catch(() => prompt("Copy:", command));
    };
    return b;
}

function issueRow(main, sub, badgeText, badgeCls, fixCommand) {
    const r = el("div", { style:
        "display:flex;align-items:center;gap:8px;padding:5px 0;border-bottom:1px solid var(--dba-border);font-size:11px" });
    const left = el("div", { style: "flex:1;min-width:0" });
    left.appendChild(el("div", { text: main, style:
        "font-family:monospace;font-size:11px;color:var(--dba-text-1);overflow:hidden;text-overflow:ellipsis;white-space:nowrap" }));
    if (sub) left.appendChild(el("div", { text: sub, style: "font-size:10px;color:var(--dba-text-4)" }));
    r.appendChild(left);
    if (badgeText) r.appendChild(el("span", { className: badgeCls, text: badgeText }));
    if (fixCommand) r.appendChild(copyBtn(fixCommand));
    return r;
}

function renderStorage(target, serverId, r) {
    target.innerHTML = "";
    target.style.color = "";

    const [txt, cls] = ST_BADGE[r.status] || ST_BADGE.unknown;
    const head = el("div", { style: "display:flex;justify-content:space-between;align-items:center;margin-bottom:8px" });
    head.appendChild(el("span", { className: cls, text: txt }));
    if (r.response_ms != null)
        head.appendChild(el("span", { text: `${r.response_ms} ms`, style: "font-size:11px;color:var(--dba-text-4)" }));
    target.appendChild(head);

    if (!r.connected) {
        target.appendChild(el("div", { text: r.message, style: "color:var(--dba-red);font-size:12px" }));
        return;
    }

    // ── Summary chips ──
    const s = r.summary || {};
    const chips = el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;margin-bottom:4px" });
    chips.appendChild(chip("Data", fmtMb(s.total_data_mb)));
    if (s.total_index_mb != null) {
        const ratioWarn = s.total_data_mb > 0 && s.total_index_mb > s.total_data_mb;
        chips.appendChild(chip("Indexes", fmtMb(s.total_index_mb), ratioWarn));
    }
    chips.appendChild(chip("Databases", s.db_count ?? "—"));
    chips.appendChild(chip("Tables", (s.table_count ?? 0).toLocaleString()));
    chips.appendChild(chip("Reclaimable", fmtMb(s.reclaimable_mb), (s.reclaimable_mb || 0) > 5120));
    target.appendChild(chips);
    if (s.total_index_mb != null && s.total_data_mb > 0 && s.total_index_mb > s.total_data_mb) {
        target.appendChild(el("div", { text:
            "⚠ Index size exceeds data size — likely over-indexing, review index hygiene below.",
            style: "font-size:10px;color:var(--dba-amber)" }));
    }

    // ── Auto-increment danger ──
    const gw = r.growth_warnings || [];
    if (gw.length) {
        target.appendChild(section("Auto-increment exhaustion", gw.length));
        gw.forEach(w => target.appendChild(issueRow(
            `${w.schema}.${w.table}.${w.column}`,
            `${(w.current || 0).toLocaleString()} of ${(w.max || 0).toLocaleString()} (${w.pct_used}%) · ${w.column_type || ""}`,
            `${w.pct_used}%`,
            w.pct_used >= 90 ? "dba-badge-r" : "dba-badge-a",
            w.fix_command,
        )));
    }

    // ── Fragmentation ──
    const ft = r.fragmented_tables || [];
    if (ft.length) {
        target.appendChild(section("Fragmented tables", ft.length));
        ft.slice(0, 6).forEach(f => target.appendChild(issueRow(
            `${f.schema}.${f.table}`,
            `${fmtMb(f.data_free_mb ?? f.reclaimable_mb)} reclaimable`,
            `${f.frag_pct}%`,
            f.frag_pct >= 50 ? "dba-badge-r" : "dba-badge-a",
            f.fix_command,
        )));
    }

    // ── Index hygiene (MySQL sys schema) ──
    const ui = r.unused_indexes || [];
    const ri = r.redundant_indexes || [];
    if (ui.length || ri.length) {
        target.appendChild(section("Index hygiene"));
        if (ui.length) {
            target.appendChild(el("div", { text:
                `${ui.length} unused index(es) — never read since last restart, but slow every write:`,
                style: "font-size:10px;color:var(--dba-text-3);margin:2px 0" }));
            ui.slice(0, 5).forEach(u => target.appendChild(issueRow(
                `${u.schema}.${u.table} → ${u.index}`, null, "unused", "dba-badge-a", u.fix_command)));
            if (ui.length > 5) target.appendChild(el("div", {
                text: `…and ${ui.length - 5} more`, style: "font-size:10px;color:var(--dba-text-4)" }));
        }
        if (ri.length) {
            target.appendChild(el("div", { text: `${ri.length} redundant index(es) — fully covered by another index:`,
                style: "font-size:10px;color:var(--dba-text-3);margin:4px 0 2px" }));
            ri.slice(0, 4).forEach(x => target.appendChild(issueRow(
                `${x.schema}.${x.table} → ${x.index}`, `covered by ${x.covered_by}`, "redundant", "dba-badge-a", null)));
        }
    }

    // ── Databases ──
    const dbs = r.databases || [];
    if (dbs.length) {
        target.appendChild(section("Databases by size"));
        const max = Math.max(...dbs.map(d => d.size_mb), 1);
        dbs.forEach(d => {
            const row = el("div", { className: "dba-bar-row" });
            const link = el("a", { text: d.name, href: `/storage/server/${serverId}/database/${encodeURIComponent(d.name)}/tables`,
                style: "font-size:10px;color:var(--dba-blue);width:110px;flex-shrink:0;overflow:hidden;" +
                       "text-overflow:ellipsis;white-space:nowrap;text-decoration:none;font-family:monospace" });
            row.appendChild(link);
            const track = el("div", { className: "dba-bar-track" });
            track.appendChild(el("div", { className: "dba-bar-fill",
                style: `width:${Math.max(2, Math.round(d.size_mb / max * 100))}%;background:var(--dba-blue)` }));
            row.appendChild(track);
            row.appendChild(el("div", { text: fmtMb(d.size_mb), className: "dba-bar-val", style: "width:64px" }));
            target.appendChild(row);
        });
    }

    // ── Largest tables (stacked data/index bars) ──
    const lt = r.largest_tables || [];
    if (lt.length) {
        target.appendChild(section("Largest tables (data ▮ / index ▮)"));
        const max = Math.max(...lt.map(t => t.total_mb), 1);
        lt.slice(0, 8).forEach(t => {
            const row = el("div", { className: "dba-bar-row" });
            row.appendChild(el("span", { text: `${t.schema}.${t.table}`, title: `${t.schema}.${t.table} (${t.engine || ""})`,
                style: "font-size:10px;color:var(--dba-text-3);width:150px;flex-shrink:0;overflow:hidden;" +
                       "text-overflow:ellipsis;white-space:nowrap;font-family:monospace" }));
            const track = el("div", { className: "dba-bar-track", style: "display:flex" });
            const dataPct = Math.round(t.data_mb / max * 100);
            const idxPct  = Math.round(t.index_mb / max * 100);
            track.appendChild(el("div", { style: `width:${dataPct}%;background:var(--dba-blue);height:100%` }));
            track.appendChild(el("div", { style: `width:${idxPct}%;background:var(--dba-purple);height:100%` }));
            row.appendChild(track);
            row.appendChild(el("span", { text: fmtMb(t.total_mb), className: "dba-bar-val", style: "width:64px" }));
            target.appendChild(row);
        });
    }

    const foot = el("div", { style: "margin-top:8px" });
    foot.appendChild(el("a", { text: "Browse all databases →", className: "dba-smore",
        href: `/storage/server/${serverId}/databases` }));
    target.appendChild(foot);
}
