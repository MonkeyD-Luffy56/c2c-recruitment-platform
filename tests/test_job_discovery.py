from dataclasses import replace
from pathlib import Path

import pytest
import requests

from core.settings import PROJECT_ROOT, Settings
from job_discovery import (
    AdzunaSource,
    DiscoveryError,
    FetchNotAllowed,
    HttpClient,
    JobDiscovery,
    RemotiveSource,
    SourceNotConfigured,
    clean_url,
    detect_employment_type,
    extract_contact_name,
    extract_emails,
    extract_location,
    extract_title,
    linkedin_activity_id,
    linkedin_author_from_url,
    name_from_email,
    normalize_record,
    parse_feed,
)
from tests.fakes import FakeResponse, FakeSession

SAMPLES = PROJECT_ROOT / "data" / "samples"
UA = "TestAgent/1.0"


def make_http(routes) -> HttpClient:
    return HttpClient(UA, min_interval=0, session=FakeSession(routes), sleep=lambda s: None)


@pytest.fixture
def settings(tmp_path):
    s = Settings.load(env_file=tmp_path / "none.env")
    return replace(s, feeds_file=tmp_path / "feeds.json", adzuna_app_id="", adzuna_app_key="",
                   remotive_enabled=False)


@pytest.fixture
def disc(db, settings):
    return JobDiscovery(db, settings, http=make_http({}))


# ------------------------------------------------------------------ extraction helpers
def test_extract_emails():
    text = "Mail John.Doe@Example.com or jobs@acme.io. Ignore noreply@acme.io and logo@2x.png. john.doe@example.com"
    assert extract_emails(text, extra=["first@corp.com?subject=Hi"]) == [
        "first@corp.com", "john.doe@example.com", "jobs@acme.io"]


@pytest.mark.parametrize("text, expected", [
    ("Job Title: Sr. Java Developer\nmore", "Sr. Java Developer"),
    ("Role - Data Engineer (Remote)", "Data Engineer (Remote)"),
    ("We are #hiring a Senior React Developer for a 12 month role", "Senior React Developer"),
    ("Urgent requirement for Java Developer in Pune", "Java Developer"),
    ("\n\nPython Backend Engineer needed\nDetails", "Python Backend Engineer needed"),
    ("#hiring We are hiring a Senior React Developer 🚀", "Senior React Developer"),
    ("Location: Remote\nDuration: 6 months\nGolang Engineer", "Golang Engineer"),
    ("", None),
])
def test_extract_title(text, expected):
    assert extract_title(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("Location: Irving, TX (Hybrid)\nmore", "Irving, TX (Hybrid)"),
    ("Contract role for a Developer in New York, NY starting soon", "New York, NY"),
    ("Fully remote, US only", "Remote (US)"),
    ("Remote anywhere", "Remote"),
    ("Onsite in Pune, India", None),
])
def test_extract_location(text, expected):
    assert extract_location(text) == expected


def test_detect_employment_type():
    assert detect_employment_type("12 month contract, Corp-to-Corp OK, W2 also") == "C2C, W2, Contract"
    assert detect_employment_type("Full time only") == "Full-time"
    assert detect_employment_type("W2 only, no C2C") == "No C2C, W2"
    assert detect_employment_type("Corp to corp not accepted") == "No C2C"
    assert detect_employment_type("nothing here") is None


def test_contact_name_extraction():
    assert extract_contact_name("Details...\n\nThanks,\nDaniel Kim\n") == "Daniel Kim"
    assert extract_contact_name("Recruiter: priya sharma\n") == "Priya Sharma"
    assert extract_contact_name("Contact: priya@example.com") is None
    assert name_from_email("priya.sharma@example.com") == "Priya Sharma"
    assert name_from_email("hr123@example.com") is None


def test_url_helpers():
    url = "https://www.linkedin.com/posts/jane-doe-8a7b6c_hiring-activity-7265123456789012345-AbCd/?utm_source=share"
    cleaned = clean_url(url)
    assert "?" not in cleaned and cleaned.endswith("-AbCd")
    assert linkedin_activity_id(url) == "7265123456789012345"
    assert linkedin_activity_id("https://www.linkedin.com/feed/update/urn:li:activity:7265123456789012345/") \
        == "7265123456789012345"
    assert linkedin_author_from_url(url) == "Jane Doe"
    assert clean_url("https://Jobs.Example.com/a/?id=5&utm_campaign=x#frag") == "https://jobs.example.com/a?id=5"
    with pytest.raises(DiscoveryError):
        clean_url("ftp://example.com/file")


def test_normalize_record_html_and_fallbacks():
    rec = {"url": "https://x.example.com/j/1?utm_source=a",
           "description": "<p>Location: Austin, TX</p><p>C2C contract.<br>Mail <a href='mailto:a.b@example.com'>us</a></p>",
           "mailto": ["a.b@example.com"]}
    out = normalize_record(rec, "test")
    assert out["url"] == "https://x.example.com/j/1"
    assert out["title"] == "C2C contract"  # first line that is not a "Label: value" line
    assert out["location"] == "Austin, TX"
    assert out["contact_email"] == "a.b@example.com"
    assert out["contact_name"] == "A B" or out["contact_name"] is None
    assert "C2C" in out["employment_type"]
    assert "<p>" not in out["description"]


def test_normalize_record_rejects_empty():
    with pytest.raises(DiscoveryError):
        normalize_record({"description": "   "}, "test")


# ------------------------------------------------------------------ HTTP client
def test_http_retries_then_succeeds():
    sleeps = []
    http = HttpClient(UA, min_interval=0, sleep=sleeps.append, session=FakeSession({
        "https://api.example.com": [FakeResponse(429, headers={"Retry-After": "3"}),
                                    requests.ConnectionError("boom"),
                                    FakeResponse(200, {"ok": True})]}))
    assert http.get("https://api.example.com/x").json() == {"ok": True}
    assert sleeps == [3.0, 2.0]


def test_http_gives_up():
    http = make_http({"https://api.example.com": FakeResponse(503)})
    with pytest.raises(DiscoveryError, match="failed after 4 attempts"):
        http.get("https://api.example.com/x")


def test_robots_rules():
    http = make_http({
        "https://a.example.com/robots.txt": FakeResponse(200, "User-agent: *\nDisallow: /private\n"),
        "https://b.example.com/robots.txt": FakeResponse(404),
        "https://c.example.com/robots.txt": FakeResponse(503),
    })
    assert http.robots_allows("https://a.example.com/jobs/1")
    assert not http.robots_allows("https://a.example.com/private/1")
    assert http.robots_allows("https://b.example.com/anything")
    assert not http.robots_allows("https://c.example.com/anything")


# ------------------------------------------------------------------ pages
def test_linkedin_and_other_restricted_sites_are_never_fetched(db, settings):
    session = FakeSession({})
    d = JobDiscovery(db, settings, http=HttpClient(UA, session=session, sleep=lambda s: None))
    for url in ("https://www.linkedin.com/posts/x_activity-7265123456789012345",
                "https://www.indeed.com/viewjob?jk=1"):
        with pytest.raises(FetchNotAllowed, match="discover post"):
            d.add_url(url)
    assert session.calls == []  # not even robots.txt was requested
    runs = db.list_discovery_runs()
    assert len(runs) == 2 and all(r["errors"] == 1 for r in runs)


def test_fetch_page_respects_robots(db, settings):
    d = JobDiscovery(db, settings, http=make_http({
        "https://careers.example.com/robots.txt": FakeResponse(200, "User-agent: *\nDisallow: /\n")}))
    with pytest.raises(FetchNotAllowed, match="robots.txt"):
        d.add_url("https://careers.example.com/jobs/1")


def test_fetch_page_imports_job(db, settings):
    html = """<html><head><title>Careers</title><meta property="og:title" content="Java Developer (C2C)"></head>
      <body><nav>menu</nav><main><h1>Java Developer</h1><p>Location: Plano, TX</p>
      <p>Contract, C2C OK.</p><a href="mailto:talent@example.com">Apply</a></main>
      <script>var x = 1;</script></body></html>"""
    d = JobDiscovery(db, settings, http=make_http({
        "https://careers.example.com/robots.txt": FakeResponse(404),
        "https://careers.example.com/jobs/7": FakeResponse(200, html)}))
    result = d.add_url("https://careers.example.com/jobs/7?utm_source=x")
    assert result.created == 1
    job = db.get_job(result.job_ids[0])
    assert job["title"] == "Java Developer (C2C)"
    assert job["location"] == "Plano, TX"
    assert job["contact_email"] == "talent@example.com"
    assert "menu" not in job["description"] and "var x" not in job["description"]


# ------------------------------------------------------------------ manual posts
def test_manual_linkedin_post(disc, db):
    text = (SAMPLES / "sample_linkedin_post.txt").read_text(encoding="utf-8")
    url = "https://www.linkedin.com/posts/daniel-kim-12ab_hiring-activity-7265999999999999999-xY?utm_source=share"
    result = disc.add_manual_post(url, text)
    assert result.created == 1
    job = db.get_job(result.job_ids[0])
    assert job["source"] == "linkedin_manual"
    assert job["title"] == "Senior React Developer"
    assert job["location"] == "Phoenix, AZ (Hybrid, 3 days onsite)"
    assert job["contact_email"] == "daniel.kim@example.com"
    assert job["contact_name"] == "Daniel Kim"
    assert job["external_id"] == "7265999999999999999"
    assert "?" not in job["url"]
    # Same post again → duplicate
    assert disc.add_manual_post(url, text).duplicates == 1


def test_manual_post_overrides_and_empty_text(disc, db):
    result = disc.add_manual_post(None, "Some text about a role", title="Go Developer",
                                  contact_email="Boss@Example.com")
    job = db.get_job(result.job_ids[0])
    assert job["source"] == "manual" and job["title"] == "Go Developer"
    assert job["contact_email"] == "boss@example.com"
    with pytest.raises(DiscoveryError, match="empty"):
        disc.add_manual_post("https://www.linkedin.com/posts/x", "   ")


# ------------------------------------------------------------------ files & feeds
def test_import_json_and_csv(disc, db):
    r1 = disc.import_file(SAMPLES / "sample_jobs.json")
    assert (r1.fetched, r1.created, r1.errors) == (8, 8, [])
    r2 = disc.import_file(SAMPLES / "sample_jobs.csv")
    assert r2.created == 2
    frontend = [j for j in db.list_jobs() if j["company"] == "Tailspin Toys"][0]
    assert frontend["title"] == "Frontend Engineer"
    assert frontend["location"] == "Seattle, WA"
    assert frontend["contact_email"] == "lead.recruiter@example.com"
    bigdata = [j for j in db.list_jobs() if j["company"] == "Fabrikam"][0]
    assert bigdata["contact_email"] == "recruiting@example.com"  # extracted from description


def test_import_bad_files(disc, tmp_path):
    with pytest.raises(DiscoveryError, match="not found"):
        disc.import_file(tmp_path / "missing.json")
    bad = tmp_path / "x.txt"
    bad.write_text("x", encoding="utf-8")
    with pytest.raises(DiscoveryError, match=".json and .csv"):
        disc.import_file(bad)


def test_import_records_errors_but_continues(disc, tmp_path):
    f = tmp_path / "jobs.json"
    f.write_text('[{"title": "Ok job", "description": "x"}, {"description": ""}, '
                 '{"title": "Bad url", "url": "not a url"}]', encoding="utf-8")
    result = disc.import_file(f)
    assert result.created == 1 and len(result.errors) == 2


def test_parse_sample_feed():
    records = parse_feed((SAMPLES / "sample_feed.xml").read_bytes())
    assert len(records) == 3
    assert records[0]["title"].startswith("Java Microservices Developer")


def test_fetch_local_feed(disc, db):
    result = disc.fetch_feed("data/samples/sample_feed.xml", name="example")
    assert result.created == 3 and result.source == "rss:example"
    java = [j for j in db.list_jobs() if "Java" in j["title"]][0]
    assert java["location"] == "Irving, TX (Hybrid)"
    assert java["contact_email"] == "hiring.team@example.com"
    assert java["contact_name"] == "Anita Rao"
    assert java["url"] == "https://feeds.example.com/c2c/1001"
    assert java["posted_at"] == "2026-12-04T14:00:00+00:00"


def test_fetch_remote_feed_and_failure(db, settings):
    xml = (SAMPLES / "sample_feed.xml").read_text(encoding="utf-8")
    d = JobDiscovery(db, settings, http=make_http({
        "https://feeds.example.com/ok": FakeResponse(200, xml),
        "https://feeds.example.com/gone": FakeResponse(404)}))
    assert d.fetch_feed("https://feeds.example.com/ok").created == 3
    failed = d.fetch_feed("https://feeds.example.com/gone")
    assert failed.created == 0 and "404" in failed.errors[0]


# ------------------------------------------------------------------ APIs
ADZUNA_PAYLOAD = {"results": [{
    "id": "4321", "title": "Java Developer", "description": "Contract Java role, C2C ok…",
    "redirect_url": "https://www.adzuna.com/details/4321?utm_medium=api",
    "created": "2026-12-04T10:00:00Z", "company": {"display_name": "Acme"},
    "location": {"display_name": "Dallas, Dallas County"}, "contract_type": "contract",
    "contract_time": "full_time"}]}


def test_adzuna_source():
    session = FakeSession({"https://api.adzuna.com": FakeResponse(200, ADZUNA_PAYLOAD)})
    src = AdzunaSource(HttpClient(UA, session=session, sleep=lambda s: None), "id", "key")
    [rec] = src.search("Java Developer", 10)
    assert rec["company"] == "Acme" and rec["location"] == "Dallas, Dallas County"
    assert rec["employment_type"] == "contract, full_time"
    url, params = session.calls[0]
    assert url.endswith("/jobs/us/search/1")
    assert params["what"] == "Java Developer" and params["contract"] == 1 and params["max_days_old"] == 1


def test_adzuna_requires_and_validates_keys():
    with pytest.raises(SourceNotConfigured):
        AdzunaSource(make_http({}), "", "")
    src = AdzunaSource(make_http({"https://api.adzuna.com": FakeResponse(401)}), "id", "bad")
    with pytest.raises(SourceNotConfigured, match="rejected"):
        src.search("x", 5)


def test_remotive_fetches_once_and_filters_locally():
    payload = {"jobs": [
        {"id": 1, "url": "https://remotive.com/remote-jobs/software-dev/java-1", "title": "Senior Java Developer",
         "company_name": "A", "candidate_required_location": "USA", "description": "<p>Java</p>",
         "job_type": "contract", "publication_date": "2026-12-04T08:00:00"},
        {"id": 2, "url": "https://remotive.com/remote-jobs/software-dev/react-2", "title": "React Engineer",
         "company_name": "B", "candidate_required_location": "Europe", "description": "React",
         "job_type": "full_time", "publication_date": "2026-12-04T08:00:00"}]}
    session = FakeSession({"https://remotive.com": FakeResponse(200, payload)})
    src = RemotiveSource(HttpClient(UA, session=session, sleep=lambda s: None))
    assert [r["title"] for r in src.search("Java Developer", 10)] == ["Senior Java Developer"]
    assert [r["title"] for r in src.search("React Developer", 10)] == ["React Engineer"]
    assert len(session.calls) == 1


class StubSource:
    name = "stub"

    def __init__(self, fail_on=None):
        self.queries, self.fail_on = [], fail_on

    def search(self, query, limit):
        self.queries.append(query)
        if query == self.fail_on:
            raise DiscoveryError("temporary outage")
        return [{"title": f"{query} (C2C)", "description": f"{query} contract in Austin, TX",
                 "url": f"https://stub.example.com/{len(self.queries)}"}]


def test_run_for_candidates(disc, db, settings, tmp_path):
    db.upsert_candidate({"slug": "a", "name": "A", "email": "a@example.com", "primary_role": "Java Developer",
                         "target_roles": ["Java Developer", "Backend Engineer"], "skills": ["Java"]})
    db.upsert_candidate({"slug": "b", "name": "B", "email": "b@example.com", "primary_role": "Backend Engineer",
                         "skills": ["Go"]})
    settings.feeds_file.write_text(
        '{"feeds": [{"name": "local", "url": "data/samples/sample_feed.xml"}]}', encoding="utf-8")
    stub = StubSource(fail_on="Backend Engineer")
    results = disc.run(db.list_candidates(), sources=[stub])
    assert stub.queries == ["Java Developer", "Backend Engineer"]  # de-duplicated across candidates
    by_query = {r.query: r for r in results}
    assert by_query["Java Developer"].created == 1
    assert by_query["Backend Engineer"].errors == ["temporary outage"]
    assert any(r.source == "rss:local" and r.created == 3 for r in results)
    assert len(db.list_discovery_runs()) == 3


def test_api_sources_from_settings(db, settings):
    d = JobDiscovery(db, replace(settings, adzuna_app_id="i", adzuna_app_key="k", remotive_enabled=True),
                     http=make_http({}))
    assert [s.name for s in d.api_sources()] == ["adzuna", "remotive"]
    assert JobDiscovery(db, settings, http=make_http({})).api_sources() == []
