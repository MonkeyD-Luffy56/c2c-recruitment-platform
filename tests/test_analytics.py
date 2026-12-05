import csv
from dataclasses import replace
from pathlib import Path

import pytest

import main
from analytics import SEQ_BAR, SERIES, Analytics, daily_lines, export_candidates_csv, export_html, ranked_bars
from reply_detector import ReplyDetector
from tests.test_followups_replies import backdate, client, sent  # noqa: F401 (fixture)
from tests.test_gmail_sender import gmail, manager, pipeline, sample_root, settings  # noqa: F401 (fixtures)


@pytest.fixture
def activity(sent, pipeline, settings, gmail):  # noqa: F811
    """3 sent emails; Jane's recruiter replies, Arjun's bounces."""
    jane, arjun = sent["jane_doe"], sent["arjun_mehta"]
    gmail.add_incoming(jane["gmail_thread_id"], jane["recruiter_email"], "Re: hi", "Let's talk tomorrow.")
    gmail.add_incoming(arjun["gmail_thread_id"], "mailer-daemon@googlemail.com",
                       "Delivery Status Notification (Failure)", "Address not found")
    ReplyDetector(pipeline, settings, gmail=client(settings, gmail)).sync()
    return pipeline


def test_overview_counts(activity, settings):  # noqa: F811
    ov = Analytics(activity, settings).overview(days=30)
    assert (ov.jobs_imported, ov.jobs_relevant, ov.jobs_rejected) == (8, 3, 5)
    assert ov.candidate_matches == 3 and ov.resumes_tailored == 3
    assert (ov.emails_drafted, ov.emails_sent, ov.emails_awaiting_approval) == (3, 3, 0)
    assert ov.replies == 1 and ov.bounces == 1 and ov.reply_rate == pytest.approx(1 / 3)
    assert ov.followups_pending == 0


def test_candidate_and_period_filters(activity, settings):  # noqa: F811
    a = Analytics(activity, settings)
    jane = a.overview(30, "jane_doe")
    assert (jane.emails_sent, jane.replies, jane.reply_rate, jane.bounces) == (1, 1, 1.0, 0)
    assert jane.jobs_imported == 8                      # jobs are shared across candidates
    arjun = a.overview(30, "arjun_mehta")
    assert (arjun.emails_sent, arjun.replies, arjun.bounces) == (1, 0, 1)
    backdate(activity, 10)
    recent = a.overview(7)
    assert recent.emails_sent == 0 and recent.reply_rate is None
    assert a.overview(None).emails_sent == 3
    with pytest.raises(ValueError, match="No candidate"):
        a.overview(30, "ghost")


def test_followups_pending_counts_due_threads(activity, settings):  # noqa: F811
    backdate(activity, 8)
    ov = Analytics(activity, settings).overview(None)
    assert ov.followups_due == 1 and ov.followups_pending == 1   # Maria: unanswered, not bounced


def test_report_sections(activity, settings):  # noqa: F811
    rep = Analytics(activity, settings).report(30)
    assert [s for s, _ in rep.funnel] == ["Jobs imported", "Relevant jobs", "Candidate matches",
                                          "Tailored resumes", "Emails drafted", "Emails sent", "Replies"]
    assert len(rep.daily) == 30 and rep.daily[-1]["emails_sent"] == 3 and rep.daily[-1]["replies"] == 1
    assert rep.sources == [("sample", 8)]
    reasons = dict(rep.rejection_reasons)
    assert reasons == {"non-US location": 2, "not C2C": 1, "bench marketing post": 1, "no candidate match": 1}
    assert dict(rep.reply_kinds)["Bounces"] == 1
    by_slug = {c["slug"]: c for c in rep.candidates}
    assert by_slug["jane_doe"]["reply_rate"] == 100.0 and by_slug["maria_lopez"]["reply_rate"] == 0.0
    assert rep.pending_approvals == []


def test_file_sources_are_grouped(db, settings):  # noqa: F811
    for i, src in enumerate(["file:a.csv", "file:b.json", "api:adzuna"]):
        db.insert_job({"source": src, "title": f"Job {i}", "description": str(i)})
    assert dict(Analytics(db, settings).sources()) == {"file": 2, "api:adzuna": 1}


# ------------------------------------------------------------------ charts
def test_ranked_bars_follow_mark_specs():
    fig = ranked_bars([("A", 5), ("B", 2)], "Title")
    bar = fig.data[0]
    assert bar.orientation == "h" and bar.marker.color == SEQ_BAR and bar.marker.cornerradius == 4
    assert list(bar.text) == ["5", "2"] and "<extra></extra>" in bar.hovertemplate
    assert fig.layout.yaxis.autorange == "reversed"


def test_daily_lines_two_series_one_axis_and_label_spacing():
    daily = [{"date": f"2026-12-0{i}", "emails_sent": 2, "replies": 2, "jobs_imported": 0} for i in range(1, 4)]
    fig = daily_lines(daily)
    assert [t.line.color for t in fig.data] == SERIES and all(t.line.width == 2 for t in fig.data)
    assert "yaxis2" not in fig.layout.to_plotly_json()             # never a second y-axis
    shifts = {a.text: a.yshift for a in fig.layout.annotations}
    assert shifts == {"Emails sent": 8, "Replies": -8}              # equal end values: labels pushed apart
    far = [{"date": "2026-12-01", "emails_sent": 10, "replies": 0, "jobs_imported": 0}]
    assert {a.yshift for a in daily_lines(far).layout.annotations} == {0}


# ------------------------------------------------------------------ exports
def test_html_and_csv_export(activity, settings, tmp_path):  # noqa: F811
    rep = Analytics(activity, settings).report(30)
    out = export_html(rep, tmp_path / "r.html")
    text = out.read_text(encoding="utf-8")
    assert text.startswith("<!DOCTYPE html>") and "color-scheme: dark" in text
    assert text.count("plotly.js v") <= 2                          # library embedded once
    assert "Jane Doe" in text and "reply rate 33.3%" in text and text.count("class='card'") == 5
    rows = list(csv.DictReader(export_candidates_csv(rep, tmp_path / "c.csv").open(encoding="utf-8")))
    assert {r["slug"] for r in rows} == {"jane_doe", "arjun_mehta", "maria_lopez"}


def test_cli_analytics(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("FEEDS_FILE", str(tmp_path / "none.json"))
    main.main(["seed"])
    main.main(["filter", "run"])
    capsys.readouterr()
    assert main.main(["analytics", "summary", "--period", "0"]) == 0
    out = capsys.readouterr().out
    assert "Jobs imported 8  |  relevant 3  |  rejected 5" in out and "all time" in out
    assert main.main(["analytics", "export", "--csv"]) == 0
    assert (tmp_path / "out" / "analytics_report.html").is_file()
    assert (tmp_path / "out" / "candidate_performance.csv").is_file()
    assert main.main(["analytics", "summary", "--candidate", "ghost"]) == 1


# ------------------------------------------------------------------ Streamlit dashboard
def test_dashboard_renders(activity, settings, monkeypatch):  # noqa: F811
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("DB_PATH", str(activity.path))
    at = AppTest.from_file(str(main.PROJECT_ROOT / "dashboard.py"), default_timeout=60).run()
    assert not at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Emails sent"] == "3" and metrics["Replies"] == "1"
    assert len(at.get("plotly_chart")) == 5
    assert at.dataframe and at.dataframe[0].value.shape[0] == 3        # candidate table
    at.selectbox[1].select("jane_doe").run()
    assert not at.exception
    assert {m.label: m.value for m in at.metric}["Emails sent"] == "1"


def test_dashboard_without_database(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.db"))
    at = AppTest.from_file(str(main.PROJECT_ROOT / "dashboard.py"), default_timeout=60).run()
    assert not at.exception and "No database" in at.warning[0].value
