"""
Client IP Connection Analysis — Stage 1 read layer.

Everything here reads this app's OWN inventory tables only (ClientIp*,
Server) -- never a customer database connection, same as every other
module under app/services/connection_pattern_detection.py's family.

Top-N ranking is applied HERE, at read time, against the full (uncapped)
ClientIpHourlyStat rows for the requested window -- not at write time
(see app/models/client_ip_pattern.py's module docstring for why). An IP
that doesn't make the top N for a given window is folded into a
synthetic "__other__" bucket for DISPLAY only; it is never looked up this
way for new/disappeared-IP detection, which always queries ClientIpKnown
directly, so capping can never cause an active IP to be misclassified as
disconnected.

Stage 1 has no fixed sampling cadence (every sample is "on demand",
triggered by a DBA opening Health -> Connections) -- there is no
established statistical baseline (no steady 15-minute cadence like
Category B's volume_spike detector enjoys) to run a stddev-based
significance test against yet. Comparisons here are therefore
deliberately simple: a plain period-over-period delta on total observed-
connection volume, gated by a minimum sample count and a minimum
absolute-change floor so a 1-to-2 blip doesn't register as a "500%"
headline. A full statistical anomaly detector (mirroring
connection_pattern_detection.py's hybrid k-stddev approach) is left for
a later phase once Stage 2's regular cadence exists to build a real
baseline from -- this is a deliberate scope decision, not an oversight.

"Average observed concurrent connections" here means exactly that: the
mean of however many point-in-time snapshots happened to be taken,
NEVER a time-weighted average. Stage 1's on-demand cadence is
irregular, so this average can be skewed by when a DBA happened to look
-- callers must not present it as representative of continuous
activity. See get_sample_coverage()'s `sparse` flag, which every caller
of this module is expected to render visibly rather than silently
collapse into the same look as a hypothetical real continuous average.
"""

import os
from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models.client_ip_pattern import (
    ClientIpHourlyStat,
    ClientIpKnown,
    ClientIpSampleRun,
)

DEFAULT_HOURS = 24
MAX_HOURS = 24 * 30  # 30 days, mirrors connection_patterns' own MAX_TREND_HOURS
DEFAULT_TOP_N = 50
OTHER_BUCKET_LABEL = "__other__"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def get_top_n() -> int:
    return _env_int("CLIENT_IP_TOP_N_PER_SERVER", DEFAULT_TOP_N)


def bounded_hours(raw, default: int = DEFAULT_HOURS, maximum: int = MAX_HOURS) -> int:
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        return default
    if hours <= 0:
        return default
    return min(hours, maximum)


def get_sample_coverage(server_id: int, hours: int) -> dict:
    """Run-level coverage for the requested window -- how many samples
    were actually taken, of what outcome, and when the last one was.
    Stage 1 is on-demand only, so `sample_source` is always 'on_demand'
    here; the field is still reported explicitly so the UI/API shape
    does not need to change when Stage 2 background sampling is ever
    added."""
    now = _utcnow()
    window_start = now - timedelta(hours=hours)

    runs = (
        ClientIpSampleRun.query
        .filter(ClientIpSampleRun.server_id == server_id)
        .filter(ClientIpSampleRun.sampled_at >= window_start)
        .with_entities(ClientIpSampleRun.sampled_at, ClientIpSampleRun.status,
                       ClientIpSampleRun.sample_source)
        .all()
    )

    status_counts = {"success_with_ips": 0, "success_empty": 0, "failed": 0, "partial": 0}
    sample_sources = set()
    hours_covered = set()
    last_run_at = None
    last_success_at = None

    for sampled_at, status, sample_source in runs:
        status_counts[status] = status_counts.get(status, 0) + 1
        sample_sources.add(sample_source)
        hours_covered.add(sampled_at.replace(minute=0, second=0, microsecond=0))
        if last_run_at is None or sampled_at > last_run_at:
            last_run_at = sampled_at
        if status in ("success_with_ips", "success_empty") and (
                last_success_at is None or sampled_at > last_success_at):
            last_success_at = sampled_at

    return {
        "window_hours": hours,
        "total_runs": len(runs),
        "status_counts": status_counts,
        # Always true in Stage 1 (no background sampler exists yet) --
        # kept as an explicit flag, not inferred from sample_sources,
        # so a Stage 2 rollout changes this automatically once it exists
        # rather than needing this function's callers to be rewritten.
        "sparse": sample_sources == {"on_demand"} or not sample_sources,
        "sample_sources": sorted(sample_sources),
        "hours_covered": len(hours_covered),
        "hours_in_window": hours,
        "last_run_at": last_run_at.isoformat() if last_run_at else None,
        "last_success_at": last_success_at.isoformat() if last_success_at else None,
        "insufficient_samples": len(runs) == 0,
    }


def _hourly_rows(server_id: int, start: datetime, end: datetime):
    return (
        ClientIpHourlyStat.query
        .filter(ClientIpHourlyStat.server_id == server_id)
        .filter(ClientIpHourlyStat.hour_start >= start)
        .filter(ClientIpHourlyStat.hour_start < end)
        .with_entities(
            ClientIpHourlyStat.client_ip,
            ClientIpHourlyStat.max_observed_connections,
            ClientIpHourlyStat.total_observed_connections,
            ClientIpHourlyStat.sample_count,
        )
        .all()
    )


def _aggregate_by_ip(rows) -> dict:
    agg: dict = {}
    for client_ip, max_conn, total_conn, sample_count in rows:
        entry = agg.setdefault(client_ip, {
            "peak_concurrent": 0, "total_observed": 0, "sample_count": 0,
        })
        entry["peak_concurrent"] = max(entry["peak_concurrent"], max_conn)
        entry["total_observed"] += total_conn
        entry["sample_count"] += sample_count
    return agg


def get_top_ips(server_id: int, hours: int, top_n: int | None = None) -> dict:
    """Ranked, top-N-capped (for display only) client IP activity over
    the requested window, with a period-over-period comparison against
    the immediately preceding window of the same length.

    Minimum sample requirement: an IP's comparison (absolute/percentage
    change) is only computed when BOTH the current and prior windows
    have at least one sample covering it; otherwise `comparable` is
    False and only the raw current-period figures are returned -- never
    a fabricated/misleading percentage.
    """
    if top_n is None:
        top_n = get_top_n()

    now = _utcnow()
    window_end = now
    window_start = now - timedelta(hours=hours)
    prior_start = window_start - timedelta(hours=hours)
    prior_end = window_start

    current = _aggregate_by_ip(_hourly_rows(server_id, window_start, window_end))
    prior = _aggregate_by_ip(_hourly_rows(server_id, prior_start, prior_end))

    min_abs_change = _env_int("CLIENT_IP_MIN_ABSOLUTE_CHANGE", 5)
    min_pct_change = _env_int("CLIENT_IP_MIN_PERCENT_CHANGE", 20)

    entries = []
    for ip, cur in current.items():
        avg_concurrent = (cur["total_observed"] / cur["sample_count"]) if cur["sample_count"] else 0.0
        prior_entry = prior.get(ip)

        comparable = cur["sample_count"] >= 1 and bool(prior_entry) and prior_entry["sample_count"] >= 1
        absolute_change = None
        percent_change = None
        baseline_zero = False
        significant = False

        if comparable:
            absolute_change = cur["total_observed"] - prior_entry["total_observed"]
            if prior_entry["total_observed"] > 0:
                percent_change = round(
                    (absolute_change / prior_entry["total_observed"]) * 100, 1)
                significant = (
                    abs(absolute_change) >= min_abs_change
                    and abs(percent_change) >= min_pct_change
                )
            else:
                # Zero-baseline guard: never divide by zero / report an
                # undefined or infinite percentage.
                baseline_zero = True
                significant = cur["total_observed"] >= min_abs_change

        entries.append({
            "ip": ip,
            "peak_concurrent": cur["peak_concurrent"],
            "avg_concurrent": round(avg_concurrent, 2),
            "total_observed": cur["total_observed"],
            "sample_count": cur["sample_count"],
            "comparable": comparable,
            "absolute_change": absolute_change,
            "percent_change": percent_change,
            "baseline_zero": baseline_zero,
            "significant_change": significant,
        })

    # Stable ranking: peak concurrent descending, IP ascending as the
    # deterministic tiebreak, so which entries land in/out of the top N
    # is reproducible rather than dict/iteration-order-dependent.
    entries.sort(key=lambda e: (-e["peak_concurrent"], e["ip"]))

    top_entries = entries[:top_n]
    overflow_entries = entries[top_n:]

    other_bucket = None
    if overflow_entries:
        other_bucket = {
            "ip": OTHER_BUCKET_LABEL,
            "ip_count": len(overflow_entries),
            "peak_concurrent": max((e["peak_concurrent"] for e in overflow_entries), default=0),
            "total_observed": sum(e["total_observed"] for e in overflow_entries),
            "sample_count": sum(e["sample_count"] for e in overflow_entries),
        }

    return {
        "window_hours": hours,
        "top_n": top_n,
        "ip_count_total": len(entries),
        "top_ips": top_entries,
        "other_bucket": other_bucket,
    }


def get_new_and_disappeared_ips(server_id: int, hours: int,
                                min_disappeared_inactivity_hours: int | None = None) -> dict:
    """New/disappeared IPs for the window, computed ENTIRELY from
    ClientIpKnown -- never from the top-N-capped ClientIpHourlyStat rows
    (see module docstring). An IP that merely fell out of the ranked
    top-N in get_top_ips() is therefore never reported as disappeared
    here, and an IP sampling failure (no run succeeded this window) never
    manufactures a false "disappeared" either, since last_seen_at is only
    ever advanced by a successful sample that actually observed the IP.

    Cold start: if this server has no ClientIpKnown rows with
    first_seen_at before the window, every IP in the window is reported
    under `initial_baseline` instead of `new_ips` -- a server's very
    first-ever sampled period is a baseline, not N simultaneous "new IP"
    findings, mirroring app/services/auth_pattern_detection.py's own
    cold-start guard for KnownSourceIP.
    """
    now = _utcnow()
    window_start = now - timedelta(hours=hours)

    if min_disappeared_inactivity_hours is None:
        # An IP must have been silent for at least 2x the requested
        # window before being called "disappeared" -- dampens flapping
        # from Stage 1's irregular on-demand cadence (see module
        # docstring); a single missed check-in is not a disappearance.
        min_disappeared_inactivity_hours = hours * 2

    known_rows = (
        ClientIpKnown.query
        .filter(ClientIpKnown.server_id == server_id)
        .with_entities(ClientIpKnown.client_ip, ClientIpKnown.first_seen_at,
                       ClientIpKnown.last_seen_at)
        .all()
    )

    prior_known_count = sum(1 for _, first_seen, _ in known_rows if first_seen < window_start)
    is_cold_start = prior_known_count == 0

    new_or_initial = [
        {"ip": ip, "first_seen_at": first_seen.isoformat()}
        for ip, first_seen, _ in known_rows
        if first_seen >= window_start
    ]

    disappeared_cutoff = now - timedelta(hours=min_disappeared_inactivity_hours)
    disappeared = [
        {"ip": ip, "last_seen_at": last_seen.isoformat()}
        for ip, first_seen, last_seen in known_rows
        if first_seen < window_start and last_seen < disappeared_cutoff
    ]

    return {
        "window_hours": hours,
        "is_cold_start": is_cold_start,
        "new_ips": [] if is_cold_start else new_or_initial,
        "initial_baseline_ips": new_or_initial if is_cold_start else [],
        "disappeared_ips": disappeared,
        "disappeared_inactivity_threshold_hours": min_disappeared_inactivity_hours,
    }
