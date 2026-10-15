"""
Phase 6a — DBA_TOOL authentication pattern detection ("Category A" only:
this tool's OWN login history, never a customer database connection).

Deliberately named auth_pattern.* throughout (model, table, event types,
env vars) -- never connection_pattern.* -- so a future Phase 6b/6c
detector built on top of Category B (DBA_TOOL -> customer-DB connection)
data can never be confused with this one, structurally, by name alone.
See app/services/auth_pattern_detection.py for the detection logic that
reads/writes this table; this module is schema only.

KnownSourceIP is the "have we ever seen this (user, IP) pair before"
lookup backing new-source-IP detection. It is NOT audit history (it is
mutable -- last_seen updates in place) and is NOT part of audit_logs,
by design: an audit row is immutable and append-only, this is current
derived state that ages and gets purged on its own, much shorter-lived
retention schedule (see AUTH_KNOWN_IP_RETENTION_DAYS in
auth_pattern_detection.py), independent of AuditLog's own 15/180-day
tiers.

actor_user_id uses ON DELETE SET NULL, same reasoning as
AuditLog.actor_user_id (app/models/audit_log.py's own docstring):
deleting a ToolUser must never be blocked by their own known-IP history,
and actor_username is denormalized so "whose IP was this" stays readable
even after the ToolUser row is gone -- though a row with a NULL
actor_user_id is inert for detection purposes going forward (there is no
user left to log in again), it is kept rather than cascade-deleted so a
re-created account with the same username doesn't silently inherit a
stranger's old "known" IPs.
"""

from datetime import datetime, timezone

from app.extensions import db


def _utcnow() -> datetime:
    """Same naive-but-correctly-computed-UTC convention as
    app/models/audit_log.py -- see that module's docstring for why."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class KnownSourceIP(db.Model):
    __tablename__ = "auth_known_source_ips"

    id = db.Column(db.Integer, primary_key=True)

    actor_user_id = db.Column(
        db.Integer, db.ForeignKey("tool_users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Always populated at insert time (a successful login always has a
    # real user) -- the durable identity key this table is actually
    # keyed on, since actor_user_id can go NULL later.
    actor_username = db.Column(db.String(80), nullable=False)

    source_ip = db.Column(db.String(45), nullable=False)

    first_seen = db.Column(db.DateTime, nullable=False, default=_utcnow)
    last_seen = db.Column(db.DateTime, nullable=False, default=_utcnow, index=True)

    __table_args__ = (
        # The real lookup this table serves: "does (this user, this IP)
        # already exist." Postgres/MySQL/SQLite all back a unique
        # constraint with an index automatically, so this single
        # constraint also IS the index that query needs -- no separate
        # index=True on either column alone.
        db.UniqueConstraint("actor_username", "source_ip", name="uq_auth_known_source_ips_user_ip"),
    )

    def __repr__(self):
        return f"<KnownSourceIP {self.actor_username!r} {self.source_ip} last_seen={self.last_seen}>"
