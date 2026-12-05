"""Job discovery from permitted sources.

Supported sources
-----------------
* **Manually supplied posts**: a LinkedIn (or any) post URL plus the post text
  that you copy from the page yourself. LinkedIn pages are never fetched,
  logged in to or scraped.
* **Job pages you may fetch**: a single URL on a site whose robots.txt allows
  it, optionally rendered with Playwright (headless Chromium) for JavaScript
  pages. Sites whose terms forbid automated access are refused (see
  ``NO_FETCH_DOMAINS``).
* **Job APIs**: Adzuna (developer key) and Remotive (public, rate-limited).
* **RSS/Atom feeds** and **JSON/CSV files**.

Every record goes through :func:`normalize_record`, which extracts the title,
location, employment type and any contact address published in the posting,
then :meth:`JobDiscovery.ingest` stores it with de-duplication and records a
``discovery_runs`` row.
"""
from __future__ import annotations

import csv
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib import robotparser
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import requests
from bs4 import BeautifulSoup

from core.logging_setup import get_logger
from core.settings import Settings
from core.utils import is_valid_email, normalize_email, utcnow_iso
from database import Database, DatabaseError

log = get_logger("job_discovery")


class DiscoveryError(Exception):
    """A source could not be read or a record could not be used."""


class FetchNotAllowed(DiscoveryError):
    """Automated fetching of this URL is not permitted."""


class SourceNotConfigured(DiscoveryError):
    """A source needs credentials or settings that are missing."""


# Sites whose terms of use prohibit automated access. Their pages are never
# fetched; paste the posting text instead.
NO_FETCH_DOMAINS = (
    "linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com", "dice.com", "monster.com",
)

US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()

# ----------------------------------------------------------------------------- regexes
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_NOREPLY_LOCALS = {"noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "mailer-daemon"}
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "pdf", "docx"}

_TITLE_LABEL_RE = re.compile(
    r"^\s*(?:job\s+title|position|role|title|requirement|opening|hiring)\s*[:\-–]\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_HIRING_RE = re.compile(
    r"(?i:\b(?:hiring|looking\s+for|seeking|requirement\s+for|opening\s+for|need)\b)\s*[:\-–!]?\s*"
    r"(?:(?i:an?|the)\s+)?(?:(?i:urgent(?:ly)?|immediate(?:ly)?)\s+)?"
    r"((?:[A-Z][A-Za-z0-9+#./-]*\s?){1,6})"
)
_LOCATION_LABEL_RE = re.compile(r"^\s*(?:job\s+)?location\s*[:\-–]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_CITY_STATE_RE = re.compile(
    r"\b((?:[A-Z][a-z]+\.?\s){0,2}[A-Z][a-z]+),\s*(" + "|".join(US_STATES) + r")\b"
)
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)
_US_RE = re.compile(r"\b(?:usa|u\.s\.a?\.?|united states|us only|us-based|us based)\b", re.IGNORECASE)
_SIGNOFF_RE = re.compile(
    r"(?m)^\s*(?i:(?:best\s+)?(?:regards|thanks|thank\s+you|best|cheers|sincerely))[,!.]*\s*\n"
    r"\s*([A-Z][a-z]+(?:[ ][A-Z][a-zA-Z'.-]+){1,2})\s*$"
)
_CONTACT_LABEL_RE = re.compile(
    r"(?im)^\s*(?:contact|recruiter|point\s+of\s+contact)(?:\s+name)?\s*[:\-–]\s*"
    r"([A-Za-z][A-Za-z'.-]+(?:\s[A-Za-z][A-Za-z'.-]+){0,2})(?![\w.@])"
)
_LINKEDIN_ACTIVITY_RE = re.compile(r"(?:activity|ugcPost|share)[:\-](\d{15,25})")


# ----------------------------------------------------------------------------- text helpers
def host_matches(host: str, domain: str) -> bool:
    host = host.lower().split(":")[0]
    return host == domain or host.endswith("." + domain)


def is_linkedin_url(url: str) -> bool:
    return host_matches(urlparse(url).netloc, "linkedin.com")


def is_no_fetch_url(url: str) -> bool:
    host = urlparse(url).netloc
    return any(host_matches(host, d) for d in NO_FETCH_DOMAINS)


def clean_url(url: str) -> str:
    """Validate an http(s) URL and strip tracking parameters and fragments.

    LinkedIn URLs lose their whole query string (it only holds tracking data).
    """
    p = urlparse((url or "").strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        raise DiscoveryError(f"Not a valid http(s) URL: {url!r}")
    if is_linkedin_url(url):
        query = ""
    else:
        query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                           if not k.lower().startswith(("utm_", "trk"))])
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", query, ""))


def linkedin_activity_id(url: str) -> str | None:
    m = _LINKEDIN_ACTIVITY_RE.search(url or "")
    return m.group(1) if m else None


def linkedin_author_from_url(url: str) -> str | None:
    """Best-effort author name from a /posts/<vanity>_... URL (e.g. jane-doe-1a2b → Jane Doe)."""
    m = re.search(r"/posts/([^/_]+)_", url or "")
    if not m:
        return None
    parts = [p for p in m.group(1).split("-") if p.isalpha() and len(p) >= 2][:3]
    return " ".join(p.capitalize() for p in parts) if len(parts) >= 2 else None


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return clean_text(soup.get_text("\n"))


def clean_text(text: str) -> str:
    lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in (text or "").splitlines()]
    out, blank = [], 0
    for line in lines:
        blank = blank + 1 if not line else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip()


def clean_title(title: str | None) -> str | None:
    if not title:
        return None
    t = re.sub(r"#(\w+)", r"\1", title)                     # drop hashtag marks
    t = re.sub(r"[^\w\s/&()+#.,'-]", " ", t)                # drop emoji and symbols
    t = re.sub(r"\s+", " ", t).strip(" -–|:,.")
    return t[:150] or None


def extract_emails(text: str, extra: Iterable[str] = ()) -> list[str]:
    """Contact addresses published in the posting (mailto links first), de-duplicated."""
    found: list[str] = []
    for candidate in list(extra) + EMAIL_RE.findall(text or ""):
        addr = normalize_email(candidate.split("?")[0])
        if not addr or not is_valid_email(addr):
            continue
        local, _, domain = addr.partition("@")
        if local in _NOREPLY_LOCALS or domain.rsplit(".", 1)[-1] in _FILE_TLDS:
            continue
        if addr not in found:
            found.append(addr)
    return found


_NON_TITLE_LABEL_RE = re.compile(
    r"^\s*(?:location|duration|rate|pay|salary|email|e-mail|contact|phone|type|engagement|visa|"
    r"start|client|experience|mode|work\s+mode)\s*[:\-–]", re.IGNORECASE)


def extract_title(text: str) -> str | None:
    m = _TITLE_LABEL_RE.search(text or "")
    if m:
        return clean_title(m.group(1))
    for m in _HIRING_RE.finditer(text or ""):
        if len(m.group(1).split()) >= 2:
            return clean_title(m.group(1))
    for line in (text or "").splitlines():
        if line.strip() and not _NON_TITLE_LABEL_RE.match(line):
            return clean_title(line[:120])
    return None


def extract_location(text: str) -> str | None:
    m = _LOCATION_LABEL_RE.search(text or "")
    if m:
        return clean_title(re.split(r"\s+\|\s+", m.group(1))[0][:80])
    m = _CITY_STATE_RE.search(text or "")
    if m:
        return f"{m.group(1)}, {m.group(2)}"
    if _REMOTE_RE.search(text or ""):
        return "Remote (US)" if _US_RE.search(text) else "Remote"
    return None


def detect_employment_type(text: str) -> str | None:
    t = (text or "").lower()
    tags = []
    c2c = r"(?:c2c|corp[\s-]?to[\s-]?corp|corp2corp)"
    if re.search(rf"\b(?:no|not|without|cannot\s+do)\s+{c2c}\b|\b{c2c}\s+(?:not\s+(?:allowed|accepted|ok)|is\s+not)\b", t):
        tags.append("No C2C")
    elif re.search(rf"\b{c2c}\b", t):
        tags.append("C2C")
    if re.search(r"\bw-?2\b", t):
        tags.append("W2")
    if re.search(r"\b1099\b", t):
        tags.append("1099")
    if re.search(r"\bcontract\b|contract[\s-]to[\s-]hire|\bc2h\b", t):
        tags.append("Contract")
    if re.search(r"full[\s-]?time|\bfte\b", t):
        tags.append("Full-time")
    return ", ".join(tags) or None


def name_from_email(email: str | None) -> str | None:
    if not email:
        return None
    parts = re.split(r"[._-]", email.split("@")[0])
    if 2 <= len(parts) <= 3 and all(p.isalpha() and len(p) >= 2 for p in parts):
        return " ".join(p.capitalize() for p in parts)
    return None


def extract_contact_name(text: str) -> str | None:
    for regex in (_CONTACT_LABEL_RE, _SIGNOFF_RE):
        m = regex.search(text or "")
        if m:
            return " ".join(w.capitalize() if w.islower() else w for w in m.group(1).split())
    return None


def _iso(value: Any) -> str | None:
    """Convert a struct_time / datetime / ISO-ish string to ISO-8601 UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, time.struct_time):
        return datetime(*value[:6], tzinfo=timezone.utc).isoformat()
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    s = str(value).strip()
    try:
        return _iso(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        return s


def normalize_record(rec: dict[str, Any], source: str) -> dict[str, Any]:
    """Turn a raw source record into a dict for :meth:`Database.insert_job`."""
    description = rec.get("description") or ""
    if re.search(r"<[a-zA-Z/][^>]*>", description):
        description = html_to_text(description)
    description = clean_text(description)

    url = clean_url(rec["url"]) if rec.get("url") else None
    title = clean_title(rec.get("title")) or extract_title(description)
    if not title:
        raise DiscoveryError("Record has neither a title nor text to derive one from")

    emails = extract_emails(description, extra=rec.get("mailto") or [])
    contact_email = normalize_email(rec.get("contact_email"))
    if contact_email and not is_valid_email(contact_email):
        log.warning("Ignoring invalid contact_email %r for %r", contact_email, title)
        contact_email = None
    contact_email = contact_email or (emails[0] if emails else None)

    contact_name = (rec.get("contact_name")
                    or extract_contact_name(description)
                    or (linkedin_author_from_url(url) if url and is_linkedin_url(url) else None)
                    or name_from_email(contact_email))

    raw = {k: v for k, v in rec.items() if k not in ("description", "mailto")}
    raw["all_emails"] = emails
    return {
        "source": source,
        "external_id": str(rec["external_id"]) if rec.get("external_id") else
        (linkedin_activity_id(url) if url else None),
        "url": url,
        "title": title,
        "company": (rec.get("company") or "").strip() or None,
        "location": (rec.get("location") or "").strip() or extract_location(description),
        "description": description,
        "employment_type": rec.get("employment_type") or detect_employment_type(f"{title}\n{description}"),
        "contact_name": contact_name,
        "contact_email": contact_email,
        "posted_at": _iso(rec.get("posted_at")),
        "raw": raw,
    }


# ----------------------------------------------------------------------------- HTTP
class HttpClient:
    """requests wrapper with an honest User-Agent, per-host throttling,
    retries with back-off (honouring Retry-After) and a robots.txt check."""

    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(self, user_agent: str, timeout: float = 20, max_retries: int = 3,
                 min_interval: float = 1.0, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self.min_interval = min_interval
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent})
        self.sleep = sleep
        self._last: dict[str, float] = {}
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}

    def _throttle(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            wait = self.min_interval - (time.monotonic() - last)
            if wait > 0:
                self.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> requests.Response:
        host = urlparse(url).netloc.lower()
        last_error: object = None
        for attempt in range(self.max_retries + 1):
            retry_after = None
            self._throttle(host)
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = exc
                log.warning("GET %s failed (attempt %d): %s", host, attempt + 1, exc)
            else:
                if resp.status_code not in self.RETRY_STATUS:
                    return resp
                last_error = f"HTTP {resp.status_code}"
                retry_after = resp.headers.get("Retry-After")
                log.warning("GET %s returned %s (attempt %d)", host, resp.status_code, attempt + 1)
            if attempt < self.max_retries:
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2.0 ** attempt
                self.sleep(min(delay, 60.0))
        raise DiscoveryError(f"Request to {host} failed after {self.max_retries + 1} attempts: {last_error}")

    def robots_allows(self, url: str) -> bool:
        """RFC 9309: 4xx robots.txt → allowed; unreachable/5xx → disallowed."""
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            parser: robotparser.RobotFileParser | None = robotparser.RobotFileParser()
            try:
                resp = self.get(base + "/robots.txt")
            except DiscoveryError:
                parser = None
            else:
                if resp.status_code >= 500:
                    parser = None
                elif resp.status_code >= 400:
                    parser.parse([])
                else:
                    parser.parse(resp.text.splitlines())
            self._robots[base] = parser
        parser = self._robots[base]
        return parser is not None and parser.can_fetch(self.user_agent, url)


# ----------------------------------------------------------------------------- API sources
class JobSource(Protocol):
    name: str

    def search(self, query: str, limit: int) -> list[dict[str, Any]]: ...


class AdzunaSource:
    """Adzuna job search API: https://developer.adzuna.com/docs/search"""

    name = "adzuna"
    BASE = "https://api.adzuna.com/v1/api/jobs/{country}/search/1"

    def __init__(self, http: HttpClient, app_id: str, app_key: str,
                 country: str = "us", max_days_old: int = 1):
        if not (app_id and app_key):
            raise SourceNotConfigured("Adzuna needs ADZUNA_APP_ID and ADZUNA_APP_KEY in .env")
        self.http, self.app_id, self.app_key = http, app_id, app_key
        self.country, self.max_days_old = country, max_days_old

    def search(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        resp = self.http.get(
            self.BASE.format(country=self.country),
            params={
                "app_id": self.app_id, "app_key": self.app_key, "what": query,
                "results_per_page": max(1, min(limit, 50)), "max_days_old": self.max_days_old,
                "sort_by": "date", "contract": 1,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code in (401, 403):
            raise SourceNotConfigured("Adzuna rejected the credentials (check ADZUNA_APP_ID/ADZUNA_APP_KEY)")
        if resp.status_code != 200:
            raise DiscoveryError(f"Adzuna returned HTTP {resp.status_code}")
        try:
            results = resp.json().get("results", [])
        except ValueError as exc:
            raise DiscoveryError("Adzuna returned invalid JSON") from exc
        return [{
            "external_id": r.get("id"),
            "url": r.get("redirect_url"),
            "title": r.get("title"),
            "company": (r.get("company") or {}).get("display_name"),
            "location": (r.get("location") or {}).get("display_name"),
            "description": r.get("description") or "",
            "employment_type": ", ".join(x for x in (r.get("contract_type"), r.get("contract_time")) if x) or None,
            "posted_at": r.get("created"),
        } for r in results]


class RemotiveSource:
    """Remotive public API: https://remotive.com/api/remote-jobs

    Remotive asks clients to call it only a few times a day, so the job list is
    fetched once per instance and each query is matched locally against titles.
    """

    name = "remotive"
    URL = "https://remotive.com/api/remote-jobs"

    def __init__(self, http: HttpClient, category: str = "software-dev"):
        self.http, self.category = http, category
        self._cache: list[dict[str, Any]] | None = None

    def _all(self) -> list[dict[str, Any]]:
        if self._cache is None:
            resp = self.http.get(self.URL, params={"category": self.category})
            if resp.status_code != 200:
                raise DiscoveryError(f"Remotive returned HTTP {resp.status_code}")
            try:
                self._cache = resp.json().get("jobs", [])
            except ValueError as exc:
                raise DiscoveryError("Remotive returned invalid JSON") from exc
        return self._cache

    def search(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        words = [w for w in re.findall(r"[a-z0-9+#.]+", query.lower()) if w not in {"developer", "engineer"}]
        words = words or query.lower().split()
        hits = [j for j in self._all() if all(w in (j.get("title") or "").lower() for w in words)]
        return [{
            "external_id": j.get("id"),
            "url": j.get("url"),
            "title": j.get("title"),
            "company": j.get("company_name"),
            "location": j.get("candidate_required_location"),
            "description": j.get("description") or "",
            "employment_type": j.get("job_type"),
            "posted_at": j.get("publication_date"),
        } for j in hits[:limit]]


def parse_feed(content: bytes | str) -> list[dict[str, Any]]:
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        raise DiscoveryError(f"Could not parse feed: {parsed.get('bozo_exception')}")
    records = []
    for e in parsed.entries:
        body = ""
        if e.get("content"):
            body = e["content"][0].get("value", "")
        body = body or e.get("summary", "")
        records.append({
            "external_id": e.get("id") or e.get("link"),
            "url": e.get("link"),
            "title": e.get("title"),
            "description": body,
            "contact_name": None,
            "posted_at": e.get("published_parsed") or e.get("updated_parsed"),
            "feed_author": e.get("author"),
        })
    return records


def parse_job_page(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    mailtos = [a["href"][7:] for a in soup.select('a[href^="mailto:"]')]
    og = soup.find("meta", attrs={"property": "og:title"})
    title = (og.get("content") if og else None) or (soup.title.get_text() if soup.title else None)
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "form"]):
        tag.decompose()
    body = soup.find("main") or soup.find("article") or soup.body or soup
    return {"url": url, "title": title, "description": html_to_text(str(body)), "mailto": mailtos}


# ----------------------------------------------------------------------------- orchestration
@dataclass
class DiscoveryResult:
    source: str
    query: str | None = None
    fetched: int = 0
    created: int = 0
    duplicates: int = 0
    errors: list[str] = field(default_factory=list)
    job_ids: list[int] = field(default_factory=list)

    def summary(self) -> str:
        q = f" [{self.query}]" if self.query else ""
        err = f", {len(self.errors)} error(s)" if self.errors else ""
        return (f"{self.source}{q}: {self.fetched} fetched, {self.created} new, "
                f"{self.duplicates} duplicate{err}")


class JobDiscovery:
    def __init__(self, db: Database, settings: Settings, http: HttpClient | None = None):
        self.db = db
        self.settings = settings
        self.http = http or HttpClient(settings.http_user_agent,
                                       min_interval=settings.http_min_interval_seconds)

    # ---- storing -------------------------------------------------------------
    def ingest(self, records: Iterable[dict[str, Any]], source: str, query: str | None = None,
               started_at: str | None = None) -> DiscoveryResult:
        started_at = started_at or utcnow_iso()
        result = DiscoveryResult(source=source, query=query)
        for rec in records:
            result.fetched += 1
            try:
                job_id, created = self.db.insert_job(normalize_record(rec, source))
            except (DiscoveryError, DatabaseError) as exc:
                result.errors.append(f"{rec.get('url') or rec.get('title') or 'record'}: {exc}")
                log.warning("Skipped record from %s: %s", source, exc)
                continue
            result.job_ids.append(job_id)
            if created:
                result.created += 1
            else:
                result.duplicates += 1
        self._record(result, started_at)
        return result

    def _record(self, result: DiscoveryResult, started_at: str) -> None:
        self.db.record_discovery_run(result.source, result.query, started_at, result.fetched,
                                     result.created, result.duplicates, result.errors)
        log.info("Discovery %s", result.summary())

    def _failed(self, source: str, query: str | None, error: Exception, started_at: str) -> DiscoveryResult:
        result = DiscoveryResult(source=source, query=query, errors=[str(error)])
        self._record(result, started_at)
        return result

    # ---- manual & single pages ---------------------------------------------------
    def add_manual_post(self, url: str | None, text: str, title: str | None = None,
                        company: str | None = None, location: str | None = None,
                        contact_name: str | None = None, contact_email: str | None = None) -> DiscoveryResult:
        """Import a posting whose text the user copied themselves (e.g. a LinkedIn post)."""
        if not (text or "").strip():
            raise DiscoveryError("The post text is empty. Copy the post text from the page and supply it.")
        rec = {"url": url, "description": text, "title": title, "company": company,
               "location": location, "contact_name": contact_name, "contact_email": contact_email}
        source = "linkedin_manual" if url and is_linkedin_url(url) else "manual"
        return self.ingest([rec], source=source)

    def fetch_page(self, url: str, render: bool = False) -> dict[str, Any]:
        url = clean_url(url)
        host = urlparse(url).netloc
        if is_no_fetch_url(url):
            raise FetchNotAllowed(
                f"{host} does not permit automated access. Open the post in your browser, copy its "
                f"text, and run: python main.py discover post \"{url}\" --text-file post.txt")
        if not self.http.robots_allows(url):
            raise FetchNotAllowed(f"robots.txt on {host} does not allow fetching {url}")
        if render:
            html = self._render(url)
        else:
            resp = self.http.get(url)
            if resp.status_code >= 400:
                raise DiscoveryError(f"{url} returned HTTP {resp.status_code}")
            html = resp.text
        return parse_job_page(html, url)

    def _render(self, url: str) -> str:
        try:
            from playwright.sync_api import Error as PlaywrightError, sync_playwright
        except ImportError as exc:
            raise DiscoveryError("Playwright is not installed: pip install playwright") from exc
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page(user_agent=self.settings.http_user_agent)
                    page.goto(url, wait_until="networkidle", timeout=30_000)
                    return page.content()
                finally:
                    browser.close()
        except PlaywrightError as exc:
            hint = " Run: playwright install chromium" if "Executable doesn't exist" in str(exc) else ""
            raise DiscoveryError(f"Browser rendering failed: {exc}".splitlines()[0] + hint) from exc

    def add_url(self, url: str, render: bool = False) -> DiscoveryResult:
        started = utcnow_iso()
        try:
            page = self.fetch_page(url, render=render)
        except DiscoveryError as exc:
            self._failed("web_page", url, exc, started)
            raise
        return self.ingest([page], source="web_page", query=url, started_at=started)

    # ---- files & feeds ---------------------------------------------------------
    def import_file(self, path: Path) -> DiscoveryResult:
        if not path.is_file():
            raise DiscoveryError(f"File not found: {path}")
        suffix = path.suffix.lower()
        if suffix == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise DiscoveryError(f"{path.name} is not valid JSON (line {exc.lineno})") from exc
            records = data.get("jobs") if isinstance(data, dict) else data
            if not isinstance(records, list):
                raise DiscoveryError(f"{path.name} must be a list of jobs or {{\"jobs\": [...]}}")
        elif suffix == ".csv":
            with path.open(newline="", encoding="utf-8-sig") as fh:
                records = [{k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                           for row in csv.DictReader(fh)]
        else:
            raise DiscoveryError("Only .json and .csv files can be imported")
        return self.ingest(records, source=f"file:{path.name}", query=str(path))

    def fetch_feed(self, location: str, name: str | None = None) -> DiscoveryResult:
        source = f"rss:{name or urlparse(location).netloc or Path(location).stem}"
        started = utcnow_iso()
        try:
            if location.startswith(("http://", "https://")):
                resp = self.http.get(location)
                if resp.status_code != 200:
                    raise DiscoveryError(f"Feed returned HTTP {resp.status_code}")
                records = parse_feed(resp.content)
            else:
                path = Path(location)
                if not path.is_absolute():
                    path = self.settings.project_root / path
                if not path.is_file():
                    raise DiscoveryError(f"Feed file not found: {path}")
                records = parse_feed(path.read_bytes())
        except DiscoveryError as exc:
            return self._failed(source, location, exc, started)
        return self.ingest(records, source=source, query=location, started_at=started)

    def load_feeds(self) -> list[dict[str, str]]:
        path = self.settings.feeds_file
        if not path.is_file():
            return []
        try:
            feeds = json.loads(path.read_text(encoding="utf-8")).get("feeds", [])
        except (json.JSONDecodeError, AttributeError) as exc:
            raise DiscoveryError(f"{path.name} must be {{\"feeds\": [{{\"name\":..., \"url\":...}}]}}") from exc
        return [f for f in feeds if isinstance(f, dict) and f.get("url")]

    # ---- APIs --------------------------------------------------------------------
    def api_sources(self) -> list[JobSource]:
        s = self.settings
        sources: list[JobSource] = []
        if s.adzuna_app_id and s.adzuna_app_key:
            sources.append(AdzunaSource(self.http, s.adzuna_app_id, s.adzuna_app_key,
                                        s.adzuna_country, s.discovery_max_days_old))
        if s.remotive_enabled:
            sources.append(RemotiveSource(self.http))
        return sources

    @staticmethod
    def search_queries(candidates: Iterable[dict[str, Any]]) -> list[str]:
        """Unique role queries across candidates, primary roles first."""
        roles: dict[str, None] = {}
        for c in candidates:
            for role in [c["primary_role"], *c.get("target_roles", [])]:
                roles.setdefault(role.strip(), None)
        return [r for r in roles if r]

    def run(self, candidates: list[dict[str, Any]], limit_per_query: int = 25,
            sources: list[JobSource] | None = None, include_feeds: bool = True) -> list[DiscoveryResult]:
        sources = self.api_sources() if sources is None else sources
        results: list[DiscoveryResult] = []
        for src in sources:
            for query in self.search_queries(candidates):
                started = utcnow_iso()
                try:
                    records = src.search(query, limit_per_query)
                except DiscoveryError as exc:
                    log.error("%s search %r failed: %s", src.name, query, exc)
                    results.append(self._failed(f"api:{src.name}", query, exc, started))
                    if isinstance(exc, SourceNotConfigured):
                        break
                    continue
                results.append(self.ingest(records, source=f"api:{src.name}", query=query, started_at=started))
        if include_feeds:
            for feed in self.load_feeds():
                results.append(self.fetch_feed(feed["url"], feed.get("name")))
        return results
