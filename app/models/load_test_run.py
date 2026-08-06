"""
LoadTestRun model.

One row per Index Impact Test — a full before/after load-test comparison
of one candidate index against a target table/collection, on a dedicated
LoadTestServer (see app/models/load_test_server.py). Persists the entire
run configuration (so a run is reproducible from this row alone) plus its
results, so history/reporting never depends on anything still being in
memory — the load runner (app/modules/index_tester/load_runner.py) is a
background thread and the Flask process can be restarted or serve the
request from a different worker without losing a run's results.

`before_results`/`after_results` are stored as JSON text (not JSON/JSONB
columns) to keep this model portable across every engine the inventory DB
itself might run (MySQL or PostgreSQL — see CLAUDE.md), matching the same
"stringified JSON in a Text column" convention already used elsewhere in
this codebase (e.g. log_manual's job files).
"""

from datetime import datetime

from app.extensions import db


class LoadTestRun(db.Model):
    __tablename__ = "load_test_runs"

    id = db.Column(db.Integer, primary_key=True)
    server_id = db.Column(db.Integer, db.ForeignKey("load_test_servers.id"), nullable=False)
    test_name = db.Column(db.String(200))
    database_name = db.Column(db.String(100))
    table_name = db.Column(db.String(100))
    engine = db.Column(db.String(20))
    index_ddl = db.Column(db.Text)
    benchmark_query = db.Column(db.Text)

    # Per-operation config — mode is one of random/custom/disabled.
    insert_mode = db.Column(db.String(20))
    insert_query = db.Column(db.Text)
    update_mode = db.Column(db.String(20))
    update_query = db.Column(db.Text)
    delete_mode = db.Column(db.String(20))
    delete_query = db.Column(db.Text)
    select_mode = db.Column(db.String(20))
    select_query = db.Column(db.Text)

    insert_pct = db.Column(db.Integer, default=25)
    update_pct = db.Column(db.Integer, default=25)
    delete_pct = db.Column(db.Integer, default=10)
    select_pct = db.Column(db.Integer, default=40)

    load_tool = db.Column(db.String(50), default="python")
    duration_seconds = db.Column(db.Integer, default=900)
    connections = db.Column(db.Integer, default=2000)
    warmup_seconds = db.Column(db.Integer, default=60)
    rampup_seconds = db.Column(db.Integer, default=30)

    # pending -> running -> done, or -> error / aborted at any point.
    status = db.Column(db.String(20), default="pending")

    before_results = db.Column(db.Text)   # JSON: PhaseResult for the 'before' phase

    index_build_seconds = db.Column(db.Integer)
    index_size_mb = db.Column(db.Float)

    after_results = db.Column(db.Text)    # JSON: PhaseResult for the 'after' phase

    verdict = db.Column(db.String(20))    # approved/conditional/rejected
    report_path = db.Column(db.String(500))
    email_recipients = db.Column(db.String(500))

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime)

    def __repr__(self) -> str:
        return f"<LoadTestRun {self.id} {self.test_name!r} status={self.status}>"
