/**
 * Cross-page background-job completion toast.
 *
 * Loaded from base.html (every page, not just Log Insight Manually) so a
 * long-running diagnosis still notifies you no matter which module you've
 * navigated to — the parse itself already runs server-side in a background
 * thread regardless of what page you're on; this just polls for "did one of
 * my jobs finish" and surfaces it. Persists until you dismiss it or click
 * through (server-side "acknowledged" flag, not a timed auto-hide).
 */
(function () {
    const POLL_MS = 15000;
    const shown = new Set();  // job ids already rendered a toast for, this page load

    function containerEl() {
        return document.getElementById('dba-job-toast-container');
    }

    function ack(jobId) {
        fetch(`/log-manual/api/jobs/${jobId}/ack`, { method: 'POST' }).catch(() => {});
    }

    function renderToast(job) {
        const container = containerEl();
        if (!container || shown.has(job.id)) return;
        shown.add(job.id);

        const el = document.createElement('div');
        el.className = 'dba-job-toast';
        const isError = job.status === 'error';
        el.innerHTML = `
            <div class="dba-job-toast-icon" style="color:${isError ? 'var(--dba-red)' : 'var(--dba-green)'}">
                <i class="ti ${isError ? 'ti-alert-circle' : 'ti-circle-check'}" aria-hidden="true"></i>
            </div>
            <div class="dba-job-toast-body">
                <div class="dba-job-toast-title">
                    ${isError ? 'Diagnosis failed' : 'Diagnosis complete'}
                </div>
                <div class="dba-job-toast-msg">${job.server || ''} &middot; ${job.filename || ''}</div>
                ${!isError ? `<a href="/log-manual/?job=${encodeURIComponent(job.id)}" class="dba-job-toast-link">View results &rarr;</a>` : ''}
            </div>
            <button type="button" class="dba-job-toast-close" aria-label="Dismiss">
                <i class="ti ti-x" aria-hidden="true"></i>
            </button>`;

        el.querySelector('.dba-job-toast-close').addEventListener('click', () => {
            ack(job.id);
            el.remove();
        });
        const link = el.querySelector('.dba-job-toast-link');
        if (link) link.addEventListener('click', () => ack(job.id));

        container.appendChild(el);
    }

    function poll() {
        fetch('/log-manual/api/jobs/recent')
            .then(r => (r.ok ? r.json() : []))
            .then(jobs => jobs.forEach(renderToast))
            .catch(() => { /* quietly skip this tick — never let this break the page */ });
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (!containerEl()) return;
        poll();
        setInterval(poll, POLL_MS);
    });
})();
