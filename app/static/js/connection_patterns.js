/*
 * Connection Patterns Dashboard (Phase 6d Batch B).
 *
 * Reads filters (project_id/engine/server_id/hours) from #cp-root's data
 * attributes -- set server-side from the page's own query string, same
 * values the filter form just submitted -- and fetches the Phase 6d
 * Batch A JSON APIs (app/modules/connection_patterns/routes.py) with
 * those same filters applied, so the KPI row / alert cards / trend chart
 * always reflect exactly what the visible filter bar says.
 *
 * Manual refresh only (a button click) -- no setInterval auto-polling.
 * This mirrors every "click-to-check" module in this app (health,
 * replication, storage, ...): the page loads once, instantly, with no
 * background requests firing on their own.
 *
 * Every value that can originate from user-entered data (a server name,
 * a project name) is written with textContent / createElement, never
 * innerHTML -- the one exception is the small number of places that
 * render ONLY a plain integer or a value this file itself produced
 * (e.g. a percentage), never a string that passed through unescaped.
 *
 * Shared trend-chart/status/link helpers now live in
 * connection_patterns_common.js (Phase 6d Batch C), reused unchanged by
 * the per-server detail page's own connection_patterns_detail.js.
 */

(function () {
  const root = document.getElementById('cp-root');
  if (!root) return;

  const filters = {
    project_id: root.dataset.projectId || '',
    engine: root.dataset.engine || '',
    server_id: root.dataset.serverId || '',
    hours: root.dataset.hours || '24',
  };

  function qs(params) {
    const usp = new URLSearchParams();
    Object.keys(params).forEach((k) => {
      if (params[k]) usp.set(k, params[k]);
    });
    const s = usp.toString();
    return s ? '?' + s : '';
  }

  function setText(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function clearChildren(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  const {
    STATUS_LABELS, statusBadgeStyle, fmtTimestamp, buildAuditLink, buildTrendChartConfig,
    trendHasAnyData, monitoringBannerMessage, createStaleGuard,
  } = window.CPCommon;
  const summaryGuard = createStaleGuard();
  const trendGuard = createStaleGuard();

  // Set from the last successful summary response, read by renderTrend()
  // to word its own empty-state message correctly ("monitoring disabled"
  // vs. "monitoring enabled, just nothing recorded yet") -- null until
  // the first summary load completes, in which case the trend empty
  // state falls back to a neutral, not-incorrect wording rather than
  // guessing.
  let lastRollupEnabled = null;

  // href for a "View Details" link to the per-server detail page (Batch
  // C), carrying the dashboard's current project/engine/hours filters so
  // its own "Back to Dashboard" link can restore them exactly.
  function buildDetailsLink(serverId) {
    const params = new URLSearchParams();
    if (filters.project_id) params.set('project_id', filters.project_id);
    if (filters.engine) params.set('engine', filters.engine);
    if (filters.hours) params.set('hours', filters.hours);
    const qsStr = params.toString();
    return `/admin/connection-patterns/servers/${serverId}` + (qsStr ? '?' + qsStr : '');
  }

  // ── Monitoring banner ──────────────────────────────────────────────
  function renderMonitoringBanner(body) {
    const banner = document.getElementById('cp-monitoring-banner');
    const text = document.getElementById('cp-monitoring-banner-text');
    const message = monitoringBannerMessage(body);
    if (!message) {
      banner.style.display = 'none';
      return;
    }
    text.textContent = message;
    banner.style.display = 'flex';
  }

  function renderErrorBanner(message) {
    const banner = document.getElementById('cp-error-banner');
    const text = document.getElementById('cp-error-banner-text');
    text.textContent = message;
    banner.style.display = 'flex';
  }

  function hideErrorBanner() {
    document.getElementById('cp-error-banner').style.display = 'none';
  }

  // ── Summary ────────────────────────────────────────────────────────
  function renderSummary(body) {
    setText('kpi-total-val', body.servers.total);
    const byEngine = body.servers.by_engine || {};
    const engineParts = Object.keys(byEngine).map((k) => k + ': ' + byEngine[k]);
    setText('kpi-total-delta', engineParts.join('  ·  '));

    setText('kpi-rollup-val', fmtTimestamp(body.rollup.last_rolled_up_at));
    setText('kpi-rollup-delta', body.rollup.enabled ? 'Rollup enabled' : 'Rollup disabled');
    lastRollupEnabled = !!body.rollup.enabled;

    setText('kpi-new-category-val', body.alerts.new_operation_category);
    setText('kpi-repeated-failures-val', body.alerts.repeated_failures);
    setText('kpi-volume-spike-val', body.alerts.volume_spike);
    setText('cp-count-new-category', body.alerts.new_operation_category);
    setText('cp-count-repeated-failures', body.alerts.repeated_failures);
    setText('cp-count-volume-spike', body.alerts.volume_spike);

    // filters.server_id is always either '' or a plain digit string (it
    // comes straight from an <int:server_id>-validated query param), so
    // it is always a safe, unescaped CSS attribute-selector value -- no
    // need for CSS.escape() here (which some older/embedded WebViews
    // don't implement).
    const serverName = filters.server_id
      ? (root.querySelector(`option[value="${filters.server_id}"]`) || {}).dataset?.name
      : null;
    ['new-category', 'repeated-failures', 'volume-spike'].forEach((key) => {
      const eventType = {
        'new-category': 'connection_pattern.new_operation_category',
        'repeated-failures': 'connection_pattern.repeated_failures',
        'volume-spike': 'connection_pattern.volume_spike',
      }[key];
      const link = document.getElementById('cp-link-' + key);
      link.href = buildAuditLink(eventType, serverName);
      link.style.display = '';
    });

    const statusCounts = body.server_status_counts || {};
    const needingAttention = (statusCounts.missing_current_hour || 0) + (statusCounts.insufficient_samples || 0);
    setText('kpi-coverage-val', needingAttention);
    setText('kpi-coverage-delta',
      `${statusCounts.normal || 0} healthy · ${statusCounts.spike_detected || 0} spiking`);

    renderMonitoringBanner(body);
    renderAttentionTable(body);

    const issues = body.alerts.new_operation_category + body.alerts.repeated_failures + body.alerts.volume_spike;
    setText('cp-subtitle', body.servers.total === 0
      ? 'No servers match the current filters.'
      : issues > 0
        ? `${body.servers.total} server(s) monitored -- ${issues} alert(s) in the selected time range.`
        : `${body.servers.total} server(s) monitored -- no alerts in the selected time range.`);
    setText('cp-last-updated', 'Updated ' + new Date().toLocaleTimeString());
  }

  function renderAttentionTable(body) {
    const tbody = document.getElementById('cp-attention-body');
    clearChildren(tbody);
    const list = body.servers_needing_attention || [];
    if (!list.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 3;
      td.style.paddingLeft = '16px';
      td.style.fontSize = '11px';
      td.style.color = 'var(--dba-text-4)';
      td.style.fontStyle = 'italic';
      td.textContent = 'No servers currently need attention.';
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      list.forEach((entry) => {
        const tr = document.createElement('tr');
        const tdName = document.createElement('td');
        tdName.style.paddingLeft = '16px';
        tdName.textContent = entry.server_name || ('Server #' + entry.server_id);
        const tdStatus = document.createElement('td');
        const badge = document.createElement('span');
        badge.className = 'dba-badge-a';
        badge.style.fontSize = '10px';
        badge.textContent = STATUS_LABELS[entry.status] || entry.status;
        tdStatus.appendChild(badge);
        const tdLink = document.createElement('td');
        const link = document.createElement('a');
        link.href = buildDetailsLink(entry.server_id);
        link.className = 'dba-smore';
        link.textContent = 'View Details →';
        tdLink.appendChild(link);
        tr.appendChild(tdName);
        tr.appendChild(tdStatus);
        tr.appendChild(tdLink);
        tbody.appendChild(tr);
      });
    }
    const note = document.getElementById('cp-attention-truncated-note');
    if (body.servers_needing_attention_truncated) {
      note.textContent = 'Showing the first ' + list.length + ' servers needing attention -- narrow the filters above to see others.';
      note.style.display = 'block';
    } else {
      note.style.display = 'none';
    }
  }

  // Both renderSummary() and renderAttentionTable() are the ONLY code that
  // ever moves cp-subtitle/cp-attention-body out of their initial
  // "Loading…" template text -- neither runs on a failed fetch, so
  // without this, a summary API failure left both elements stuck
  // reading "Loading…" forever (a real defect: the loading indicator
  // never cleared on a failed request, only on a successful one). Called
  // from both of loadSummary()'s own failure paths below.
  function clearSummaryLoadingPlaceholders() {
    setText('cp-subtitle', 'Could not load summary data.');
    const tbody = document.getElementById('cp-attention-body');
    if (!tbody) return;
    clearChildren(tbody);
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 3;
    td.style.paddingLeft = '16px';
    td.style.fontSize = '11px';
    td.style.color = 'var(--dba-text-4)';
    td.style.fontStyle = 'italic';
    td.textContent = 'Could not load this data.';
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  async function loadSummary() {
    const token = summaryGuard.start();
    const kpiRow = document.getElementById('cp-kpi-row');
    if (kpiRow) kpiRow.classList.add('cp-loading');
    try {
      const r = await fetch('/admin/connection-patterns/api/summary' + qs(filters));
      const body = await r.json();
      if (!summaryGuard.isCurrent(token)) return; // a newer request already superseded this one
      if (!r.ok || body.ok === false) {
        renderErrorBanner(body.error || body.message || 'The summary API returned an error.');
        clearSummaryLoadingPlaceholders();
        return;
      }
      hideErrorBanner();
      renderSummary(body);
    } catch (e) {
      if (!summaryGuard.isCurrent(token)) return;
      console.error('Connection Patterns summary failed:', e);
      renderErrorBanner('Could not load summary data -- check the browser console.');
      clearSummaryLoadingPlaceholders();
    } finally {
      if (summaryGuard.isCurrent(token) && kpiRow) kpiRow.classList.remove('cp-loading');
    }
  }

  // ── Trend chart ────────────────────────────────────────────────────
  let trendChart = null;

  function destroyChart() {
    if (trendChart) {
      try { trendChart.destroy(); } catch (e) { /* ignore */ }
      trendChart = null;
    }
  }

  function renderTrend(body) {
    document.getElementById('cp-trend-placeholder').style.display = 'none';
    document.getElementById('cp-trend-body').style.display = 'block';
    setText('cp-trend-server-name', `${body.server.name} (${body.server.engine})`);
    const detailsLink = document.getElementById('cp-trend-details-link');
    if (detailsLink) {
      detailsLink.href = buildDetailsLink(body.server.id);
      detailsLink.style.display = '';
    }

    const badge = document.getElementById('cp-trend-status-badge');
    const style = statusBadgeStyle(body.status);
    badge.style.background = style.bg;
    badge.style.color = style.fg;
    badge.textContent = STATUS_LABELS[body.status] || body.status;

    const insufficientEl = document.getElementById('cp-trend-insufficient');
    const emptyEl = document.getElementById('cp-trend-empty');
    const chartWrap = document.getElementById('cp-trend-chart-wrap');
    const legend = document.getElementById('cp-trend-legend');

    if (!trendHasAnyData(body)) {
      // Nothing at all to plot across the whole requested range -- a
      // Chart.js bar chart with every value null would render as a
      // large, empty plot area on a meaningless 0-1 y-axis. Show one
      // clear, context-aware message instead and skip Chart.js
      // entirely. This supersedes the finer-grained insufficientEl text
      // below -- there is nothing for that text to qualify when there is
      // no chart to show in the first place.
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
    const ctx = document.getElementById('cp-trend-chart');
    trendChart = new Chart(ctx, buildTrendChartConfig(body));
  }

  function renderTrendError(message) {
    document.getElementById('cp-trend-placeholder').style.display = 'block';
    document.getElementById('cp-trend-placeholder').textContent = message;
    document.getElementById('cp-trend-body').style.display = 'none';
    destroyChart();
  }

  async function loadTrend() {
    const token = trendGuard.start();
    if (!filters.server_id) {
      document.getElementById('cp-trend-placeholder').textContent = 'Select a server above to view its hourly connection trend.';
      document.getElementById('cp-trend-placeholder').style.display = 'block';
      document.getElementById('cp-trend-body').style.display = 'none';
      destroyChart();
      return;
    }
    try {
      const r = await fetch(`/admin/connection-patterns/api/servers/${encodeURIComponent(filters.server_id)}/trend${qs({ hours: filters.hours })}`);
      if (!trendGuard.isCurrent(token)) return; // a newer selection/refresh already superseded this one
      if (r.status === 404) {
        renderTrendError('That server could not be found.');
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
      console.error('Connection Patterns trend failed:', e);
      renderTrendError('Could not load the trend chart -- check the browser console.');
    }
  }

  function refreshAll() {
    const icon = document.getElementById('cp-refresh-icon');
    if (icon) { icon.style.transition = 'transform .6s'; icon.style.transform = 'rotate(360deg)'; }
    Promise.all([loadSummary(), loadTrend()]).finally(() => {
      if (icon) setTimeout(() => { icon.style.transform = ''; icon.style.transition = ''; }, 700);
    });
  }

  document.getElementById('cp-refresh-btn').addEventListener('click', refreshAll);

  // ── Searchable server select (Batch D) ──────────────────────────────
  // Only rendered server-side when the fleet is large enough to make a
  // flat <select> hard to scan (see server_detail... no, index.html's
  // own `{% if servers|length > 20 %}` guard) -- a plain client-side
  // filter of the already-embedded <option> list, no new library, no
  // server round-trip.
  (function setupServerSearch() {
    const search = document.getElementById('cp-server-search');
    const select = document.getElementById('cp-server-select');
    if (!search || !select) return;
    const allOptions = Array.from(select.options).map((o) => ({
      value: o.value, text: o.textContent, name: o.dataset.name || '',
    }));
    search.addEventListener('input', () => {
      const q = search.value.trim().toLowerCase();
      const currentValue = select.value;
      clearChildren(select);
      allOptions.forEach((o) => {
        if (o.value === '' || !q || o.name.toLowerCase().includes(q)) {
          const opt = document.createElement('option');
          opt.value = o.value;
          opt.textContent = o.text;
          if (o.value) opt.dataset.name = o.name;
          select.appendChild(opt);
        }
      });
      if (Array.from(select.options).some((o) => o.value === currentValue)) {
        select.value = currentValue;
      }
    });
  })();

  // Initial load only -- no setInterval/auto-polling, per the "manual
  // refresh initially" requirement.
  loadSummary();
  loadTrend();
})();
