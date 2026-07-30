/**
 * Service Management — Project Database Mapping page.
 * Loads the services x environments matrix for one project, lets an admin
 * edit database_name per (service, environment) cell, saves the whole
 * batch, and offers a downloadable extraction config per (engine, environment).
 */

let smProjectId = null;
let smData = null; // {environments: [...], engines: {mysql: [{service_id, name, mapping: {env: dbname}}]}}

function smSelectProject(projectId, skipUrlUpdate) {
    smProjectId = projectId;
    if (!projectId) {
        document.getElementById("sm-mapping-body").style.display = "none";
        document.getElementById("sm-no-project").style.display = "block";
        return;
    }
    if (!skipUrlUpdate) {
        const url = new URL(window.location);
        url.searchParams.set("project_id", projectId);
        window.history.replaceState({}, "", url);
    }
    fetch(`/service-management/mapping/api/data?project_id=${encodeURIComponent(projectId)}`)
        .then(r => r.json())
        .then(data => {
            smData = data;
            document.getElementById("sm-mapping-body").style.display = "block";
            document.getElementById("sm-no-project").style.display = "none";
            smRenderMatrix();
            smRenderExportPickers();
        });
}

function smRenderMatrix() {
    const container = document.getElementById("sm-engines-container");
    const engines = Object.keys(smData.engines);
    if (!engines.length) {
        container.innerHTML = '<div class="dba-metric-card" style="color:var(--dba-text-4);font-size:12px">No active services yet — add some in the Service catalog first.</div>';
        return;
    }
    container.innerHTML = engines.map(eng => {
        const label = (window.SM_ENGINE_LABELS && window.SM_ENGINE_LABELS[eng]) || eng;
        const services = smData.engines[eng];
        const envHeaders = smData.environments.map(env => `<th>${env}</th>`).join("");
        const rows = services.map(s => {
            const cells = smData.environments.map(env => `
                <td><input type="text" class="form-control form-control-sm sm-cell"
                    data-service-id="${s.service_id}" data-environment="${env}"
                    value="${(s.mapping[env] || "").replace(/"/g, '&quot;')}" placeholder="db name…"></td>
            `).join("");
            return `<tr><td style="font-weight:500">${s.name}</td>${cells}</tr>`;
        }).join("");
        return `
        <div class="dba-metric-card mb-3" style="padding:0;overflow-x:auto">
            <div style="padding:10px 14px;border-bottom:1px solid var(--dba-border);font-weight:600;font-size:12px">${label}</div>
            <table class="table table-sm mb-0 sm-matrix-table" style="font-size:12px">
                <thead style="background:var(--dba-bg-hover)"><tr><th style="padding-left:14px">Service</th>${envHeaders}</tr></thead>
                <tbody>${rows || `<tr><td colspan="${smData.environments.length + 1}" class="text-center text-muted py-2">No ${label} services</td></tr>`}</tbody>
            </table>
        </div>`;
    }).join("");
}

function smAddEnvironment() {
    const input = document.getElementById("sm-new-env");
    const name = input.value.trim();
    if (!name) return;
    if (smData.environments.includes(name)) {
        input.value = "";
        return;
    }
    smData.environments.push(name);
    Object.values(smData.engines).forEach(services => {
        services.forEach(s => { s.mapping[name] = ""; });
    });
    input.value = "";
    smRenderMatrix();
    smRenderExportPickers();
}

function smSaveMapping() {
    const entries = [];
    document.querySelectorAll(".sm-cell").forEach(input => {
        entries.push({
            service_id: parseInt(input.dataset.serviceId),
            environment: input.dataset.environment,
            database_name: input.value.trim(),
        });
    });
    const status = document.getElementById("sm-save-status");
    status.textContent = "Saving…";
    fetch("/service-management/mapping/api/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: smProjectId, entries }),
    })
        .then(r => r.json().then(body => ({ ok: r.ok, body })))
        .then(({ ok, body }) => {
            status.style.color = ok ? "var(--dba-green)" : "var(--dba-red)";
            status.textContent = ok ? `Saved ${body.saved} mapping(s).` : `Error: ${body.error || "unknown"}`;
        })
        .catch(() => {
            status.style.color = "var(--dba-red)";
            status.textContent = "Save failed — check the browser console.";
        });
}

function smRenderExportPickers() {
    const engineSelect = document.getElementById("sm-export-engine");
    const envSelect = document.getElementById("sm-export-env");
    const engines = Object.keys(smData.engines);
    engineSelect.innerHTML = engines.map(eng =>
        `<option value="${eng}">${(window.SM_ENGINE_LABELS && window.SM_ENGINE_LABELS[eng]) || eng}</option>`
    ).join("") || '<option value="">No engines</option>';
    envSelect.innerHTML = smData.environments.map(env => `<option value="${env}">${env}</option>`).join("");
}

function smExportConfig() {
    const engine = document.getElementById("sm-export-engine").value;
    const environment = document.getElementById("sm-export-env").value;
    if (!engine || !environment) return;
    window.location = `/service-management/mapping/api/export-config?project_id=${smProjectId}&engine=${engine}&environment=${encodeURIComponent(environment)}`;
}
