"""
Client IP Connection Analysis — Stage 1 (on-demand snapshot history only;
Stage 2 background sampling is explicitly NOT implemented or activated by
this change set — see docs/PHASE_6C_CONNECTION_PATTERNS.md's Client IP
Connection Analysis design notes for the full two-stage plan).

Four tables, each with a distinct, deliberately separated job — folding
them into fewer tables was considered and rejected during design review
because it kept reintroducing the exact bug this split exists to prevent
(an IP excluded from a capped top-N ranking being misread as
"disconnected"):

  ClientIpSampleRun — one row per attempt to read a server's live client
    connection list (successful-with-IPs / successful-empty / failed /
    partial). This is the only place "was a sample even taken" is
    answered — there is no separate "no_sample" status, since the
    absence of a row for an expected period already means that,
    following the exact same "row existence is the signal, not a
    redundant flag" convention app/models/connection_pattern.py's
    ConnectionHourlyStat already established for Category B.

  ClientIpConnectionSample — raw, UNCAPPED per-IP counts for one single
    snapshot (one row per distinct client IP observed in that sample,
    linked back to its ClientIpSampleRun). Short retention (7 days) —
    this is the drill-down/debug layer, not what any trend query reads.

  ClientIpHourlyStat — hourly aggregate per (server, hour, client_ip),
    UNCAPPED at write time (every distinct IP seen in that hour gets its
    own row here; the earlier design draft's write-time top-N capping
    was dropped in favor of applying the cap only at query/display time
    in app/services/client_ip_query.py — this means the cap can never
    cause data loss or a false "disappeared" classification, which is a
    stronger guarantee than trying to get write-time capping logic
    exactly right). Longer retention (45 days) for trend queries.

  ClientIpKnown — one row per (server, client_ip) ever observed, holding
    only first_seen_at/last_seen_at. This, not ClientIpHourlyStat, is the
    sole source of truth for "new IP" / "disappeared IP" detection —
    direct structural port of app/models/auth_pattern.py's KnownSourceIP
    cold-start pattern, applied to a different dimension (client IP
    rather than DBA login source IP). Deliberately NEVER pruned by the
    normal time-based retention sweep (it tracks lifetime history, not a
    rolling window) and NEVER top-N capped — an IP that drops out of the
    ranked top-50 display still updates last_seen_at here every time, so
    it is never misclassified as disconnected.

FK policy on all four: `ON DELETE CASCADE` against servers.id — same
deliberate choice ConnectionHourlyStat/ConnectionKnownOperationCategory
already made (this is working/derived state describing a Server, not an
audit trail of record; it has no meaning once that Server is gone), not
the SET NULL policy AuditLog/KnownSourceIP use for their own user-identity
FKs.
"""

from datetime import datetime, timezone

from app.extensions import db


def _utcnow() -> datetime:
    """Same naive-but-correctly-computed-UTC convention as every other
    timestamped model in this app."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


SAMPLE_STATUSES = ("success_with_ips", "success_empty", "failed", "partial")
SAMPLE_SOURCES = ("on_demand", "background")


class ClientIpSampleRun(db.Model):
    __tablename__ = "client_ip_sample_runs"

    id = db.Column(db.Integer, primary_key=True)

    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False, index=True)

    sampled_at = db.Column(db.DateTime, nullable=False, default=_utcnow, index=True)
    # Floored to the start of the hour this run belongs to -- same
    # "never the current, still-elapsing hour" convention is NOT required
    # here (Stage 1 runs are on-demand, not a finalized-hour rollup job),
    # but the column itself uses the identical floor-to-hour convention
    # so it joins cleanly against ClientIpHourlyStat.hour_start.
    hour_start = db.Column(db.DateTime, nullable=False, index=True)

    engine = db.Column(db.String(20), nullable=False)
    # 'on_demand' for every Stage 1 run; 'background' is reserved for
    # Stage 2, which this change set does not implement.
    sample_source = db.Column(db.String(20), nullable=False, default="on_demand")

    status = db.Column(db.String(20), nullable=False)  # one of SAMPLE_STATUSES

    ip_count = db.Column(db.Integer, nullable=False, default=0)
    total_observed_connections = db.Column(db.Integer, nullable=False, default=0)

    # Coarse, safe category only -- never a raw driver exception message,
    # same discipline as app/services/db_connection_audit.py's
    # _classify_error(). Null on success.
    error_category = db.Column(db.String(50), nullable=True)

    duration_ms = db.Column(db.Integer, nullable=True)
    app_instance = db.Column(db.String(255), nullable=True)

    # Provenance only (which ToolUser's page view triggered this) --
    # never read by any detection/aggregation logic. Null for a
    # background-sourced run (none exist yet in Stage 1).
    triggered_by_user_id = db.Column(
        db.Integer, db.ForeignKey("tool_users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        db.Index("ix_client_ip_sample_runs_server_hour", "server_id", "hour_start"),
    )

    def __repr__(self):
        return (f"<ClientIpSampleRun server={self.server_id} sampled_at={self.sampled_at} "
                f"status={self.status}>")


class ClientIpConnectionSample(db.Model):
    __tablename__ = "client_ip_connection_samples"

    id = db.Column(db.Integer, primary_key=True)

    run_id = db.Column(
        db.Integer, db.ForeignKey("client_ip_sample_runs.id", ondelete="CASCADE"),
        nullable=False, index=True)
    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False, index=True)

    # No column-level index=True here -- the explicit, named
    # ix_client_ip_connection_samples_sampled_at index below already
    # covers this column; adding both would declare the same index
    # twice under colliding names.
    sampled_at = db.Column(db.DateTime, nullable=False)
    hour_start = db.Column(db.DateTime, nullable=False)

    client_ip = db.Column(db.String(45), nullable=False)  # IPv4 or IPv6, port already stripped
    observed_connections = db.Column(db.Integer, nullable=False, default=1)

    __table_args__ = (
        # Protects against a genuine duplicate write (e.g. a retried
        # request landing on the exact same wall-clock microsecond is
        # astronomically unlikely, but this is the same database-enforced
        # idempotency guarantee ConnectionHourlyStat's own unique
        # constraint gives Category B) -- the persistence layer catches
        # and swallows the resulting IntegrityError rather than ever
        # surfacing it to the caller.
        db.UniqueConstraint(
            "server_id", "sampled_at", "client_ip",
            name="uq_client_ip_connection_samples_server_sampled_ip"),
        # Retention cleanup deletes by age across every server
        # (`WHERE sampled_at < cutoff`), same rationale as
        # ConnectionHourlyStat's own hour_start-only index.
        db.Index("ix_client_ip_connection_samples_sampled_at", "sampled_at"),
        db.Index("ix_client_ip_connection_samples_server_hour", "server_id", "hour_start"),
    )

    def __repr__(self):
        return (f"<ClientIpConnectionSample server={self.server_id} ip={self.client_ip} "
                f"sampled_at={self.sampled_at}>")


class ClientIpHourlyStat(db.Model):
    __tablename__ = "client_ip_hourly_stats"

    id = db.Column(db.Integer, primary_key=True)

    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False, index=True)

    hour_start = db.Column(db.DateTime, nullable=False)
    client_ip = db.Column(db.String(45), nullable=False)

    max_observed_connections = db.Column(db.Integer, nullable=False, default=0)
    # Sum + count, not a stored average -- average is derived at read
    # time (total / sample_count) so every new sample within the hour is
    # a single cheap incremental update, never a read-modify-write of a
    # pre-computed average.
    total_observed_connections = db.Column(db.Integer, nullable=False, default=0)
    sample_count = db.Column(db.Integer, nullable=False, default=0)

    rolled_up_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        db.UniqueConstraint(
            "server_id", "hour_start", "client_ip",
            name="uq_client_ip_hourly_stats_server_hour_ip"),
        db.Index("ix_client_ip_hourly_stats_server_hour", "server_id", "hour_start"),
        db.Index("ix_client_ip_hourly_stats_hour_start", "hour_start"),
    )

    def __repr__(self):
        return (f"<ClientIpHourlyStat server={self.server_id} hour={self.hour_start} "
                f"ip={self.client_ip} max={self.max_observed_connections}>")


class ClientIpKnown(db.Model):
    """Long-lived, never-capped, never-time-retention-pruned record of
    every distinct client IP ever observed for a server. The sole source
    of truth for new-IP and disappeared-IP detection -- see this module's
    own docstring for why ClientIpHourlyStat (capped for display) must
    never be used for that instead."""
    __tablename__ = "client_ip_known"

    id = db.Column(db.Integer, primary_key=True)

    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False, index=True)
    client_ip = db.Column(db.String(45), nullable=False)

    first_seen_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        db.UniqueConstraint(
            "server_id", "client_ip", name="uq_client_ip_known_server_ip"),
    )

    def __repr__(self):
        return (f"<ClientIpKnown server={self.server_id} ip={self.client_ip} "
                f"last_seen={self.last_seen_at}>")
