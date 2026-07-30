/**
 * Schema Diff — frontend JS for all 3 pages.
 * Page 1 (Setup): Engine -> Service -> Projects (multi-select, >=2) with a
 * per-project environment picker -> Baseline project -> Options+Run
 * -> POST /api/compare -> Page 2 (Summary) -> click a row ->
 * GET .../object/<key> -> Page 3 (Detail, N-way matrix).
 */

let sdEngine = null;
let sdServiceId = null;
let sdServiceName = null;
let sdSelectedProjects = {};   // {project_id: {name, environment, environments: [...], default: ...}}
let sdBaselineProjectId = null;
let sdCurrentResult = null;    // full /api/results/<id> payload (Page 2 state)

let sdObjPage = 1;
let sdObjPageSize = 25;

const SD_ENGINE_LABEL = { mysql: "MySQL", mongodb: "MongoDB", postgresql: "PostgreSQL" };

// ── page switching ──────────────────────────────────────────────────────
function sdShowPage(name) {
    ['setup', 'summary', 'detail'].forEach(p => {
        const el = document.getElementById(`sd-page-${p}`);
        if (el) el.style.display = (p === name) ? 'block' : 'none';
    });
    window.scrollTo({ top: 0, behavior: 'smooth' });
}

// ── Page 1, step 1: engine selection ─────────────────────────────────────
function sdSelectEngine(engine, btn) {
    sdEngine = engine;
    document.querySelectorAll(".sd-engine-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");

    sdServiceId = null;
    sdServiceName = null;
    sdLoadServices(engine);

    // Environments are per-engine, so every already-checked project needs
    // its picker reloaded against the newly chosen engine.
    Object.keys(sdSelectedProjects).forEach(projectId => {
        const row = document.querySelector(`.sd-project-row[data-project-id="${projectId}"]`);
        if (row) sdLoadProjectEnvironments(projectId, row.querySelector(".sd-project-env"), row.querySelector(".sd-project-db"));
    });
    sdRefreshStatusSection();
    sdUpdateRunButtonState();
}

// ── Page 1, step 2: service selection ────────────────────────────────────
function sdLoadServices(engine) {
    const placeholder = document.getElementById("sd-service-placeholder");
    const list = document.getElementById("sd-service-list");
    placeholder.textContent = "Loading…";
    placeholder.style.display = "block";
    list.style.display = "none";
    list.innerHTML = "";

    fetch(`/schema-diff/api/services?engine=${engine}`)
        .then(r => r.json())
        .then(services => {
            if (!services.length) {
                placeholder.textContent = `No active ${SD_ENGINE_LABEL[engine] || engine} services — add one in Service Management first.`;
                placeholder.style.display = "block";
                list.style.display = "none";
                return;
            }
            placeholder.style.display = "none";
            list.style.display = "flex";
            list.innerHTML = services.map(s => `
                <button type="button" class="btn btn-outline-secondary btn-sm text-start sd-service-btn"
                        data-service-id="${s.id}" data-service-name="${s.name.replace(/"/g, '&quot;')}"
                        onclick="sdSelectService(${s.id}, '${s.name.replace(/'/g, "\\'")}', this)"
                        title="${s.description || ''}">
                    ${s.name}
                </button>`).join("");
        });
}

function sdSelectService(serviceId, serviceName, btn) {
    sdServiceId = serviceId;
    sdServiceName = serviceName;
    document.querySelectorAll(".sd-service-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");

    // Freshness/availability is per-service, so every already-checked
    // project needs its environment picker reloaded against the new service.
    Object.keys(sdSelectedProjects).forEach(projectId => {
        const row = document.querySelector(`.sd-project-row[data-project-id="${projectId}"]`);
        if (row) sdLoadProjectEnvironments(projectId, row.querySelector(".sd-project-env"), row.querySelector(".sd-project-db"));
    });
    sdRefreshStatusSection();
    sdUpdateRunButtonState();
}

// ── Page 1, step 2: project multi-select + per-project environment ──────
function sdToggleProject(checkbox) {
    const projectId = checkbox.value;
    const row = checkbox.closest(".sd-project-row");
    const envSelect = row.querySelector(".sd-project-env");
    const dbSelect = row.querySelector(".sd-project-db");
    const projectName = row.dataset.projectName;

    if (checkbox.checked) {
        sdSelectedProjects[projectId] = { name: projectName, environment: null, environments: [], database: null, databases: [] };
        envSelect.style.display = "inline-block";
        if (sdEngine) {
            sdLoadProjectEnvironments(projectId, envSelect, dbSelect);
        } else {
            envSelect.disabled = true;
            envSelect.innerHTML = '<option value="">Select an engine first</option>';
        }
    } else {
        delete sdSelectedProjects[projectId];
        envSelect.style.display = "none";
        envSelect.innerHTML = "";
        dbSelect.style.display = "none";
        dbSelect.innerHTML = "";
    }
    sdRefreshBaselineList();
    sdRefreshStatusSection();
    sdUpdateRunButtonState();
}

function sdLoadProjectEnvironments(projectId, envSelect, dbSelect) {
    envSelect.disabled = true;
    envSelect.innerHTML = '<option value="">Loading…</option>';
    dbSelect.style.display = "none";
    dbSelect.innerHTML = "";
    fetch(`/schema-diff/api/environments?project_id=${encodeURIComponent(projectId)}&engine=${sdEngine}&service_id=${sdServiceId}`)
        .then(r => r.json())
        .then(data => {
            const info = sdSelectedProjects[projectId];
            if (!info) return; // project was unchecked while this request was in flight
            info.environments = data.environments || [];
            info.default = data.default;

            if (!info.environments.length) {
                envSelect.innerHTML = `<option value="">No ${SD_ENGINE_LABEL[sdEngine] || sdEngine} snapshot</option>`;
                envSelect.disabled = true;
                info.environment = null;
            } else {
                envSelect.innerHTML = info.environments.map(e =>
                    `<option value="${e.environment}" ${e.environment === info.default ? "selected" : ""}>${e.environment}</option>`
                ).join("");
                envSelect.disabled = false;
                info.environment = info.default || info.environments[0].environment;
            }
            if (info.environment) {
                sdLoadProjectDatabases(projectId, dbSelect);
            }
            sdRefreshStatusSection();
            sdUpdateRunButtonState();
        })
        .catch(() => {
            envSelect.innerHTML = '<option value="">Could not load</option>';
        });
}

function sdEnvChanged(envSelect) {
    const row = envSelect.closest(".sd-project-row");
    const projectId = row.dataset.projectId;
    const dbSelect = row.querySelector(".sd-project-db");
    if (sdSelectedProjects[projectId]) {
        sdSelectedProjects[projectId].environment = envSelect.value;
    }
    if (envSelect.value) {
        sdLoadProjectDatabases(projectId, dbSelect);
    }
    sdRefreshStatusSection();
    sdUpdateRunButtonState();
}

// ── Page 1, step 2b: per-project database selection ──────────────────────
// Database names are never assumed to match across projects — the same
// logical application can live in a differently-named database in every
// project, so the user picks explicitly which one participates.
function sdLoadProjectDatabases(projectId, dbSelect) {
    const info = sdSelectedProjects[projectId];
    if (!info || !info.environment) return;
    dbSelect.disabled = true;
    dbSelect.style.display = "inline-block";
    dbSelect.innerHTML = '<option value="">Loading…</option>';
    fetch(`/schema-diff/api/databases?project_id=${encodeURIComponent(projectId)}&engine=${sdEngine}&service_id=${sdServiceId}&environment=${encodeURIComponent(info.environment)}`)
        .then(r => r.json())
        .then(databases => {
            const current = sdSelectedProjects[projectId];
            if (!current) return; // project was unchecked while this request was in flight
            current.databases = databases || [];
            if (!current.databases.length) {
                dbSelect.innerHTML = '<option value="">No databases found</option>';
                dbSelect.disabled = true;
                current.database = null;
            } else {
                dbSelect.innerHTML = current.databases.map(d => `<option value="${d}">${d}</option>`).join("");
                dbSelect.disabled = false;
                current.database = current.databases[0];
            }
            sdUpdateRunButtonState();
        })
        .catch(() => {
            dbSelect.innerHTML = '<option value="">Could not load</option>';
        });
}

function sdDbChanged(dbSelect) {
    const row = dbSelect.closest(".sd-project-row");
    const projectId = row.dataset.projectId;
    if (sdSelectedProjects[projectId]) {
        sdSelectedProjects[projectId].database = dbSelect.value;
    }
    sdUpdateRunButtonState();
}

// ── Page 1, step 3: baseline project ─────────────────────────────────────
function sdRefreshBaselineList() {
    const placeholder = document.getElementById("sd-baseline-placeholder");
    const list = document.getElementById("sd-baseline-list");
    const ids = Object.keys(sdSelectedProjects);

    if (ids.length < 2) {
        placeholder.style.display = "block";
        list.style.display = "none";
        list.innerHTML = "";
        sdBaselineProjectId = null;
        return;
    }
    placeholder.style.display = "none";
    list.style.display = "flex";

    if (!sdBaselineProjectId || !ids.includes(String(sdBaselineProjectId))) {
        sdBaselineProjectId = ids[0];
    }
    list.innerHTML = ids.map(id => `
        <label class="sd-baseline-radio">
            <input type="radio" name="sd-baseline" value="${id}" ${String(sdBaselineProjectId) === id ? "checked" : ""}
                   onchange="sdBaselineChanged(this)">
            ${sdSelectedProjects[id].name}
        </label>`).join("");
}

function sdBaselineChanged(radio) {
    sdBaselineProjectId = radio.value;
    sdUpdateRunButtonState();
}

// ── snapshot status panel ─────────────────────────────────────────────────
function sdRefreshStatusSection() {
    const section = document.getElementById("sd-status-section");
    const tag = document.getElementById("sd-status-engine-tag");
    const list = document.getElementById("sd-status-list");
    const ids = Object.keys(sdSelectedProjects);

    if (!sdEngine || !ids.length) {
        section.style.display = "none";
        return;
    }
    section.style.display = "block";
    tag.textContent = `— ${SD_ENGINE_LABEL[sdEngine] || sdEngine}`;

    list.innerHTML = ids.map(id => {
        const info = sdSelectedProjects[id];
        const entry = (info.environments || []).find(e => e.environment === info.environment);
        const [color, label] = entry ? sdFreshnessColorLabel(entry) : ["var(--dba-text-4)", "Loading…"];
        const envLabel = info.environment ? ` (${info.environment})` : "";
        const dbLabel = info.database ? ` → <code>${info.database}</code>` : "";
        return `<div class="sd-status-row">
            <span class="sd-status-dot" style="background:${color}"></span>
            <span style="font-weight:500;min-width:160px">${info.name}${envLabel}${dbLabel}</span>
            <span style="color:${color};flex:1">${label}${entry && entry.error ? ' — ' + entry.error : ''}</span>
            <span style="color:var(--dba-text-4);font-size:10px">${entry && entry.server_version || ''}</span>
        </div>`;
    }).join("");
}

function sdStatusRowsHtml(entries) {
    return entries.map(s => {
        const [color, label] = sdFreshnessColorLabel(s);
        const label2 = s.project_name ? `${s.project_name} (${s.environment})` : s.environment;
        const dbLabel = s.database ? ` → <code>${s.database}</code>` : "";
        return `<div class="sd-status-row">
            <span class="sd-status-dot" style="background:${color}"></span>
            <span style="font-weight:500;min-width:160px">${label2}${dbLabel}</span>
            <span style="color:${color};flex:1">${label}${s.error ? ' — ' + s.error : ''}</span>
            <span style="color:var(--dba-text-4);font-size:10px">${s.server_version || ''}</span>
        </div>`;
    }).join("");
}

function sdFreshnessColorLabel(s) {
    if (!s.available) return ["var(--dba-text-4)", "No snapshot"];
    if (s.age_hours == null) return ["var(--dba-text-3)", "Available"];
    if (s.age_hours <= 24) return ["var(--dba-green)", `Fresh — ${s.age_hours}h old`];
    if (s.age_hours <= 24 * 7) return ["var(--dba-amber)", `${Math.round(s.age_hours / 24)}d old`];
    return ["var(--dba-red)", `Stale — ${Math.round(s.age_hours / 24)}d old`];
}

// ── Page 1, step 4: run ────────────────────────────────────────────────
function sdUpdateRunButtonState() {
    const ids = Object.keys(sdSelectedProjects);
    const ok = sdEngine && sdServiceId && ids.length >= 2 && sdBaselineProjectId
        && ids.every(id => sdSelectedProjects[id].environment && sdSelectedProjects[id].database);
    document.getElementById("sd-run-btn").disabled = !ok;
}

function sdRunComparison() {
    const projects = Object.entries(sdSelectedProjects).map(([id, info]) => ({
        project_id: parseInt(id), environment: info.environment, database: info.database,
    }));
    const options = {};
    document.querySelectorAll("#sd-options input").forEach(i => { options[i.value] = i.checked; });
    const searchObject = document.getElementById("sd-search-object").value;

    const btn = document.getElementById("sd-run-btn");
    const note = document.getElementById("sd-run-note");
    btn.disabled = true;
    note.style.display = "block";
    note.style.color = "var(--dba-text-4)";
    note.innerHTML = "Comparing…";

    fetch("/schema-diff/api/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            engine: sdEngine, service_id: sdServiceId, projects,
            baseline_project_id: parseInt(sdBaselineProjectId),
            options, search_object: searchObject,
        }),
    })
        .then(r => r.json().then(body => ({ ok: r.ok, body })))
        .then(({ ok, body }) => {
            btn.disabled = false;
            if (!ok) {
                note.style.color = "var(--dba-red)";
                note.innerHTML = `Comparison failed: ${body.error || "unknown error"}`;
                return;
            }
            note.style.display = "none";
            return fetch(`/schema-diff/api/results/${body.result_id}`).then(r => r.json());
        })
        .then(result => {
            if (!result) return;
            sdCurrentResult = result;
            sdRenderSummaryPage(result);
            sdShowPage("summary");
        })
        .catch(() => {
            btn.disabled = false;
            note.style.color = "var(--dba-red)";
            note.innerHTML = "Request failed — check the browser console.";
        });
}

// ── Page 2: summary dashboard ────────────────────────────────────────────
function sdRenderSummaryPage(result) {
    const engLabel = SD_ENGINE_LABEL[result.engine] || result.engine;
    const others = result.projects.filter(p => p.project_id !== result.baseline_project_id)
        .map(p => `${p.project_name} (${p.environment} → ${p.database})`);
    const baseline = result.projects.find(p => p.project_id === result.baseline_project_id);
    document.getElementById("sd-summary-title").textContent =
        `${engLabel} · ${result.service_name} — Baseline: ${baseline.project_name} (${baseline.environment} → ${baseline.database}) vs ${others.join(", ")}`;
    document.getElementById("sd-summary-sub").textContent =
        `Generated ${sdFormatTs(result.generated_at)}` +
        (result.search_object ? ` · filtered to "${result.search_object}"` : "");

    document.getElementById("sd-export-csv").href = `/schema-diff/api/export/${result.id}?format=csv`;
    document.getElementById("sd-export-json").href = `/schema-diff/api/export/${result.id}?format=json`;

    const s = result.summary;
    const ages = (result.snapshot_status || []).map(st => st.age_hours).filter(a => a != null);
    const freshness = ages.length ? `${Math.max(...ages).toFixed(1)}h oldest` : "—";
    const cards = [
        ["Projects Compared", result.projects.length, "var(--dba-text-1)"],
        ["Objects Compared", s.total_objects, "var(--dba-text-1)"],
        ["Matching Objects", s.matching, "var(--dba-green)"],
        ["Objects with Differences", s.with_differences, s.with_differences > 0 ? "var(--dba-red)" : "var(--dba-text-1)"],
        ["Missing Objects", s.missing, s.missing > 0 ? "var(--dba-amber)" : "var(--dba-text-1)"],
        ["Snapshot Freshness", freshness, "var(--dba-text-1)"],
    ];
    document.getElementById("sd-summary-cards").innerHTML = cards.map(([label, val, color]) => `
        <div class="col-auto"><div class="sd-summary-card">
            <div class="sd-summary-card-label">${label}</div>
            <div class="sd-summary-card-val" style="color:${color}">${val}</div>
        </div></div>`).join("");

    document.getElementById("sd-summary-status-list").innerHTML = sdStatusRowsHtml(result.snapshot_status || []);

    sdObjPage = 1;
    document.getElementById("sd-obj-search").value = "";
    document.getElementById("sd-obj-status-filter").value = "";
    sdRenderObjectTable();
}

const SD_SORTS = {
    diff_desc: o => -(o.difference_count || 0),
    name_asc: o => o.key,
    type_asc: o => o.type + o.key,
};

function sdSetPageSize(size) { sdObjPageSize = parseInt(size); sdObjPage = 1; sdRenderObjectTable(); }
function sdObjPrevPage() { if (sdObjPage > 1) { sdObjPage--; sdRenderObjectTable(); } }
function sdObjNextPage() { sdObjPage++; sdRenderObjectTable(); }

function sdRenderObjectTable() {
    if (!sdCurrentResult) return;
    const search = document.getElementById("sd-obj-search").value.toLowerCase();
    const statusFilter = document.getElementById("sd-obj-status-filter").value;
    const sortKey = document.getElementById("sd-obj-sort").value;
    const baselineName = sdCurrentResult.baseline_project_name;

    let objects = sdCurrentResult.objects.filter(o => {
        if (search && !o.key.toLowerCase().includes(search)) return false;
        if (statusFilter && o.status !== statusFilter) return false;
        return true;
    });
    const sortFn = SD_SORTS[sortKey] || SD_SORTS.diff_desc;
    objects = [...objects].sort((a, b) => {
        const av = sortFn(a), bv = sortFn(b);
        return av < bv ? -1 : av > bv ? 1 : 0;
    });

    const total = objects.length;
    const totalPages = Math.max(1, Math.ceil(total / sdObjPageSize));
    if (sdObjPage > totalPages) sdObjPage = totalPages;
    const start = (sdObjPage - 1) * sdObjPageSize;
    const pageRows = objects.slice(start, start + sdObjPageSize);

    document.getElementById("sd-obj-count").textContent = `${total} objects`;
    document.getElementById("sd-obj-page-info").textContent = `Page ${sdObjPage} of ${totalPages}`;

    const tbody = document.getElementById("sd-obj-tbody");
    if (!pageRows.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="text-center text-muted py-3">No matching objects</td></tr>';
        return;
    }
    const statusBadge = { match: ["success", "Match"], differences: ["danger", "Differences"], missing: ["warning", "Missing"] };
    tbody.innerHTML = pageRows.map(o => {
        const [cls, label] = statusBadge[o.status] || ["secondary", o.status];
        const diffText = o.status === "missing" ? "—" :
            `${o.diff_count_by_severity.hard} hard / ${o.diff_count_by_severity.soft} soft`;
        const baselineOk = o.sites_present.includes(baselineName);
        const baselineBadge = baselineOk
            ? '<span style="color:var(--dba-green)">✓</span>'
            : '<span style="color:var(--dba-red)">✗</span>';
        const matrix = sdCurrentResult.all_sites.map(name => {
            const present = o.sites_present.includes(name);
            return `<span class="sd-matrix-badge ${present ? 'ok' : 'missing'}" title="${name}">${name}: ${present ? '✓' : '✗'}</span>`;
        }).join("");
        return `<tr style="cursor:pointer" onclick="sdOpenDetail('${o.key.replace(/'/g, "\\'")}')">
            <td style="font-family:monospace">${o.key}</td>
            <td><span class="badge bg-secondary" style="font-size:9px">${o.type}</span></td>
            <td>${baselineBadge}</td>
            <td>${matrix}</td>
            <td><span class="badge bg-${cls}" style="font-size:9px">${label}</span> ${diffText}</td>
            <td><span style="color:var(--dba-blue);font-size:11px">View details →</span></td>
        </tr>`;
    }).join("");
}

// ── Page 3: detail comparison ─────────────────────────────────────────────
function sdOpenDetail(key) {
    if (!sdCurrentResult) return;
    fetch(`/schema-diff/api/results/${sdCurrentResult.id}/object/${encodeURIComponent(key)}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(detail => sdRenderDetailPage(detail))
        .catch(e => alert(`Could not load detail: ${e.message}`));
}

function sdRenderDetailPage(detail) {
    document.getElementById("sd-detail-title").textContent = detail.key;
    document.getElementById("sd-detail-sub").textContent = `Type: ${detail.type}`;

    const missingNote = document.getElementById("sd-detail-missing");
    const table = document.getElementById("sd-detail-table");
    if (detail.missing_note) {
        missingNote.style.display = "block";
        missingNote.innerHTML = `<i class="ti ti-alert-triangle" aria-hidden="true"></i> ${detail.missing_note}`;
        table.style.display = "none";
        sdShowPage("detail");
        return;
    }
    missingNote.style.display = "none";
    table.style.display = "table";

    const sites = detail.all_sites;
    const baselineId = sdCurrentResult ? sdCurrentResult.baseline_project_id : null;
    const envByName = {};
    (detail.projects || []).forEach(p => { envByName[p.project_name] = { environment: p.environment, database: p.database, isBaseline: p.project_id === baselineId }; });

    document.getElementById("sd-detail-thead-row").innerHTML =
        `<th>Field</th>` + sites.map(s => {
            const meta = envByName[s] || {};
            const envLabel = meta.environment ? ` (${meta.environment} → ${meta.database})` : "";
            const badge = meta.isBaseline ? ' <span class="badge bg-primary" style="font-size:8px">baseline</span>' : "";
            return `<th>${s}${envLabel}${badge}</th>`;
        }).join("");

    let currentSection = null;
    const rowsHtml = [];
    detail.rows.forEach(r => {
        if (r.section !== currentSection) {
            currentSection = r.section;
            rowsHtml.push(`<tr class="sd-detail-section-hdr"><td colspan="${sites.length + 1}">${currentSection}</td></tr>`);
        }
        const rowCls = r.severity === "hard" ? "sd-detail-row-hard" : r.severity === "soft" ? "sd-detail-row-soft" : "";
        const dot = r.severity === "hard" ? "🔴" : r.severity === "soft" ? "🟠" : "⚪";
        const cells = sites.map(s => `<td>${sdFormatCell(r.values[s])}</td>`).join("");
        rowsHtml.push(`<tr class="${rowCls}"><td>${dot} ${r.field}</td>${cells}</tr>`);
    });
    document.getElementById("sd-detail-tbody").innerHTML = rowsHtml.join("");
    sdShowPage("detail");
}

function sdFormatCell(v) {
    if (v === null || v === undefined) return '<span style="color:var(--dba-text-4)">—</span>';
    if (Array.isArray(v)) return v.join(", ") || '<span style="color:var(--dba-text-4)">—</span>';
    if (typeof v === "boolean") return v ? "true" : "false";
    return String(v);
}

function sdFormatTs(ts) {
    return ts ? ts.toString().slice(0, 19).replace("T", " ") : "—";
}
