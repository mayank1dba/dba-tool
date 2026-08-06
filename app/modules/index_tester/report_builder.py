"""
Index Impact Tester — report builder.

Builds a downloadable report and email body for one completed
LoadTestRun. Excel export uses openpyxl (added to requirements.txt for
this module) for the full 5-sheet report with colored cells; if it's ever
missing at runtime, falls back to a flat CSV covering the Summary + DML
Comparison data only — sheets/colors/timeline/explain-plan detail have no
flat-CSV equivalent, so that fallback is deliberately degraded, not a
silent equivalent.

Email reuses this app's existing smtplib + MAIL_SERVER/MAIL_PORT/
MAIL_USERNAME/MAIL_PASSWORD/MAIL_FROM/MAIL_USE_TLS .env convention already
established for password-reset emails (app/auth.py) — if MAIL_SERVER isn't
configured, the email body is logged as a WARNING instead of sent, same
graceful-degradation pattern used there.
"""

import csv
import io
import json
import logging
import os
import smtplib
from email.message import EmailMessage

from app.modules.index_tester.load_runner import OP_TYPES

logger = logging.getLogger(__name__)

try:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    _OPENPYXL_AVAILABLE = True
except ImportError:
    _OPENPYXL_AVAILABLE = False

_GREEN = "C6EFCE"
_AMBER = "FFEB9C"
_RED = "FFC7CE"
_VERDICT_FILL = {"approved": _GREEN, "conditional": _AMBER, "rejected": _RED}


class ReportBuilder:
    def build_excel(self, run):
        """Returns (content: bytes, mimetype: str, filename: str)."""
        if _OPENPYXL_AVAILABLE:
            return self._build_xlsx(run)
        logger.warning("openpyxl not installed — falling back to a flat CSV for run %s "
                        "(sheets/colors/timeline/explain-plan detail are lost in this fallback).", run.id)
        return self._build_csv_fallback(run)

    # ── xlsx ─────────────────────────────────────────────────────────────

    def _build_xlsx(self, run):
        before = self._parse(run.before_results)
        after = self._parse(run.after_results)

        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        self._sheet_summary(wb, run, before, after)
        self._sheet_dml_comparison(wb, run, before, after)
        self._sheet_query_benchmark(wb, before, after)
        self._sheet_timeline(wb, before, after)
        self._sheet_index_info(wb, run)

        buf = io.BytesIO()
        wb.save(buf)
        filename = f"index_impact_test_{run.id}_{run.table_name or 'run'}.xlsx".replace(" ", "_")
        return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename

    @staticmethod
    def _parse(text):
        if not text:
            return {}
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return {}

    def _change_pct(self, before_avg, after_avg):
        if before_avg is None or after_avg is None or not before_avg:
            return None
        return round(((after_avg - before_avg) / before_avg) * 100, 1)

    def _fill_for_change(self, change_pct):
        """red if worse >15%, amber if worse <15%, green if better — a
        per-cell visual flag, deliberately simpler than
        LoadRunner.calculate_verdict's own 15/50 thresholds, which decide
        the overall run verdict, not individual cell coloring."""
        if change_pct is None:
            return None
        if change_pct <= 0:
            return _GREEN
        if change_pct <= 15:
            return _AMBER
        return _RED

    def _autosize(self, ws, widths):
        for col, width in widths.items():
            ws.column_dimensions[col].width = width

    def _sheet_summary(self, wb, run, before, after):
        ws = wb.create_sheet("Summary")
        ws.append(["Index Impact Test — Summary"])
        ws["A1"].font = Font(bold=True, size=14)
        ws.append([])

        meta = [
            ("Server", run.server.name if run.server else run.server_id),
            ("Database", run.database_name), ("Table", run.table_name), ("Engine", run.engine),
            ("Test name", run.test_name or "—"),
            ("Created", run.created_at.isoformat() if run.created_at else "—"),
            ("Completed", run.completed_at.isoformat() if run.completed_at else "—"),
            ("Duration (s)", run.duration_seconds), ("Connections", run.connections),
            ("Warmup (s)", run.warmup_seconds), ("Ramp-up (s)", run.rampup_seconds),
        ]
        for label, value in meta:
            ws.append([label, value])

        ws.append([])
        ws.append(["Load mix"])
        ws[f"A{ws.max_row}"].font = Font(bold=True)
        ws.append(["Operation", "Mode", "Weight"])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
        for op in OP_TYPES:
            ws.append([op.capitalize(), getattr(run, f"{op}_mode"), f"{getattr(run, f'{op}_pct')}%"])

        ws.append([])
        verdict_label_row = ws.max_row + 1
        ws.append(["Verdict", (run.verdict or "pending").upper()])
        fill_color = _VERDICT_FILL.get(run.verdict)
        if fill_color:
            cell = ws.cell(row=verdict_label_row, column=2)
            cell.fill = PatternFill("solid", fgColor=fill_color)
            cell.font = Font(bold=True)

        ws.append([])
        ws.append(["Before vs after"])
        ws[f"A{ws.max_row}"].font = Font(bold=True)
        ws.append(["Operation", "Before avg (ms)", "After avg (ms)", "Change %"])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
        for op in OP_TYPES + ("benchmark",):
            b, a = before.get(op), after.get(op)
            if not b or not a:
                continue
            change = self._change_pct(b["avg_ms"], a["avg_ms"])
            ws.append([op.capitalize(), b["avg_ms"], a["avg_ms"], change])
            fill_color = self._fill_for_change(change)
            if fill_color:
                ws.cell(row=ws.max_row, column=4).fill = PatternFill("solid", fgColor=fill_color)

        self._autosize(ws, {"A": 22, "B": 20, "C": 20, "D": 14})

    def _sheet_dml_comparison(self, wb, run, before, after):
        ws = wb.create_sheet("DML Comparison")
        headers = ["Op", "Mode", "Before avg", "Before p95", "Before p99", "Before ops/s",
                   "After avg", "After p95", "After p99", "After ops/s", "Change %"]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True)

        for op in OP_TYPES:
            b, a = before.get(op), after.get(op)
            mode = getattr(run, f"{op}_mode")
            if mode == "disabled" or not b or not a:
                ws.append([op.capitalize(), mode, "—", "—", "—", "—", "—", "—", "—", "—", "—"])
                continue
            change = self._change_pct(b["avg_ms"], a["avg_ms"])
            ws.append([
                op.capitalize(), mode,
                b["avg_ms"], b["p95"], b["p99"], b["ops_per_sec"],
                a["avg_ms"], a["p95"], a["p99"], a["ops_per_sec"], change,
            ])
            fill_color = self._fill_for_change(change)
            if fill_color:
                ws.cell(row=ws.max_row, column=11).fill = PatternFill("solid", fgColor=fill_color)

        self._autosize(ws, {c: 13 for c in "ABCDEFGHIJK"})

    def _sheet_query_benchmark(self, wb, before, after):
        ws = wb.create_sheet("Query Benchmark")
        b_bench, a_bench = before.get("benchmark"), after.get("benchmark")

        ws.append(["Metric", "Before", "After"])
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for label, key in (("Avg (ms)", "avg_ms"), ("p50 (ms)", "p50"), ("p95 (ms)", "p95"),
                           ("p99 (ms)", "p99"), ("Ops total", "ops_total"), ("Ops/s", "ops_per_sec"),
                           ("Rows/docs examined", "rows_examined")):
            ws.append([label, (b_bench or {}).get(key, "—"), (a_bench or {}).get(key, "—")])

        ws.append([])
        ws.append(["Execution plan — before"])
        ws[f"A{ws.max_row}"].font = Font(bold=True)
        ws.append([self._pretty_json((b_bench or {}).get("explain_plan"))])
        ws[f"A{ws.max_row}"].alignment = Alignment(wrap_text=True, vertical="top")

        ws.append([])
        ws.append(["Execution plan — after"])
        ws[f"A{ws.max_row}"].font = Font(bold=True)
        ws.append([self._pretty_json((a_bench or {}).get("explain_plan"))])
        ws[f"A{ws.max_row}"].alignment = Alignment(wrap_text=True, vertical="top")

        self._autosize(ws, {"A": 60, "B": 20, "C": 20})

    @staticmethod
    def _pretty_json(text):
        if not text:
            return "(no explain plan captured — no benchmark_query configured)"
        try:
            return json.dumps(json.loads(text), indent=2)
        except (ValueError, TypeError):
            return text

    def _sheet_timeline(self, wb, before, after):
        ws = wb.create_sheet("Timeline")
        ws.append(["timestamp", "phase", "insert_ms", "update_ms", "delete_ms", "select_ms", "tps"])
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for phase_name, phase_data in (("before", before), ("after", after)):
            for snap in phase_data.get("timeline") or []:
                ws.append([
                    snap.get("timestamp"), phase_name,
                    snap.get("insert_avg_ms"), snap.get("update_avg_ms"),
                    snap.get("delete_avg_ms"), snap.get("select_avg_ms"),
                    snap.get("total_tps"),
                ])
        self._autosize(ws, {c: 16 for c in "ABCDEFG"})

    def _sheet_index_info(self, wb, run):
        ws = wb.create_sheet("Index Info")
        ws.append(["Index DDL / spec"])
        ws["A1"].font = Font(bold=True)
        ws.append([run.index_ddl or "—"])
        ws["A2"].alignment = Alignment(wrap_text=True)
        ws.append([])
        ws.append(["Build time (s)", run.index_build_seconds])
        ws.append(["Index size (MB)", run.index_size_mb])
        ws.append([])
        ws.append(["Server details"])
        ws[f"A{ws.max_row}"].font = Font(bold=True)
        server = run.server
        if server:
            for label, value in (
                ("Name", server.name), ("Engine", server.engine), ("Host", server.hostname),
                ("Port", server.port), ("Environment", server.environment),
            ):
                ws.append([label, value])
        self._autosize(ws, {"A": 60, "B": 20})

    # ── csv fallback ─────────────────────────────────────────────────────

    def _build_csv_fallback(self, run):
        before = self._parse(run.before_results)
        after = self._parse(run.after_results)

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Index Impact Test", run.id, run.table_name, run.verdict])
        w.writerow([])
        w.writerow(["Operation", "Mode", "Before avg ms", "After avg ms", "Change %"])
        for op in OP_TYPES + ("benchmark",):
            b, a = before.get(op), after.get(op)
            if not b or not a:
                continue
            mode = getattr(run, f"{op}_mode", "") if op != "benchmark" else ""
            change = self._change_pct(b["avg_ms"], a["avg_ms"])
            w.writerow([op.capitalize(), mode, b["avg_ms"], a["avg_ms"], change])

        filename = f"index_impact_test_{run.id}_{run.table_name or 'run'}.csv".replace(" ", "_")
        return buf.getvalue().encode("utf-8"), "text/csv", filename

    # ── email ────────────────────────────────────────────────────────────

    def build_email_body(self, run):
        """Returns (plain_text, html) — a subject line, summary table,
        verdict with explanation, and a link back to the run's results
        page in this tool."""
        before = self._parse(run.before_results)
        after = self._parse(run.after_results)
        verdict = run.verdict or "pending"
        server_host = os.environ.get("SERVER_HOST", "")
        link = f"http{'s' if server_host else ''}://{server_host}/index-tester/#/results/{run.id}" if server_host \
            else f"/index-tester/#/results/{run.id}"

        explanations = {
            "approved": "The benchmark query improved and no DML operation degraded by more than 15%.",
            "conditional": "The benchmark query improved, but at least one DML operation degraded 15-50% — review before rolling out.",
            "rejected": "Either the benchmark query did not improve, or a DML operation degraded by more than 50%.",
            "pending": "This test has not completed yet.",
        }

        lines = [f"Index Impact Test Results — {run.table_name} — {verdict.upper()}", ""]
        lines.append(explanations.get(verdict, ""))
        lines.append("")
        for op in OP_TYPES + ("benchmark",):
            b, a = before.get(op), after.get(op)
            if not b or not a:
                continue
            change = self._change_pct(b["avg_ms"], a["avg_ms"])
            lines.append(f"  {op.capitalize():10s}  before {b['avg_ms']:>8.2f}ms   after {a['avg_ms']:>8.2f}ms   ({change:+.1f}%)")
        lines.append("")
        lines.append(f"Full results: {link}")
        plain_text = "\n".join(lines)

        rows_html = "".join(
            f"<tr><td>{op.capitalize()}</td><td>{before[op]['avg_ms']}</td><td>{after[op]['avg_ms']}</td>"
            f"<td>{self._change_pct(before[op]['avg_ms'], after[op]['avg_ms'])}%</td></tr>"
            for op in OP_TYPES + ("benchmark",) if before.get(op) and after.get(op)
        )
        verdict_color = {"approved": "#16a34a", "conditional": "#d97706", "rejected": "#dc2626"}.get(verdict, "#6c757d")
        html = f"""
        <div style="font-family:sans-serif">
          <h2>Index Impact Test Results — {run.table_name}</h2>
          <p style="color:{verdict_color};font-weight:bold;font-size:16px">{verdict.upper()}</p>
          <p>{explanations.get(verdict, '')}</p>
          <table border="1" cellpadding="6" style="border-collapse:collapse">
            <tr><th>Operation</th><th>Before (ms)</th><th>After (ms)</th><th>Change</th></tr>
            {rows_html}
          </table>
          <p><a href="{link}">View full results in the DBA Ops Tool →</a></p>
        </div>
        """
        return plain_text, html

    def send_email(self, run, recipients: list) -> None:
        """Sends the report by email if MAIL_SERVER is configured;
        otherwise logs the body as a WARNING and returns normally — same
        "not configured" graceful-degradation as app/auth.py's password-
        reset emails. Unlike that flow, a REAL send failure (SMTP
        connect/auth/send error) is deliberately allowed to propagate:
        this is an explicit "email this report" action a DBA is watching
        for confirmation on, not a security-sensitive flow that must
        always look identical whether it worked or not — routes.py's
        caller catches this to report a real failure back accurately."""
        plain_text, html = self.build_email_body(run)
        subject = f"Index Impact Test Results — {run.table_name} — {(run.verdict or 'pending').upper()}"

        mail_server = os.environ.get("MAIL_SERVER")
        if not mail_server:
            logger.warning("MAIL_SERVER not configured — index impact test report for run %s "
                            "(recipients: %s):\n%s", run.id, recipients, plain_text)
            return

        mail_port = int(os.environ.get("MAIL_PORT", "587"))
        mail_username = os.environ.get("MAIL_USERNAME")
        mail_password = os.environ.get("MAIL_PASSWORD")
        mail_from = os.environ.get("MAIL_FROM", mail_username or "no-reply@dba-tool")
        mail_use_tls = os.environ.get("MAIL_USE_TLS", "true").lower() not in ("false", "0", "no")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = mail_from
        msg["To"] = ", ".join(recipients)
        msg.set_content(plain_text)
        msg.add_alternative(html, subtype="html")

        try:
            content, mimetype, filename = self.build_excel(run)
            maintype, subtype = mimetype.split("/", 1)
            msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
        except Exception:  # noqa: BLE001
            logger.exception("Could not attach report to email for run %s — sending without attachment.", run.id)

        with smtplib.SMTP(mail_server, mail_port, timeout=10) as smtp:
            if mail_use_tls:
                smtp.starttls()
            if mail_username:
                smtp.login(mail_username, mail_password or "")
            smtp.send_message(msg)
