/**
 * Users & Privileges — clean table renderer.
 * Users grouped: Danger → Warnings → Clean.
 * Each user = one card row; risks listed neatly below.
 */

function checkUsers(serverId) {
    const target = document.getElementById(`users-result-${serverId}`);
    const btn    = document.getElementById(`users-btn-${serverId}`);
    if (!target) return;
    target.textContent = "Checking…";
    target.style.color = "var(--dba-text-4)";
    if (btn) btn.disabled = true;

    fetch(`/users/api/check/${serverId}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(res => renderUsers(target, res, serverId))
        .catch(err => {
            target.textContent = `Check failed: ${err.message}`;
            target.style.color = "var(--dba-red)";
        })
        .finally(() => { if (btn) btn.disabled = false; });
}

function checkAllUsers() {
    document.querySelectorAll('[id^="users-btn-"]').forEach(btn =>
        checkUsers(parseInt(btn.id.replace("users-btn-", "")))
    );
}

// ── helpers ────────────────────────────────────────────────────────
function el(tag, opts = {}, children = []) {
    const n = document.createElement(tag);
    if (opts.className) n.className = opts.className;
    if (opts.style) n.style.cssText = opts.style;
    if (opts.text !== undefined) n.textContent = opts.text;
    if (opts.title) n.title = opts.title;
    children.forEach(c => n.appendChild(c));
    return n;
}

function copyBtn(text, label) {
    const b = el("button", { text: label, style:
        "border:1px solid var(--dba-border);background:transparent;border-radius:4px;" +
        "font-size:10px;padding:1px 8px;color:var(--dba-blue);cursor:pointer;white-space:nowrap" });
    b.onclick = () => {
        navigator.clipboard.writeText(text).then(() => {
            const o = b.textContent; b.textContent = "✓ Copied";
            setTimeout(() => { b.textContent = o; }, 1400);
        }).catch(() => prompt("Copy:", text));
    };
    return b;
}

const RISK_STYLE = {
    danger:  { bg: "var(--dba-red-bg)",   color: "var(--dba-red)",   label: "DANGER"  },
    warning: { bg: "var(--dba-amber-bg)", color: "var(--dba-amber)", label: "WARN"    },
    ok:      { bg: "var(--dba-green-bg)", color: "var(--dba-green)", label: "OK"      },
    info:    { bg: "var(--dba-blue-bg)",  color: "var(--dba-blue)",  label: "INFO"    },
};

function riskPill(level) {
    const s = RISK_STYLE[level] || RISK_STYLE.info;
    return el("span", { text: s.label, style:
        `background:${s.bg};color:${s.color};font-size:10px;font-weight:600;` +
        `padding:1px 7px;border-radius:4px;flex-shrink:0` });
}

function sectionHeader(text, count) {
    const s = el("div", { style:
        "display:flex;align-items:center;gap:8px;margin:10px 0 4px;" +
        "font-size:9px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--dba-text-4)" });
    s.appendChild(el("span", { text }));
    if (count) {
        const badge = el("span", { text: String(count), style:
            "background:var(--dba-red-bg);color:var(--dba-red);font-size:10px;font-weight:600;padding:0 6px;border-radius:8px" });
        s.appendChild(badge);
    }
    // thin divider line
    const line = el("div", { style: "flex:1;height:1px;background:var(--dba-border)" });
    s.appendChild(line);
    return s;
}

// ── main render ────────────────────────────────────────────────────
function renderUsers(target, r, serverId) {
    target.innerHTML = "";
    target.style.color = "";

    if (!r.ok) {
        const box = el("div", { style:
            "background:var(--dba-red-bg);border:1px solid rgba(220,38,38,.3);border-radius:7px;" +
            "padding:10px 12px;font-size:11px;color:var(--dba-red)" });
        box.textContent = r.message || "Check failed";
        // hint for MongoDB auth error
        if ((r.message || "").includes("Not authorized") || (r.message || "").includes("not authorized")) {
            box.style.background = "var(--dba-amber-bg)";
            box.style.borderColor = "rgba(217,119,6,.3)";
            box.style.color = "var(--dba-amber)";
        }
        target.appendChild(box);
        return;
    }

    const users = r.users || [];
    const byLevel = { danger: [], warning: [], ok: [], info: [] };
    users.forEach(u => (byLevel[u.risk_level] || byLevel.ok).push(u));

    // ── Summary KPI chips ──
    const chips = el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px" });
    const makeChip = (label, val, color) => {
        const c = el("div", { style:
            "background:var(--dba-bg-hover);border:1px solid var(--dba-border);border-radius:7px;padding:5px 12px;min-width:70px" });
        c.appendChild(el("div", { text: label, style: "font-size:9px;color:var(--dba-text-4);margin-bottom:2px" }));
        c.appendChild(el("div", { text: String(val), style: `font-size:15px;font-weight:600;color:${color}` }));
        return c;
    };
    chips.appendChild(makeChip("Total", users.length, "var(--dba-text-1)"));
    chips.appendChild(makeChip("Danger",   byLevel.danger.length,  byLevel.danger.length  ? "var(--dba-red)"   : "var(--dba-text-1)"));
    chips.appendChild(makeChip("Warnings", byLevel.warning.length, byLevel.warning.length ? "var(--dba-amber)" : "var(--dba-text-1)"));
    chips.appendChild(makeChip("Clean",    byLevel.ok.length,      byLevel.ok.length      ? "var(--dba-green)" : "var(--dba-text-4)"));
    target.appendChild(chips);

    // read_only + super_read_only context
    if (r.read_only !== undefined) {
        const roWrap = el("div", { style: "margin-bottom:6px;display:flex;flex-direction:column;gap:2px" });
        // read_only line
        const roColor = r.read_only === "OFF" ? "var(--dba-amber)" : "var(--dba-text-4)";
        const roText  = r.read_only === "ON"
            ? "read_only = ON  —  replica, SUPER/SHUTDOWN privileges are especially dangerous here"
            : "read_only = OFF  —  this node accepts writes";
        roWrap.appendChild(el("div", { text: roText,
            style: `font-size:10px;color:${roColor}` }));
        // super_read_only line
        if (r.super_read_only !== undefined) {
            const sroColor = r.super_read_only === "ON" ? "var(--dba-text-4)" : "var(--dba-amber)";
            const sroText  = r.super_read_only === "ON"
                ? "super_read_only = ON  —  even SUPER users cannot write (strongest protection)"
                : "super_read_only = OFF  —  SUPER users can bypass read_only and write directly";
            roWrap.appendChild(el("div", { text: sroText,
                style: `font-size:10px;color:${sroColor}` }));
        }
        target.appendChild(roWrap);
    }

    if (!users.length) {
        target.appendChild(el("div", { text: "No users returned — monitoring user may lack SELECT on mysql.user.",
            style: "color:var(--dba-text-4);font-size:11px" }));
        return;
    }

    // ── Render each group ──
    const groups = [
        { key: "danger",  label: "Danger" },
        { key: "warning", label: "Warnings" },
        { key: "ok",      label: "Clean" },
    ];

    groups.forEach(({ key, label }) => {
        const list = byLevel[key];
        if (!list.length) return;
        target.appendChild(sectionHeader(`${label} — ${list.length} account${list.length > 1 ? "s" : ""}`,
                                          key === "danger" ? list.length : null));
        list.forEach(u => renderUserRow(target, r, u, serverId, key));
    });
}

function renderUserRow(container, r, u, serverId, level) {
    const card = el("div", { style:
        "background:var(--dba-bg-main);border:1px solid var(--dba-border);border-radius:7px;" +
        "padding:8px 10px;margin-bottom:6px;" +
        (level === "danger"  ? "border-left:3px solid var(--dba-red)"   :
         level === "warning" ? "border-left:3px solid var(--dba-amber)" : "") });

    // ── Row 1: pill + identity + action buttons ──
    const row1 = el("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap" });
    row1.appendChild(riskPill(u.risk_level));

    if (r.engine === "mysql" || r.engine === "mariadb") {
        row1.appendChild(el("code", { text: `${u.user || "(anonymous)"}@${u.host}`, style:
            "font-size:12px;font-weight:600;color:var(--dba-text-1);background:none;padding:0" }));
        row1.appendChild(el("span", { text: u.auth_plugin || "", style:
            "font-size:10px;color:var(--dba-text-4);background:var(--dba-bg-hover);" +
            "padding:1px 6px;border-radius:4px" }));
        if (u.account_locked)
            row1.appendChild(el("span", { text: "LOCKED", style:
                "font-size:10px;background:#6b728022;color:var(--dba-text-3);padding:1px 6px;border-radius:4px" }));
        if (u.password_expired)
            row1.appendChild(el("span", { text: "PWD EXPIRED", className: "dba-badge-a", style: "font-size:9px" }));
        if (u.password_last_changed)
            row1.appendChild(el("span", { text: `changed ${u.password_last_changed}`, style:
                "font-size:10px;color:var(--dba-text-4)" }));
        // action buttons pushed right
        const btnWrap = el("div", { style: "display:flex;gap:5px;margin-left:auto" });
        if (u.grants_raw && u.grants_raw.length)
            btnWrap.appendChild(copyBtn(u.grants_raw.join(";\n"), "Copy GRANTs"));
        if (u.grant_privs && u.grant_privs.filter(p => p !== "usage").length) {
            const revokes = u.grant_privs.filter(p => p !== "usage")
                .map(p => `REVOKE ${p.toUpperCase()} ON *.* FROM '${u.user}'@'${u.host}';`)
                .join("\n");
            btnWrap.appendChild(copyBtn(revokes, "Copy REVOKEs"));
        }
        row1.appendChild(btnWrap);

    } else if (r.engine === "mongodb") {
        row1.appendChild(el("code", { text: `${u.user} @ ${u.db}`, style:
            "font-size:12px;font-weight:600;color:var(--dba-text-1);background:none;padding:0" }));
        const btnWrap = el("div", { style: "margin-left:auto" });
        btnWrap.appendChild(copyBtn(
            `db.getSiblingDB("${u.db}").dropUser("${u.user}")`, "Copy dropUser"));
        row1.appendChild(btnWrap);

    } else if (r.engine === "postgresql") {
        row1.appendChild(el("code", { text: u.user, style:
            "font-size:12px;font-weight:600;color:var(--dba-text-1);background:none;padding:0" }));
        const attrs = [];
        if (!u.can_login)  attrs.push("NOLOGIN");
        if (u.superuser)   attrs.push("SUPERUSER");
        if (u.createrole)  attrs.push("CREATEROLE");
        if (u.createdb)    attrs.push("CREATEDB");
        if (u.replication) attrs.push("REPLICATION");
        attrs.forEach(a => row1.appendChild(el("span", { text: a, style:
            "font-size:9px;background:var(--dba-bg-hover);color:var(--dba-text-3);" +
            "padding:1px 6px;border-radius:4px" })));
        if (u.valid_until)
            row1.appendChild(el("span", { text: `expires ${u.valid_until}`, style:
                "font-size:10px;color:var(--dba-text-4)" }));
    }
    card.appendChild(row1);

    // ── Row 2: risk messages as a neat list ──
    if (u.risks && u.risks.length) {
        const riskWrap = el("div", { style: "margin-top:5px;display:flex;flex-direction:column;gap:2px" });
        u.risks.forEach(risk => {
            const s = RISK_STYLE[risk.level] || RISK_STYLE.info;
            const rr = el("div", { style: "display:flex;align-items:center;gap:6px" });
            rr.appendChild(el("span", { text: risk.level === "danger" ? "●" : "○", style: `color:${s.color};font-size:10px;flex-shrink:0` }));
            rr.appendChild(el("span", { text: risk.msg, style: `font-size:11px;color:${s.color}` }));
            riskWrap.appendChild(rr);
        });
        card.appendChild(riskWrap);
    }

    // ── Row 3: MongoDB roles ──
    if (r.engine === "mongodb" && u.roles && u.roles.length) {
        const rl = el("div", { style: "margin-top:5px;display:flex;flex-wrap:wrap;gap:4px" });
        u.roles.forEach(role => rl.appendChild(el("span", { text: `${role.role} @ ${role.db}`, style:
            "font-size:10px;background:var(--dba-bg-hover);color:var(--dba-text-3);" +
            "padding:2px 7px;border-radius:4px;border:1px solid var(--dba-border)" })));
        card.appendChild(rl);
    }

    // ── Row 4: MySQL collapsible GRANT statements ──
    if ((r.engine === "mysql" || r.engine === "mariadb") && u.grants_raw && u.grants_raw.length) {
        const toggle = el("div", { style:
            "margin-top:5px;font-size:10px;color:var(--dba-blue);cursor:pointer;user-select:none" });
        const box = el("div", { style:
            "display:none;margin-top:5px;padding:7px 8px;background:var(--dba-bg-main);" +
            "border:1px solid var(--dba-border);border-radius:5px" });
        u.grants_raw.forEach(g => {
            box.appendChild(el("div", { text: g + ";", style:
                "font-family:monospace;font-size:10px;color:var(--dba-text-2);padding:2px 0;word-break:break-all;line-height:1.6" }));
        });
        const update = () => {
            const open = box.style.display === "block";
            toggle.textContent = (open ? "▶" : "▼") + ` ${u.grants_raw.length} GRANT statement${u.grants_raw.length > 1 ? "s" : ""}`;
        };
        toggle.onclick = () => {
            box.style.display = box.style.display === "block" ? "none" : "block";
            update();
        };
        update();
        card.appendChild(toggle);
        card.appendChild(box);
    }

    container.appendChild(card);
}
