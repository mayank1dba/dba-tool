"""
Phase 6c Batch 1 — derived, rolled-up state over Category B data
(DBA_TOOL-initiated connections to registered customer database servers,
captured since Phase 6b as db_connection.success/db_connection.failure
AuditLog rows). Neither table here stores anything about Category A
(this tool's own login history -- see app/models/auth_pattern.py, never
touched by this module) or Category C (customer-database-native
telemetry, never claimed or captured anywhere in this app).

connection_hourly_stats is the rollup this batch actually computes and
maintains -- see app/services/connection_rollup.py for the full
algorithm. Deliberately simple and INSERT-ONLY: a row, once written,
represents a fully-elapsed hour and is never updated again (every
db_connection.* write for that hour already happened synchronously by
the time the hour closes -- there is no late-arriving data to reconcile
against). Row EXISTENCE is the only "was this hour processed" signal:
a present row with success_count=0 and failure_count=0 means the hour
was rolled up and genuinely saw no connection activity; a MISSING row
means the hour has not been rolled up (or, if older than raw audit
retention, can no longer be reconstructed at all) -- these two states
must never be conflated, which is why no separate "is_complete"/status
flag exists here: row presence already is that flag, and a second,
independent signal could only ever drift out of sync with it.

connection_known_operation_categories is schema-only in this batch --
created additively (safe, unused) for the "new operation category for
this server" detector a later batch will add; nothing in Batch 1 reads
or writes it.

FK policy -- deliberately `ON DELETE CASCADE`, NOT the `SET NULL` that
app/models/audit_log.py and app/models/auth_pattern.py use for their own
user-identity FKs: both tables here are *working baseline/derived state*,
not an audit trail of record. They have no meaning once the Server they
describe is gone, and nothing requires them to survive a server deletion
the way an audit row must survive a user deletion -- this is a
deliberate, different policy from those tables, not an oversight.
"""

from datetime import datetime, timezone

from app.extensions import db


def _utcnow() -> datetime:
    """Same naive-but-correctly-computed-UTC convention as every other
    timestamped model in this app (see app/models/audit_log.py's own
    docstring for why naive-but-UTC, not timezone-aware, is used)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ConnectionHourlyStat(db.Model):
    __tablename__ = "connection_hourly_stats"

    id = db.Column(db.Integer, primary_key=True)

    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"), nullable=False)

    # Floored to the start of the hour it represents (UTC, naive) --
    # e.g. 2026-10-13 14:00:00 covers [14:00:00, 15:00:00). Only ever
    # written for an hour that has FULLY elapsed by the time the rollup
    # job considers it -- see connection_rollup.py's "finalized-hour
    # boundary" for the exact rule. Never the current, still-elapsing
    # hour.
    hour_start = db.Column(db.DateTime, nullable=False)

    success_count = db.Column(db.Integer, nullable=False, default=0)
    failure_count = db.Column(db.Integer, nullable=False, default=0)

    # Observability only (when this row was actually computed) --
    # never read by any detection/baseline logic, which relies solely on
    # hour_start and row existence.
    rolled_up_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        # The real lookup this table serves ("has this server's hour
        # already been rolled up") AND the atomic, database-enforced
        # idempotency guarantee against a concurrent duplicate insert --
        # a second worker/instance racing to roll up the same
        # (server_id, hour_start) gets a real IntegrityError, not just an
        # application-level check-then-insert race window.
        db.UniqueConstraint("server_id", "hour_start", name="uq_connection_hourly_stats_server_hour"),
        # Separate from the composite above: the retention-cleanup step
        # deletes by age ACROSS every server (`WHERE hour_start < cutoff`,
        # no server_id in the predicate), which the composite index
        # (leading with server_id) would not serve efficiently.
        db.Index("ix_connection_hourly_stats_hour_start", "hour_start"),
    )

    def __repr__(self):
        return (f"<ConnectionHourlyStat server={self.server_id} hour={self.hour_start} "
                f"success={self.success_count} failure={self.failure_count}>")


class ConnectionKnownOperationCategory(db.Model):
    """Schema only in Batch 1 -- reserved for a later batch's "new
    operation category for this server" detector (direct structural port
    of auth_pattern.py's KnownSourceIP pattern, applied to Category B).
    Nothing in this batch reads or writes this table."""
    __tablename__ = "connection_known_operation_categories"

    id = db.Column(db.Integer, primary_key=True)

    server_id = db.Column(
        db.Integer, db.ForeignKey("servers.id", ondelete="CASCADE"), nullable=False)
    operation_category = db.Column(db.String(100), nullable=False)

    first_seen = db.Column(db.DateTime, nullable=False, default=_utcnow)
    last_seen = db.Column(db.DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_id", "operation_category",
                            name="uq_connection_known_op_categories_server_category"),
    )

    def __repr__(self):
        return f"<ConnectionKnownOperationCategory server={self.server_id} category={self.operation_category!r}>"
