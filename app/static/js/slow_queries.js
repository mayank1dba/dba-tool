/**
 * Slow Queries — DBA-grade renderer.
 * Top patterns ranked by cumulative server time, each with:
 *   % of total server load bar (the prioritisation signal),
 *   no-index + examine-ratio badges, copy-query button.
 */

const SQ_BADGE = {
    ok:       ["OK",       "dba-badge-g"],
    warning:  ["WARNING",  "dba-badge-a"],
    critical: ["CRITICAL", "dba-badge-r"],
    unknown:  ["UNKNOWN",  "badge text-bg-secondary"],
};

function checkSlowQueries(serverId) {
    const target = document.getElementById(`sq-result-${serverId}`);
    const btn = document.getElementById(`sq-btn-${serverId}`);
    if (!target) return;
    target.textContent = "Checking…";
    target.style.color = "var(--dba-text-4)";
    if (btn) btn.disabled = true;

    fetch(`/slow-queries/check/${serverId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(res => renderSQ(target, serverId, res))
        .catch(err => {
            target.textContent = `Check failed: ${err.message}`;
            target.style.color = "var(--dba-red)";
        })
        .finally(() => { if (btn) btn.disabled = false; });
}

function checkAllSlowQueries() {
    document.querySelectorAll('[id^="sq-btn-"]').forEach(btn => {
        checkSlowQueries(parseInt(btn.id.replace("sq-btn-", "")));
    });
}

function el(tag, opts = {}, children = []) {
    const n = document.createElement(tag);
    if (opts.className) n.className = opts.className;
    if (opts.style) n.style.cssText = opts.style;
    if (opts.text !== undefined) n.textContent = opts.text;
    children.forEach(c => n.appendChild(c));
    return n;
}

function section(text) {
    return el("div", { text, style:
        "font-size:9px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;" +
        "color:var(--dba-text-4);margin:10px 0 4px" });
}

function copyBtn(text, label) {
    const b = el("button", { text: label || "Copy", title: "Copy query", style:
        "border:1px solid var(--dba-border);background:transparent;border-radius:4px;" +
        "font-size:10px;padding:1px 7px;color:var(--dba-blue);cursor:pointer;flex-shrink:0" });
    b.onclick = () => {
        navigator.clipboard.writeText(text).then(() => {
            const old = b.textContent;
            b.textContent = "✓";
            setTimeout(() => { b.textContent = old; }, 1200);
        }).catch(() => prompt("Copy:", text));
    };
    return b;
}

function fmtN(n) { return (n === null || n === undefined) ? "—" : Number(n).toLocaleString(); }

function renderSQ(target, serverId, r) {
    target.innerHTML = "";
    target.style.color = "";

    const [txt, cls] = SQ_BADGE[r.status] || SQ_BADGE.unknown;
    const head = el("div", { style: "display:flex;justify-content:space-between;align-items:center;margin-bottom:6px" });
    head.appendChild(el("span", { className: cls, text: txt }));
    if (r.response_ms != null)
        head.appendChild(el("span", { text: `${r.response_ms} ms`, style: "font-size:11px;color:var(--dba-text-4)" }));
    target.appendChild(head);

    if (!r.connected) {
        target.appendChild(el("div", { text: r.message, style: "color:var(--dba-red);font-size:12px" }));
        return;
    }
    if (r.message && r.message !== "Reachable") {
        target.appendChild(el("div", { text: r.message,
            style: "font-size:11px;color:var(--dba-amber);margin-bottom:6px" }));
    }
    if (r.profiling_enabled === false) return;

    // ── Config chips ──
    const cfg = r.config || {};
    if (Object.keys(cfg).length) {
        const chips = el("div", { style: "display:flex;gap:5px;flex-wrap:wrap;margin-bottom:2px" });
        Object.entries(cfg).forEach(([k, v]) => {
            const c = el("span", { style:
                "font-size:10px;background:var(--dba-bg-hover);border:1px solid var(--dba-border);" +
                "border-radius:5px;padding:2px 7px;color:var(--dba-text-3)" });
            c.appendChild(el("span", { text: k.replace(/_/g, " ") + ": " }));
            c.appendChild(el("strong", { text: String(v), style: "color:var(--dba-text-1)" }));
            chips.appendChild(c);
        });
        target.appendChild(chips);
    }

    // ── Running now ──
    const running = r.running_now || [];
    target.appendChild(section(`Running now (${running.length})`));
    if (!running.length) {
        target.appendChild(el("div", { text: "No queries currently over threshold.",
            style: "font-size:11px;color:var(--dba-text-4)" }));
    } else {
        running.forEach(q => {
            const card = el("div", { style:
                "display:flex;gap:8px;align-items:flex-start;padding:6px 0;border-bottom:1px solid var(--dba-border)" });
            card.appendChild(el("span", { className: "dba-badge-r", text: `${q.duration_sec}s` }));
            const main = el("div", { style: "flex:1;min-width:0" });
            main.appendChild(el("div", { text: q.query || "(no text)", style:
                "font-family:monospace;font-size:10px;color:var(--dba-text-1);" +
                "overflow:hidden;text-overflow:ellipsis;white-space:nowrap" }));
            main.appendChild(el("div", {
                text: [q.user, q.db, q.state].filter(Boolean).join(" · "),
                style: "font-size:10px;color:var(--dba-text-4)" }));
            card.appendChild(main);
            card.appendChild(copyBtn(q.query || ""));
            target.appendChild(card);
        });
        const link = el("a", { text: "Kill / explain in Runtime Queries →", className: "dba-smore" });
        link.href = "/query-monitor/";
        target.appendChild(link);
    }

    // ── Top patterns ──
    const patterns = r.top_patterns || [];
    target.appendChild(section(`Top patterns by total server time (${patterns.length})`));
    if (!patterns.length) {
        target.appendChild(el("div", { text: "No slow patterns found (avg < 1s).",
            style: "font-size:11px;color:var(--dba-text-4)" }));
        return;
    }

    patterns.forEach((p, i) => {
        const card = el("div", { style:
            "padding:7px 0;border-bottom:1px solid var(--dba-border)" });

        // % of load bar — THE prioritisation line
        if (p.pct_of_load !== null && p.pct_of_load !== undefined) {
            const loadRow = el("div", { style: "display:flex;align-items:center;gap:7px;margin-bottom:3px" });
            loadRow.appendChild(el("span", { text: "#" + (i + 1),
                style: "font-size:10px;color:var(--dba-text-4);width:22px" }));
            const track = el("div", { style:
                "flex:1;height:6px;background:var(--dba-bg-hover);border-radius:3px;overflow:hidden" });
            const color = p.pct_of_load >= 20 ? "var(--dba-red)"
                        : p.pct_of_load >= 5 ? "var(--dba-amber)" : "var(--dba-blue)";
            track.appendChild(el("div", { style:
                `width:${Math.max(1, Math.min(100, p.pct_of_load))}%;height:100%;background:${color};border-radius:3px` }));
            loadRow.appendChild(track);
            loadRow.appendChild(el("span", { text: p.pct_of_load + "% of load",
                style: `font-size:10px;font-weight:600;color:${color};width:86px;text-align:right` }));
            card.appendChild(loadRow);
        }

        const qRow = el("div", { style: "display:flex;gap:8px;align-items:flex-start" });
        const main = el("div", { style: "flex:1;min-width:0" });
        main.appendChild(el("div", { text: p.query, title: p.query, style:
            "font-family:monospace;font-size:10px;color:var(--dba-text-1);line-height:1.5;" +
            "max-height:45px;overflow:hidden" }));

        const stats = el("div", { style: "font-size:10px;color:var(--dba-text-4);margin-top:2px" });
        const bits = [
            `${fmtN(p.exec_count)} execs`,
            `total ${fmtN(p.total_sec)}s`,
            `avg ${p.avg_sec}s`,
            `max ${p.max_sec}s`,
            p.db_name && p.db_name !== "(all)" ? p.db_name : null,
        ].filter(Boolean);
        stats.textContent = bits.join(" · ");
        main.appendChild(stats);

        const badges = el("div", { style: "display:flex;gap:4px;margin-top:3px;flex-wrap:wrap" });
        if (p.no_index_count > 0)
            badges.appendChild(el("span", { className: "dba-badge-r",
                text: `no index × ${fmtN(p.no_index_count)}` }));
        if (p.examine_ratio)
            badges.appendChild(el("span", { className: "dba-badge-a",
                text: `examines ${fmtN(p.examine_ratio)}:1` }));
        if (badges.children.length) main.appendChild(badges);

        qRow.appendChild(main);
        qRow.appendChild(copyBtn(p.query));
        card.appendChild(qRow);
        target.appendChild(card);
    });
}
