/**
 * Slow Log Analyzer wizard.
 *
 * Credentials (ssh_host, ssh_user, ssh_password) are kept in JS variables
 * only - never written to localStorage, sessionStorage, or any DOM attribute.
 * They are sent in each AJAX request over HTTPS.
 */

let _creds = { ssh_host: "", ssh_port: 22, ssh_user: "", ssh_password: "" };
let _server_id = null;
let _db_type = "mysql";
let _log_file = "";
let _job_id = null;
let _job_result = null;
let _poll_timer = null;

function sq(id) { return document.getElementById(id); }

function el(tag, opts, children) {
    const n = document.createElement(tag);
    if (opts && opts.className) n.className = opts.className;
    if (opts && opts.text !== undefined) n.textContent = String(opts.text);
    if (opts && opts.html !== undefined) n.innerHTML = opts.html;
    if (opts && opts.href) n.href = opts.href;
    (children || []).forEach(c => n.appendChild(c));
    return n;
}

function showMsg(id, text, type) {
    const el_ = sq(id);
    if (!el_) return;
    el_.className = type === "error" ? "small text-danger mb-3" : "small text-success mb-3";
    el_.textContent = text;
}

function goStep(n) {
    [1,2,3,4,5].forEach(i => {
        const panel = sq(`step-${i}`);
        if (panel) panel.style.display = i === n ? "" : "none";
        const dot = sq(`step-dot-${i}`);
        if (dot) {
            dot.className = "wiz-step" + (i < n ? " done" : i === n ? " active" : "");
            const circle = dot.querySelector(".wiz-step-circle");
            if (circle) circle.textContent = i < n ? "✓" : i;
        }
    });
}

// ---------- Step 1: Test SSH ----------

sq("server-select").addEventListener("change", function() {
    const opt = this.options[this.selectedIndex];
    _server_id = this.value || null;
    _db_type = opt.dataset.type || "mysql";
    const host = opt.dataset.host || "";
    sq("ssh-host").value = host;
    if (_db_type === "mongodb") {
        sq("min-time-label").textContent = "Min query time (sec) = milliseconds × 1000";
        sq("min-query-time").value = "0.1";
    } else {
        sq("min-time-label").textContent = "Min query time (sec)";
        sq("min-query-time").value = "1";
    }
});

async function wizStep1() {
    _creds.ssh_host = sq("ssh-host").value.trim();
    _creds.ssh_port = parseInt(sq("ssh-port").value) || 22;
    _creds.ssh_user = sq("ssh-user").value.trim();
    _creds.ssh_password = sq("ssh-password").value;

    if (!_server_id) { showMsg("step1-message", "Select a server first.", "error"); return; }
    if (!_creds.ssh_host || !_creds.ssh_user || !_creds.ssh_password) {
        showMsg("step1-message", "SSH host, username and password are required.", "error"); return;
    }

    showMsg("step1-message", "Testing SSH connection...", "ok");
    const resp = await fetch("/slow-log/api/test-ssh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ..._creds }),
    }).then(r => r.json());

    if (!resp.ok) { showMsg("step1-message", resp.message, "error"); return; }
    showMsg("step1-message", resp.message, "ok");
    goStep(2);
    autoDetectLog();
}

// ---------- Step 2: Log file detection ----------

async function autoDetectLog() {
    showMsg("step2-message", "Auto-detecting log path from DB connection...", "ok");
    const resp = await fetch("/slow-log/api/detect-log", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ..._creds, server_id: _server_id }),
    }).then(r => r.json());

    if (!resp.ok) { showMsg("step2-message", resp.message, "error"); return; }

    if (resp.detected_path) {
        sq("log-file-path").value = resp.detected_path;
        _log_file = resp.detected_path;
    }

    let cfgLines = [];
    if (resp.log_enabled !== undefined)
        cfgLines.push(`slow_query_log: ${resp.log_enabled ? "ON" : "OFF"}`);
    if (resp.long_query_time !== undefined)
        cfgLines.push(`long_query_time: ${resp.long_query_time}s`);
    const cfgInfo = sq("step2-config-info");
    if (cfgInfo) cfgInfo.textContent = cfgLines.join("  ·  ") || "Log config retrieved.";

    if (resp.file_info) {
        sq("file-info-panel").style.display = "";
        sq("fi-size").textContent = resp.file_info.size_gb >= 1
            ? `${resp.file_info.size_gb} GB`
            : `${resp.file_info.size_mb} MB`;
        sq("fi-server-free").textContent = `${resp.server_free_gb ?? "—"} GB`;
        sq("fi-local-free").textContent = `${resp.local_free_gb ?? "—"} GB`;
        const statusEl = sq("fi-status");
        const colorMap = { ok: "text-success", warning: "text-warning", danger: "text-danger" };
        statusEl.className = `fw-medium ${colorMap[resp.size_status] || ""}`;
        statusEl.textContent = resp.size_status === "ok" ? "Safe to proceed"
            : resp.size_status === "warning" ? "Large file" : "Very large";
        sq("fi-note").textContent = resp.size_note || "";
    }
    showMsg("step2-message", resp.detected_path ? "Log path detected." : "Enter log path manually.", "ok");
}

async function wizStep2Next() {
    _log_file = sq("log-file-path").value.trim();
    if (!_log_file) { showMsg("step2-message", "Enter a log file path.", "error"); return; }
    goStep(3);
    updateEstimate();
}

// ---------- Step 3: Time range + estimate ----------

async function updateEstimate() {
    const hours = parseInt(sq("period-select").value);
    const minQt = parseFloat(sq("min-query-time").value);
    _log_file = sq("log-file-path").value.trim();

    const resp = await fetch("/slow-log/api/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ..._creds, log_file: _log_file, db_type: _db_type, hours, min_query_time: minQt }),
    }).then(r => r.json()).catch(() => null);

    if (!resp || !resp.ok) return;
    sq("grep-preview").textContent = resp.grep_preview || "—";
    sq("estimate-panel").style.display = "";
    sq("est-queries").textContent = (resp.estimated_queries || 0).toLocaleString();
    sq("est-size").textContent = `~${resp.estimated_size_mb || 0} MB`;
}

async function wizStep3() {
    const hours = parseInt(sq("period-select").value);
    const minQt = parseFloat(sq("min-query-time").value);
    _log_file = sq("log-file-path").value.trim();
    if (!_log_file) { showMsg("step3-message", "Log file path is required.", "error"); return; }

    goStep(4);
    const resp = await fetch("/slow-log/api/process", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            ..._creds, server_id: _server_id, db_type: _db_type,
            log_file: _log_file, hours, min_query_time: minQt,
        }),
    }).then(r => r.json());

    if (!resp.ok) { sq("step4-message").textContent = resp.message; return; }
    _job_id = resp.job_id;
    startPolling();
}

// ---------- Step 4: Polling ----------

function startPolling() {
    clearInterval(_poll_timer);
    _poll_timer = setInterval(pollJobStatus, 1500);
}

async function pollJobStatus() {
    if (!_job_id) return;
    const resp = await fetch(`/slow-log/api/status/${_job_id}`).then(r => r.json());

    renderProgressSteps(resp.steps || []);
    sq("step4-status-text").textContent = resp.status === "running" ? "Processing..." : resp.status;

    if (resp.status === "done") {
        clearInterval(_poll_timer);
        const results = await fetch(`/slow-log/api/results/${_job_id}`).then(r => r.json());
        if (results.ok) {
            _job_result = results.result;
            goStep(5);
            renderResults();
        }
    } else if (resp.status === "error") {
        clearInterval(_poll_timer);
        sq("step4-message").className = "small text-danger";
        sq("step4-message").textContent = `Error: ${resp.error}`;
    }
}

function renderProgressSteps(steps) {
    const container = sq("progress-steps");
    container.innerHTML = "";
    const stepLabels = ["", "SSH connect", "Filter on server", "Copy to container", "Delete from server", "Parse queries"];

    for (let i = 1; i <= 5; i++) {
        const step = steps.find(s => s.step === i);
        const div = el("div", { className: "d-flex align-items-center gap-2 py-2 border-bottom" });

        const badge = el("span", { className: "badge" });
        if (!step) {
            badge.className = "badge text-bg-secondary";
            badge.textContent = i;
        } else if (step.status === "done" || step.status === "skip") {
            badge.className = "badge text-bg-success";
            badge.textContent = "✓";
        } else if (step.status === "running") {
            badge.className = "badge text-bg-warning";
            badge.textContent = i;
        } else {
            badge.className = "badge text-bg-secondary";
            badge.textContent = i;
        }
        div.appendChild(badge);

        const label = el("span", { className: "small fw-medium", text: stepLabels[i] || `Step ${i}` });
        div.appendChild(label);

        if (step && step.message) {
            div.appendChild(el("span", { className: "small text-muted ms-auto", text: step.message }));
        }

        container.appendChild(div);
    }
}

// ---------- Step 5: Results ----------

function renderResults() {
    if (!_job_result) return;
    const r = _job_result;

    const summary = sq("results-summary");
    summary.innerHTML = "";
    const metrics = [
        ["Queries", (r.total_queries || 0).toLocaleString(), ""],
        ["Patterns", (r.total_patterns || 0).toLocaleString(), ""],
        ["No-index", (r.no_index_count || 0).toLocaleString(), r.no_index_count > 0 ? "bg-danger bg-opacity-10" : ""],
        ["Period", `${r.hours}h / >${r.min_query_time}s`, ""],
    ];
    metrics.forEach(([label, value, cls]) => {
        const col = el("div", { className: "col-md-3" });
        const card = el("div", { className: `bg-light rounded p-2 text-center ${cls}` });
        card.appendChild(el("div", { className: "small text-muted", text: label }));
        card.appendChild(el("div", { className: "fw-medium", text: value }));
        col.appendChild(card);
        summary.appendChild(col);
    });

    sq("export-btn").href = `/slow-log/api/export/${_job_id}`;
    sq("result-file-info").textContent = `Local file: ${r.local_file || ""} · ${r.file_size_mb || 0} MB`;

    renderPatterns();
}

function renderPatterns() {
    if (!_job_result) return;
    const sortKey = sq("sort-select").value;
    const patterns = [...(_job_result.patterns || [])];
    patterns.sort((a, b) => (b[sortKey] || 0) - (a[sortKey] || 0));

    const container = sq("patterns-list");
    container.innerHTML = "";

    patterns.slice(0, 50).forEach(p => {
        const card = el("div", { className: "slow-log-query-card mb-2" });

        const pre = el("div", { className: "slow-log-query-pre", text: p.query });
        card.appendChild(pre);

        const meta = el("div", { className: "d-flex flex-wrap gap-1 mt-1 align-items-center" });

        [
            [`${(p.exec_count || 0).toLocaleString()} calls`],
            [`avg ${p.avg_sec}s`],
            [`max ${p.max_sec}s`],
            [`total ${p.total_sec}s`],
        ].forEach(([text]) => {
            meta.appendChild(el("span", { className: "slow-log-meta-pill", text }));
        });

        if (p.db_name) meta.appendChild(el("span", { className: "slow-log-meta-pill", text: `db: ${p.db_name}` }));

        if (p.no_index_count > 0) {
            const badge = el("span", {
                className: "badge text-bg-warning",
                text: `no index (${p.no_index_count}×)`,
            });
            meta.appendChild(badge);
        }

        if (p.first_seen || p.last_seen) {
            const ts = el("span", {
                className: "ms-auto small text-muted",
                text: `${p.first_seen ? p.first_seen.slice(0,19) : "?"} → ${p.last_seen ? p.last_seen.slice(0,19) : "?"}`,
            });
            meta.appendChild(ts);
        }

        card.appendChild(meta);
        container.appendChild(card);
    });

    if (patterns.length === 0) {
        container.appendChild(el("p", { className: "text-muted small", text: "No slow queries found." }));
    } else if (patterns.length > 50) {
        container.appendChild(el("p", {
            className: "text-muted small text-center mt-2",
            text: `Showing top 50 of ${patterns.length} patterns. Export CSV for full list.`,
        }));
    }
}

async function cleanupJob() {
    if (!_job_id) return;
    await fetch(`/slow-log/api/cleanup/${_job_id}`, { method: "POST" });
    _job_id = null;
    _job_result = null;
    goStep(1);
}
