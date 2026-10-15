"""
Audit Logging — Phase 1 data model.

See app/services/audit_events.py for the recognized event_type catalog
(grouped into three reliability tiers) and app/services/audit_service.py
for the only code that should ever construct a row here.

Deliberately NOT given a UNIQUE(correlation_id, event_type) constraint:
multiple legitimate events of the same event_type can occur within one
correlation_id (e.g. a bulk-kill action may in principle record one row
per affected thread), so correlation_id is a grouping key, never a
dedup key. Each row's own event_id is the canonical unique identifier
for that single event.

actor_user_id uses ON DELETE SET NULL (not RESTRICT, and not a plain
no-action default): deleting a ToolUser must never be blocked by their
own audit history existing (RESTRICT would do that — the same way
tool_users.role_id's own FK already blocks deleting an in-use Role, by
design, for roles; audit rows are a different case, since blocking a
user deletion because of their audit trail would be a real operational
problem, not a safety feature), and the row itself must never be
deleted either. SET NULL satisfies both: the FK clears, the row and its
denormalized actor_username snapshot survive untouched, so "who did
this" remains readable from actor_username even after the ToolUser row
is gone. Verified via direct DDL inspection to compile correctly as
"ON DELETE SET NULL" on both Postgres and SQLite — note SQLite does not
enforce foreign keys at all unless "PRAGMA foreign_keys=ON" is set
(this app never sets it), so this behavior is only actually exercised
against the real Postgres database, not the SQLite test backend; the
test suite can only confirm the DDL compiles correctly, not that the
cascade fires.

Timestamps are stored as naive UTC (datetime.now(timezone.utc), tzinfo
stripped before storage), matching every other model in this app
(ToolUser.created_at/last_login etc. all use the equivalent
datetime.utcnow()) rather than a timezone-aware column type
(DateTime(timezone=True)). Deliberately not timezone-aware at the
column-type level: empirically verified that SQLAlchemy's sqlite
dialect silently drops tzinfo on read-back for a DateTime(timezone=True)
column (confirmed via direct test against an in-memory SQLite engine),
while Postgres preserves it correctly — using that type would make the
test suite and production backend disagree about whether timestamps
come back aware or naive, exactly the kind of cross-backend
inconsistency this app already avoids elsewhere (e.g. JSON-as-Text
instead of JSONB, chosen for the same reason). Storing a
consistently-naive-but-correctly-computed-UTC value sidesteps that
inconsistency while still never being ambiguous about which timezone
it represents.
"""

from datetime import datetime, timezone

from app.extensions import db


def _utcnow() -> datetime:
    """datetime.now(timezone.utc) with tzinfo stripped before storage —
    see module docstring's "Timestamps" section for why this, not a
    timezone-aware column type, and not the now-soft-deprecated
    datetime.utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    # Integer (not BigInteger): SQLAlchemy only aliases a plain Integer
    # primary key to SQLite's own auto-incrementing ROWID — a BigInteger
    # PK silently fails to auto-populate on SQLite (this app's test
    # backend), while working fine on the real Postgres/MySQL deployment
    # targets (BIGSERIAL). Using Integer avoids that split behavior
    # entirely, and this table is never meant to grow unbounded anyway —
    # it has an active retention/cleanup policy (Phase 5), unlike a
    # table designed to retain every row forever.
    id = db.Column(db.Integer, primary_key=True)

    # The canonical unique identifier for this one event (a fresh uuid4
    # per row, set by audit_service.py) — distinct from `id`, which is
    # just this table's own auto-increment ordering key. unique=True
    # alone is sufficient (Postgres/MySQL/SQLite all back a unique
    # constraint with an index automatically) — no separate index=True,
    # which would just be a second, redundant index on the same column.
    event_id = db.Column(db.String(36), unique=True, nullable=False)

    # Groups every event produced by one originating HTTP request or one
    # scheduled-job run. NOT a dedup key — see module docstring.
    correlation_id = db.Column(db.String(36), nullable=False, index=True)

    timestamp = db.Column(db.DateTime, nullable=False, default=_utcnow, index=True)

    # Nullable + denormalized username snapshot + ON DELETE SET NULL:
    # see module docstring.
    actor_user_id = db.Column(
        db.Integer, db.ForeignKey("tool_users.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_username = db.Column(db.String(80), nullable=True)

    # request.remote_addr — the app's own direct view of the connecting
    # peer. NOT corrected for any reverse proxy (no ProxyFix configured
    # in this app today — see app/__init__.py's docstring) so this may
    # show a proxy's own address rather than the real client in a
    # proxied deployment.
    source_ip = db.Column(db.String(45), nullable=True)
    # The raw X-Forwarded-For header value, if present — stored
    # separately and explicitly UNTRUSTED (client-supplied, spoofable)
    # rather than merged into source_ip. For operator review only.
    forwarded_for = db.Column(db.String(255), nullable=True)

    # No standalone index=True here: ix_audit_logs_event_type_timestamp
    # below already serves a pure event_type-equality lookup via
    # leftmost-prefix matching, so a second single-column index would
    # just be redundant write overhead.
    event_type = db.Column(db.String(60), nullable=False)
    # "security_critical" | "administrative" | "operational" — see
    # app/services/audit_events.py::tier_for_event(). Denormalized onto
    # the row (not re-derived from event_type at query time) so a future
    # change to an event_type's tier classification never silently
    # reclassifies historical rows.
    event_tier = db.Column(db.String(20), nullable=False)

    target_type = db.Column(db.String(50), nullable=True)   # e.g. "Server", "Project", "ToolUser", "Role"
    target_id = db.Column(db.String(100), nullable=True)    # stringified — not every target is an int PK
    target_label = db.Column(db.String(200), nullable=True)  # denormalized human-readable name snapshot

    outcome = db.Column(db.String(20), nullable=False)  # "success" | "failure" | "denied"

    # Stringified JSON, same "JSON-in-a-Text-column" convention already
    # used by app/models/load_test_run.py (portable across this app's
    # supported MySQL/PostgreSQL backends without a dialect-specific
    # JSON/JSONB column type). Built exclusively by
    # audit_service.py::_build_detail() from a per-event_type allowlist —
    # never a raw request body or an unfiltered dict.
    detail = db.Column(db.Text, nullable=True)

    # Full indexing rationale (verified via direct DDL inspection, not
    # just declared and assumed correct):
    #   event_id       — unique=True above already indexes it; no
    #                    separate entry needed here.
    #   correlation_id — standalone index=True above; nothing else
    #                    starts with this column, so it needs its own.
    #   timestamp      — standalone index=True above, for a pure
    #                    date-range scan across every event (e.g. the
    #                    Phase 5 retention-cleanup "WHERE timestamp <
    #                    cutoff" query) — none of the three composites
    #                    below have timestamp as their LEFTMOST column,
    #                    so none of them would serve that query.
    #   actor_user_id  — standalone index=True above (common practice
    #                    for an FK column regardless of composite
    #                    coverage) PLUS the composite below, for
    #                    "this actor's history, most recent first."
    #   event_type     — no standalone index (removed — would be
    #                    redundant with the composite below's leftmost
    #                    column); composite below serves both
    #                    "this event_type" alone and "this event_type
    #                    in this time range."
    #   event_tier     — no standalone index; only ever queried either
    #                    alone (rare — "all security-critical events,"
    #                    served by the composite's leftmost column) or
    #                    combined with a time range (the composite).
    __table_args__ = (
        db.Index("ix_audit_logs_actor_timestamp", "actor_user_id", "timestamp"),
        db.Index("ix_audit_logs_event_type_timestamp", "event_type", "timestamp"),
        db.Index("ix_audit_logs_tier_timestamp", "event_tier", "timestamp"),
    )

    def __repr__(self):
        return f"<AuditLog {self.event_id} {self.event_type} actor={self.actor_username!r}>"
