/**
 * Schema Diff — frontend JS for all 3 pages.
 * Page 1 (Setup): Project -> Engine -> Environments -> Options+Run
 * -> POST /api/compare -> Page 2 (Summary) -> click a row ->
 * GET .../object/<key> -> Page 3 (Detail, side-by-side).
 */

let sdProjectId = null;
let sdEngine = null;
let sdSites = [];            // environment_status() results for the selected project+engine (Page 1)
let sdCurrentResult = null;  // full /api/results/<id> payload (Page 2 state)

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

// ── Page 1, step 1: project selection ────────────────────────────────────
function sdSelectProject(projectId) {
    sdProjectId = projectId || null;
    sdEngine = null;
    document.querySelectorAll(".sd-engine-btn").forEach(b => {
        b.classList.remove("active");
        b.disabled = !sdProjectId;
    });

    document.getElementById("sd-engine-tag").textContent = "";
    document.getElementById("sd-sites-placeholder").textContent = "Select an engine first";
    document.getElementById("sd-sites-placeholder").style.display = "block";
    document.getElementById("sd-sites-body").style.display = "none";
    document.getElementById("sd-status-section").style.display = "none";
    document.getElementById("sd-run-btn").disabled = true;
}

// ── Page 1, step 2: engine selection ─────────────────────────────────────
function sdSelectEngine(engine, btn) {
    if (!sdProjectId) return;
    sdEngine = engine;
    document.querySelectorAll(".sd-engine-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("sd-engine-tag").textContent = `— ${SD_ENGINE_LABEL[engine] || engine}`;

    document.getElementById("sd-sites-placeholder").textContent = "Loading environments…";
    document.getElementById("sd-sites-placeholder").style.display = "block";
    document.getElementById("sd-sites-body").style.display = "none";

    fetch(`/schema-diff/api/environments?project_id=${encodeURIComponent(sdProjectId)}&engine=${engine}`)
        .then(r => r.json())
        .then(sites => {
            sdSites = sites;
            sdRenderSitePickers(sites);
            sdRenderStatusSection(sites);
        })
        .catch(() => {
            document.getElementById("sd-sites-placeholder").textContent = "Could not load environments.";
        });
}

function sdRenderSitePickers(sites) {
    const available = sites.filter(s => s.available);
    const placeholder = document.getElementById("sd-sites-placeholder");
    const body = document.getElementById("sd-sites-body");

    if (!available.length) {
        placeholder.textContent = `No snapshots found for ${SD_ENGINE_LABEL[sdEngine] || sdEngine} in this project yet — run an extraction script and drop the JSON into the project's snapshot directory.`;
        placeholder.style.display = "block";
        body.style.display = "none";
        return;
    }
    placeholder.style.display = "none";
    body.style.display = "block";

    const refSel = document.getElementById("sd-reference-site");
    refSel.innerHTML = available.map(s => `<option value="${s.environment}">${s.environment}</option>`).join("");

    const compareBox = document.getElementById("sd-compare-sites");
    compareBox.innerHTML = available.map(s => `
        <label class="sd-site-check">
            <input type="checkbox" value="${s.environment}" onchange="sdOptionsChanged()">
            ${s.environment}
        </label>`).join("");

    sdOptionsChanged();
}

function sdRenderStatusSection(sites) {
    const section = document.getElementById("sd-status-section");
    const tag = document.getElementById("sd-status-engine-tag");
    const list = document.getElementById("sd-status-list");
    section.style.display = "block";
    tag.textContent = `— ${SD_ENGINE_LABEL[sdEngine] || sdEngine}`;
    list.innerHTML = sdStatusRowsHtml(sites);
}

function sdStatusRowsHtml(sites) {
    return sites.map(s => {
        const [color, label] = sdFreshnessColorLabel(s);
        return `<div class="sd-status-row">
            <span class="sd-status-dot" style="background:${color}"></span>
            <span style="font-weight:500;min-width:140px">${s.environment}</span>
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

function sdOptionsChanged() {
    const ref = document.getElementById("sd-reference-site").value;
    const compareChecked = Array.from(document.querySelectorAll("#sd-compare-sites input:checked")).map(i => i.value);
    document.getElementById("sd-run-btn").disabled = !ref || !compareChecked.length;
}

function sdRunComparison() {
    const ref = document.getElementById("sd-reference-site").value;
    const compareSitesList = Array.from(document.querySelectorAll("#sd-compare-sites input:checked")).map(i => i.value);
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
            project_id: sdProjectId, engine: sdEngine,
            reference_environment: ref, compare_environments: compareSitesList,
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
    document.getElementById("sd-summary-title").textContent =
        `${result.project_name} · ${engLabel} — ${result.reference_environment} vs ${result.compare_environments.join(", ")}`;
    document.getElementById("sd-summary-sub").textContent =
        `Generated ${sdFormatTs(result.generated_at)}` +
        (result.search_object ? ` · filtered to "${result.search_object}"` : "");

    document.getElementById("sd-export-csv").href = `/schema-diff/api/export/${result.id}?format=csv`;
    document.getElementById("sd-export-json").href = `/schema-diff/api/export/${result.id}?format=json`;

    const s = result.summary;
    const ages = (result.snapshot_status || []).map(st => st.age_hours).filter(a => a != null);
    const freshness = ages.length ? `${Math.max(...ages).toFixed(1)}h oldest` : "—";
    const cards = [
        ["Total Objects Compared", s.total_objects, "var(--dba-text-1)"],
        ["Matching Objects", s.matching, "var(--dba-green)"],
        ["Objects with Differences", s.with_differences, s.with_differences > 0 ? "var(--dba-red)" : "var(--dba-text-1)"],
        ["Missing Objects", s.missing, s.missing > 0 ? "var(--dba-amber)" : "var(--dba-text-1)"],
        ["Environments Compared", s.sites_compared, "var(--dba-text-1)"],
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
        return `<tr style="cursor:pointer" onclick="sdOpenDetail('${o.key.replace(/'/g, "\\'")}')">
            <td style="font-family:monospace">${o.key}</td>
            <td><span class="badge bg-secondary" style="font-size:9px">${o.type}</span></td>
            <td style="font-size:10px">${o.sites_present.join(", ")}</td>
            <td><span class="badge bg-${cls}" style="font-size:9px">${label}</span></td>
            <td>${diffText}</td>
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
    document.getElementById("sd-detail-thead-row").innerHTML =
        `<th>Field</th>` + sites.map((s, i) => `<th>${s}${i === 0 ? ' <span class="badge bg-primary" style="font-size:8px">reference</span>' : ''}</th>`).join("");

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
