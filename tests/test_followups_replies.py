from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

import pytest

import main
from followup_sender import FollowupManager, check_value_prop, reply_subject, template_value_prop
from gmail_sender import GmailClient, OutreachError
from reply_detector import ReplyDetector, classify, message_text, strip_quoted
from resume_customizer import GeminiClient
from tests.fake_gmail import FakeGmailService
from tests.test_gmail_sender import SENDER, gmail, manager, pipeline, sample_root, settings  # noqa: F401 (fixtures)
from tests.test_resume_customizer import FakeClient

NOW = datetime.now(timezone.utc)


def client(settings, service):
    return GmailClient(settings.gmail_credentials_file, settings.gmail_token_file, service=service,
                       sleep=lambda s: None)


def detector(db, settings, service):
    return ReplyDetector(db, settings, gmail=client(settings, service))


def followups(db, settings, service, ai=None):
    return FollowupManager(db, replace(settings, followup_use_ai="never") if ai is None else settings,
                           gmail=client(settings, service), ai=ai, sleep=lambda s: None)


def backdate(db, days: int) -> None:
    """Pretend every email in the database was sent ``days`` earlier."""
    shift = f"-{days} days"
    with db.transaction() as conn:
        for table, cols in (("outreach", ("sent_at", "last_followup_at", "created_at")),
                            ("followups", ("sent_at", "created_at"))):
            for col in cols:
                conn.execute(f"UPDATE {table} SET {col}=strftime('%Y-%m-%dT%H:%M:%S+00:00', {col}, ?) "
                             f"WHERE {col} IS NOT NULL", (shift,))


@pytest.fixture
def sent(pipeline, settings, gmail):  # noqa: F811
    """Three outreach emails drafted, approved and sent through the fake Gmail."""
    mgr = manager(pipeline, settings, gmail)
    mgr.create_drafts()
    for o in pipeline.list_outreach(status="drafted"):
        mgr.approve(o["id"])
    assert [r.status for r in mgr.send_approved()] == ["sent"] * 3
    return {o["candidate_slug"]: o for o in pipeline.list_outreach(status="sent")}


# ------------------------------------------------------------------ classification
QUOTED_FOOTER = ("\n\nOn Mon, Dec 1, 2026 at 9:00 AM Sam Sender <sender@example.com> wrote:\n"
                 "> If you'd rather not receive emails like this, reply \"unsubscribe\"")


@pytest.mark.parametrize("from_, subject, headers, body, kind", [
    ("r@x.com", "Re: Java Developer", {}, "Thanks! Can we talk at 3pm?" + QUOTED_FOOTER, "reply"),
    ("r@x.com", "Re: Java Developer", {}, "Please unsubscribe me." + QUOTED_FOOTER, "opt_out"),
    ("r@x.com", "Re: hi", {}, "Not interested, please remove me from your list", "opt_out"),
    ("r@x.com", "Re: hi", {}, "Stop emailing me.", "opt_out"),
    ("r@x.com", "Automatic reply: Java Developer", {}, "I am out of the office until Monday.", "auto_reply"),
    ("r@x.com", "Re: Java Developer", {"Auto-Submitted": "auto-replied"}, "Away.", "auto_reply"),
    ("r@x.com", "Out of Office", {}, "Back next week; unsubscribe link below", "auto_reply"),
    ("mailer-daemon@googlemail.com", "Delivery Status Notification (Failure)", {}, "Address not found", "bounce"),
    ("postmaster@corp.com", "Undeliverable: Java Developer", {}, "", "bounce"),
])
def test_classify(from_, subject, headers, body, kind):
    assert classify(from_, subject, {k.lower(): v for k, v in headers.items()}, body) == kind


def test_strip_quoted_variants():
    outlook = "Sounds good.\n\nFrom: Sam Sender\nSent: Monday\nTo: Priya\nSubject: Java\n\nreply unsubscribe"
    assert strip_quoted(outlook) == "Sounds good."
    wrapped = "Call me.\nOn Mon, Dec 1, 2026 at 9:00 AM Sam Sender <\nsender@example.com> wrote:\n> old"
    assert strip_quoted(wrapped) == "Call me."
    assert strip_quoted("Line\n> quoted\nmore") == "Line\nmore"


def test_message_text_html_fallback():
    service = FakeGmailService()
    mid = service.add_incoming("t1", "a@b.com", "Hi", "<p>Hello <b>there</b></p>", html=True)
    assert "Hello" in message_text(service.inbox_message(mid, "full"))


# ------------------------------------------------------------------ reply sync
def test_thread_reply_marks_replied(sent, pipeline, settings, gmail):  # noqa: F811
    jane = sent["jane_doe"]
    gmail.add_incoming(jane["gmail_thread_id"], "Priya Sharma <priya.sharma@example.com>",
                       "Re: " + jane["subject"], "Thanks, is Jane free Thursday?" + QUOTED_FOOTER)
    gmail.add_incoming(None, "newsletter@shop.example", "Sale!", "50% off")        # unrelated mail
    det = detector(pipeline, settings, gmail)
    result = det.sync()
    assert (result.matched, result.kinds["reply"]) == (1, 1)
    o = pipeline.get_outreach(jane["id"])
    assert o["replied"] == 1 and o["replied_at"]
    [r] = pipeline.list_replies()
    assert r["matched_by"] == "thread" and r["snippet"] == "Thanks, is Jane free Thursday?"
    assert "after:" in gmail.queries[-1] and "-from:me" in gmail.queries[-1]
    # Running again records nothing new.
    assert det.sync().matched == 0
    assert len(pipeline.list_replies()) == 1


def test_address_match_for_new_thread(sent, pipeline, settings, gmail):  # noqa: F811
    arjun = sent["arjun_mehta"]
    gmail.add_incoming(None, "kevin.brooks@example.org", "About Arjun Mehta", "Send me Arjun's rate please.")
    gmail.add_incoming(None, "kevin.brooks@example.org", "Older note", "hello",
                       when=NOW - timedelta(days=3))                                  # before we emailed
    det = detector(pipeline, settings, gmail)
    result = det.sync(days=10)
    assert result.matched == 1
    [r] = pipeline.list_replies()
    assert r["outreach_id"] == arjun["id"] and r["matched_by"] == "address"


def test_opt_out_reply_suppresses_address(sent, pipeline, settings, gmail):  # noqa: F811
    maria = sent["maria_lopez"]
    gmail.add_incoming(maria["gmail_thread_id"], maria["recruiter_email"], "Re: hi",
                       "Please take me off your list." + QUOTED_FOOTER)
    result = detector(pipeline, settings, gmail).sync()
    assert result.kinds["opt_out"] == 1 and result.opted_out == [maria["recruiter_email"]]
    assert pipeline.is_opted_out(maria["recruiter_email"])
    assert pipeline.get_outreach(maria["id"])["replied"] == 1


def test_auto_reply_is_not_a_reply(sent, pipeline, settings, gmail):  # noqa: F811
    jane = sent["jane_doe"]
    gmail.add_incoming(jane["gmail_thread_id"], jane["recruiter_email"], "Automatic reply: " + jane["subject"],
                       "I'm out until Monday.", headers={"Auto-Submitted": "auto-replied"})
    result = detector(pipeline, settings, gmail).sync()
    assert result.kinds["auto_reply"] == 1
    assert pipeline.get_outreach(jane["id"])["replied"] == 0


def test_bounce_suppresses_and_blocks_followups(sent, pipeline, settings, gmail):  # noqa: F811
    arjun = sent["arjun_mehta"]
    gmail.add_incoming(None, "mailer-daemon@googlemail.com", "Delivery Status Notification (Failure)",
                       f"Address not found: {arjun['recruiter_email']}",
                       headers={"X-Failed-Recipients": arjun["recruiter_email"]})
    result = detector(pipeline, settings, gmail).sync()
    assert result.kinds["bounce"] == 1
    o = pipeline.get_outreach(arjun["id"])
    assert o["bounced"] == 1 and o["replied"] == 0
    assert pipeline.is_opted_out(arjun["recruiter_email"])
    backdate(pipeline, 8)
    due = followups(pipeline, settings, gmail).due()
    assert arjun["id"] not in [d["id"] for d in due]


def test_sync_window(sent, pipeline, settings, gmail):  # noqa: F811
    det = detector(pipeline, settings, gmail)
    oldest = datetime.fromisoformat(pipeline.oldest_unreplied_sent_at())
    assert abs((det.window_start() - oldest).total_seconds()) < 1
    det.sync()
    # Next sync resumes one day before the last one, not from the oldest email again.
    backdate(pipeline, 20)
    start = det.window_start()
    assert NOW - timedelta(days=1, minutes=5) < start < NOW
    assert det.window_start(days=3) < NOW - timedelta(days=2)


# ------------------------------------------------------------------ follow-ups
def test_followup_eligibility_and_threading(sent, pipeline, settings, gmail):  # noqa: F811
    fm = followups(pipeline, settings, gmail)
    assert fm.due() == []                                  # nothing is 7 days old yet
    backdate(pipeline, 8)
    assert len(fm.due()) == 3
    sync, outcomes = fm.create_drafts(limit=1)
    assert sync is not None and sync.scanned == 0
    [made] = [o for o in outcomes if o.followup_id]
    f = pipeline.get_followup(made.followup_id)
    o = pipeline.get_outreach(f["outreach_id"])
    assert f["subject"] == "Re: " + o["subject"] and f["sequence"] == 1
    assert f["in_reply_to"] == o["rfc_message_id"] and f["value_source"] == "template"
    draft = gmail.drafts[f["gmail_draft_id"]]
    assert draft["thread_id"] == o["gmail_thread_id"]      # same Gmail thread
    msg = BytesParser(policy=policy.default).parsebytes(draft["raw"])
    assert msg["In-Reply-To"] == o["rfc_message_id"] and msg["References"] == o["rfc_message_id"]
    assert any((p.get_filename() or "").endswith(".docx") for p in msg.walk())   # resume re-attached
    assert "Following up on my note about" in f["body"] and "unsubscribe" in f["body"]
    # Only approved follow-ups are sent.
    assert fm.send_approved()[1] == []
    fm.approve(f["id"])
    _, [res] = fm.send_approved()
    assert res.status == "sent"
    o = pipeline.get_outreach(o["id"])
    assert o["followup_count"] == 1 and o["last_followup_at"]
    first_rfc = pipeline.get_followup(f["id"])["rfc_message_id"]
    # Second follow-up: chained References, replies to the first follow-up.
    backdate(pipeline, 8)
    _, outcomes = fm.create_drafts(limit=3)
    f2 = next(pipeline.get_followup(x.followup_id) for x in outcomes
              if x.followup_id and x.outreach_id == o["id"])
    assert f2["sequence"] == 2 and f2["in_reply_to"] == first_rfc
    assert f2["references_ids"] == f"{o['rfc_message_id']} {first_rfc}"
    assert f2["subject"] == f["subject"]                    # no "Re: Re:"


def test_max_followups_respected(sent, pipeline, settings, gmail):  # noqa: F811
    fm = followups(pipeline, replace(settings, max_followups=1), gmail)
    backdate(pipeline, 8)
    _, outcomes = fm.create_drafts()
    for x in outcomes:
        fm.approve(x.followup_id)
    fm.send_approved()
    backdate(pipeline, 8)
    assert fm.due() == []


def test_reply_after_approval_cancels_followup(sent, pipeline, settings, gmail):  # noqa: F811
    fm = followups(pipeline, settings, gmail)
    backdate(pipeline, 8)
    _, outcomes = fm.create_drafts()
    for x in outcomes:
        fm.approve(x.followup_id)
    jane = sent["jane_doe"]
    gmail.add_incoming(jane["gmail_thread_id"], jane["recruiter_email"], "Re: hi", "Yes, let's talk.")
    sync, results = fm.send_approved()
    assert sync.kinds["reply"] == 1 and sync.cancelled_followups == 1
    assert len(results) == 2 and all(r.status == "sent" for r in results)
    jane_f = pipeline.list_followups(outreach_id=jane["id"])[0]
    assert jane_f["status"] == "cancelled" and jane_f["error"] == "recruiter replied"
    assert jane_f["gmail_draft_id"] not in gmail.drafts


def test_cancelled_followup_is_not_redrafted(sent, pipeline, settings, gmail):  # noqa: F811
    fm = followups(pipeline, settings, gmail)
    backdate(pipeline, 8)
    _, outcomes = fm.create_drafts()
    fm.cancel(outcomes[0].followup_id)
    _, again = fm.create_drafts()
    assert outcomes[0].outreach_id not in [x.outreach_id for x in again]


def test_opted_out_recipient_skipped_and_blocked(sent, pipeline, settings, gmail):  # noqa: F811
    fm = followups(pipeline, settings, gmail)
    backdate(pipeline, 8)
    jane = sent["jane_doe"]
    _, outcomes = fm.create_drafts()
    jane_f = next(x for x in outcomes if x.outreach_id == jane["id"])
    pipeline.add_opt_out(jane["recruiter_email"], "phone call")
    with pytest.raises(OutreachError, match="opted out"):
        fm.approve(jane_f.followup_id)
    fm.cancel(jane_f.followup_id)
    backdate(pipeline, 8)
    with pipeline.transaction() as conn:                   # allow re-evaluation despite the cancellation
        conn.execute("DELETE FROM followups WHERE id=?", (jane_f.followup_id,))
    _, again = fm.create_drafts()
    assert next(x for x in again if x.outreach_id == jane["id"]).skipped.endswith("has opted out")


def test_local_only_requires_known_message_id(sent, pipeline, settings, gmail):  # noqa: F811
    backdate(pipeline, 8)
    with pipeline.transaction() as conn:
        conn.execute("UPDATE outreach SET rfc_message_id=NULL")
    _, outcomes = followups(pipeline, settings, gmail).create_drafts(local_only=True)
    assert all("Message-ID unknown" in x.skipped for x in outcomes)
    # With Gmail available, the Message-ID is looked up and drafting proceeds.
    _, outcomes = followups(pipeline, settings, gmail).create_drafts()
    assert all(x.followup_id for x in outcomes)


# ------------------------------------------------------------------ value proposition
JANE = {"name": "Jane Doe", "primary_role": "Java Developer", "experience_years": 8,
        "skills": ["Java", "Spring Boot", "Kafka", "AWS"]}


def test_template_value_prop_and_subject():
    assert template_value_prop(JANE, ["Java", "Kafka", "AWS"]) == (
        "Jane brings 8+ years as a Java Developer, with hands-on Java and Kafka experience "
        "that lines up with your requirements.")
    assert template_value_prop({**JANE, "experience_years": None}, []) == \
        "Jane's background as a Java Developer lines up with what you described."
    assert reply_subject("Re: Hello") == "Re: Hello" and reply_subject("Hello") == "Re: Hello"


@pytest.mark.parametrize("text, problem", [
    ("Jane's 8 years of Java and Kafka work map directly onto your event-driven platform.", None),
    ("Jane has deep GraphQL experience that fits your API work perfectly well.", "GraphQL"),
    ("Jane cut latency by 40% using Java and Kafka on your kind of platform.", "numbers"),
    ("Jane is an AWS certified Java developer ready for your platform team.", "certification"),
    ("Too short.", "length"),
    ("Jane writes production Rust and Java services for platforms like yours.", "Rust"),
    ("Maria's hands-on Java and Kafka work maps directly onto your platform.", "by name"),
])
def test_check_value_prop(text, problem):
    result = check_value_prop(text, JANE, ["Java", "Kafka"])
    assert (result is None) if problem is None else (problem in result)


def test_ai_value_prop_used_and_guarded(sent, pipeline, settings, gmail):  # noqa: F811
    backdate(pipeline, 8)
    good = {"value_proposition": "Jane's hands-on Java and Spring Boot work matches your microservices stack."}
    bad = {"value_proposition": "Jane is a GraphQL and Rust expert who would excel in this role immediately."}
    ai = GeminiClient("k", "m", client=FakeClient([good, bad, bad]), sleep=lambda s: None)
    fm = FollowupManager(pipeline, settings, gmail=client(settings, gmail), ai=ai, sleep=lambda s: None)
    _, outcomes = fm.create_drafts()
    sources = sorted(pipeline.get_followup(x.followup_id)["value_source"] for x in outcomes)
    assert sources == ["ai", "template", "template"]
    assert any("AI text rejected" in x.note for x in outcomes)


# ------------------------------------------------------------------ CLI
def test_cli_followup_and_reply_commands(tmp_path, monkeypatch, capsys):
    for k, v in {"DB_PATH": tmp_path / "c.db", "LOG_DIR": tmp_path / "logs", "OUTPUT_DIR": tmp_path / "out",
                 "GMAIL_CREDENTIALS_FILE": tmp_path / "c.json", "GMAIL_TOKEN_FILE": tmp_path / "t.json"}.items():
        monkeypatch.setenv(k, str(v))
    for k, v in {"GMAIL_SENDER": SENDER, "SENDER_NAME": "Sam", "SENDER_POSTAL_ADDRESS": "1 Main St, X, TX"}.items():
        monkeypatch.setenv(k, v)
    main.main(["init"])
    capsys.readouterr()
    assert main.main(["followups", "due"]) == 0
    assert "0 thread(s) due" in capsys.readouterr().out
    assert main.main(["followups", "draft", "--local-only"]) == 0
    assert "No follow-ups are due." in capsys.readouterr().out
    assert main.main(["replies", "sync"]) == 1
    assert "enable 'Gmail API'" in capsys.readouterr().err
    assert main.main(["replies", "list"]) == 0
    assert main.main(["followups", "send"]) == 0
    assert "Nothing to send" in capsys.readouterr().out
