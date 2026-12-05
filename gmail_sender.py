"""Gmail integration: OAuth, personalized outreach drafts, human approval and sending.

Lifecycle of an outreach email (``outreach.status``)::

    drafted  --approve-->  approved  --send-->  sent
       |                      |                  (failed --retry--> approved)
       +------cancel----------+--> cancelled

* **Drafting** creates a local ``.eml`` copy under ``output/<slug>/drafts`` and,
  when Gmail is authorized, a draft in the Gmail account so it can be read and
  edited in Gmail before approval.
* **Approval** is an explicit per-email action (``outreach approve`` /
  ``outreach review``). Nothing is ever sent from the ``drafted`` state.
* **Sending** sends only ``approved`` emails, after a typed ``SEND``
  confirmation, re-checking the opt-out list and daily limits immediately
  before each send. Gmail sends the draft as it currently is, so edits made in
  Gmail are kept.

Compliance: every email carries the sender's postal address and an opt-out
line; opted-out addresses are never drafted or sent; per-recruiter cooldowns
and daily caps prevent repeat or bulk mailing.
"""
from __future__ import annotations

import base64
import html
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr
from pathlib import Path
from string import Template
from typing import Any, Callable

from core.logging_setup import get_logger
from core.settings import Settings
from core.utils import is_valid_email, normalize_email, utcnow_iso
from database import Database

log = get_logger("gmail_sender")

SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",   # create drafts, send drafts
    "https://www.googleapis.com/auth/gmail.readonly",  # read replies and sent-message headers (Phase 6)
]
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


class OutreachError(Exception):
    """Outreach cannot proceed (configuration, state or data problem)."""


class GmailError(OutreachError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class GmailNotConfigured(GmailError):
    """OAuth client file or token missing / revoked."""


class DraftMissing(GmailError):
    """The Gmail draft no longer exists (deleted, or sent manually from Gmail)."""


# ============================================================================ Gmail client
class GmailClient:
    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(self, credentials_file: Path, token_file: Path, service: Any = None,
                 sleep: Callable[[float], None] = time.sleep, max_retries: int = 3):
        self.credentials_file = credentials_file
        self.token_file = token_file
        self._service = service
        self.sleep = sleep
        self.max_retries = max_retries

    @classmethod
    def from_settings(cls, settings: Settings, service: Any = None) -> "GmailClient":
        return cls(settings.gmail_credentials_file, settings.gmail_token_file, service=service)

    # ---- OAuth -------------------------------------------------------------------
    def setup_instructions(self) -> str:
        return (
            "Gmail is not set up. One-time setup:\n"
            "  1. https://console.cloud.google.com/ -> create or select a project\n"
            "  2. APIs & Services -> Library -> enable 'Gmail API'\n"
            "  3. APIs & Services -> OAuth consent screen -> External, add your Gmail address as a test user\n"
            "  4. Credentials -> Create credentials -> OAuth client ID -> 'Desktop app' -> Download JSON\n"
            f"  5. Save it as {self.credentials_file}\n"
            "  6. Run: python main.py gmail auth"
        )

    def authorize(self, interactive: bool = False):
        """Return valid OAuth credentials, refreshing or (if interactive) running the browser consent flow."""
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        creds = None
        if self.token_file.is_file():
            try:
                creds = Credentials.from_authorized_user_file(str(self.token_file), SCOPES)
            except (ValueError, KeyError) as exc:
                log.warning("Ignoring unreadable token file %s: %s", self.token_file, exc)
        if creds and creds.valid and creds.has_scopes(SCOPES):
            return creds
        if creds and creds.expired and creds.refresh_token and creds.has_scopes(SCOPES):
            try:
                creds.refresh(Request())
                self._save(creds)
                return creds
            except RefreshError as exc:
                log.warning("Gmail token refresh failed (revoked or expired): %s", exc)
                creds = None
        if not interactive:
            if not self.credentials_file.is_file():
                raise GmailNotConfigured(self.setup_instructions())
            raise GmailNotConfigured("Gmail is not authorized (or the token was revoked). "
                                     "Run: python main.py gmail auth")
        if not self.credentials_file.is_file():
            raise GmailNotConfigured(self.setup_instructions())
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_file), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=300)
        self._save(creds)
        return creds

    def _save(self, creds) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(creds.to_json(), encoding="utf-8")

    def ensure_ready(self) -> None:
        """Fail fast (with setup instructions) if Gmail cannot be used."""
        _ = self.service

    @property
    def service(self):
        if self._service is None:
            from googleapiclient.discovery import build

            self._service = build("gmail", "v1", credentials=self.authorize(interactive=False),
                                  cache_discovery=False)
        return self._service

    # ---- API calls ---------------------------------------------------------------------
    def _execute(self, make_request: Callable[[], Any], what: str) -> Any:
        from googleapiclient.errors import HttpError

        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return make_request().execute()
            except HttpError as exc:
                status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
                status = int(status) if status else None
                if status == 404:
                    raise DraftMissing(f"{what}: not found in Gmail", 404) from exc
                if status in (401, 403):
                    raise GmailError(f"{what}: Gmail refused the request ({status}). Re-run "
                                     f"`python main.py gmail auth`; details: {exc}", status) from exc
                if status not in self.RETRY_STATUS:
                    raise GmailError(f"{what} failed ({status}): {exc}", status) from exc
                last = exc
                log.warning("%s: Gmail returned %s (attempt %d)", what, status, attempt + 1)
            except OSError as exc:              # network errors, timeouts
                last = exc
                log.warning("%s: network error (attempt %d): %s", what, attempt + 1, exc)
            if attempt < self.max_retries:
                self.sleep(min(2 ** attempt * 2, 30))
        raise GmailError(f"{what} failed after {self.max_retries + 1} attempts: {last}")

    def profile_email(self) -> str:
        users = self.service.users()
        return self._execute(lambda: users.getProfile(userId="me"), "Read Gmail profile")["emailAddress"]

    @staticmethod
    def _encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def create_draft(self, raw: bytes, thread_id: str | None = None) -> dict[str, str]:
        message: dict[str, Any] = {"raw": self._encode(raw)}
        if thread_id:
            message["threadId"] = thread_id
        drafts = self.service.users().drafts()
        d = self._execute(lambda: drafts.create(userId="me", body={"message": message}), "Create draft")
        return {"draft_id": d["id"], "message_id": d["message"]["id"], "thread_id": d["message"].get("threadId")}

    def draft_exists(self, draft_id: str) -> bool:
        drafts = self.service.users().drafts()
        try:
            self._execute(lambda: drafts.get(userId="me", id=draft_id, format="minimal"), "Get draft")
            return True
        except DraftMissing:
            return False

    def delete_draft(self, draft_id: str) -> None:
        drafts = self.service.users().drafts()
        self._execute(lambda: drafts.delete(userId="me", id=draft_id), "Delete draft")

    def send_draft(self, draft_id: str) -> dict[str, str]:
        drafts = self.service.users().drafts()
        m = self._execute(lambda: drafts.send(userId="me", body={"id": draft_id}), "Send draft")
        return {"message_id": m["id"], "thread_id": m.get("threadId")}

    def list_messages(self, query: str, max_total: int = 2000, page_size: int = 100) -> list[dict[str, str]]:
        """Message refs ({id, threadId}) matching a Gmail search query, newest first, paginated."""
        messages = self.service.users().messages()
        out: list[dict[str, str]] = []
        token: str | None = None
        while len(out) < max_total:
            size = min(page_size, max_total - len(out))
            page = self._execute(lambda: messages.list(userId="me", q=query, maxResults=size, pageToken=token),
                                 "List messages")
            out.extend(page.get("messages", []))
            token = page.get("nextPageToken")
            if not token:
                break
        return out[:max_total]

    def get_message(self, message_id: str, fmt: str = "full") -> dict[str, Any]:
        messages = self.service.users().messages()
        return self._execute(lambda: messages.get(userId="me", id=message_id, format=fmt), "Read message")

    def get_headers(self, message_id: str, names: list[str]) -> dict[str, str]:
        messages = self.service.users().messages()
        m = self._execute(lambda: messages.get(userId="me", id=message_id, format="metadata",
                                               metadataHeaders=names), "Read message headers")
        return {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}


# ============================================================================ composition
TEMPLATE_FIELDS = {
    "greeting", "job_title", "company_clause", "location_clause", "candidate_name", "candidate_first_name",
    "candidate_headline", "primary_role", "experience_clause", "hook", "candidate_location",
    "relocation_clause", "work_authorization", "availability", "sender_name", "sender_company_line",
    "sender_phone_line", "sender_email", "postal_address", "optout_line",
}
OPTOUT_LINE = ("If you'd rather not receive emails like this, reply \"unsubscribe\" "
               "and I won't contact you again.")


def ascii_filename(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "Resume"


def join_natural(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def build_hook(first_name: str, primary_role: str, matched_skills: list[str]) -> str:
    """Contextual hook from the top 3 skills that appear in BOTH the job post and the candidate profile."""
    top = matched_skills[:3]
    if top:
        return (f"{first_name}'s hands-on experience with {join_natural(top)} maps directly "
                f"to what you're looking for.")
    return f"{first_name}'s background as a {primary_role} lines up well with the responsibilities you described."


_TITLE_NOISE = re.compile(
    r"^(?:c2c|corp[\s-]*to[\s-]*corp|w2|1099|contract(?:\s+to\s+hire)?|c2h|remote|hybrid|onsite|on-site|"
    r"urgent(?:\s+need)?|immediate(?:\s+need)?|full[\s-]*time|part[\s-]*time|(?:remote|hybrid|onsite)?\s*,?\s*us(?:a)?|"
    r"[A-Z][a-zA-Z.]+(?:\s[A-Z][a-zA-Z.]+){0,2},\s*[A-Z]{2})$",
    re.IGNORECASE,
)


def display_title(title: str) -> str:
    """Strip engagement/location fragments from a posting title.

    'Java Microservices Developer - C2C - Irving, TX' -> 'Java Microservices Developer'
    'Senior Java Developer (C2C)'                      -> 'Senior Java Developer'
    """
    t = re.sub(r"\s*[(\[]([^)\]]*)[)\]]", lambda m: "" if _TITLE_NOISE.match(m.group(1).strip()) else m.group(0), title)
    parts = [p.strip() for p in re.split(r"\s+[-–|]\s+|\s*\|\s*", t) if p.strip()]
    kept = [p for p in parts if not _TITLE_NOISE.match(p)]
    return (" - ".join(kept) if kept else title).strip() or title


def text_to_html(text: str) -> str:
    paras = re.split(r"\n\s*\n", text.strip())
    return "\n".join("<p>" + "<br>\n".join(html.escape(line) for line in p.splitlines()) + "</p>" for p in paras)


@dataclass
class ComposedEmail:
    from_name: str
    from_addr: str
    to_name: str | None
    to_addr: str
    subject: str
    body_text: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    attachment_path: Path | None = None
    attachment_name: str | None = None
    in_reply_to: str | None = None       # RFC Message-ID this email replies to (threaded follow-ups)
    references: str | None = None        # full References chain; defaults to in_reply_to

    def to_mime(self) -> EmailMessage:
        msg = EmailMessage(policy=policy.SMTP)
        msg["From"] = formataddr((self.from_name, self.from_addr))
        msg["To"] = formataddr((self.to_name or "", self.to_addr))
        if self.cc:
            msg["Cc"] = ", ".join(self.cc)
        if self.bcc:
            msg["Bcc"] = ", ".join(self.bcc)
        msg["Subject"] = self.subject
        if self.in_reply_to:
            msg["In-Reply-To"] = self.in_reply_to
            msg["References"] = self.references or self.in_reply_to
        msg.set_content(self.body_text)
        msg.add_alternative(text_to_html(self.body_text), subtype="html")
        if self.attachment_path:
            data = self.attachment_path.read_bytes()
            subtype = {".pdf": "pdf", ".docx": "vnd.openxmlformats-officedocument.wordprocessingml.document"}.get(
                self.attachment_path.suffix.lower(), "octet-stream")
            maintype = "application"
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=self.attachment_name)
        return msg

    def raw(self) -> bytes:
        return self.to_mime().as_bytes()


class EmailComposer:
    def __init__(self, settings: Settings, template_text: str | None = None, template_file: Path | None = None,
                 allowed_fields: set[str] = TEMPLATE_FIELDS):
        self.settings = settings
        self.allowed_fields = allowed_fields
        if template_text is None:
            template_text = self._read_template(template_file or settings.outreach_template_file)
        self.subject_template, self.body_template = self._parse_template(template_text, allowed_fields)

    @staticmethod
    def _read_template(path: Path) -> str:
        if not path.is_file():
            raise OutreachError(f"Email template not found: {path}")
        return path.read_text(encoding="utf-8")

    @staticmethod
    def _parse_template(text: str, allowed: set[str] = TEMPLATE_FIELDS) -> tuple[Template, Template]:
        first, _, body = text.lstrip("﻿").partition("\n")
        if not first.lower().startswith("subject:"):
            raise OutreachError("The email template must start with a 'Subject: ...' line")
        subject, body_t = Template(first[len("subject:"):].strip()), Template(body.strip("\n") + "\n")
        for t in (subject, body_t):
            if not t.is_valid():
                raise OutreachError("The email template has an invalid $placeholder")
            unknown = set(t.get_identifiers()) - allowed
            if unknown:
                raise OutreachError(f"Unknown template placeholders: {sorted(unknown)}. "
                                    f"Allowed: {sorted(allowed)}")
        return subject, body_t

    def fields(self, candidate: dict[str, Any], job: dict[str, Any], matched_skills: list[str]) -> dict[str, str]:
        s = self.settings
        first = candidate["name"].split()[0]
        exp = candidate.get("experience_years")
        exp_text = f"{exp:g}+ yrs" if exp else ""
        recruiter_first = (job.get("contact_name") or "").split()[0] if job.get("contact_name") else ""
        headline = ", ".join(x for x in (candidate["primary_role"], exp_text, candidate.get("work_authorization")) if x)
        na = "Available on request"
        loc = (job.get("location") or "").strip()
        if not loc:
            location_clause = ""
        elif loc.lower().startswith("remote"):
            location_clause = " (remote)"
        else:
            location_clause = f" in {loc}"
        return {
            "greeting": f"Hi {recruiter_first}," if recruiter_first else "Hello,",
            "job_title": display_title(job["title"]),
            "company_clause": f" at {job['company']}" if job.get("company") else "",
            "location_clause": location_clause,
            "candidate_name": candidate["name"],
            "candidate_first_name": first,
            "candidate_headline": headline,
            "primary_role": candidate["primary_role"],
            "experience_clause": f" with {exp:g}+ years of experience" if exp else "",
            "hook": build_hook(first, candidate["primary_role"], matched_skills),
            "candidate_location": candidate.get("location") or na,
            "relocation_clause": " (open to relocation)" if candidate.get("open_to_relocation") else "",
            "work_authorization": candidate.get("work_authorization") or na,
            "availability": candidate.get("availability") or na,
            "sender_name": s.sender_name,
            "sender_company_line": f"{s.sender_company}\n" if s.sender_company else "",
            "sender_phone_line": f"{s.sender_phone}\n" if s.sender_phone else "",
            "sender_email": s.gmail_sender,
            "postal_address": s.sender_postal_address,
            "optout_line": OPTOUT_LINE,
        }

    def compose(self, candidate: dict[str, Any], job: dict[str, Any], matched_skills: list[str],
                attachment: Path, timestamp: int | None = None) -> ComposedEmail:
        return self.render(self.fields(candidate, job, matched_skills), candidate,
                           job.get("contact_name"), job["contact_email"], attachment, timestamp)

    def render(self, fields: dict[str, str], candidate: dict[str, Any], to_name: str | None, to_addr: str,
               attachment: Path | None, timestamp: int | None = None, in_reply_to: str | None = None,
               references: str | None = None) -> ComposedEmail:
        subject = re.sub(r"\s+", " ", self.subject_template.substitute(fields)).strip()[:150]
        body = re.sub(r"\n{3,}", "\n\n", self.body_template.substitute(fields))
        if self.settings.sender_postal_address not in body or "unsubscribe" not in body.lower():
            raise OutreachError("The email template must include $postal_address and $optout_line "
                                "(CAN-SPAM requires a postal address and a working opt-out).")
        name = None
        if attachment is not None:
            name = (f"{ascii_filename(candidate['name'])}_Resume_{timestamp or int(time.time())}"
                    f"{attachment.suffix.lower()}")
        cc = [candidate["email"]] if self.settings.outreach_cc_candidate and candidate.get("email") else []
        bcc = [self.settings.outreach_bcc] if self.settings.outreach_bcc else []
        return ComposedEmail(
            from_name=self.settings.sender_name, from_addr=self.settings.gmail_sender,
            to_name=to_name, to_addr=to_addr, subject=subject, body_text=body,
            cc=cc, bcc=bcc, attachment_path=attachment, attachment_name=name,
            in_reply_to=in_reply_to, references=references,
        )


# ============================================================================ outreach manager
@dataclass
class DraftOutcome:
    candidate_slug: str
    job_id: int
    title: str
    recruiter: str | None
    outreach_id: int | None = None
    skipped: str | None = None
    note: str = ""


@dataclass
class SendOutcome:
    outreach_id: int
    recipient: str
    status: str            # sent, failed, skipped, cancelled, would_send
    detail: str = ""


def utc_day_start(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


class OutreachManager:
    def __init__(self, db: Database, settings: Settings, gmail: GmailClient | None = None,
                 composer: EmailComposer | None = None, sleep: Callable[[float], None] = time.sleep):
        self.db = db
        self.settings = settings
        self.gmail = gmail or GmailClient.from_settings(settings)
        self._composer = composer
        self.sleep = sleep
        self._verified_sender = False

    @property
    def composer(self) -> EmailComposer:
        if self._composer is None:
            self._composer = EmailComposer(self.settings)
        return self._composer

    def _verify_sender(self) -> None:
        """Make sure the authorized Gmail account is the configured sender."""
        if self._verified_sender:
            return
        actual = normalize_email(self.gmail.profile_email())
        if actual != normalize_email(self.settings.gmail_sender):
            raise OutreachError(f"Gmail is authorized as {actual}, but GMAIL_SENDER is "
                                f"{self.settings.gmail_sender}. Fix .env or re-run `python main.py gmail auth`.")
        self._verified_sender = True

    # ---- eligibility -------------------------------------------------------------------
    def _attachment(self, candidate_id: int, job_id: int) -> Path | None:
        tr = self.db.get_tailored_resume(candidate_id, job_id)
        if not tr:
            return None
        for p in (tr.get("pdf_path"), tr.get("output_path")):
            if p and Path(p).is_file():
                return Path(p)
        return None

    def skip_reason(self, match: dict[str, Any], job: dict[str, Any], day_start: str) -> str | None:
        email = normalize_email(job.get("contact_email"))
        if not match.get("candidate_active", 1):
            return f"{match['candidate_slug']} is inactive"
        if job.get("filter_status") != "relevant":
            return "job is no longer marked relevant"
        if not email:
            return "no recruiter email in the posting"
        if not is_valid_email(email):
            return f"invalid recruiter email {email!r}"
        if self.db.is_opted_out(email):
            return f"{email} has opted out"
        if self.db.outreach_exists(match["candidate_id"], job["id"]):
            return "already drafted for this job"
        cooldown = self.settings.recruiter_cooldown_days
        if cooldown:
            since = (datetime.now(timezone.utc) - timedelta(days=cooldown)).replace(microsecond=0).isoformat()
            if self.db.recently_contacted(match["candidate_id"], email, since):
                return f"{match['candidate_slug']} was already pitched to {email} in the last {cooldown} days"
        if self.db.count_recruiter_outreach_since(email, day_start) >= self.settings.max_emails_per_recruiter_per_day:
            return f"{email} already has {self.settings.max_emails_per_recruiter_per_day} email(s) today"
        attachment = self._attachment(match["candidate_id"], job["id"])
        if not attachment:
            return "tailored resume file is missing (run `python main.py resume tailor ... --force`)"
        if attachment.stat().st_size > MAX_ATTACHMENT_BYTES:
            return "tailored resume is larger than 20 MB"
        return None

    # ---- drafting ---------------------------------------------------------------------
    def create_drafts(self, candidate: str | None = None, limit: int | None = None,
                      local_only: bool = False, job_ids: list[int] | None = None) -> list[DraftOutcome]:
        problems = self.settings.outreach_problems()
        if problems:
            raise OutreachError("Set these in .env before drafting outreach:\n  - " + "\n  - ".join(problems))
        if not local_only:
            self.gmail.ensure_ready()
            self._verify_sender()
        composer = self.composer
        day_start = utc_day_start()
        created_today = self.db.count_outreach_created_since(day_start)
        outcomes: list[DraftOutcome] = []
        for m in self.db.list_matches(candidate=candidate, status="resume_ready", limit=1000):
            if job_ids and m["job_id"] not in job_ids:
                continue
            job = self.db.get_job(m["job_id"])
            outcome = DraftOutcome(m["candidate_slug"], m["job_id"], m["title"], job.get("contact_email"))
            outcomes.append(outcome)
            reason = self.skip_reason(m, job, day_start)
            if reason:
                outcome.skipped = reason
                continue
            if limit is not None and sum(1 for o in outcomes if o.outreach_id) >= limit:
                outcome.skipped = "--limit reached"
                continue
            if created_today >= self.settings.daily_draft_limit:
                outcome.skipped = f"daily draft limit ({self.settings.daily_draft_limit}) reached"
                continue
            cand = self.db.get_candidate(m["candidate_id"])
            attachment = self._attachment(cand["id"], job["id"])
            email = composer.compose(cand, job, m["matched_skills"], attachment)
            oid = self.db.create_outreach(
                cand["id"], job["id"], job.get("contact_name"), job["contact_email"], email.subject,
                email.body_text, str(attachment), email.attachment_name,
                ", ".join(email.cc) or None, ", ".join(email.bcc) or None)
            created_today += 1
            outcome.outreach_id = oid
            raw = email.raw()
            eml = self.settings.output_dir / cand["slug"] / "drafts" / f"outreach_{oid}.eml"
            eml.parent.mkdir(parents=True, exist_ok=True)
            eml.write_bytes(raw)
            self.db.update_outreach(oid, eml_path=str(eml))
            if local_only:
                outcome.note = "local draft only"
                continue
            try:
                d = self.gmail.create_draft(raw)
                self.db.update_outreach(oid, event="outreach_gmail_draft", gmail_draft_id=d["draft_id"],
                                        gmail_thread_id=d["thread_id"])
                outcome.note = "saved to Gmail Drafts"
            except GmailError as exc:
                self.db.update_outreach(oid, error=f"Gmail draft not created: {exc}")
                outcome.note = f"local draft only (Gmail error: {exc})"
                if exc.status in (401, 403):
                    raise
        return outcomes

    # ---- review & approval --------------------------------------------------------------
    def _require(self, outreach_id: int, *statuses: str) -> dict[str, Any]:
        o = self.db.get_outreach(outreach_id)
        if not o:
            raise OutreachError(f"No outreach with id {outreach_id}")
        if o["status"] not in statuses:
            raise OutreachError(f"Outreach {outreach_id} is {o['status']}; expected {' or '.join(statuses)}")
        return o

    def approve(self, outreach_id: int) -> None:
        o = self._require(outreach_id, "drafted")
        if self.db.is_opted_out(o["recruiter_email"]):
            raise OutreachError(f"{o['recruiter_email']} has opted out; cancel this draft instead")
        self.db.update_outreach(outreach_id, event="outreach_approved", status="approved", approved_at=utcnow_iso())

    def unapprove(self, outreach_id: int) -> None:
        self._require(outreach_id, "approved")
        self.db.update_outreach(outreach_id, event="outreach_unapproved", status="drafted", approved_at=None)

    def cancel(self, outreach_id: int, reason: str = "cancelled by user") -> None:
        o = self._require(outreach_id, "drafted", "approved", "failed")
        if o.get("gmail_draft_id"):
            try:
                self.gmail.delete_draft(o["gmail_draft_id"])
            except DraftMissing:
                pass
            except GmailNotConfigured:
                log.warning("Could not delete Gmail draft %s: Gmail not authorized", o["gmail_draft_id"])
        self.db.update_outreach(outreach_id, event="outreach_cancelled", status="cancelled", error=reason)

    def retry(self, outreach_id: int) -> None:
        """Move a failed email back to approved. A vanished Gmail draft is re-created from the local copy,
        so only retry after checking Gmail's Sent folder."""
        o = self._require(outreach_id, "failed")
        fields: dict[str, Any] = {"status": "approved", "error": None}
        if o.get("gmail_draft_id") and not self.gmail.draft_exists(o["gmail_draft_id"]):
            fields["gmail_draft_id"] = None
        self.db.update_outreach(outreach_id, event="outreach_retry", **fields)

    # ---- sending ------------------------------------------------------------------------
    def _ensure_gmail_draft(self, o: dict[str, Any]) -> str:
        if o.get("gmail_draft_id") and self.gmail.draft_exists(o["gmail_draft_id"]):
            return o["gmail_draft_id"]
        if o.get("gmail_draft_id"):
            # The draft vanished: it was deleted, or sent by hand from Gmail. Never send it twice.
            raise DraftMissing("the Gmail draft no longer exists (deleted, or already sent from Gmail). "
                               "Check your Sent folder; use `outreach retry` + `outreach send` only if it was not sent.")
        eml = Path(o.get("eml_path") or "")
        if not eml.is_file():
            raise OutreachError("local draft file is missing; cancel and re-draft this outreach")
        d = self.gmail.create_draft(eml.read_bytes())
        self.db.update_outreach(o["id"], gmail_draft_id=d["draft_id"], gmail_thread_id=d["thread_id"])
        return d["draft_id"]

    def send_approved(self, limit: int | None = None, dry_run: bool = False,
                      ids: list[int] | None = None) -> list[SendOutcome]:
        approved = self.db.list_outreach(status="approved", limit=1000, oldest_first=True)
        if ids:
            approved = [o for o in approved if o["id"] in set(ids)]
        if limit is not None:
            approved = approved[:limit]
        if not approved:
            return []
        if not dry_run:
            self.gmail.ensure_ready()
            self._verify_sender()
        sent_today = self.db.count_sent_since(utc_day_start())
        outcomes: list[SendOutcome] = []
        for i, o in enumerate(approved):
            to = o["recruiter_email"]
            if self.db.is_opted_out(to):
                self.cancel(o["id"], reason="recipient opted out before sending")
                outcomes.append(SendOutcome(o["id"], to, "cancelled", "recipient opted out"))
                continue
            if sent_today >= self.settings.daily_send_limit:
                outcomes.append(SendOutcome(o["id"], to, "skipped",
                                            f"daily send limit ({self.settings.daily_send_limit}) reached"))
                continue
            if dry_run:
                outcomes.append(SendOutcome(o["id"], to, "would_send", o["subject"]))
                continue
            if i and self.settings.send_delay_seconds:
                self.sleep(self.settings.send_delay_seconds)
            try:
                draft_id = self._ensure_gmail_draft(o)
                res = self.gmail.send_draft(draft_id)
            except OutreachError as exc:
                self.db.update_outreach(o["id"], event="outreach_failed", status="failed", error=str(exc),
                                        send_attempts=o["send_attempts"] + 1)
                outcomes.append(SendOutcome(o["id"], to, "failed", str(exc)))
                if isinstance(exc, GmailError) and exc.status in (401, 403):
                    break                       # authorization problem: stop the batch
                continue
            # The email is sent; record it before anything else can fail.
            self.db.update_outreach(o["id"], event="outreach_sent", status="sent", sent_at=utcnow_iso(),
                                    gmail_message_id=res["message_id"], gmail_thread_id=res["thread_id"],
                                    gmail_draft_id=None, send_attempts=o["send_attempts"] + 1, error=None)
            sent_today += 1
            try:
                headers = self.gmail.get_headers(res["message_id"], ["Message-ID", "Subject"])
                self.db.update_outreach(o["id"], rfc_message_id=headers.get("message-id"),
                                        subject=headers.get("subject") or o["subject"])
            except GmailError as exc:
                log.warning("Sent outreach %s but could not read its Message-ID: %s", o["id"], exc)
            outcomes.append(SendOutcome(o["id"], to, "sent", res["message_id"]))
        return outcomes


def read_eml(path: Path) -> EmailMessage:
    with path.open("rb") as fh:
        return BytesParser(policy=policy.default).parse(fh)
