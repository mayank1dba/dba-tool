/*
 * Shared rendering helpers for the Connection Patterns dashboard (Phase
 * 6d Batch B, app/static/js/connection_patterns.js) and its per-server
 * detail page (Phase 6d Batch C, connection_patterns_detail.js). Pure
 * functions only -- no DOM lookups by fixed id -- so both pages can use
 * identical trend-chart rendering and status/link logic without
 * duplicating it, even though each page wires the result into its own
 * canvas/elements.
 *
 * Exposed as window.CPCommon (a plain global, consistent with every
 * other page script in this app -- no module bundler is used anywhere).
 */
(function (global) {
  const STATUS_LABELS = {
    missing_current_hour: 'Missing current-hour rollup',
    insufficient_samples: 'Insufficient baseline samples',
    normal: 'Healthy',
    spike_detected: 'Alert detected',
    spike_detected_already_recorded: 'Alert detected',
  };

  function statusBadgeStyle(status) {
    if (status === 'normal') return { bg: 'var(--dba-green-bg)', fg: 'var(--dba-green)' };
    if (status === 'spike_detected' || status === 'spike_detected_already_recorded') {
      return { bg: 'var(--dba-red-bg)', fg: 'var(--dba-red)' };
    }
    return { bg: 'var(--dba-amber-bg)', fg: 'var(--dba-amber)' };
  }

  function fmtTimestamp(iso) {
    if (!iso) return 'never';
    try {
      const d = new Date(iso + (iso.endsWith('Z') ? '' : 'Z'));
      return d.toLocaleString();
    } catch (e) {
      return iso;
    }
  }

  // All timestamps this app stores/returns are UTC (see audit_log.py's
  // own _utcnow()) -- labeling the chart's own x-axis explicitly in UTC
  // (rather than silently rendering in the viewer's browser-local
  // timezone via toLocaleString, which it did before Batch D) keeps it
  // consistent with the Audit Viewer's own "Timestamp (UTC)" column and
  // the Audit History link a user might open side-by-side.
  function fmtHourLabelUTC(d) {
    const mm = d.getUTCMonth() + 1;
    const dd = d.getUTCDate();
    const hh = String(d.getUTCHours()).padStart(2, '0');
    return `${mm}/${dd} ${hh}:00`;
  }

  function _parseNaiveUtc(iso) {
    return new Date(iso + (iso.endsWith('Z') ? '' : 'Z'));
  }

  function _isoHourKey(d) {
    // Matches the backend's datetime.isoformat() for an exact, zero-
    // second, zero-microsecond hour boundary: "YYYY-MM-DDTHH:00:00".
    return d.toISOString().slice(0, 19);
  }

  // Every hour-start slot between time_range.start and time_range.end,
  // inclusive -- a slot with no matching row in hourly_series is left as
  // a genuine gap (never a fabricated zero). This is what makes a
  // missing hour visually distinguishable from a real zero-connection
  // hour on a plain category-axis bar chart, without pulling in a
  // Chart.js time-scale adapter (a new dependency this phase's scope
  // rules out).
  function _buildHourlySlots(startIso, endIso) {
    const start = _parseNaiveUtc(startIso);
    const end = _parseNaiveUtc(endIso);
    const floorHour = (d) => new Date(Date.UTC(
      d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate(), d.getUTCHours(), 0, 0, 0,
    ));
    const endFloored = floorHour(end);
    const slots = [];
    let cur = floorHour(start);
    // Hard cap matches this app's own MAX_TREND_HOURS (30 days) -- this
    // loop can never run away even if time_range were ever malformed.
    let guard = 0;
    while (cur.getTime() <= endFloored.getTime() && guard < 24 * 31) {
      slots.push(new Date(cur));
      cur = new Date(cur.getTime() + 3600000);
      guard += 1;
    }
    return slots;
  }

  // The Audit Viewer's own filter contract (app/modules/audit_viewer/
  // routes.py::_build_filtered_query) supports event_type and a "target"
  // ilike match against target_label/target_type -- it has no project/
  // engine filter at all, so a project/engine-only filter cannot be
  // carried over into it; only a specific server (by name) can be.
  function buildAuditLink(eventType, serverName) {
    const params = new URLSearchParams();
    if (eventType) params.set('event_type', eventType);
    if (serverName) params.set('target', serverName);
    return '/admin/audit-log/?' + params.toString();
  }

  // Shared by buildTrendChartConfig() and trendHasAnyData() so the two
  // can never disagree about which slots are real data vs. a genuine gap
  // -- exactly one place computes the gap-aware hourly grid.
  function _computeTrendPoints(body) {
    const series = body.hourly_series || [];
    const byHour = new Map(series.map((p) => [p.hour_start, p]));
    const timeRange = body.time_range || {};

    // Build the full expected hourly grid (time_range.start..end) when
    // available, so a gap in hourly_series renders as a genuine blank
    // slot at its correct position rather than being silently skipped
    // (which would compress the x-axis and make a missing hour
    // indistinguishable from "this range is simply shorter"). Falls back
    // to the series' own points if time_range is ever absent.
    const slots = (timeRange.start && timeRange.end)
      ? _buildHourlySlots(timeRange.start, timeRange.end)
      : series.map((p) => _parseNaiveUtc(p.hour_start));

    const points = slots.map((d) => byHour.get(_isoHourKey(d)) || null);
    return { slots, points };
  }

  // True when at least one hourly slot has a REAL recorded point --
  // including one whose total_count is legitimately 0 (a real "nothing
  // happened this hour" fact, never the same thing as a missing/never-
  // rolled-up hour: a missing slot is `null`, a real zero-connection hour
  // is a present point object with total_count === 0). Never touches the
  // slot-building logic itself -- just asks the same question
  // _computeTrendPoints() already answers, so this can never drift out of
  // sync with what the chart itself would actually plot.
  function trendHasAnyData(body) {
    const { points } = _computeTrendPoints(body);
    return points.some((p) => p !== null);
  }

  // Builds a Chart.js mixed bar/line config from a Batch A/C trend API
  // response shape ({hourly_series, baseline}) -- used identically by
  // both pages. Returns null datasets/lines are simply omitted when the
  // backend reports no trustworthy baseline (insufficient_samples /
  // missing_current_hour) rather than drawing a misleading line at zero.
  // Callers should check trendHasAnyData(body) first and skip calling
  // this entirely when it returns false (see the per-page renderTrend()
  // functions) -- called anyway, this still builds a valid, all-null-bars
  // config, which is exactly the "big empty 0-1 axis graph" this change
  // exists to stop presenting.
  function buildTrendChartConfig(body) {
    const { slots, points } = _computeTrendPoints(body);
    const labels = slots.map(fmtHourLabelUTC);
    // null (not 0) for a missing hour -- Chart.js draws a real gap for a
    // null data point, never a bar/line dipping to zero.
    const totals = points.map((p) => (p ? p.total_count : null));

    const datasets = [{
      type: 'bar',
      label: 'Hourly connections',
      data: totals,
      backgroundColor: points.map((p) => (p && p.is_alert ? '#f85149' : '#388bfd')),
      borderWidth: 0,
      order: 3,
    }];

    if (body.baseline && body.baseline.mean !== null && body.baseline.mean !== undefined) {
      datasets.push({
        type: 'line',
        label: 'Baseline mean',
        data: labels.map(() => body.baseline.mean),
        borderColor: '#8b949e',
        borderDash: [4, 3],
        borderWidth: 1.5,
        pointRadius: 0,
        fill: false,
        order: 1,
      });
    }
    if (body.baseline && body.baseline.spike_threshold !== null && body.baseline.spike_threshold !== undefined) {
      datasets.push({
        type: 'line',
        label: 'Spike threshold',
        data: labels.map(() => body.baseline.spike_threshold),
        borderColor: '#e3b341',
        borderDash: [2, 2],
        borderWidth: 1.5,
        pointRadius: 0,
        fill: false,
        order: 2,
      });
    }

    return {
      type: 'bar',
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        plugins: {
          legend: { display: false },
          tooltip: { enabled: true },
        },
        scales: {
          x: { ticks: { maxRotation: 45, minRotation: 0, autoSkip: true, maxTicksLimit: 16 } },
          y: { beginAtZero: true },
        },
      },
    };
  }

  // Returns null when both are enabled (no banner needed), else the
  // exact warning text to show -- shared so the dashboard and the
  // per-server detail page never drift into different wording for the
  // same "zero alerts is not the same as healthy monitoring" distinction.
  function monitoringBannerMessage(body) {
    const rollupOn = !!(body.rollup && body.rollup.enabled);
    const detectionOn = !!(body.detection && body.detection.enabled);
    if (rollupOn && detectionOn) return null;
    if (!rollupOn && !detectionOn) {
      return 'Connection rollup and pattern detection are both disabled. ' +
        'The counts on this page reflect no active monitoring -- they are not evidence of a healthy environment.';
    }
    if (!rollupOn) {
      return 'Connection rollup is disabled. Hourly volume and historical baselines will not update.';
    }
    return 'Pattern detection is disabled. Existing historical data may still be visible, but new alerts will not be generated.';
  }

  // Guards against an in-flight request's response arriving AFTER a
  // newer one for the same slot (e.g. two Refresh clicks, or a filter
  // change firing a second request before the first settles) and
  // overwriting the page with stale data. Each loader calls start() at
  // the beginning of its own async function and checks isCurrent(token)
  // before touching the DOM with its result; a superseded response is
  // simply dropped.
  function createStaleGuard() {
    let currentToken = 0;
    return {
      start() { currentToken += 1; return currentToken; },
      isCurrent(token) { return token === currentToken; },
    };
  }

  global.CPCommon = {
    STATUS_LABELS, statusBadgeStyle, fmtTimestamp, buildAuditLink, buildTrendChartConfig,
    trendHasAnyData, monitoringBannerMessage, createStaleGuard,
  };
})(window);
