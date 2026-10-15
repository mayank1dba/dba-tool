"""
Phase 6a — authentication pattern detection over Category A data ONLY
(DBA_TOOL's own login/logout/failure history, already captured since
Phase 2 as auth.login.success/auth.login.failure AuditLog rows). This
module never touches a customer database, never opens a connection to a
monitored Server, and never reads/writes anything about a DBA_TOOL ->
customer-DB connection (that is Category B, explicitly NOT built yet --
see the Phase 6 design report). Everything here is named auth_pattern.*
(module, table, event types, env vars) specifically so it can never be
confused with a future Category B "connection_pattern.*" detector.

Two detectors, both read-only against auth.login.* AuditLog rows:

  new-source-IP — for each auth.login.success event in the lookback
    window, checks app.models.auth_pattern.KnownSourceIP for whether
    (actor_username, source_ip) has been seen before. A user's very
    FIRST known IP ever is never alerted on (cold start -- there is no
    baseline yet to call anything "unusual" against); every subsequent
    genuinely new IP is. The KnownSourceIP row itself is both the
    baseline state AND the dedup mechanism: once an IP is recorded
    known, it is structurally impossible to alert on it again -- no
    separate "already alerted" check is needed for this detector, unlike
    repeated-failures below.

    KNOWN BLIND SPOT (by design, not a bug): a user's first-ever login
    is never flagged no matter what IP it comes from -- there is no
    baseline to compare a cold start against, so an attacker who
    compromises credentials and logs in from a brand-new account (or
    before this feature ever recorded anything for an existing one) gets
    exactly one free, unflagged login. This is the standard, unavoidable
    cost of cold-start protection (the alternative -- alerting on every
    single login until some arbitrary sample size is reached -- would
    make the very first week of this feature's life pure noise). Mitigate
    at the account-provisioning layer (e.g. requiring MFA or an
    out-of-band confirmation on a brand-new account's first login) if
    this blind spot matters for a given deployment; not something a
    later login-history detector can retroactively close.

    IP NORMALIZATION: both detectors normalize source_ip through
    _normalize_ip() (Python's ipaddress module) before using it as a
    comparison/storage key -- IPv6 has multiple equally-valid textual
    forms for the same address (e.g. compressed vs. expanded,
    IPv4-mapped "::ffff:192.0.2.1" vs plain "192.0.2.1"), and without
    normalization the same physical client could be miscounted as a
    "new" IP on every request. AuditLog.source_ip itself is left exactly
    as Phase 2 originally captured it (request.remote_addr, unmodified)
    -- normalization happens only here, at read time, never retroactively
    rewriting existing audit history.

  repeated-auth-failures — groups auth.login.failure events by
    source_ip (NOT by username: a failed login's actor_user_id/username
    are always NULL by design, per Phase 2's anti-enumeration
    requirement -- the submitted username only ever lives inside that
    event's own allowlisted `detail` blob, never as a queryable column;
    grouping by source_ip is also the more actionable brute-force signal
    anyway) within a configurable time window, and alerts once a
    configurable absolute threshold is crossed within that window.

Idempotency (per the explicit correction that "advisory locks alone are
insufficient to prevent duplicate alerts" -- a lock only ever prevents
two RUNS from overlapping, never a single condition from being detected
again on a LATER, non-overlapping run): every alert's AuditLog row
carries a deterministic fingerprint in `target_id` --
  new_source_ip:        sha256("new_source_ip", actor_username, source_ip)
  repeated_failures:    sha256("repeated_failures", source_ip, window_bucket_start_iso)
-- and a fingerprint already present in audit_logs is never re-inserted.
For new-source-IP this is pure defense-in-depth (the KnownSourceIP
uniqueness constraint already prevents it structurally); for
repeated-failures it is the ONLY thing preventing the same ongoing spike
from re-alerting every time this job runs within the same window bucket
-- see _window_bucket_start()'s own docstring for why that bucketing,
not a separate "cooldown timer," is what makes this one idempotent.

Cross-process/cross-instance safety: a PostgreSQL SESSION-level advisory
lock (a second, distinct, reserved key -- never the same one Phase 5's
audit-retention cleanup uses) serializes this job across every gunicorn
worker, and -- because pg_advisory_lock is a property of the database
cluster, not of any one host or process group -- across any number of
SEPARATE application instances pointed at the same inventory database
too, not just this one host's workers. Skipped entirely on SQLite (no
advisory-lock concept), exactly like Phase 5's job.
"""

import hashlib
import ipaddress
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.extensions import db
from app.models.audit_log import AuditLog
from app.models.auth_pattern import KnownSourceIP

logger = logging.getLogger(__name__)

# Arbitrary, fixed 63-bit signed int reserved exclusively for this job's
# advisory lock. Deliberately different from
# app.services.audit_retention.AUDIT_CLEANUP_ADVISORY_LOCK_KEY -- two
# unrelated jobs must never serialize against each other by accident.
AUTH_PATTERN_ADVISORY_LOCK_KEY = 72_154_602

DEFAULT_LOOKBACK_MINUTES = 1440          # 24h -- bounds query cost, tolerates a missed run
DEFAULT_FAILURE_WINDOW_MINUTES = 15
DEFAULT_FAILURE_THRESHOLD = 5            # absolute floor -- see module docstring
DEFAULT_KNOWN_IP_RETENTION_DAYS = 365


class AuthPatternConfigError(ValueError):
    """Same fail-closed contract as
    app.services.audit_retention.AuditRetentionConfigError: an invalid
    value aborts the ENTIRE run, never falls back to a default."""


def _validated_positive_int(raw, var_name: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise AuthPatternConfigError(f"{var_name}={raw!r} is not a valid integer.")
    if value <= 0:
        raise AuthPatternConfigError(f"{var_name}={raw!r} must be a positive integer (got {value}).")
    return value


def _env_int(os_environ, var_name: str, default: int) -> int:
    raw = os_environ.get(var_name)
    if raw is None:
        return default
    return _validated_positive_int(raw, var_name)


def get_detection_config() -> dict:
    """Reads and validates every env var fresh on each call (never
    cached) -- same reasoning as audit_retention.get_retention_config()."""
    import os
    return {
        "lookback_minutes": _env_int(os.environ, "AUTH_PATTERN_LOOKBACK_MINUTES", DEFAULT_LOOKBACK_MINUTES),
        "failure_window_minutes": _env_int(
            os.environ, "AUTH_PATTERN_FAILURE_WINDOW_MINUTES", DEFAULT_FAILURE_WINDOW_MINUTES),
        "failure_threshold": _env_int(
            os.environ, "AUTH_PATTERN_FAILURE_THRESHOLD", DEFAULT_FAILURE_THRESHOLD),
        "known_ip_retention_days": _env_int(
            os.environ, "AUTH_KNOWN_IP_RETENTION_DAYS", DEFAULT_KNOWN_IP_RETENTION_DAYS),
    }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _normalize_ip(raw: str | None) -> str | None:
    """Canonicalizes an IPv4/IPv6 address string so equivalent textual
    forms of the same address (compressed vs. expanded IPv6,
    IPv4-mapped-IPv6 vs. plain IPv4) always compare equal -- see the
    module docstring's "IP NORMALIZATION" note. Falls back to the raw,
    unmodified string for anything that doesn't parse as an address
    (never raises -- a malformed/unexpected value here must never crash
    the detection job over a formatting quirk)."""
    if not raw:
        return raw
    try:
        parsed = ipaddress.ip_address(raw.strip())
    except ValueError:
        return raw
    # IPv4-mapped IPv6 (e.g. "::ffff:192.0.2.1") needs an explicit
    # unwrap -- .compressed alone does NOT fold it to match plain IPv4
    # "192.0.2.1" (verified: they stay textually different otherwise).
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return str(parsed.ipv4_mapped)
    return parsed.compressed


def _fingerprint(*parts: str) -> str:
    """Deterministic, stable across runs/processes -- sha256 of the
    exact rule+scope+window identity, truncated to fit target_id's
    String(100). Never derived from anything time-varying except the
    caller-supplied, already-bucketed window boundary."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:64]


def _window_bucket_start(now: datetime, window_minutes: int) -> datetime:
    """Floors `now` down to the start of its window_minutes-sized bucket
    since midnight -- e.g. window=15 maps 10:07 and 10:14 to the SAME
    10:00 bucket, but 10:16 to a new 10:15 bucket. This bucketing IS the
    cooldown: every run within the same bucket computes the identical
    fingerprint for an ongoing spike and therefore never re-alerts for
    it; the NEXT bucket gets a fresh chance to alert if failures
    continue, so a persistent attack is never silenced forever either."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes_since_midnight = (now - midnight).total_seconds() / 60
    bucket_index = int(minutes_since_midnight // window_minutes)
    return midnight + timedelta(minutes=bucket_index * window_minutes)


def _alert_already_recorded(event_type: str, fingerprint: str) -> bool:
    return AuditLog.query.filter_by(event_type=event_type, target_id=fingerprint).first() is not None


def _detect_new_source_ips(cutoff: datetime, run_correlation_id: str, dry_run: bool) -> dict:
    logins = (AuditLog.query
             .filter(AuditLog.event_type == "auth.login.success")
             .filter(AuditLog.timestamp >= cutoff)
             .filter(AuditLog.source_ip.isnot(None))
             .order_by(AuditLog.timestamp.asc())
             .all())

    checked = 0
    new_ips_recorded = 0
    alerts_fired = 0
    for login in logins:
        username = login.actor_username
        ip = _normalize_ip(login.source_ip)
        if not username or not ip:
            continue
        checked += 1

        existing = KnownSourceIP.query.filter_by(actor_username=username, source_ip=ip).first()
        if existing is not None:
            if not dry_run:
                existing.last_seen = _utcnow()
                db.session.commit()
            continue

        prior_count = KnownSourceIP.query.filter_by(actor_username=username).count()
        is_cold_start = prior_count == 0

        if dry_run:
            new_ips_recorded += 1
            if not is_cold_start:
                alerts_fired += 1
            continue

        db.session.add(KnownSourceIP(
            actor_user_id=login.actor_user_id, actor_username=username, source_ip=ip,
        ))
        new_ips_recorded += 1

        if not is_cold_start:
            fingerprint = _fingerprint("new_source_ip", username, ip)
            if not _alert_already_recorded("auth_pattern.new_source_ip", fingerprint):
                from app.services.audit_service import record_security_critical_event
                record_security_critical_event(
                    "auth_pattern.new_source_ip", "success",
                    actor_user_id=None, actor_username="system:auth_pattern_detection",
                    target_type="ToolUser", target_id=fingerprint, target_label=username,
                    correlation_id=run_correlation_id,
                    detail_fields={"source_ip": ip, "prior_known_ip_count": prior_count},
                )
                alerts_fired += 1
        db.session.commit()

    return {"logins_checked": checked, "new_ips_recorded": new_ips_recorded, "alerts_fired": alerts_fired}


def _detect_repeated_failures(window_minutes: int, threshold: int,
                              run_correlation_id: str, dry_run: bool) -> dict:
    """Counts failures within its OWN window_minutes-sized lookback --
    deliberately NOT the caller's (much longer) new-source-IP lookback
    window, which serves a different purpose (tolerating a missed
    scheduler run, not bounding what counts as "repeated"). Confusing
    the two was a real defect caught in review: using the long lookback
    here meant failures from hours ago could count toward a "repeated in
    15 minutes" alert, which is what window_minutes is supposed to
    prevent."""
    now = _utcnow()
    failure_cutoff = now - timedelta(minutes=window_minutes)
    failures = (AuditLog.query
               .filter(AuditLog.event_type == "auth.login.failure")
               .filter(AuditLog.timestamp >= failure_cutoff)
               .filter(AuditLog.source_ip.isnot(None))
               .all())

    by_ip: dict[str, int] = {}
    for row in failures:
        ip = _normalize_ip(row.source_ip)
        if not ip:
            continue
        by_ip[ip] = by_ip.get(ip, 0) + 1

    bucket_start = _window_bucket_start(now, window_minutes)
    alerts_fired = 0
    ips_over_threshold = 0
    for ip, count in by_ip.items():
        if count < threshold:
            continue
        ips_over_threshold += 1
        fingerprint = _fingerprint("repeated_failures", ip, bucket_start.isoformat())
        if dry_run:
            if not _alert_already_recorded("auth_pattern.repeated_failures", fingerprint):
                alerts_fired += 1
            continue
        if _alert_already_recorded("auth_pattern.repeated_failures", fingerprint):
            continue
        from app.services.audit_service import record_standalone_security_event
        record_standalone_security_event(
            "auth_pattern.repeated_failures", "success",
            actor_user_id=None, actor_username="system:auth_pattern_detection",
            target_type=None, target_id=fingerprint, target_label=ip,
            correlation_id=run_correlation_id,
            detail_fields={"source_ip": ip, "failure_count": count, "window_minutes": window_minutes},
        )
        alerts_fired += 1

    return {"ips_with_failures": len(by_ip), "ips_over_threshold": ips_over_threshold,
            "alerts_fired": alerts_fired, "window_bucket_start": bucket_start.isoformat()}


def _purge_stale_known_ips(retention_days: int, dry_run: bool) -> int:
    cutoff = _utcnow() - timedelta(days=retention_days)
    query = KnownSourceIP.query.filter(KnownSourceIP.last_seen < cutoff)
    if dry_run:
        return query.count()
    count = query.count()
    if count:
        query.delete(synchronize_session=False)
        db.session.commit()
    return count


def _is_postgres(engine) -> bool:
    return engine.dialect.name == "postgresql"


def _try_acquire_lock(conn) -> bool:
    acquired = bool(conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": AUTH_PATTERN_ADVISORY_LOCK_KEY},
    ).scalar())
    conn.commit()  # close out the autobegun transaction -- see audit_retention.py's identical note
    return acquired


def _release_lock(conn) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": AUTH_PATTERN_ADVISORY_LOCK_KEY})
    conn.commit()


def run_auth_pattern_detection(app, dry_run: bool = False) -> dict:
    """The one entry point, for both the scheduled job and manual/dry-run
    invocation. Always returns a summary dict, never raises. Pushes its
    own app context only if one isn't already active -- see
    audit_retention.run_audit_log_cleanup's identical docstring note for
    exactly why unconditional `with app.app_context():` would be wrong."""
    import flask
    pushed_context = None
    if not flask.has_app_context():
        pushed_context = app.app_context()
        pushed_context.push()
    try:
        return _run_detection(dry_run)
    finally:
        if pushed_context is not None:
            pushed_context.pop()


def _run_detection(dry_run: bool) -> dict:
    try:
        config = get_detection_config()
    except AuthPatternConfigError as exc:
        logger.error(
            "Auth pattern detection aborted: invalid configuration (%s). "
            "No detection was run.", exc,
        )
        return {"ok": False, "dry_run": dry_run, "error": str(exc), "aborted_reason": "invalid_config"}

    engine = db.engine
    is_postgres = _is_postgres(engine)
    start = time.monotonic()

    lock_conn = None
    lock_acquired = False
    try:
        if not dry_run and is_postgres:
            lock_conn = engine.connect()
            lock_acquired = _try_acquire_lock(lock_conn)
            if not lock_acquired:
                logger.info(
                    "Auth pattern detection skipped: another worker/instance "
                    "already holds the advisory lock (key=%s).",
                    AUTH_PATTERN_ADVISORY_LOCK_KEY,
                )
                return {"ok": True, "dry_run": dry_run, "skipped": True, "reason": "lock_held_elsewhere"}

        from app.services.audit_service import new_correlation_id
        run_correlation_id = new_correlation_id()

        now = _utcnow()
        lookback_cutoff = now - timedelta(minutes=config["lookback_minutes"])

        new_ip_result = _detect_new_source_ips(lookback_cutoff, run_correlation_id, dry_run)
        failure_result = _detect_repeated_failures(
            config["failure_window_minutes"], config["failure_threshold"],
            run_correlation_id, dry_run,
        )
        purged = _purge_stale_known_ips(config["known_ip_retention_days"], dry_run)

        duration = round(time.monotonic() - start, 3)
        logger.info(
            "Auth pattern detection finished in %.3fs (dry_run=%s): "
            "new_ip=%s repeated_failures=%s known_ips_purged=%s",
            duration, dry_run, new_ip_result, failure_result, purged,
        )
        return {
            "ok": True, "dry_run": dry_run, "duration_seconds": duration,
            "correlation_id": run_correlation_id,
            "new_source_ip": new_ip_result,
            "repeated_failures": failure_result,
            "known_ips_purged": purged,
        }
    except Exception as exc:  # noqa: BLE001 — never let a maintenance job crash a worker
        logger.error("Auth pattern detection failed: %s", exc, exc_info=True)
        return {"ok": False, "dry_run": dry_run, "error": str(exc)}
    finally:
        if lock_acquired:
            try:
                _release_lock(lock_conn)
            except Exception:  # noqa: BLE001
                logger.error(
                    "Auth pattern detection: failed to release advisory lock (key=%s) -- "
                    "it will be released when this connection closes.",
                    AUTH_PATTERN_ADVISORY_LOCK_KEY, exc_info=True,
                )
        if lock_conn is not None:
            lock_conn.close()
