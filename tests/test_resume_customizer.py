import json
import threading
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from docx import Document
from google.genai import errors

import main
from client_config import load_candidates, sync_candidates_to_db
from core.sample_resumes import create_sample_resumes
from core.settings import Settings
from core.word_pdf import PdfExportError, file_lock, word_available
from resume_customizer import (
    AIError,
    BasicEngine,
    GeminiClient,
    GeminiEngine,
    JobContext,
    ResumeCustomizer,
    ResumeError,
    apply_changes,
    extract_text,
    load_resume,
    set_paragraph_text,
    validate_changes,
)


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def sample_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("proj")
    create_sample_resumes(root)
    return root


@pytest.fixture
def jane(sample_root, tmp_path):
    return load_resume(sample_root / "clients/jane_doe/Jane_Doe_Resume.docx", tmp_path)


@pytest.fixture
def arjun(sample_root, tmp_path):
    return load_resume(sample_root / "clients/arjun_mehta/Arjun_Mehta_Resume.docx", tmp_path)


@pytest.fixture(scope="module")
def maria(sample_root, tmp_path_factory):
    return load_resume(sample_root / "clients/maria_lopez/Maria_Lopez_Resume.pdf", tmp_path_factory.mktemp("cache"))


def block(structure, startswith):
    return next(b for b in structure.blocks if b.text.startswith(startswith))


JOB = {"title": "Senior Java Developer", "company": "Acme",
       "description": "C2C. Java, Spring Boot, Kafka, AWS, Kubernetes, GraphQL. Dallas, TX"}


# ------------------------------------------------------------------ parsing
def test_parse_docx_with_skills_table(jane):
    s = jane.summary()
    assert s["sections"] == ["summary", "skills", "experience", "education", "certifications"]
    assert (s["roles"], s["summary_paragraphs"], s["skills_lines"], s["bullets"]) == (2, 4, 4, 7)
    skills = jane.of_kind("skills_line")
    assert skills[0].label == "Languages" and skills[0].in_table and skills[0].text == "Java, SQL, JavaScript"
    env = jane.of_kind("environment")
    assert len(env) == 2 and env[0].role_index == 0 and env[1].role_index == 1
    assert block(jane, "B.S. in Computer Science").kind == "text"   # education untouched
    assert block(jane, "Jane Doe").kind == "header"


def test_parse_docx_with_inline_labels_and_manual_bullets(arjun):
    line = arjun.of_kind("skills_line")[1]
    assert line.label == "Big Data: " and line.text.startswith("Apache Spark")
    b = block(arjun, "Migrated 120 legacy ETL")
    assert b.kind == "bullet" and b.bullet == "• " and b.role_index == 0
    assert "Node.js" not in arjun.resume_techs()       # "200-node Hadoop cluster" is not Node.js


def test_parse_converted_pdf(maria):
    assert maria.converted and maria.source_format == "pdf"
    assert maria.summary()["bullets"] == 6            # packed bullets were split
    assert [b.label for b in maria.of_kind("skills_line")] == ["Frontend: ", "Backend & Testing: "]
    fonts = {f.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}ascii")
             for f in maria.document.element.iter(
                 "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}rFonts")}
    assert not any("Nimbus" in (f or "") for f in fonts)


def test_unrecognized_document_is_rejected(tmp_path):
    p = tmp_path / "x.docx"
    d = Document()
    d.add_paragraph("Just a letter with no resume sections.")
    d.save(p)
    with pytest.raises(ResumeError, match="No summary, skills or experience"):
        load_resume(p, tmp_path)
    with pytest.raises(ResumeError, match="not found"):
        load_resume(tmp_path / "missing.docx", tmp_path)
    with pytest.raises(ResumeError, match="Unsupported"):
        load_resume(p.with_suffix(".txt"), tmp_path) if p.with_suffix(".txt").write_text("x") else None


def test_extract_text(sample_root):
    assert "Kafka" in extract_text(sample_root / "clients/jane_doe/Jane_Doe_Resume.docx")
    assert "Redux Toolkit" in extract_text(sample_root / "clients/maria_lopez/Maria_Lopez_Resume.pdf")


# ------------------------------------------------------------------ guardrails
def test_guardrails(jane):
    r0 = block(jane, "Containerized services")       # role 0 (Kafka, Kubernetes, ...)
    r1 = block(jane, "Developed order-management")  # role 1 (Spring MVC, Hibernate, Oracle)
    summary = block(jane, "Java developer with 8 years")
    skills = jane.of_kind("skills_line")[3]          # AWS, Docker, Kubernetes, Jenkins, Git
    header = block(jane, "Jane Doe")
    proposed = {
        r0.id: "Deployed containerized services to Kubernetes on AWS with Docker, automated through Jenkins pipelines.",
        r1.id: "Developed order-management features in Java with Kafka, Spring MVC and Hibernate on Oracle.",  # Kafka not in role 1
        block(jane, "Optimized PostgreSQL").id: "Optimized PostgreSQL queries, reducing p95 API latency by 60%.",  # new metric
        block(jane, "Built a Redis cache").id: "Built a Redis cache for product lookups as a certified Redis architect.",
        summary.id: "Java developer with 8 years of experience building GraphQL services.",                   # GraphQL nowhere
        skills.id: "Kubernetes, AWS, Docker, Jenkins, Git",
        jane.of_kind("skills_line")[0].id: "Java, SQL, JavaScript, Go",                                       # adds Go
        header.id: "Jane Q. Doe",
        block(jane, "Works in Agile teams").id: "Agile.",
    }
    accepted, rejected = validate_changes(jane, proposed)
    assert set(accepted) == {r0.id, skills.id}
    reasons = {r.block_id: r.reason for r in rejected}
    assert "Kafka not shown in this role" in reasons[r1.id]
    assert "numbers/metrics" in reasons[block(jane, "Optimized PostgreSQL").id]
    assert "certification" in reasons[block(jane, "Built a Redis cache").id]
    assert "GraphQL not shown in the resume" in reasons[summary.id]
    assert "may only be reordered" in reasons[jane.of_kind("skills_line")[0].id]
    assert reasons[header.id] == "not an editable block"
    assert "length" in reasons[block(jane, "Works in Agile teams").id]


def test_guardrails_allow_reordering_and_label_echo(arjun):
    bullets = [b for b in arjun.of_kind("bullet") if b.role_index == 0]
    line = arjun.of_kind("skills_line")[2]
    proposed = {bullets[0].id: bullets[1].text, bullets[1].id: bullets[0].text,
                line.id: "Cloud & Warehousing: Snowflake, Redshift, AWS Glue, S3"}
    accepted, rejected = validate_changes(arjun, proposed)
    assert not rejected
    assert accepted[line.id] == "Snowflake, Redshift, AWS Glue, S3"


# ------------------------------------------------------------------ writing
def test_set_paragraph_text_keeps_label_bold_and_style(arjun, tmp_path):
    line = arjun.of_kind("skills_line")[0]
    bullet = block(arjun, "Migrated 120 legacy ETL")
    apply_changes(arjun, {line.id: "SQL, Python, Scala",
                          bullet.id: "Migrated 120 legacy ETL jobs to PySpark on Databricks, cutting compute cost by 35%."})
    out = tmp_path / "out.docx"
    arjun.document.save(out)
    d = Document(out)
    p = next(p for p in d.paragraphs if p.text.startswith("Languages"))
    assert p.text == "Languages: SQL, Python, Scala"
    assert p.runs[0].bold and p.runs[0].text == "Languages: " and not p.runs[1].bold
    b = next(p for p in d.paragraphs if "cutting compute cost" in p.text)
    assert b.text.startswith("• Migrated")


def test_set_paragraph_text_list_style_and_dominant_run(tmp_path):
    d = Document()
    p = d.add_paragraph(style="List Bullet")
    p.add_run("Led:").bold = True
    p.add_run(" the migration of twelve services to the cloud platform")
    set_paragraph_text(p, "Migrated twelve services to the cloud platform")
    assert p.text == "Migrated twelve services to the cloud platform"
    assert p.style.name == "List Bullet"
    assert [r.bold for r in p.runs if r.text] == [None]     # took the body run's (non-bold) formatting


def test_converted_pdf_rewrite_keeps_label(maria, tmp_path):
    line = maria.of_kind("skills_line")[0]
    apply_changes(maria, {line.id: "TypeScript, React, Redux, Next.js, JavaScript, HTML, CSS"})
    out = tmp_path / "m.docx"
    maria.document.save(out)
    p = next(p for p in Document(out).paragraphs if p.text.startswith("Frontend:"))
    assert p.text.replace("  ", " ") == "Frontend: TypeScript, React, Redux, Next.js, JavaScript, HTML, CSS"
    assert p.runs[0].bold


# ------------------------------------------------------------------ engines
def test_basic_engine_only_reorders(jane):
    ctx = JobContext.from_job({"title": "Kafka Engineer", "company": "X",
                               "description": "Kafka, Kubernetes and AWS. Some Docker."})
    proposed, _ = BasicEngine().propose(jane, ctx, {})
    accepted, rejected = validate_changes(jane, proposed)
    assert not rejected and accepted
    before = Counter(b.text for b in jane.blocks if b.kind != "skills_line")
    apply_changes(jane, accepted)
    assert Counter(b.text for b in jane.blocks if b.kind != "skills_line") == before   # nothing reworded
    role0 = [b.text for b in jane.of_kind("bullet") if b.role_index == 0]
    # Kubernetes + AWS + Docker outrank Kafka alone; the Kafka bullet comes second.
    assert role0[0].startswith("Containerized") and role0[1].startswith("Introduced Kafka")
    assert jane.of_kind("skills_line")[3].text == "Kubernetes, AWS, Docker, Jenkins, Git"


class FakeModels:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return type("Resp", (), {"text": r if isinstance(r, str) else json.dumps(r)})()

    def list(self):
        return [type("M", (), {"name": "models/gemini-x-flash", "supported_actions": ["generateContent"]})(),
                type("M", (), {"name": "models/embed-1", "supported_actions": ["embedContent"]})()]


class FakeClient:
    def __init__(self, responses):
        self.models = FakeModels(responses)


def api_error(code):
    return errors.APIError(code, {"error": {"code": code, "message": f"err {code}", "status": "X"}})


def test_gemini_engine_payload_and_guardrails(jane):
    r0 = block(jane, "Containerized services")
    r1 = block(jane, "Developed order-management")
    response = {
        "rewritten_summary": [{"id": block(jane, "Java developer").id,
                               "text": "Java developer with 8 years of experience building Spring Boot and Kafka "
                                       "backend services for banking and retail clients."}],
        "rewritten_paragraphs": [
            {"id": r0.id, "text": "Deployed Docker containers to Kubernetes on AWS through Jenkins pipelines."},
            {"id": r1.id, "text": "Developed order-management features in Java with Kafka and Spring MVC."}],
        "rewritten_skills": [{"id": jane.of_kind("skills_line")[2].id, "text": "Kafka, PostgreSQL, Redis, Oracle"}],
        "notes": "Emphasized Kafka and Kubernetes.",
    }
    client = GeminiClient("key", "gemini-x", client=FakeClient([response]), sleep=lambda s: None)
    engine = GeminiEngine(client)
    proposed, notes = engine.propose(jane, JobContext.from_job(JOB), {"name": "Jane", "primary_role": "Java Developer"})
    sent = client.client.models.calls[0]
    payload = json.loads(sent["contents"].split("Input JSON:\n", 1)[1].split("\n\nReturn JSON", 1)[0])
    assert payload["job_technologies_NOT_on_resume_do_not_add"] == ["GraphQL"]
    assert "555-019-2834" not in sent["contents"] and "University of Texas" not in sent["contents"]
    assert sent["config"].response_mime_type == "application/json"
    accepted, rejected = validate_changes(jane, proposed)
    assert set(accepted) == {block(jane, "Java developer").id, r0.id, jane.of_kind("skills_line")[2].id}
    assert [r.block_id for r in rejected] == [r1.id]
    assert notes == "Emphasized Kafka and Kubernetes."


def test_gemini_client_retries_and_errors():
    ok = {"rewritten_summary": [], "rewritten_paragraphs": [], "rewritten_skills": []}
    sleeps = []
    c = GeminiClient("k", "m", client=FakeClient([api_error(429), "not json", ok]), sleep=sleeps.append)
    assert c.generate_json("s", "p", {}) == ok and len(sleeps) == 2
    with pytest.raises(AIError, match="resume models"):
        GeminiClient("k", "m", client=FakeClient([api_error(404)]), sleep=lambda s: None).generate_json("s", "p", {})
    with pytest.raises(AIError, match="failed after 2 attempts"):
        GeminiClient("k", "m", max_retries=1, client=FakeClient([api_error(503), api_error(503)]),
                     sleep=lambda s: None).generate_json("s", "p", {})
    with pytest.raises(AIError, match="GEMINI_API_KEY"):
        GeminiClient("", "m")
    assert GeminiClient("k", "m", client=FakeClient([])).list_models() == ["gemini-x-flash"]


# ------------------------------------------------------------------ orchestration
class FixedEngine:
    name, model = "fake", "fake-1"

    def __init__(self, fn):
        self.fn = fn

    def propose(self, structure, job, candidate):
        return self.fn(structure), "fake notes"


@pytest.fixture
def env(db, tmp_path, sample_root):
    settings = replace(Settings.load(env_file=tmp_path / "none.env"), project_root=sample_root,
                       output_dir=tmp_path / "output", gemini_api_key="")
    sync_candidates_to_db(db, load_candidates(main.SAMPLE_CANDIDATES), sample_root)
    job_id, _ = db.insert_job({**JOB, "source": "test", "contact_email": "r@example.com"})
    cid = db.get_candidate("jane_doe")["id"]
    db.save_filter_result(job_id, "relevant", None, True, True, [(cid, 90.0, ["Java"], "matched", None, "{}")])
    return settings, job_id


def fake_pdf(docx, pdf, lock):
    pdf.write_bytes(b"%PDF-1.4 fake")
    return pdf


def test_tailor_end_to_end(db, env):
    settings, job_id = env

    def edit(s):
        b = next(b for b in s.blocks if b.text.startswith("Containerized"))
        return {b.id: "Deployed Docker containers to Kubernetes on AWS through Jenkins pipelines.",
                next(b for b in s.blocks if b.text.startswith("Developed order")).id: "Used GraphQL heavily."}

    rc = ResumeCustomizer(db, settings, engine=FixedEngine(edit), pdf_exporter=fake_pdf)
    result = rc.tailor("jane_doe", job_id)
    assert result.changed == 1 and len(result.rejected) == 1
    assert result.gaps == ["GraphQL"] and "Kafka" in result.emphasized
    text = "\n".join(p.text for p in Document(result.docx_path).paragraphs)
    assert "Deployed Docker containers" in text and "Used GraphQL" not in text
    assert "Jane Doe" in text and "AWS Certified Developer - Associate (2022)" in text
    assert result.pdf_path.read_bytes().startswith(b"%PDF")
    row = db.get_tailored_resume(db.get_candidate("jane_doe")["id"], job_id)
    assert row["engine"] == "fake" and row["report"]["changed_blocks"] == 1
    assert db.list_matches(candidate="jane_doe", status="resume_ready")[0]["job_id"] == job_id
    with pytest.raises(ResumeError, match="--force"):
        rc.tailor("jane_doe", job_id)
    assert rc.tailor("jane_doe", job_id, force=True).changed == 1


def test_tailor_engine_selection_and_pdf_modes(db, env):
    settings, job_id = env
    rc = ResumeCustomizer(db, settings)
    assert rc.engine().name == "basic"                     # auto without a key
    with pytest.raises(AIError, match="GEMINI_API_KEY"):
        rc.engine("gemini")

    def failing(docx, pdf, lock):
        raise PdfExportError("Word crashed")

    rc2 = ResumeCustomizer(db, settings, engine=BasicEngine(), pdf_exporter=failing)
    r = rc2.tailor("jane_doe", job_id, pdf="auto")
    assert r.pdf_path is None and "Word crashed" in r.pdf_note
    with pytest.raises(ResumeError, match="Word crashed"):
        rc2.tailor("jane_doe", job_id, pdf="always", force=True)
    assert rc2.tailor("jane_doe", job_id, pdf="never", force=True).pdf_note == "PDF export disabled"


def test_tailor_matches_and_missing_resume(db, env):
    settings, job_id = env
    results = ResumeCustomizer(db, settings, engine=BasicEngine(), pdf_exporter=fake_pdf).tailor_matches()
    assert [(m["candidate_slug"], bool(r), e) for m, r, e in results] == [("jane_doe", True, "")]
    assert ResumeCustomizer(db, settings, engine=BasicEngine()).tailor_matches() == []
    with pytest.raises(ResumeError, match="Resume not found"):
        ResumeCustomizer(db, settings, engine=BasicEngine()).tailor("arjun_mehta", job_id,
                                                                     resume_override="clients/nope.docx")


# ------------------------------------------------------------------ Word PDF lock & export
def test_file_lock_excludes_other_holders(tmp_path):
    lock = tmp_path / "w.lock"
    held, release = threading.Event(), threading.Event()

    def holder():
        with file_lock(lock):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    with pytest.raises(PdfExportError, match="Timed out"):
        with file_lock(lock, timeout=0.3, poll=0.05):
            pass
    release.set()
    t.join()
    with file_lock(lock, timeout=1):
        pass


@pytest.mark.skipif(not word_available(), reason="Microsoft Word not installed")
def test_word_pdf_export(sample_root, tmp_path):
    import faulthandler

    from core.word_pdf import docx_to_pdf

    # COM raises (and handles) RPC exceptions while Word shuts down; faulthandler would print them as "fatal".
    was_enabled = faulthandler.is_enabled()
    faulthandler.disable()
    try:
        pdf = docx_to_pdf(sample_root / "clients/jane_doe/Jane_Doe_Resume.docx", tmp_path / "jane.pdf", tmp_path / "l")
    finally:
        if was_enabled:
            faulthandler.enable()
    assert pdf.read_bytes()[:4] == b"%PDF"
    assert "Kafka" in extract_text(pdf)


# ------------------------------------------------------------------ CLI
def test_cli_resume_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("FEEDS_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    main.main(["seed"])
    main.main(["filter", "run"])
    capsys.readouterr()
    assert main.main(["resume", "parse", "jane_doe"]) == 0
    assert "summary, skills, experience, education, certifications" in capsys.readouterr().out
    assert main.main(["resume", "tailor", "jane_doe", "1", "--no-pdf"]) == 0
    out = capsys.readouterr().out
    assert "Engine: basic" in out and "Jane_Doe_Resume_job1" in out
    assert main.main(["resume", "tailor", "jane_doe", "1", "--no-pdf"]) == 1
    assert "--force" in capsys.readouterr().err
    assert main.main(["resume", "list"]) == 0
    assert "jane_doe" in capsys.readouterr().out
