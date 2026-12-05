"""Streamlit analytics dashboard (dark theme, read-only).

Run:  streamlit run dashboard.py      (or: python main.py dashboard)

The dashboard only reads the database. Approving and sending email stay in the
CLI (`outreach review`, `outreach send`), behind the typed SEND confirmation.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from analytics import CANDIDATE_COLUMNS, Analytics, build_figures, kpi_tiles
from core.settings import Settings
from database import Database

st.set_page_config(page_title="C2C Outreach Analytics", page_icon="📈", layout="wide")

PERIODS = {"Last 7 days": 7, "Last 30 days": 30, "Last 90 days": 90, "All time": None}
CHART_CONFIG = {"displaylogo": False, "modeBarButtonsToRemove": ["lasso2d", "select2d"]}


@st.cache_data(ttl=60, show_spinner=False)
def load_report(db_path: str, days: int | None, candidate: str | None):
    """Cached per database file, period and candidate (refreshes every 60 s or on 'Refresh data')."""
    settings = Settings.load()
    db = Database(db_path)
    db.migrate()
    return Analytics(db, settings).report(days, candidate), [c["slug"] for c in db.list_candidates()]


def main() -> None:
    settings = Settings.load()
    db_path = str(settings.db_path)
    st.title("C2C Outreach Analytics")
    if not settings.db_path.exists():
        st.warning(f"No database at `{settings.db_path}`. Run `python main.py init` and `python main.py seed`.")
        return

    _, all_slugs = load_report(db_path, 30, None)
    # Filters: one row above the charts.
    c1, c2, c3 = st.columns([1, 1, 2])
    period_label = c1.selectbox("Period", list(PERIODS), index=1)
    candidate = c2.selectbox("Candidate", ["All candidates", *all_slugs], index=0)
    if c3.button("Refresh data"):
        load_report.clear()
    cand = None if candidate == "All candidates" else candidate
    rep, _ = load_report(db_path, PERIODS[period_label], cand)

    st.caption(f"{period_label}{' · ' + cand if cand else ''} · data as of {rep.generated_at} UTC · "
               "read-only: approve and send from the CLI")

    # KPI row
    for col, (label, value, note) in zip(st.columns(6), kpi_tiles(rep.overview)):
        col.metric(label, value)
        col.caption(note)

    figs = build_figures(rep)
    left, right = st.columns(2)
    left.plotly_chart(figs["funnel"], use_container_width=True, config=CHART_CONFIG, key="funnel")
    right.plotly_chart(figs["daily"], use_container_width=True, config=CHART_CONFIG, key="daily")
    a, b, c = st.columns(3)
    a.plotly_chart(figs["sources"], use_container_width=True, config=CHART_CONFIG, key="sources")
    b.plotly_chart(figs["rejections"], use_container_width=True, config=CHART_CONFIG, key="rejections")
    c.plotly_chart(figs["reply_kinds"], use_container_width=True, config=CHART_CONFIG, key="reply_kinds")

    st.subheader("Candidate performance")
    if rep.candidates:
        df = pd.DataFrame(rep.candidates)[[k for k, _, _ in CANDIDATE_COLUMNS]]
        df.columns = [label for _, label, _ in CANDIDATE_COLUMNS]
        st.dataframe(df, hide_index=True, use_container_width=True)
    else:
        st.info("No candidates yet. Run `python main.py candidates sync`.")

    st.subheader("Waiting for your approval")
    if rep.pending_approvals:
        pending = pd.DataFrame(rep.pending_approvals)
        pending.columns = ["Type", "ID", "Candidate", "To", "Subject", "Created (UTC)"]
        st.dataframe(pending, hide_index=True, use_container_width=True)
        st.caption("Review with `python main.py outreach review` and `python main.py followups review`.")
    else:
        st.caption("Nothing is waiting for approval.")

    with st.expander("Daily numbers (table view of the time chart)"):
        daily = pd.DataFrame(rep.daily)
        daily.columns = ["Date (UTC)", "Jobs imported", "Emails sent", "Replies"]
        st.dataframe(daily, hide_index=True, use_container_width=True)


main()
