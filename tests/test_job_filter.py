import json
from dataclasses import replace

import pytest

import main
from client_config import load_candidates, sync_candidates_to_db
from core.settings import PROJECT_ROOT, Settings
from job_discovery import JobDiscovery
from job_filter import (
    JobFilter,
    canonical_skill,
    domains_compatible,
    find_tech,
    phrase_regex,
    role_tokens,
    title_domains,
)
from tests.fakes import FakeSession
from job_discovery import HttpClient

SAMPLES = PROJECT_ROOT / "data" / "samples"
JF = JobFilter()


def job(title="Java Developer", description="", location=None, employment_type=None,
        contact_email="r@example.com"):
    return {"id": 1, "title": title, "description": description, "location": location,
            "employment_type": employment_type, "contact_email": contact_email}


def cand(slug="jane", primary_role="Java Developer", target_roles=(), skills=("Java",), excl=()):
    return {"id": 1, "slug": slug, "primary_role": primary_role, "target_roles": list(target_roles),
            "skills": list(skills), "exclusion_keywords": list(excl)}


# ------------------------------------------------------------------ phrases
def test_phrase_regex_variants():
    rx = phrase_regex(["full time only", "hot list"])
    for text in ("Full-time only", "fulltime only", "FULL TIME ONLY", "our hot-lists", "HotLists", "hot list"):
        assert rx.search(text), text
    assert not rx.search("hotlisting")


@pytest.mark.parametrize("text, expected", [
    ("Please find our updated hotlist", True),
    ("We have Java consultants available on my bench", True),
    ("Bench sales recruiter here", True),
    ("Share your requirements with me", True),
    ("No bench sales please. Send resumes to a@b.com", False),
    ("Strictly no hotlists", False),
    ("Java developer needed in Dallas", False),
])
def test_bench_detection(text, expected):
    assert bool(JobFilter.detect_bench(text)) is expected


@pytest.mark.parametrize("text, etype, expected", [
    ("12 month contract, C2C fine", None, True),
    ("Corp-to-Corp accepted", None, True),
    ("Engagement: C2C / W2", None, True),
    ("W2 only - no C2C", None, False),
    ("Full time only", None, False),
    ("Corp to corp accepted but full-time only", None, False),   # explicit negative wins
    ("Long term contract", None, None),
    ("Great culture", "full_time", False),
    ("Great culture, contract role", "full_time", None),
    ("Great culture", "contract, full_time", None),
    ("This is a permanent role with benefits", None, False),
    ("Direct hire opportunity", "full_time", False),
    ("Contract: most roles are contract-based.\nDirect hire: some clients hire full-time.", "full_time", None),
])
def test_classify_c2c(text, etype, expected):
    assert JobFilter.classify_c2c(text, etype)[0] is expected


@pytest.mark.parametrize("location, description, expected", [
    ("Dallas, TX (Hybrid)", "", True),
    ("Remote (USA)", "", True),
    ("Pune, India", "", False),
    ("Toronto, ON, Canada", "", False),
    ("LATAM, Europe, USA, Canada, APAC", "", True),     # open to US
    ("Dallas, Dallas County", "", True),                # Adzuna style
    ("Remote", "Must be based in the US", True),
    ("Remote", "Team located in Bangalore", False),
    (None, "Onsite in Albuquerque, New Mexico", True),  # New Mexico is not Mexico
    (None, "Onsite in Plano, TX; offshore team in Hyderabad", True),
    (None, "Work with our London and India teams", False),
    (None, "Great team, great perks", None),
    (None, "Contact us today", None),                   # 'us' the pronoun is not the US
])
def test_classify_location(location, description, expected):
    assert JobFilter.classify_location(job(location=location, description=description))[0] is expected


def test_assess_job_unknowns_respect_settings():
    j = job(description="Great team", location=None)
    lenient = JF.assess_job(j)
    assert lenient.status == "relevant"
    assert "C2C not stated" in lenient.notes and "location unknown" in lenient.notes
    strict = JobFilter(require_explicit_c2c=True, allow_unknown_location=False).assess_job(j)
    assert strict.status == "rejected"
    assert "C2C not stated" in strict.reasons and "location unknown" in strict.reasons


def test_assess_job_collects_all_reasons():
    a = JF.assess_job(job(title="Java hotlist", description="W2 only. Pune, India"))
    assert a.status == "rejected" and len(a.reasons) == 3
    assert a.is_bench_marketing and a.is_c2c is False and a.is_us_based is False


# ------------------------------------------------------------------ domains & roles
@pytest.mark.parametrize("title, expected", [
    ("QA Automation Engineer", {"qa"}),
    ("Sr. Java Full-Stack Developer", {"java", "fullstack"}),
    ("Front End Developer (React)", {"frontend"}),
    ("React Native Developer", {"mobile"}),
    ("JavaScript Developer", {"frontend"}),
    ("Snowflake Data Engineer", {"data_engineering"}),
    ("Salesforce Developer", {"salesforce"}),
    (".NET Developer", {"dotnet"}),
    ("Software Engineer", set()),
])
def test_title_domains(title, expected):
    assert title_domains(title) == expected


def test_domains_compatible():
    assert domains_compatible({"frontend"}, {"fullstack"})
    assert domains_compatible({"java"}, {"backend"})
    assert domains_compatible(set(), {"java"})            # unknown job domain
    assert domains_compatible({"qa"}, set())              # generic candidate
    assert not domains_compatible({"qa"}, {"java", "backend"})
    assert not domains_compatible({"data_engineering"}, {"frontend"})


def test_role_tokens():
    assert role_tokens("Sr. Front-End Engineer (C2C)") == {"frontend", "developer"}


# ------------------------------------------------------------------ skills
@pytest.mark.parametrize("text, expected", [
    ("Java 17 and JavaScript", ["Java", "JavaScript"]),
    ("k8s, Postgres, Spring-Boot", ["Kubernetes", "PostgreSQL", "Spring Boot"]),
    ("C# and .NET Core, ASP.NET", ["C#", ".NET"]),
    ("Node.js / NodeJS backends", ["Node.js"]),
    ("RESTful APIs with MySQL", ["REST APIs", "MySQL"]),
    ("the rest of the team", []),
    ("HTML5, CSS3 and XML", ["HTML", "CSS"]),
])
def test_find_tech(text, expected):
    assert find_tech(text) == expected


def test_canonical_skill():
    assert canonical_skill("postgres")[0] == "PostgreSQL"
    assert canonical_skill("Apache Spark")[0] == "Apache Spark"
    name, rx = canonical_skill("Camunda BPM")
    assert name == "Camunda BPM" and rx.search("uses camunda-bpm daily")


# ------------------------------------------------------------------ candidate matching
def test_match_strong_candidate():
    j = job(title="Senior Java Developer (C2C)",
            description="Java, Spring Boot, Kafka, AWS. C2C. Dallas, TX")
    m = JF.match_candidate(j, cand(skills=["Java", "Spring Boot", "Kafka", "AWS", "Docker"]))
    assert m.status == "matched" and m.score == 100.0
    assert m.matched_skills == ["Java", "Spring Boot", "Kafka", "AWS"]


def test_match_rejections():
    qa = job(title="QA Automation Engineer", description="Selenium, Java")
    m = JF.match_candidate(qa, cand(target_roles=["Backend Engineer"]))
    assert m.status == "rejected" and m.reasons[0].startswith("role mismatch")

    excl = job(title="Java Developer", description="Java with Android SDK")
    assert "candidate exclusion keyword 'android'" in \
        JF.match_candidate(excl, cand(excl=["android"])).reasons

    weak = job(title="Software Engineer", description="Rust, Elixir, Haskell, Go developer")
    m = JF.match_candidate(weak, cand(skills=["Java"]))
    assert "no matching skills" in m.reasons and m.status == "rejected"


def test_match_custom_skill_and_partial_score():
    j = job(title="Workflow Developer", description="Camunda BPM, Java, Kafka, Terraform")
    m = JF.match_candidate(j, cand(skills=["Camunda BPM", "Java"]))
    assert m.matched_skills == ["Camunda BPM", "Java"]
    assert 0 < m.score < 100


# ------------------------------------------------------------------ end to end on sample data
EXPECTED = {
    # title fragment: (job status, matched candidate slugs)
    "Senior Java Developer (C2C)": ("relevant", {"jane_doe"}),
    "Data Engineer - Spark/Snowflake": ("relevant", {"arjun_mehta"}),
    "React Developer": ("relevant", {"maria_lopez"}),
    "Java Developer": ("rejected", set()),                    # Pune, India
    "Java consultants available - hotlist": ("rejected", set()),
    "QA Automation Engineer": ("rejected", set()),            # no candidate targets QA
    "Backend Engineer (Java/Kotlin)": ("rejected", set()),    # W2 / full-time only
    "Data Engineer": ("rejected", set()),                     # Toronto, Canada
    "Big Data Engineer": ("relevant", {"arjun_mehta"}),
    "Frontend Engineer": ("relevant", {"maria_lopez"}),
    "Java Microservices Developer - C2C - Irving, TX": ("relevant", {"jane_doe"}),
    "Snowflake Data Engineer (Remote, US)": ("relevant", {"arjun_mehta"}),
    "Salesforce Admin - W2 only": ("rejected", set()),
    "Senior React Developer": ("relevant", {"maria_lopez"}),
}


@pytest.fixture
def loaded(db, tmp_path):
    sync_candidates_to_db(db, load_candidates(main.SAMPLE_CANDIDATES))
    settings = replace(Settings.load(env_file=tmp_path / "none.env"), feeds_file=tmp_path / "none.json")
    disc = JobDiscovery(db, settings, http=HttpClient("t", session=FakeSession({}), sleep=lambda s: None))
    disc.ingest(json.loads(main.SAMPLE_JOBS.read_text(encoding="utf-8"))["jobs"], source="sample")
    disc.import_file(SAMPLES / "sample_jobs.csv")
    disc.fetch_feed("data/samples/sample_feed.xml", name="example")
    disc.add_manual_post("https://www.linkedin.com/posts/daniel-kim-12ab_hiring-activity-7265999999999999999-xY",
                         (SAMPLES / "sample_linkedin_post.txt").read_text(encoding="utf-8"))
    return db


def test_sample_data_outcomes(loaded):
    summary = JF.run(loaded)
    assert summary.processed == len(EXPECTED)
    matched = {}
    for m in loaded.list_matches(status="matched"):
        matched.setdefault(m["job_id"], set()).add(m["candidate_slug"])
    for j in loaded.list_jobs(limit=100):
        status, slugs = EXPECTED[j["title"]]
        assert (j["filter_status"], matched.get(j["id"], set())) == (status, slugs), \
            f"{j['title']}: {j['filter_reason']}"
    assert summary.relevant == 8 and summary.rejected == 6
    assert summary.reasons["non-US location"] == 2


def test_rerun_only_unprocessed_and_reprocess(loaded):
    assert JF.run(loaded).processed == 14
    assert JF.run(loaded).processed == 0
    assert JF.run(loaded, reprocess=True).processed == 14


def test_reprocess_keeps_progressed_status_and_handles_deactivation(loaded):
    JF.run(loaded)
    jane_match = loaded.list_matches(candidate="jane_doe")[0]
    with loaded.transaction() as conn:
        conn.execute("UPDATE job_matches SET status='drafted' WHERE id=?", (jane_match["id"],))
    loaded.set_candidate_active("maria_lopez", False)
    JF.run(loaded, reprocess=True)
    assert loaded.list_matches(candidate="jane_doe", status="drafted")[0]["id"] == jane_match["id"]
    assert loaded.list_matches(candidate="maria_lopez", status="matched") == []
    react = [j for j in loaded.list_jobs() if j["title"] == "React Developer"][0]
    assert react["filter_status"] == "rejected"   # nobody active wants it now


def test_job_level_rejection_clears_old_matches(loaded):
    JF.run(loaded)
    target = [j for j in loaded.list_jobs() if j["title"] == "Frontend Engineer"][0]
    with loaded.transaction() as conn:
        conn.execute("UPDATE jobs SET description = description || ' W2 only' WHERE id=?", (target["id"],))
    JF.run(loaded, job_ids=[target["id"]])
    assert loaded.get_job(target["id"])["filter_status"] == "rejected"
    rows = loaded.list_matches(status="rejected", candidate="maria_lopez")
    assert any(r["job_id"] == target["id"] and r["reason"].startswith("job rejected") for r in rows)


# ------------------------------------------------------------------ CLI
@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FEEDS_FILE", str(tmp_path / "none.json"))


def test_cli_filter_and_matches(cli_env, capsys):
    main.main(["seed"])
    capsys.readouterr()
    assert main.main(["filter", "run"]) == 0
    out = capsys.readouterr().out
    assert "Processed 8 job(s): 3 relevant, 5 rejected" in out
    assert main.main(["filter", "run"]) == 0
    assert "No unprocessed jobs" in capsys.readouterr().out
    assert main.main(["matches", "list"]) == 0
    out = capsys.readouterr().out
    assert "jane_doe" in out and "arjun_mehta" in out and "maria_lopez" in out
    assert main.main(["filter", "explain", "6"]) == 0          # QA job
    out = capsys.readouterr().out
    assert "role mismatch" in out and "Title domains:    qa" in out
    assert main.main(["filter", "explain", "4"]) == 0          # Pune
    assert "non-US location" in capsys.readouterr().out
