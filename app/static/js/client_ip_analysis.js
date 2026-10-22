/*
 * Client IP Connection Analysis — Stage 1 (on-demand snapshots only).
 *
 * Only loaded/rendered when the current user holds connection_ip.view
 * (see server_detail.html) -- a separate permission from the rest of
 * this page (audit.view), since client IPs are a distinct sensitivity
 * class. Fetches this app's own inventory data only; makes no
 * connection to any customer database itself. Every server-derived
 * string is written with textContent/createElement, never innerHTML,
 * same convention as connection_patterns_detail.js.
 */
(function () {
  const root = document.getElementById('cpd-root');
  if (!root) return;
  if (!document.getElementById('cip-body')) return; // section not rendered for this user

  const serverId = root.dataset.serverId;
  const hours = root.dataset.hours || '24';

  function clearChildren(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function fmtChange(entry) {
    // Distinguish "we don't have enough history to compare" from a real
    // zero/near-zero change -- a bare dash would read as "no change"
    // either way, which is exactly the kind of ambiguity this section
    // exists to avoid (per the Stage 1 design review: never let a
    // missing-baseline case look identical to a real zero).
    if (!entry.comparable) return 'insufficient baseline';
    if (entry.baseline_zero) return entry.total_observed > 0 ? 'new activity' : 'insufficient baseline';
    const sign = entry.absolute_change > 0 ? '+' : '';
    const pct = entry.percent_change === null ? '' : ` (${sign}${entry.percent_change}%)`;
    return `${sign}${entry.absolute_change}${pct}`;
  }

  function renderTopIps(topIps) {
    const body = document.getElementById('cip-top-ips-body');
    clearChildren(body);
    const rows = (topIps && topIps.top_ips) || [];
    if (!rows.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.style.paddingLeft = '16px';
      td.style.fontSize = '11px';
      td.style.color = 'var(--dba-text-4)';
      td.style.fontStyle = 'italic';
      td.textContent = 'No client IPs observed in this window.';
      tr.appendChild(td);
      body.appendChild(tr);
      return;
    }
    rows.forEach(function (entry) {
      const tr = document.createElement('tr');
      const cells = [entry.ip, entry.peak_concurrent, entry.avg_concurrent,
        entry.total_observed, fmtChange(entry)];
      cells.forEach(function (val, i) {
        const td = document.createElement('td');
        if (i === 0) td.style.paddingLeft = '16px';
        td.textContent = String(val);
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    if (topIps.other_bucket) {
      const ob = topIps.other_bucket;
      const tr = document.createElement('tr');
      tr.style.color = 'var(--dba-text-4)';
      tr.style.fontStyle = 'italic';
      const cells = [
        `+${ob.ip_count} more (outside top ${topIps.top_n})`,
        ob.peak_concurrent, '—', ob.total_observed, '—',
      ];
      cells.forEach(function (val, i) {
        const td = document.createElement('td');
        if (i === 0) td.style.paddingLeft = '16px';
        td.textContent = String(val);
        tr.appendChild(td);
      });
      body.appendChild(tr);
    }
  }

  function renderIpList(listId, ips, emptyText) {
    const ul = document.getElementById(listId);
    clearChildren(ul);
    if (!ips || !ips.length) {
      const li = document.createElement('li');
      li.style.color = 'var(--dba-text-4)';
      li.style.fontStyle = 'italic';
      li.textContent = emptyText;
      ul.appendChild(li);
      return;
    }
    ips.forEach(function (entry) {
      const li = document.createElement('li');
      li.textContent = entry.ip;
      ul.appendChild(li);
    });
  }

  function renderCoverageBadge(coverage) {
    const badge = document.getElementById('cip-coverage-badge');
    const detail = document.getElementById('cip-coverage-detail');
    if (coverage.sparse) {
      badge.textContent = 'On-demand (sparse)';
      badge.style.background = 'rgba(227,179,65,.15)';
      badge.style.color = 'var(--dba-amber)';
    } else {
      badge.textContent = 'Regular monitoring';
      badge.style.background = 'rgba(63,185,80,.15)';
      badge.style.color = 'var(--dba-green)';
    }
    const sc = coverage.status_counts || {};
    const withIps = sc.success_with_ips || 0;
    const empty = sc.success_empty || 0;
    const failed = sc.failed || 0;
    const partial = sc.partial || 0;
    const parts = [`${coverage.total_runs} sample(s)`];
    const breakdown = [];
    if (withIps) breakdown.push(`${withIps} with IPs`);
    if (empty) breakdown.push(`${empty} empty (no external IPs)`);
    if (partial) breakdown.push(`${partial} partial`);
    if (failed) breakdown.push(`${failed} failed`);
    if (breakdown.length) parts.push(`(${breakdown.join(', ')})`);
    parts.push(`over ${coverage.hours_covered}/${coverage.hours_in_window} hour(s) in window`);
    if (coverage.last_success_at) {
      parts.push(`— last successful sample ${new Date(coverage.last_success_at + 'Z').toLocaleString()}`);
    } else if (failed > 0) {
      parts.push('— no successful sample yet in this window');
    }
    detail.textContent = parts.join(' ');
  }

  async function load() {
    const placeholder = document.getElementById('cip-placeholder');
    const insufficient = document.getElementById('cip-insufficient');
    const body = document.getElementById('cip-body');
    try {
      const r = await fetch(`/admin/connection-patterns/api/servers/${encodeURIComponent(serverId)}/client-ips?hours=${encodeURIComponent(hours)}`);
      const data = await r.json();
      placeholder.style.display = 'none';

      if (!data.ok) {
        insufficient.style.display = 'block';
        insufficient.textContent = data.error || 'Client IP data is currently unavailable.';
        body.style.display = 'none';
        return;
      }

      if (data.coverage.insufficient_samples) {
        // No run of any kind exists yet -- distinct from "runs happened
        // but all failed" below.
        insufficient.style.display = 'block';
        insufficient.textContent =
          'No client IP samples yet for this window. Open Health → Connections for this server '
          + 'to take one — each view there also records a snapshot here.';
        body.style.display = 'none';
        return;
      }

      const sc = data.coverage.status_counts || {};
      const successfulRuns = (sc.success_with_ips || 0) + (sc.success_empty || 0) + (sc.partial || 0);
      if (successfulRuns === 0 && (sc.failed || 0) > 0) {
        // Runs were attempted but every single one failed -- must never
        // look the same as "sampling succeeded and found zero clients."
        insufficient.style.display = 'block';
        insufficient.textContent =
          `${sc.failed} sampling attempt(s) were made in this window, but all failed to connect. `
          + 'This reflects a connectivity/credential problem reaching the server, not an absence of client traffic.';
        body.style.display = 'none';
        return;
      }

      insufficient.style.display = 'none';
      body.style.display = 'block';
      renderCoverageBadge(data.coverage);
      renderTopIps(data.top_ips);

      const nd = data.new_and_disappeared;
      document.getElementById('cip-new-ips-label').textContent =
        nd.is_cold_start ? 'Initial baseline IPs (first time sampled)' : 'New IPs this period';
      renderIpList('cip-new-ips-list', nd.is_cold_start ? nd.initial_baseline_ips : nd.new_ips,
        'None observed.');
      renderIpList('cip-disappeared-ips-list', nd.disappeared_ips, 'None.');
    } catch (err) {
      placeholder.style.display = 'none';
      insufficient.style.display = 'block';
      insufficient.textContent = 'Failed to load Client IP Connection Analysis data.';
      body.style.display = 'none';
    }
  }

  load();
})();
