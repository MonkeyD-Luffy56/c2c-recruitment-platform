"""Pipeline analytics: metrics, per-candidate performance and shared chart builders.

All numbers come from the local SQLite database. A *period* (days, or None for
all time) limits each metric by its own event time: jobs by import time,
drafts by creation, emails by send time, replies by receipt. A *candidate*
filter applies to everything candidate-specific (matches, resumes, emails,
replies, follow-ups); job import counts stay global because jobs are shared.

The chart builders return Plotly figures styled for the dark theme, so the
Streamlit dashboard and the exported HTML report look the same.
"""
from __future__ import annotations

import html
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.logging_setup import get_logger
from core.settings import Settings
from database import Database

log = get_logger("analytics")

# ---------------------------------------------------------------- dark theme tokens (validated palette)
SURFACE = "#191919"
PAGE = "#0b0b0b"
INK = "#efefef"
INK_2 = "#9c9c9c"
GRID = "#303030"
AXIS = "#474747"
SERIES = ["#338ced", "#e76624"]          # categorical slots 1-2, dark steps (validator: all checks pass)
SEQ_BAR = "#338ced"                      # one-hue bars
FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'


def _since(days: int | None) -> str | None:
    if not days:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


@dataclass
class Overview:
    jobs_imported: int
    jobs_relevant: int
    jobs_rejected: int
    candidate_matches: int
    resumes_tailored: int
    emails_drafted: int
    emails_awaiting_approval: int
    emails_approved: int
    emails_sent: int
    emails_failed: int
    replies: int
    reply_rate: float | None         # replied / sent (period by send time)
    opt_outs: int
    auto_replies: int
    bounces: int
    followups_sent: int
    followups_pending: int           # due + drafted + approved
    followups_due: int


@dataclass
class Report:
    generated_at: str
    period_days: int | None
    candidate: str | None
    overview: Overview
    funnel: list[tuple[str, int]]
    daily: list[dict[str, Any]]
    sources: list[tuple[str, int]]
    rejection_reasons: list[tuple[str, int]]
    reply_kinds: list[tuple[str, int]]
    candidates: list[dict[str, Any]]
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Analytics:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    # ---- helpers ------------------------------------------------------------------------
    def _one(self, sql: str, args: list[Any]) -> Any:
        with self.db.reader() as conn:
            return conn.execute(sql, args).fetchone()[0]

    def _rows(self, sql: str, args: list[Any]) -> list[Any]:
        with self.db.reader() as conn:
            return conn.execute(sql, args).fetchall()

    @staticmethod
    def _filter(col: str, since: str | None, cand_col: str | None, cand_id: int | None) -> tuple[str, list[Any]]:
        clauses, args = [], []
        if since:
            clauses.append(f"{col} >= ?")
            args.append(since)
        if cand_col and cand_id is not None:
            clauses.append(f"{cand_col} = ?")
            args.append(cand_id)
        return (" AND " + " AND ".join(clauses)) if clauses else "", args

    def _candidate_id(self, slug: str | None) -> int | None:
        if not slug:
            return None
        c = self.db.get_candidate(slug)
        if not c:
            raise ValueError(f"No candidate with slug {slug!r}")
        return c["id"]

    # ---- metrics --------------------------------------------------------------------------
    def overview(self, days: int | None = None, candidate: str | None = None) -> Overview:
        since, cid = _since(days), self._candidate_id(candidate)
        jw, ja = self._filter("imported_at", since, None, None)
        jobs = lambda extra="": self._one(f"SELECT COUNT(*) FROM jobs WHERE 1=1 {extra}{jw}", ja)  # noqa: E731
        mw, ma = self._filter("created_at", since, "candidate_id", cid)
        tw, ta = self._filter("created_at", since, "candidate_id", cid)
        cw, ca = self._filter("o.created_at", since, "o.candidate_id", cid)
        sw, sa = self._filter("o.sent_at", since, "o.candidate_id", cid)
        rw, ra = self._filter("r.received_at", since, "o.candidate_id", cid)
        fw, fa = self._filter("f.sent_at", since, "o.candidate_id", cid)
        cand_only, cand_args = ("AND o.candidate_id = ?", [cid]) if cid is not None else ("", [])

        def outreach_status(status: str) -> int:
            return self._one(f"SELECT COUNT(*) FROM outreach o WHERE o.status=? {cand_only}", [status, *cand_args])

        sent = self._one(f"SELECT COUNT(*) FROM outreach o WHERE o.sent_at IS NOT NULL {sw}", sa)
        replied_of_sent = self._one(
            f"SELECT COUNT(*) FROM outreach o WHERE o.sent_at IS NOT NULL AND o.replied=1 {sw}", sa)
        kinds = dict(self._rows(
            f"SELECT r.kind, COUNT(*) FROM replies r JOIN outreach o ON o.id=r.outreach_id WHERE 1=1 {rw} "
            "GROUP BY r.kind", ra))
        replies = self._one(
            f"SELECT COUNT(DISTINCT r.outreach_id) FROM replies r JOIN outreach o ON o.id=r.outreach_id "
            f"WHERE r.kind IN ('reply','opt_out') {rw}", ra)
        pending_f = self._one(
            f"SELECT COUNT(*) FROM followups f JOIN outreach o ON o.id=f.outreach_id "
            f"WHERE f.status IN ('drafted','approved') {cand_only}", cand_args)
        due = self._followups_due(cid)
        return Overview(
            jobs_imported=jobs(), jobs_relevant=jobs("AND filter_status='relevant'"),
            jobs_rejected=jobs("AND filter_status='rejected'"),
            candidate_matches=self._one(
                f"SELECT COUNT(*) FROM job_matches WHERE status!='rejected' {mw}", ma),
            resumes_tailored=self._one(f"SELECT COUNT(*) FROM tailored_resumes WHERE 1=1 {tw}", ta),
            emails_drafted=self._one(f"SELECT COUNT(*) FROM outreach o WHERE 1=1 {cw}", ca),
            emails_awaiting_approval=outreach_status("drafted"),
            emails_approved=outreach_status("approved"),
            emails_sent=sent, emails_failed=outreach_status("failed"),
            replies=replies, reply_rate=(replied_of_sent / sent) if sent else None,
            opt_outs=kinds.get("opt_out", 0), auto_replies=kinds.get("auto_reply", 0),
            bounces=kinds.get("bounce", 0),
            followups_sent=self._one(f"SELECT COUNT(*) FROM followups f JOIN outreach o ON o.id=f.outreach_id "
                                     f"WHERE f.sent_at IS NOT NULL {fw}", fa),
            followups_pending=pending_f + due, followups_due=due,
        )

    def _followups_due(self, cid: int | None) -> int:
        before = (datetime.now(timezone.utc) - timedelta(days=self.settings.followup_after_days)) \
            .replace(microsecond=0).isoformat()
        due = self.db.followup_candidates(before, self.settings.max_followups)
        due = [d for d in due if not self.db.is_opted_out(d["recruiter_email"])]
        return sum(1 for d in due if cid is None or d["candidate_id"] == cid)

    def funnel(self, ov: Overview) -> list[tuple[str, int]]:
        return [
            ("Jobs imported", ov.jobs_imported),
            ("Relevant jobs", ov.jobs_relevant),
            ("Candidate matches", ov.candidate_matches),
            ("Tailored resumes", ov.resumes_tailored),
            ("Emails drafted", ov.emails_drafted),
            ("Emails sent", ov.emails_sent),
            ("Replies", ov.replies),
        ]

    def daily(self, days: int = 30, candidate: str | None = None) -> list[dict[str, Any]]:
        """Per-day counts (UTC dates) of jobs imported, emails sent (incl. follow-ups) and replies."""
        cid = self._candidate_id(candidate)
        start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).date()
        since = start.isoformat()
        cand, cargs = ("AND o.candidate_id=?", [cid]) if cid is not None else ("", [])

        def by_day(sql: str, args: list[Any]) -> dict[str, int]:
            return {d: n for d, n in self._rows(sql, args)}

        jobs = by_day("SELECT substr(imported_at,1,10), COUNT(*) FROM jobs WHERE imported_at >= ? GROUP BY 1",
                      [since])
        sent = by_day(f"SELECT substr(o.sent_at,1,10), COUNT(*) FROM outreach o WHERE o.sent_at >= ? {cand} "
                      "GROUP BY 1", [since, *cargs])
        fsent = by_day(f"SELECT substr(f.sent_at,1,10), COUNT(*) FROM followups f JOIN outreach o "
                       f"ON o.id=f.outreach_id WHERE f.sent_at >= ? {cand} GROUP BY 1", [since, *cargs])
        replies = by_day(f"SELECT substr(r.received_at,1,10), COUNT(*) FROM replies r JOIN outreach o "
                         f"ON o.id=r.outreach_id WHERE r.kind IN ('reply','opt_out') AND r.received_at >= ? "
                         f"{cand} GROUP BY 1", [since, *cargs])
        out = []
        for i in range(days):
            d = (start + timedelta(days=i)).isoformat()
            out.append({"date": d, "jobs_imported": jobs.get(d, 0),
                        "emails_sent": sent.get(d, 0) + fsent.get(d, 0), "replies": replies.get(d, 0)})
        return out

    def sources(self, days: int | None = None) -> list[tuple[str, int]]:
        w, a = self._filter("imported_at", _since(days), None, None)
        rows = self._rows(f"SELECT source, COUNT(*) FROM jobs WHERE 1=1 {w} GROUP BY source", a)
        grouped: dict[str, int] = {}
        for src, n in rows:
            key = src.split(":")[0] if src.startswith("file:") else src     # all file imports together
            grouped[key] = grouped.get(key, 0) + n
        return sorted(grouped.items(), key=lambda x: -x[1])

    def rejection_reasons(self, days: int | None = None) -> list[tuple[str, int]]:
        w, a = self._filter("imported_at", _since(days), None, None)
        counts: dict[str, int] = {}
        for (reason,) in self._rows(f"SELECT filter_reason FROM jobs WHERE filter_status='rejected' {w}", a):
            key = re.split(r"\s*\(|;", reason or "unknown", maxsplit=1)[0].strip() or "unknown"
            counts[key] = counts.get(key, 0) + 1
        return sorted(counts.items(), key=lambda x: -x[1])

    def reply_kinds(self, ov: Overview) -> list[tuple[str, int]]:
        replies_only = max(ov.replies - ov.opt_outs, 0)
        rows = [("Replies", replies_only), ("Opt-outs", ov.opt_outs), ("Auto-replies", ov.auto_replies),
                ("Bounces", ov.bounces)]
        return sorted(rows, key=lambda x: -x[1])

    def candidate_performance(self, days: int | None = None) -> list[dict[str, Any]]:
        since = _since(days)
        out = []
        for c in self.db.list_candidates():
            ov = self.overview(days, c["slug"])
            avg = self._one("SELECT AVG(score) FROM job_matches WHERE candidate_id=? AND status!='rejected'"
                            + (" AND created_at >= ?" if since else ""), [c["id"]] + ([since] if since else []))
            out.append({
                "candidate": c["name"], "slug": c["slug"], "role": c["primary_role"],
                "active": c["active"], "matches": ov.candidate_matches,
                "avg_match_score": round(avg, 1) if avg is not None else None,
                "resumes": ov.resumes_tailored, "drafted": ov.emails_drafted, "sent": ov.emails_sent,
                "replies": ov.replies,
                "reply_rate": round(100 * ov.reply_rate, 1) if ov.reply_rate is not None else None,
                "opt_outs": ov.opt_outs, "bounces": ov.bounces, "followups_sent": ov.followups_sent,
                "followups_pending": ov.followups_pending,
            })
        return sorted(out, key=lambda r: (-r["sent"], -r["matches"], r["candidate"]))

    def pending_approvals(self, candidate: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for o in self.db.list_outreach(status="drafted", candidate=candidate, limit=200, oldest_first=True):
            rows.append({"type": "outreach", "id": o["id"], "candidate": o["candidate_slug"],
                         "to": o["recruiter_email"], "subject": o["subject"], "created": o["created_at"][:16]})
        for f in self.db.list_followups(status="drafted", limit=200, oldest_first=True):
            if candidate and f["candidate_slug"] != candidate:
                continue
            rows.append({"type": f"follow-up #{f['sequence']}", "id": f["id"], "candidate": f["candidate_slug"],
                         "to": f["recruiter_email"], "subject": f["subject"], "created": f["created_at"][:16]})
        return rows

    def report(self, days: int | None = 30, candidate: str | None = None, daily_days: int = 30) -> Report:
        ov = self.overview(days, candidate)
        return Report(
            generated_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(), period_days=days,
            candidate=candidate, overview=ov, funnel=self.funnel(ov),
            daily=self.daily(min(days or daily_days, 365), candidate), sources=self.sources(days),
            rejection_reasons=self.rejection_reasons(days), reply_kinds=self.reply_kinds(ov),
            candidates=self.candidate_performance(days), pending_approvals=self.pending_approvals(candidate),
        )


# ============================================================================ charts
def _base_layout(fig, title: str, height: int):
    fig.update_layout(
        title={"text": title, "font": {"size": 15, "color": INK}, "x": 0, "xanchor": "left"},
        paper_bgcolor=SURFACE, plot_bgcolor=SURFACE, height=height,
        font={"family": FONT, "color": INK_2, "size": 12},
        margin={"l": 12, "r": 24, "t": 48, "b": 12},
        hoverlabel={"bgcolor": "#262626", "bordercolor": AXIS, "font": {"color": INK, "family": FONT}},
        showlegend=False,
    )
    return fig


def ranked_bars(items: list[tuple[str, int]], title: str, value_label: str = "Count", height: int | None = None):
    """Horizontal one-hue bars, largest first (or in the given order for funnels)."""
    import plotly.graph_objects as go

    labels = [k for k, _ in items]
    values = [v for _, v in items]
    fig = go.Figure(go.Bar(
        x=values, y=labels, orientation="h", marker={"color": SEQ_BAR, "cornerradius": 4},
        text=[f"{v:,}" for v in values], textposition="outside", cliponaxis=False,
        textfont={"color": INK, "size": 12},
        hovertemplate=f"%{{y}}<br>{value_label}: %{{x:,}}<extra></extra>",
    ))
    _base_layout(fig, title, height or max(160, 40 + 34 * len(items)))
    fig.update_layout(bargap=0.35)
    fig.update_yaxes(autorange="reversed", showgrid=False, linecolor=AXIS, tickfont={"color": INK_2})
    fig.update_xaxes(showgrid=True, gridcolor=GRID, zeroline=False, showticklabels=False,
                     range=[0, max(values + [1]) * 1.18])
    return fig


def daily_lines(daily: list[dict[str, Any]], title: str = "Emails sent and replies per day"):
    """Two series on one shared count axis, with legend + end labels."""
    import plotly.graph_objects as go

    dates = [d["date"] for d in daily]
    fig = go.Figure()
    series = (("emails_sent", "Emails sent"), ("replies", "Replies"))
    ends = []
    for (key, name), color in zip(series, SERIES):
        ys = [d[key] for d in daily]
        fig.add_trace(go.Scatter(
            x=dates, y=ys, name=name, mode="lines", line={"color": color, "width": 2, "shape": "linear"},
            hovertemplate=f"{name}: %{{y}}<extra></extra>",
        ))
        if ys:
            ends.append((ys[-1], name))
    # End-of-line labels; push them apart when the two lines finish close together.
    peak = max([d[k] for d in daily for k, _ in series] + [1])
    shifts = {name: 0 for _, name in ends}
    if len(ends) == 2 and abs(ends[0][0] - ends[1][0]) < 0.12 * peak:
        hi, lo = sorted(ends, key=lambda e: (e[0], e[1] == "Emails sent"), reverse=True)
        shifts[hi[1]], shifts[lo[1]] = 8, -8
    for value, name in ends:
        fig.add_annotation(x=dates[-1], y=value, text=name, showarrow=False, xanchor="left", xshift=6,
                           yshift=shifts[name], font={"color": INK_2, "size": 11})
    _base_layout(fig, title, 300)
    fig.update_layout(showlegend=True, hovermode="x unified",
                      legend={"orientation": "h", "y": 1.12, "x": 0, "font": {"color": INK_2}},
                      margin={"l": 12, "r": 90, "t": 60, "b": 12})
    fig.update_xaxes(showgrid=False, linecolor=AXIS, tickfont={"color": INK_2}, showspikes=True,
                     spikecolor=AXIS, spikethickness=1, spikedash="solid", spikemode="across")
    fig.update_yaxes(gridcolor=GRID, zeroline=True, zerolinecolor=AXIS, rangemode="tozero",
                     tickfont={"color": INK_2}, dtick=None, tickformat=",d")
    return fig


def build_figures(rep: Report) -> dict[str, Any]:
    funnel_title = "Pipeline: jobs to replies"
    if rep.candidate:
        funnel_title += "<br><sup>Jobs imported and relevant jobs are for all candidates</sup>"
    return {
        "funnel": ranked_bars(rep.funnel, funnel_title, height=40 + 34 * len(rep.funnel) + (16 if rep.candidate else 0)),
        "daily": daily_lines(rep.daily),
        "sources": ranked_bars(rep.sources or [("No jobs yet", 0)], "Jobs by source", "Jobs"),
        "rejections": ranked_bars(rep.rejection_reasons or [("No rejections", 0)], "Why jobs were rejected", "Jobs"),
        "reply_kinds": ranked_bars(rep.reply_kinds, "Responses received", "Messages"),
    }


# ============================================================================ text & HTML output
def summary_lines(rep: Report) -> list[str]:
    ov = rep.overview
    period = f"last {rep.period_days} days" if rep.period_days else "all time"
    rate = f"{100 * ov.reply_rate:.1f}%" if ov.reply_rate is not None else "n/a"
    lines = [
        f"Analytics ({period}{', candidate ' + rep.candidate if rep.candidate else ''})",
        f"  Jobs imported {ov.jobs_imported}  |  relevant {ov.jobs_relevant}  |  rejected {ov.jobs_rejected}",
        f"  Candidate matches {ov.candidate_matches}  |  tailored resumes {ov.resumes_tailored}",
        f"  Emails drafted {ov.emails_drafted}  |  awaiting approval {ov.emails_awaiting_approval}  |  "
        f"approved {ov.emails_approved}  |  sent {ov.emails_sent}  |  failed {ov.emails_failed}",
        f"  Replies {ov.replies} (reply rate {rate})  |  opt-outs {ov.opt_outs}  |  auto-replies "
        f"{ov.auto_replies}  |  bounces {ov.bounces}",
        f"  Follow-ups sent {ov.followups_sent}  |  pending {ov.followups_pending} (due now {ov.followups_due})",
    ]
    return lines


_HTML_CSS = f"""
:root {{ color-scheme: dark; }}
body {{ margin: 0; background: {PAGE}; color: {INK}; font-family: {FONT}; }}
main {{ max-width: 1240px; margin: 0 auto; padding: 28px 24px 48px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
.sub {{ color: {INK_2}; font-size: 13px; margin-bottom: 20px; }}
.kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.tile {{ background: {SURFACE}; border: 1px solid rgba(255,255,255,0.10); border-radius: 10px; padding: 14px 16px; }}
.tile .label {{ color: {INK_2}; font-size: 12px; }}
.tile .value {{ font-size: 28px; font-weight: 600; margin-top: 4px; }}
.tile .note {{ color: {INK_2}; font-size: 12px; margin-top: 2px; }}
.grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 12px; }}
.grid3 {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; margin-bottom: 12px; }}
.card {{ background: {SURFACE}; border: 1px solid rgba(255,255,255,0.10); border-radius: 10px; padding: 6px; overflow: hidden; }}
h2 {{ font-size: 15px; margin: 22px 0 10px; }}
table {{ width: 100%; border-collapse: collapse; background: {SURFACE}; border-radius: 10px; overflow: hidden; font-size: 13px; }}
th, td {{ padding: 8px 10px; border-bottom: 1px solid {GRID}; text-align: left; }}
th {{ color: {INK_2}; font-weight: 500; }}
td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
@media (max-width: 900px) {{ .grid2, .grid3 {{ grid-template-columns: 1fr; }} }}
"""


def kpi_tiles(ov: Overview) -> list[tuple[str, str, str]]:
    rate = f"{100 * ov.reply_rate:.1f}%" if ov.reply_rate is not None else "–"
    return [
        ("Jobs imported", f"{ov.jobs_imported:,}", f"{ov.jobs_relevant:,} relevant"),
        ("Candidate matches", f"{ov.candidate_matches:,}", f"{ov.resumes_tailored:,} tailored resumes"),
        ("Emails drafted", f"{ov.emails_drafted:,}", f"{ov.emails_awaiting_approval:,} awaiting approval"),
        ("Emails sent", f"{ov.emails_sent:,}", f"{ov.emails_failed:,} failed"),
        ("Replies", f"{ov.replies:,}", f"reply rate {rate}"),
        ("Follow-ups pending", f"{ov.followups_pending:,}", f"{ov.followups_sent:,} sent"),
    ]


CANDIDATE_COLUMNS = [
    ("candidate", "Candidate", False), ("role", "Primary role", False), ("matches", "Matches", True),
    ("avg_match_score", "Avg score", True), ("resumes", "Resumes", True), ("drafted", "Drafted", True),
    ("sent", "Sent", True), ("replies", "Replies", True), ("reply_rate", "Reply %", True),
    ("opt_outs", "Opt-outs", True), ("bounces", "Bounces", True), ("followups_sent", "Follow-ups sent", True),
    ("followups_pending", "Follow-ups pending", True),
]


def _table(rows: list[dict[str, Any]], cols: list[tuple[str, str, bool]]) -> str:
    if not rows:
        return "<p class='sub'>Nothing yet.</p>"
    head = "".join(f"<th class='{'num' if n else ''}'>{html.escape(label)}</th>" for _, label, n in cols)
    body = ""
    for r in rows:
        cells = "".join(
            f"<td class='{'num' if n else ''}'>{html.escape('–' if r.get(k) is None else str(r.get(k)))}</td>"
            for k, _, n in cols)
        body += f"<tr>{cells}</tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def export_html(rep: Report, path: Path) -> Path:
    """Self-contained dark HTML report (Plotly JS embedded once, works offline)."""
    figs = build_figures(rep)
    first = True

    def div(name: str) -> str:
        nonlocal first
        out = figs[name].to_html(full_html=False, include_plotlyjs=first, config={"displaylogo": False,
                                                                                  "responsive": True})
        first = False
        return f"<div class='card'>{out}</div>"

    tiles = "".join(f"<div class='tile'><div class='label'>{html.escape(l)}</div><div class='value'>{v}</div>"
                    f"<div class='note'>{html.escape(n)}</div></div>" for l, v, n in kpi_tiles(rep.overview))
    period = f"Last {rep.period_days} days" if rep.period_days else "All time"
    who = f" · candidate {html.escape(rep.candidate)}" if rep.candidate else ""
    pending_cols = [("type", "Type", False), ("id", "ID", True), ("candidate", "Candidate", False),
                    ("to", "To", False), ("subject", "Subject", False), ("created", "Created (UTC)", False)]
    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>C2C Outreach Analytics</title><style>{_HTML_CSS}</style></head>
<body><main>
<h1>C2C Outreach Analytics</h1>
<div class="sub">{period}{who} · generated {html.escape(rep.generated_at)} (UTC)</div>
<div class="kpis">{tiles}</div>
<div class="grid2">{div("funnel")}{div("daily")}</div>
<div class="grid3">{div("sources")}{div("rejections")}{div("reply_kinds")}</div>
<h2>Candidate performance</h2>{_table(rep.candidates, CANDIDATE_COLUMNS)}
<h2>Waiting for your approval</h2>{_table(rep.pending_approvals, pending_cols)}
</main></body></html>"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc, encoding="utf-8")
    log.info("Exported analytics report to %s", path)
    return path


def export_candidates_csv(rep: Report, path: Path) -> Path:
    import csv

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=[k for k, _, _ in CANDIDATE_COLUMNS] + ["slug", "active"])
        w.writeheader()
        for r in rep.candidates:
            w.writerow({k: r.get(k) for k in w.fieldnames})
    return path
