import json
import re
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

import main
from client_config import load_candidates, sync_candidates_to_db
from core.sample_resumes import create_sample_resumes
from core.settings import Settings
from gmail_sender import (
    ComposedEmail,
    DraftMissing,
    EmailComposer,
    GmailClient,
    GmailError,
    GmailNotConfigured,
    OutreachError,
    OutreachManager,
    build_hook,
)
from job_discovery import HttpClient, JobDiscovery
from job_filter import JobFilter
from resume_customizer import BasicEngine, ResumeCustomizer
from tests.fake_gmail import FakeGmailService, http_error
from tests.fakes import FakeSession

SENDER = "sender@example.com"


@pytest.fixture(scope="module")
def sample_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("proj")
    create_sample_resumes(root)
    return root


@pytest.fixture
def settings(tmp_path, sample_root):
    s = Settings.load(env_file=tmp_path / "none.env")
    return replace(s, project_root=sample_root, output_dir=tmp_path / "output", gmail_sender=SENDER,
                   sender_name="Sam Sender", sender_company="Example Staffing LLC", sender_phone="555-010-0000",
                   sender_postal_address="100 Main St, Suite 5, Dallas, TX 75201",
                   gmail_credentials_file=tmp_path / "creds" / "credentials.json",
                   gmail_token_file=tmp_path / "creds" / "token.json", send_delay_seconds=0,
                   feeds_file=tmp_path / "none.json", outreach_template_file=main.PROJECT_ROOT
                   / "data" / "templates" / "outreach_email.txt")


@pytest.fixture
def gmail():
    return FakeGmailService(SENDER)


def manager(db, settings, gmail_service):
    client = GmailClient(settings.gmail_credentials_file, settings.gmail_token_file, service=gmail_service,
                         sleep=lambda s: None)
    return OutreachManager(db, settings, gmail=client, sleep=lambda s: None)


@pytest.fixture
def pipeline(db, settings, sample_root):
    """Seed candidates + sample jobs, filter, and tailor resumes (basic engine, DOCX only)."""
    sync_candidates_to_db(db, load_candidates(main.SAMPLE_CANDIDATES), sample_root)
    disc = JobDiscovery(db, settings, http=HttpClient("t", session=FakeSession({}), sleep=lambda s: None))
    disc.ingest(json.loads(main.SAMPLE_JOBS.read_text(encoding="utf-8"))["jobs"], source="sample")
    JobFilter().run(db)
    ResumeCustomizer(db, settings, engine=BasicEngine()).tailor_matches(pdf="never")
    return db


# ------------------------------------------------------------------ composition
CAND = {"name": "José Núñez", "email": "jose@example.com", "primary_role": "Java Developer",
        "experience_years": 8, "work_authorization": "H1B", "availability": "Immediate",
        "location": "Dallas, TX", "open_to_relocation": True}
JOB = {"id": 1, "title": "Senior Java Developer", "company": "Acme", "location": "Plano, TX",
       "contact_name": "Priya Sharma", "contact_email": "priya@example.com"}


def test_build_hook():
    assert build_hook("Jane", "Java Developer", ["Java", "Kafka", "AWS", "Docker"]) == \
        "Jane's hands-on experience with Java, Kafka, and AWS maps directly to what you're looking for."
    assert "Java and Kafka maps" in build_hook("Jane", "Java Developer", ["Java", "Kafka"])
    assert "background as a Java Developer" in build_hook("Jane", "Java Developer", [])


def test_compose_email(settings, tmp_path):
    att = tmp_path / "r.pdf"
    att.write_bytes(b"%PDF-1.4")
    e = EmailComposer(settings).compose(CAND, JOB, ["Java", "Spring Boot", "Kafka"], att, timestamp=1700000000)
    assert e.subject == "Senior Java Developer - José Núñez (Java Developer, 8+ yrs, H1B) | C2C"
    assert e.body_text.startswith("Hi Priya,")
    assert "opening for Senior Java Developer at Acme in Plano, TX and wanted" in e.body_text
    assert "a Java Developer with 8+ years of experience" in e.body_text
    assert "José's hands-on experience with Java, Spring Boot, and Kafka" in e.body_text
    assert "Dallas, TX (open to relocation)" in e.body_text
    assert "100 Main St, Suite 5, Dallas, TX 75201" in e.body_text and "unsubscribe" in e.body_text
    assert "$" not in e.body_text and "\n\n\n" not in e.body_text
    assert e.attachment_name == "Jose_Nunez_Resume_1700000000.pdf"
    assert e.cc == [] and e.bcc == []


@pytest.mark.parametrize("title, expected", [
    ("Senior Java Developer (C2C)", "Senior Java Developer"),
    ("Java Microservices Developer - C2C - Irving, TX", "Java Microservices Developer"),
    ("Snowflake Data Engineer (Remote, US)", "Snowflake Data Engineer"),
    ("Data Engineer - Spark/Snowflake", "Data Engineer - Spark/Snowflake"),
    ("Backend Engineer (Java/Kotlin)", "Backend Engineer (Java/Kotlin)"),
    ("React Developer | Hybrid | Contract", "React Developer"),
    ("C2C", "C2C"),
])
def test_display_title(title, expected):
    from gmail_sender import display_title

    assert display_title(title) == expected


def test_remote_location_phrase(settings, tmp_path):
    att = tmp_path / "r.pdf"
    att.write_bytes(b"%PDF")
    e = EmailComposer(settings).compose(CAND, {**JOB, "location": "Remote (USA)"}, [], att)
    assert "at Acme (remote) and wanted" in e.body_text


def test_compose_optional_fields_and_cc(settings, tmp_path):
    att = tmp_path / "r.docx"
    att.write_bytes(b"PK")
    s = replace(settings, outreach_cc_candidate=True, outreach_bcc="log@example.com", sender_company="",
                sender_phone="")
    job = {**JOB, "contact_name": None, "company": None, "location": None}
    cand = {**CAND, "experience_years": None, "work_authorization": None, "open_to_relocation": False}
    e = EmailComposer(s).compose(cand, job, [], att)
    assert e.body_text.startswith("Hello,")
    assert "opening for Senior Java Developer and wanted" in e.body_text
    assert "Work authorization: Available on request" in e.body_text
    assert e.cc == ["jose@example.com"] and e.bcc == ["log@example.com"]
    assert re.fullmatch(r"Jose_Nunez_Resume_\d+\.docx", e.attachment_name)


@pytest.mark.parametrize("template, message", [
    ("Hello $candidate_name", "Subject"),
    ("Subject: Hi\n$not_a_field", "Unknown template placeholders"),
    ("Subject: Hi\nCost: $", "invalid"),
])
def test_template_validation(settings, template, message):
    with pytest.raises(OutreachError, match=message):
        EmailComposer(settings, template_text=template)


def test_template_must_keep_compliance_footer(settings, tmp_path):
    att = tmp_path / "r.pdf"
    att.write_bytes(b"%PDF")
    c = EmailComposer(settings, template_text="Subject: $job_title\nHi, see attached.\n$sender_name")
    with pytest.raises(OutreachError, match="CAN-SPAM"):
        c.compose(CAND, JOB, [], att)


def test_mime_structure(tmp_path):
    att = tmp_path / "r.pdf"
    att.write_bytes(b"%PDF-1.4 data")
    e = ComposedEmail("Sam Sender", SENDER, "Priya Sharma", "priya@example.com", "Hello", "Line 1\n\nLine <2>",
                      cc=["c@example.com"], bcc=["b@example.com"], attachment_path=att,
                      attachment_name="Jane_Resume_1.pdf", in_reply_to="<abc@mail.gmail.com>")
    msg = BytesParser(policy=policy.default).parsebytes(e.raw())
    assert msg["To"] == "Priya Sharma <priya@example.com>" and msg["Bcc"] == "b@example.com"
    assert msg["In-Reply-To"] == msg["References"] == "<abc@mail.gmail.com>"
    parts = [(p.get_content_type(), p.get_filename()) for p in msg.walk() if not p.is_multipart()]
    assert parts == [("text/plain", None), ("text/html", None), ("application/pdf", "Jane_Resume_1.pdf")]
    html_part = next(p for p in msg.walk() if p.get_content_type() == "text/html")
    assert "Line &lt;2&gt;" in html_part.get_content()


# ------------------------------------------------------------------ Gmail client
def test_gmail_client_retries_and_errors(tmp_path, gmail):
    sleeps = []
    c = GmailClient(tmp_path / "c.json", tmp_path / "t.json", service=gmail, sleep=sleeps.append)
    gmail.fail["drafts.create"] = [http_error(503), ConnectionResetError("reset")]
    d = c.create_draft(b"Subject: x\r\n\r\nbody")
    assert d["draft_id"] in gmail.drafts and len(sleeps) == 2
    assert not c.draft_exists("nope")
    with pytest.raises(DraftMissing):
        c.send_draft("nope")
    gmail.fail["drafts.send"] = [http_error(403)]
    with pytest.raises(GmailError) as exc:
        c.send_draft(d["draft_id"])
    assert exc.value.status == 403 and "gmail auth" in str(exc.value)
    gmail.fail["drafts.delete"] = [http_error(400)]
    with pytest.raises(GmailError, match="failed \\(400\\)"):
        c.delete_draft(d["draft_id"])


def test_gmail_not_configured(tmp_path):
    c = GmailClient(tmp_path / "missing.json", tmp_path / "token.json")
    with pytest.raises(GmailNotConfigured, match="enable 'Gmail API'"):
        c.ensure_ready()
    (tmp_path / "missing.json").write_text("{}")
    with pytest.raises(GmailNotConfigured, match="gmail auth"):
        c.ensure_ready()


# ------------------------------------------------------------------ drafting
def test_create_drafts_end_to_end(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    outcomes = mgr.create_drafts()
    made = [o for o in outcomes if o.outreach_id]
    assert sorted(o.candidate_slug for o in made) == ["arjun_mehta", "jane_doe", "maria_lopez"]
    assert all(o.note == "saved to Gmail Drafts" for o in made)
    assert len(gmail.drafts) == 3
    jane = next(o for o in pipeline.list_outreach() if o["candidate_slug"] == "jane_doe")
    assert jane["status"] == "drafted" and jane["recruiter_email"] == "priya.sharma@example.com"
    assert "Jane's hands-on experience with Java, Spring Boot, and Microservices" in jane["body"]
    assert Path(jane["eml_path"]).is_file() and jane["gmail_draft_id"] in gmail.drafts
    raw = gmail.drafts[jane["gmail_draft_id"]]["raw"]
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert msg["From"] == f"Sam Sender <{SENDER}>"
    assert any(p.get_filename() and p.get_filename().startswith("Jane_Doe_Resume_") for p in msg.walk())
    assert pipeline.list_matches(candidate="jane_doe", status="drafted")
    # Second run: nothing new
    assert mgr.create_drafts() == []                       # matches moved to 'drafted'
    # Even if a match is reset by hand, the outreach table still blocks a duplicate.
    with pipeline.transaction() as conn:
        conn.execute("UPDATE job_matches SET status='resume_ready' WHERE status='drafted'")
    again = mgr.create_drafts()
    assert {o.skipped for o in again} == {"already drafted for this job"}
    assert gmail.calls.count("drafts.send") == 0          # drafting never sends


def test_create_drafts_for_selected_jobs_only(pipeline, settings, gmail):
    target = next(m["job_id"] for m in pipeline.list_matches(status="resume_ready")
                  if m["candidate_slug"] == "maria_lopez")
    outcomes = manager(pipeline, settings, gmail).create_drafts(job_ids=[target])
    assert [(o.job_id, bool(o.outreach_id)) for o in outcomes] == [(target, True)]
    assert len(gmail.drafts) == 1


def test_draft_rules(pipeline, settings, gmail):
    db = pipeline
    db.add_opt_out("kevin.brooks@example.org", "asked")
    mgr = manager(db, replace(settings, daily_draft_limit=1), gmail)
    outcomes = {o.candidate_slug: o for o in mgr.create_drafts()}
    assert outcomes["arjun_mehta"].skipped == "kevin.brooks@example.org has opted out"
    assert sum(1 for o in outcomes.values() if o.outreach_id) == 1
    assert any("daily draft limit (1)" in (o.skipped or "") for o in outcomes.values())


def test_recruiter_cooldown_and_daily_cap(db, settings, gmail, sample_root):
    sync_candidates_to_db(db, load_candidates(main.SAMPLE_CANDIDATES), sample_root)
    cids = {c["slug"]: c["id"] for c in db.list_candidates()}
    rc = ResumeCustomizer(db, settings, engine=BasicEngine())
    jobs = []
    for i, (slug, title) in enumerate([("jane_doe", "Java Developer"), ("jane_doe", "Senior Java Developer"),
                                       ("maria_lopez", "React Developer"), ("arjun_mehta", "Data Engineer")]):
        jid, _ = db.insert_job({"source": "t", "title": title, "description": f"C2C {i} Dallas, TX",
                                "contact_email": "same.recruiter@example.com"})
        db.save_filter_result(jid, "relevant", None, True, True,
                              [(cids[slug], 90.0 - i, ["Java"], "matched", None, "{}")])
        rc.tailor(slug, jid, pdf="never")
        jobs.append(jid)
    outcomes = manager(db, settings, gmail).create_drafts()
    by_job = {o.job_id: o for o in outcomes}
    assert by_job[jobs[0]].outreach_id
    assert "already pitched to same.recruiter@example.com in the last 30 days" in by_job[jobs[1]].skipped
    assert by_job[jobs[2]].outreach_id                     # second candidate, same recruiter: allowed (cap 2)
    assert "already has 2 email(s) today" in by_job[jobs[3]].skipped


def test_drafting_requires_settings_and_matching_sender(pipeline, settings, gmail):
    with pytest.raises(OutreachError, match="SENDER_POSTAL_ADDRESS"):
        manager(pipeline, replace(settings, sender_postal_address=""), gmail).create_drafts()
    with pytest.raises(OutreachError, match="authorized as other@example.com"):
        manager(pipeline, settings, FakeGmailService("other@example.com")).create_drafts()


def test_local_only_drafts_then_send_creates_gmail_draft(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    outcomes = mgr.create_drafts(local_only=True, limit=1)
    assert [o.note for o in outcomes if o.outreach_id] == ["local draft only"]
    assert any(o.skipped == "--limit reached" for o in outcomes)
    assert gmail.calls == []
    oid = next(o.outreach_id for o in outcomes if o.outreach_id)
    mgr.approve(oid)
    [res] = mgr.send_approved()
    assert res.status == "sent"
    assert gmail.calls[:2] == ["getProfile", "drafts.create"]


# ------------------------------------------------------------------ approval & sending
def test_only_approved_emails_are_sent(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    mgr.create_drafts()
    assert mgr.send_approved() == []                       # nothing approved yet
    assert "drafts.send" not in gmail.calls
    drafts = pipeline.list_outreach(status="drafted", oldest_first=True)
    mgr.approve(drafts[0]["id"])
    assert [r.status for r in mgr.send_approved(dry_run=True)] == ["would_send"]
    assert "drafts.send" not in gmail.calls
    [res] = mgr.send_approved()
    assert res.status == "sent"
    o = pipeline.get_outreach(drafts[0]["id"])
    assert o["status"] == "sent" and o["sent_at"] and o["gmail_draft_id"] is None
    assert o["rfc_message_id"].startswith("<s") and o["gmail_thread_id"]
    assert pipeline.list_outreach(status="drafted").__len__() == 2
    with pytest.raises(OutreachError, match="is sent; expected drafted"):
        mgr.approve(o["id"])


def test_send_safety_checks(pipeline, settings, gmail):
    mgr = manager(pipeline, replace(settings, daily_send_limit=1), gmail)
    mgr.create_drafts()
    ids = [o["id"] for o in pipeline.list_outreach(status="drafted", oldest_first=True)]
    for i in ids:
        mgr.approve(i)
    first = pipeline.get_outreach(ids[0])
    pipeline.add_opt_out(first["recruiter_email"], "replied unsubscribe")
    results = {r.outreach_id: r for r in mgr.send_approved()}
    assert results[ids[0]].status == "cancelled"
    assert pipeline.get_outreach(ids[0])["gmail_draft_id"] not in gmail.drafts   # draft deleted
    assert results[ids[1]].status == "sent"
    assert results[ids[2]].status == "skipped" and "daily send limit" in results[ids[2]].detail


def test_vanished_draft_is_not_resent_blindly(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    mgr.create_drafts(limit=1)
    oid = pipeline.list_outreach(status="drafted")[0]["id"]
    mgr.approve(oid)
    gmail.drafts.clear()                                   # user deleted / sent it from Gmail
    [res] = mgr.send_approved()
    assert res.status == "failed" and "Sent folder" in res.detail
    assert pipeline.get_outreach(oid)["send_attempts"] == 1
    mgr.retry(oid)                                         # user checked Sent; it was not sent
    o = pipeline.get_outreach(oid)
    assert o["status"] == "approved" and o["gmail_draft_id"] is None
    [res] = mgr.send_approved()
    assert res.status == "sent"


def test_auth_failure_stops_batch(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    mgr.create_drafts()
    for o in pipeline.list_outreach(status="drafted"):
        mgr.approve(o["id"])
    gmail.fail["drafts.send"] = [http_error(401)]
    results = mgr.send_approved()
    assert [r.status for r in results] == ["failed"]       # stopped after the first
    assert len(pipeline.list_outreach(status="approved")) == 2


def test_cancel_and_unapprove(pipeline, settings, gmail):
    mgr = manager(pipeline, settings, gmail)
    mgr.create_drafts(limit=2)
    a, b = [o["id"] for o in pipeline.list_outreach(status="drafted", oldest_first=True)]
    draft_a = pipeline.get_outreach(a)["gmail_draft_id"]
    mgr.cancel(a)
    assert draft_a not in gmail.drafts and pipeline.get_outreach(a)["status"] == "cancelled"
    mgr.approve(b)
    mgr.unapprove(b)
    assert pipeline.get_outreach(b)["status"] == "drafted"
    events = [e["event"] for e in pipeline.recent_activity(50)]
    assert {"outreach_cancelled", "outreach_approved", "outreach_unapproved"} <= set(events)


# ------------------------------------------------------------------ CLI
@pytest.fixture
def cli_env(tmp_path, monkeypatch, sample_root):
    env = {"DB_PATH": tmp_path / "cli.db", "LOG_DIR": tmp_path / "logs", "OUTPUT_DIR": tmp_path / "output",
           "FEEDS_FILE": tmp_path / "none.json", "GMAIL_CREDENTIALS_FILE": tmp_path / "c.json",
           "GMAIL_TOKEN_FILE": tmp_path / "t.json"}
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    for k, v in {"GEMINI_API_KEY": "", "GMAIL_SENDER": SENDER, "SENDER_NAME": "Sam Sender",
                 "SENDER_POSTAL_ADDRESS": "100 Main St, Dallas, TX 75201", "RESUME_PDF_EXPORT": "never"}.items():
        monkeypatch.setenv(k, v)


def test_cli_outreach_flow(cli_env, monkeypatch, capsys):
    for cmd in (["seed"], ["filter", "run"], ["resume", "tailor-matches"]):
        assert main.main(cmd) == 0
    capsys.readouterr()
    assert main.main(["outreach", "draft"]) == 1           # Gmail not set up: clear error
    assert "enable 'Gmail API'" in capsys.readouterr().err
    assert main.main(["outreach", "draft", "--local-only"]) == 0
    assert "3 draft(s) created. Nothing has been sent." in capsys.readouterr().out
    answers = iter(["a", "s", "c"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main.main(["outreach", "review"]) == 0
    assert "1 approved" in capsys.readouterr().out
    assert main.main(["outreach", "show", "1", "--mime"]) == 0
    out = capsys.readouterr().out
    assert "[approved]" in out and "application/" in out and "unsubscribe" in out
    monkeypatch.setattr("builtins.input", lambda prompt="": "send")   # wrong confirmation
    assert main.main(["outreach", "send"]) == 1
    assert "Not sent." in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda prompt="": "SEND")
    assert main.main(["outreach", "send"]) == 1            # typed SEND, but Gmail is not authorized
    assert "Gmail" in capsys.readouterr().err
    assert main.main(["outreach", "list", "--status", "approved"]) == 0
    assert "approved" in capsys.readouterr().out
