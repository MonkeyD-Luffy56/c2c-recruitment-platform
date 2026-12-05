"""End-to-end: the batch pipeline across its whole lifecycle, the CLI and the interactive menu."""
import json
from dataclasses import replace

import pytest

import main
from analytics import Analytics
from gmail_sender import OutreachManager
from followup_sender import FollowupManager
from job_discovery import HttpClient, JobDiscovery
from pipeline import Pipeline
from resume_customizer import BasicEngine
from tests.fakes import FakeSession
from tests.test_followups_replies import backdate, client
from tests.test_gmail_sender import gmail, sample_root, settings  # noqa: F401 (fixtures)

SAMPLE_FEED = main.PROJECT_ROOT / "data" / "samples" / "sample_feed.xml"


def make_pipeline(db, settings, gmail_service, progress=None):  # noqa: F811
    disc = JobDiscovery(db, settings, http=HttpClient("t", session=FakeSession({}), sleep=lambda s: None))
    return Pipeline(db, settings, gmail=client(settings, gmail_service), discovery=disc,
                    resume_engine=BasicEngine(), progress=progress, sleep=lambda s: None)


@pytest.fixture
def env(db, settings, tmp_path):  # noqa: F811
    feeds = tmp_path / "feeds.json"
    feeds.write_text(json.dumps({"feeds": [{"name": "example", "url": str(SAMPLE_FEED)}]}), encoding="utf-8")
    s = replace(settings, feeds_file=feeds, gemini_api_key="")
    # Recruiter posts the user pasted in earlier (stand-in for `discover post`).
    JobDiscovery(db, s, http=HttpClient("t", session=FakeSession({}), sleep=lambda x: None)).ingest(
        json.loads(main.SAMPLE_JOBS.read_text(encoding="utf-8"))["jobs"], source="sample")
    return s


def statuses(result):
    return {s.name: s.status for s in result.steps}


def test_full_lifecycle(db, env, gmail):  # noqa: F811
    lines: list[str] = []
    # Run 1: discover (feed), filter, tailor, draft. Nothing is sent.
    r1 = make_pipeline(db, env, gmail, progress=lines.append).run(pdf="never")
    st = statuses(r1)
    assert not r1.failed, r1.lines()
    assert st["preflight"] == "warning"                      # no Gemini key -> basic engine
    assert st["discovery"] == "ok" and r1.step("discovery").data["new_jobs"] == 3
    assert r1.step("tailor").data["tailored"] == 5
    assert r1.step("outreach").data["drafted"] == 5
    assert st["send"] == "skipped" and "drafts.send" not in gmail.calls
    assert r1.step("summary").data["waiting_for_approval"] == 5
    assert len(lines) == len(r1.steps)                       # progress reported live

    # A person reviews and approves every draft; run 2 sends only after confirmation.
    om = OutreachManager(db, env, gmail=client(env, gmail))
    for o in db.list_outreach(status="drafted"):
        om.approve(o["id"])
    asked = []
    r2 = make_pipeline(db, env, gmail).run(discover=False, pdf="never", send_approved=True,
                                           confirm_send=lambda a, b: asked.append((a, b)) or True)
    assert asked == [(5, 0)] and r2.step("send").detail == "5 sent, 0 failed"
    sent = {o["candidate_slug"] + str(o["job_id"]): o for o in db.list_outreach(status="sent")}
    assert len(sent) == 5

    # A week later: one recruiter replies, one address bounces.
    replied, bounced = list(sent.values())[:2]
    gmail.add_incoming(replied["gmail_thread_id"], replied["recruiter_email"], "Re: hi", "Interested, call me.")
    gmail.add_incoming(bounced["gmail_thread_id"], "mailer-daemon@googlemail.com",
                       "Delivery Status Notification (Failure)", "Address not found")
    backdate(db, 8)
    r3 = make_pipeline(db, env, gmail).run(discover=False, pdf="never")
    assert "replies 1" in r3.step("replies").detail and "bounces 1" in r3.step("replies").detail
    assert r3.step("followups").data["drafted"] == 3        # only the three silent threads
    assert r3.step("outreach").data["drafted"] == 0
    assert db.is_opted_out(bounced["recruiter_email"])

    # Approved follow-ups are not sent when the person declines the confirmation.
    fm = FollowupManager(db, env, gmail=client(env, gmail))
    for f in db.list_followups(status="drafted"):
        fm.approve(f["id"])
    r4 = make_pipeline(db, env, gmail).run(discover=False, pdf="never", send_approved=True,
                                           confirm_send=lambda a, b: False)
    assert "not sent (not confirmed)" in r4.step("send").detail
    assert len(db.list_followups(status="approved")) == 3

    ov = Analytics(db, env).overview(None)
    assert (ov.emails_sent, ov.replies, ov.bounces, ov.followups_sent) == (5, 1, 1, 0)
    assert ov.reply_rate == pytest.approx(0.2)
    assert [e["event"] for e in db.recent_activity(500)].count("pipeline_run") == 4


def test_pipeline_stops_without_candidates(db, env, gmail, tmp_path):  # noqa: F811
    bad = tmp_path / "cands.json"
    bad.write_text('{"candidates": [{"slug": "x"}]}', encoding="utf-8")
    r = make_pipeline(db, replace(env, candidates_file=bad), gmail).run()
    assert [s.name for s in r.steps] == ["preflight", "candidates"]
    assert r.failed[0].name == "candidates" and "missing required fields" in r.failed[0].detail


def test_pipeline_continues_without_active_candidates(db, env, gmail, tmp_path):  # noqa: F811
    cands = json.loads(main.SAMPLE_CANDIDATES.read_text(encoding="utf-8"))
    for c in cands["candidates"]:
        c["active"] = False
    f = tmp_path / "inactive.json"
    f.write_text(json.dumps(cands), encoding="utf-8")
    r = make_pipeline(db, replace(env, candidates_file=f), gmail).run(pdf="never")
    st = statuses(r)
    assert not r.failed
    assert st["candidates"] == "warning" and "no active candidates" in r.step("candidates").detail
    assert st["discovery"] == "skipped" and st["replies"] == "ok"       # replies still synced
    assert r.step("outreach").data["drafted"] == 0
    assert all(not c["active"] for c in db.list_candidates())            # file setting is respected


def test_deactivated_candidates_get_no_drafts_tailoring_or_followups(db, env, gmail, tmp_path):  # noqa: F811
    """Regression: a scheduled run drafted emails for deactivated sample candidates' old matches."""
    p = make_pipeline(db, env, gmail)
    p.run(pdf="never")                                       # matches + resumes + drafts while active
    om = OutreachManager(db, env, gmail=client(env, gmail))
    first = db.list_outreach(status="drafted")[0]
    om.approve(first["id"])
    om.send_approved()                                       # one thread now eligible for follow-ups
    for o in db.list_outreach(status="drafted"):
        om.cancel(o["id"])
    with db.transaction() as conn:                           # pretend drafts were never made
        conn.execute("UPDATE job_matches SET status='resume_ready' WHERE status='drafted'")
        conn.execute("DELETE FROM outreach WHERE status='cancelled'")
    cands = json.loads(main.SAMPLE_CANDIDATES.read_text(encoding="utf-8"))
    for c in cands["candidates"]:
        c["active"] = False
    f = tmp_path / "inactive.json"
    f.write_text(json.dumps(cands), encoding="utf-8")
    backdate(db, 8)
    r = make_pipeline(db, replace(env, candidates_file=f), gmail).run(pdf="never")
    assert r.step("outreach").data["drafted"] == 0
    assert r.step("followups").data["drafted"] == 0
    assert db.list_outreach(status="drafted") == []
    skipped = OutreachManager(db, replace(env, candidates_file=f), gmail=client(env, gmail)).create_drafts()
    assert skipped and all(o.skipped.endswith("is inactive") for o in skipped)


def test_pipeline_without_outreach_settings_or_gmail(db, env):  # noqa: F811
    from gmail_sender import GmailClient

    no_gmail = GmailClient(env.gmail_credentials_file, env.gmail_token_file)   # not configured
    p = Pipeline(db, replace(env, sender_postal_address=""), gmail=no_gmail, resume_engine=BasicEngine(),
                 discovery=JobDiscovery(db, env, http=HttpClient("t", session=FakeSession({}), sleep=lambda s: None)))
    r = p.run(pdf="never", send_approved=True, confirm_send=lambda a, b: True)
    st = statuses(r)
    assert not r.failed
    assert "Gmail not set up" in r.step("preflight").detail
    assert st["replies"] == st["outreach"] == st["followups"] == st["send"] == "skipped"
    assert r.step("tailor").data["tailored"] == 5            # 3 pasted posts + 2 relevant feed jobs


def test_pipeline_local_drafts_when_gmail_missing(db, env):  # noqa: F811
    from gmail_sender import GmailClient

    p = Pipeline(db, env, gmail=GmailClient(env.gmail_credentials_file, env.gmail_token_file),
                 resume_engine=BasicEngine(), discovery=JobDiscovery(
                     db, env, http=HttpClient("t", session=FakeSession({}), sleep=lambda s: None)))
    r = p.run(pdf="never")
    assert "local .eml" in r.step("outreach").detail and r.step("outreach").data["drafted"] == 5


# ------------------------------------------------------------------ CLI & menu
@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    for k, v in {"DB_PATH": tmp_path / "c.db", "LOG_DIR": tmp_path / "logs", "OUTPUT_DIR": tmp_path / "out",
                 "FEEDS_FILE": tmp_path / "none.json", "GMAIL_CREDENTIALS_FILE": tmp_path / "c.json",
                 "GMAIL_TOKEN_FILE": tmp_path / "t.json"}.items():
        monkeypatch.setenv(k, str(v))
    for k, v in {"GEMINI_API_KEY": "", "GMAIL_SENDER": "s@example.com", "SENDER_NAME": "Sam",
                 "SENDER_POSTAL_ADDRESS": "1 Main St, Dallas, TX", "RESUME_PDF_EXPORT": "never"}.items():
        monkeypatch.setenv(k, v)


def test_cli_pipeline(cli_env, capsys):
    main.main(["seed"])
    capsys.readouterr()
    assert main.main(["pipeline", "run", "--no-pdf", "--daily-limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "drafts only, nothing is sent" in out
    assert "[OK  ] outreach    2 draft(s) created (local .eml); 1 skipped" in out
    assert "[SKIP] send" in out


def test_interactive_menu(cli_env, monkeypatch, capsys):
    main.main(["seed"])
    capsys.readouterr()
    answers = iter(["1", "42", "3", "1", "5", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main.main([]) == 0
    out = capsys.readouterr().out
    assert "> python main.py config-check" in out and "Candidate configuration: OK" in out
    assert "Unknown option." in out
    assert "> python main.py candidates list" in out and "jane_doe" in out
    assert "> python main.py filter run" in out and "Processed 8 job(s)" in out


def test_menu_handles_bad_input_and_eof(cli_env, monkeypatch, capsys):
    answers = iter(["4", "2", ""])        # import a file but give no path -> handled, then EOF
    def fake_input(prompt=""):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError
    monkeypatch.setattr("builtins.input", fake_input)
    assert main.main([]) == 0                               # EOF ends the menu cleanly
    captured = capsys.readouterr()
    assert "> python main.py discover import" in captured.out
    assert "File not found" in captured.err                 # the command reported the problem; menu kept going
