/*
 * Per-server Connection Patterns detail page (Phase 6d Batch C).
 *
 * Reuses the Batch A trend API (unchanged) scoped to this one server,
 * the Batch A summary API scoped to this one server (for last-rollup-
 * timestamp / monitoring-enabled flags / alert counts -- "reuse existing
 * API functionality where practical"), and the new Batch C alert-history
 * API for the paginated, filterable alert table below the chart.
 *
 * Manual refresh only, no auto-polling -- same convention as the main
 * dashboard (connection_patterns.js). Every server/project-derived
 * string is written with textContent / createElement, never innerHTML.
 */
(function () {
  const root = document.getElementById('cpd-root');
  if (!root) return;

  const serverId = root.dataset.serverId;
  let hours = root.dataset.hours || '24';

  const {
    STATUS_LABELS, statusBadgeStyle, fmtTimestamp, buildAuditLink, buildTrendChartConfig,
    trendHasAnyData, monitoringBannerMessage, createStaleGuard,
  } = window.CPCommon;
  const summaryGuard = createStaleGuard();
  const trendGuard = createStaleGuard();
  const alertsGuard = createStaleGuard();

  // Set from the last successful summary response, read by renderTrend()
  // to word its own empty-state message correctly -- see the dashboard's
  // own identical pattern in connection_patterns.js.
  let lastRollupEnabled = null;

  function noteRefreshed() {
    setText('cpd-last-updated', 'Updated ' + new Date().toLocaleTimeString());
  }

  function setText(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function clearChildren(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function renderErrorBanner(message) {
    const banner = document.getElementById('cpd-error-banner');
    document.getElementById('cpd-error-banner-text').textContent = message;
    banner.style.display = 'flex';
  }

  function hideErrorBanner() {
    document.getElementById('cpd-error-banner').style.display = 'none';
  }

  // ── Summary (scoped to this one server) — rollup timestamp, flags ──
  async function loadServerSummary() {
    const token = summaryGuard.start();
    const kpiRow = document.getElementById('cpd-kpi-row');
    if (kpiRow) kpiRow.classList.add('cp-loading');
    try {
      const r = await fetch(`/admin/connection-patterns/api/summary?server_id=${encodeURIComponent(serverId)}&hours=${encodeURIComponent(hours)}`);
      const body = await r.json();
      if (!summaryGuard.isCurrent(token)) return;
      if (!r.ok || body.ok === false) {
        renderErrorBanner(body.error || body.message || 'The summary API returned an error.');
        return;
      }
      hideErrorBanner();
      setText('kpi-rollup-val', fmtTimestamp(body.rollup.last_rolled_up_at));
      lastRollupEnabled = !!body.rollup.enabled;
      noteRefreshed();

      const banner = document.getElementById('cpd-monitoring-banner');
      const message = monitoringBannerMessage(body);
      if (message) {
        document.getElementById('cpd-monitoring-banner-text').textContent = message;
        banner.style.display = 'flex';
      } else {
        banner.style.display = 'none';
      }
    } catch (e) {
      if (!summaryGuard.isCurrent(token)) return;
      console.error('Connection Patterns server summary failed:', e);
      // Previously silent (no user-visible message at all on a genuine
      // fetch/parse failure here, unlike the dashboard's own equivalent
      // loader) -- fixed to match.
      renderErrorBanner('Could not load summary data -- check the browser console.');
    } finally {
      if (summaryGuard.isCurrent(token) && kpiRow) kpiRow.classList.remove('cp-loading');
    }
  }

  // ── Trend chart ─────────────────────────────────────────────────────
  let trendChart = null;
  function destroyChart() {
    if (trendChart) {
      try { trendChart.destroy(); } catch (e) { /* ignore */ }
      trendChart = null;
    }
  }

  function renderTrend(body) {
    document.getElementById('cpd-trend-placeholder').style.display = 'none';
    document.getElementById('cpd-trend-body').style.display = 'block';
    setText('cpd-trend-server-name', `${body.server.name} (${body.server.engine})`);

    const badge = document.getElementById('cpd-trend-status-badge');
    const style = statusBadgeStyle(body.status);
    badge.style.background = style.bg;
    badge.style.color = style.fg;
    badge.textContent = STATUS_LABELS[body.status] || body.status;
    setText('kpi-status-val', STATUS_LABELS[body.status] || body.status);

    const insufficientEl = document.getElementById('cpd-trend-insufficient');
    const emptyEl = document.getElementById('cpd-trend-empty');
    const chartWrap = document.getElementById('cpd-trend-chart-wrap');
    const legend = document.getElementById('cpd-trend-legend');

    setText('kpi-baseline-mean-val', body.baseline && body.baseline.mean !== null && body.baseline.mean !== undefined
      ? body.baseline.mean.toLocaleString() : '—');
    setText('kpi-threshold-val', body.baseline && body.baseline.spike_threshold !== null && body.baseline.spike_threshold !== undefined
      ? body.baseline.spike_threshold.toLocaleString() : '—');

    if (!trendHasAnyData(body)) {
      // Same reasoning as the dashboard's own renderTrend() -- see
      // connection_patterns.js. Nothing to plot across the whole
      // requested range, so skip Chart.js entirely rather than show an
      // empty 0-1-axis graph.
      destroyChart();
      chartWrap.style.display = 'none';
      legend.style.display = 'none';
      insufficientEl.style.display = 'none';
      emptyEl.textContent = lastRollupEnabled === false
        ? 'Connection rollup is disabled, so no historical data exists yet for this server.'
        : 'No connection data recorded for this server in the selected time range -- try a wider time range.';
      emptyEl.style.display = 'block';
      return;
    }

    emptyEl.style.display = 'none';
    chartWrap.style.display = '';
    legend.style.display = '';

    if (body.status === 'missing_current_hour') {
      insufficientEl.textContent = 'The most recent hour has not been rolled up yet -- shown data stops before "now".';
      insufficientEl.style.display = 'block';
    } else if (body.status === 'insufficient_samples') {
      insufficientEl.textContent = `Only ${body.sample_count} historical sample(s) are available -- ` +
        'not yet enough for a trustworthy baseline, so no baseline/threshold line is shown.';
      insufficientEl.style.display = 'block';
    } else {
      insufficientEl.style.display = 'none';
    }

    destroyChart();
    const ctx = document.getElementById('cpd-trend-chart');
    trendChart = new Chart(ctx, buildTrendChartConfig(body));
  }

  function renderTrendError(message) {
    document.getElementById('cpd-trend-placeholder').style.display = 'block';
    document.getElementById('cpd-trend-placeholder').textContent = message;
    document.getElementById('cpd-trend-body').style.display = 'none';
    destroyChart();
  }

  async function loadTrend() {
    const token = trendGuard.start();
    try {
      const r = await fetch(`/admin/connection-patterns/api/servers/${encodeURIComponent(serverId)}/trend?hours=${encodeURIComponent(hours)}`);
      if (!trendGuard.isCurrent(token)) return;
      if (r.status === 404) {
        renderTrendError('This server could not be found.');
        return;
      }
      const body = await r.json();
      if (!trendGuard.isCurrent(token)) return;
      if (!r.ok || body.ok === false) {
        renderTrendError(body.error || body.message || 'The trend API returned an error.');
        return;
      }
      renderTrend(body);
    } catch (e) {
      if (!trendGuard.isCurrent(token)) return;
      console.error('Connection Patterns server trend failed:', e);
      renderTrendError('Could not load the trend chart -- check the browser console.');
    }
  }

  // ── Alert history (paginated) ───────────────────────────────────────
  let alertPage = 1;
  const ALERT_DETAIL_LABELS = {
    operation_category: 'Category',
    failure_count: 'Failures',
    window_minutes: 'Window (min)',
    hour_count: 'Hour count',
    baseline_mean: 'Baseline mean',
    baseline_stddev: 'Baseline stddev',
    bucket_hour: 'Bucket hour',
  };

  function formatAlertDetails(entry) {
    const parts = [];
    Object.keys(ALERT_DETAIL_LABELS).forEach((key) => {
      if (entry[key] !== undefined && entry[key] !== null) {
        parts.push(`${ALERT_DETAIL_LABELS[key]}: ${entry[key]}`);
      }
    });
    return parts.join('  ·  ');
  }

  function renderAlertsTable(body) {
    const tbody = document.getElementById('cpd-alerts-body');
    clearChildren(tbody);
    const alerts = body.alerts || [];
    if (!alerts.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.style.paddingLeft = '16px';
      td.style.fontSize = '11px';
      td.style.color = 'var(--dba-text-4)';
      td.style.fontStyle = 'italic';
      td.textContent = 'No alerts recorded for this server in the selected time range.';
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      alerts.forEach((entry) => {
        const tr = document.createElement('tr');

        const tdTs = document.createElement('td');
        tdTs.style.paddingLeft = '16px';
        tdTs.style.whiteSpace = 'nowrap';
        tdTs.textContent = entry.timestamp ? entry.timestamp.replace('T', ' ').replace(/\.\d+$/, '') : '—';

        const tdType = document.createElement('td');
        tdType.textContent = entry.event_type;

        const tdDetails = document.createElement('td');
        tdDetails.style.fontSize = '11px';
        tdDetails.style.color = 'var(--dba-text-3)';
        tdDetails.textContent = formatAlertDetails(entry) || '—';

        const tdOutcome = document.createElement('td');
        const badge = document.createElement('span');
        badge.className = entry.outcome === 'success' ? 'dba-badge-g' : 'dba-badge-r';
        badge.style.fontSize = '10px';
        badge.textContent = entry.outcome;
        tdOutcome.appendChild(badge);

        const tdLink = document.createElement('td');
        const link = document.createElement('a');
        link.href = buildAuditLink(entry.event_type, root.dataset.serverName || '');
        link.className = 'dba-smore';
        link.textContent = 'Audit →';
        tdLink.appendChild(link);

        tr.appendChild(tdTs);
        tr.appendChild(tdType);
        tr.appendChild(tdDetails);
        tr.appendChild(tdOutcome);
        tr.appendChild(tdLink);
        tbody.appendChild(tr);
      });
    }

    setText('cpd-alerts-pagination-label', `Page ${body.page} of ${body.total_pages} (${body.total} total)`);
    document.getElementById('cpd-alerts-prev').disabled = body.page <= 1;
    document.getElementById('cpd-alerts-next').disabled = body.page >= body.total_pages;

    const note = document.getElementById('cpd-scan-truncated-note');
    if (body.scan_truncated) {
      note.textContent = 'This time range has more raw audit events than can be scanned in one request ' +
        (body.scanned_back_to
          ? `-- results only reflect events back to ${body.scanned_back_to.replace('T', ' ').replace(/\.\d+$/, '')} UTC. `
          : '-- ') +
        'Narrow the time range for complete results.';
      note.style.display = 'block';
    } else {
      note.style.display = 'none';
    }
  }

  async function loadAlerts() {
    const token = alertsGuard.start();
    const alertType = document.getElementById('cpd-alert-type-filter').value;
    const params = new URLSearchParams({ hours, page: String(alertPage) });
    if (alertType) params.set('alert_type', alertType);
    try {
      const r = await fetch(`/admin/connection-patterns/api/servers/${encodeURIComponent(serverId)}/alerts?${params.toString()}`);
      const body = await r.json();
      if (!alertsGuard.isCurrent(token)) return;
      if (!r.ok || body.ok === false) {
        renderErrorBanner(body.error || body.message || 'The alert history API returned an error.');
        return;
      }
      renderAlertsTable(body);
      noteRefreshed();
    } catch (e) {
      if (!alertsGuard.isCurrent(token)) return;
      console.error('Connection Patterns alert history failed:', e);
      renderErrorBanner('Could not load alert history -- check the browser console.');
    }
  }

  document.getElementById('cpd-alert-type-filter').addEventListener('change', () => {
    alertPage = 1;
    loadAlerts();
  });
  document.getElementById('cpd-alerts-prev').addEventListener('click', () => {
    if (alertPage > 1) { alertPage -= 1; loadAlerts(); }
  });
  document.getElementById('cpd-alerts-next').addEventListener('click', () => {
    alertPage += 1;
    loadAlerts();
  });

  function refreshAll() {
    const icon = document.getElementById('cpd-refresh-icon');
    if (icon) { icon.style.transition = 'transform .6s'; icon.style.transform = 'rotate(360deg)'; }
    Promise.all([loadServerSummary(), loadTrend(), loadAlerts()]).finally(() => {
      if (icon) setTimeout(() => { icon.style.transform = ''; icon.style.transition = ''; }, 700);
    });
  }
  document.getElementById('cpd-refresh-btn').addEventListener('click', refreshAll);

  // Initial load only -- no setInterval/auto-polling.
  loadServerSummary();
  loadTrend();
  loadAlerts();
})();
