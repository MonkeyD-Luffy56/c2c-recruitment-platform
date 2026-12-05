"""Threaded follow-ups for unanswered outreach, with the same approval gate as first emails.

Eligibility (all must hold): the outreach was sent, has no reply and did not
bounce; the recruiter has not opted out; fewer than ``MAX_FOLLOWUPS``
follow-ups were sent; the last email in the thread is at least
``FOLLOWUP_AFTER_DAYS`` old; no follow-up is waiting for review or sending;
and the user has not cancelled a follow-up for this thread since its last email.

Replies are synced from Gmail before drafting and again before sending, so a
recruiter who answered in the meantime never receives a follow-up (pending
follow-ups for that thread are cancelled automatically).

Threading: the draft is created in the original Gmail thread (``threadId``),
with ``Subject: Re: <original subject>``, ``In-Reply-To`` set to the last
message's Message-ID and ``References`` listing the whole chain.

Value proposition: one or two sentences linking the candidate's matched skills
to the job. Written by Gemini when enabled (``FOLLOWUP_USE_AI``) and accepted
only if it names no technology outside the candidate's skills, no number other
than their years of experience and no certification; otherwise a template
sentence built from the matched skills is used.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core.logging_setup import get_logger
from core.settings import Settings
from core.utils import utcnow_iso
from database import Database
from gmail_sender import (
    TEMPLATE_FIELDS,
    DraftMissing,
    EmailComposer,
    GmailClient,
    GmailError,
    OutreachError,
    OutreachManager,
    SendOutcome,
    join_natural,
    utc_day_start,
)
from job_filter import find_tech
from reply_detector import ReplyDetector, SyncResult
from resume_customizer import AIError, GeminiClient

log = get_logger("followup_sender")

FOLLOWUP_FIELDS = TEMPLATE_FIELDS | {"reply_subject", "value_proposition"}
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CERT_RE = re.compile(r"\b(?:certif\w*|licensed|accredited)\b", re.IGNORECASE)

VALUE_PROP_SYSTEM = """You write one or two sentences for a recruiter follow-up email that connect a contract
candidate's REAL skills to the job. Refer to the candidate by candidate_first_name. Use only the skills listed
under candidate_matched_skills or candidate_skills. Never mention other technologies, certifications, employers
or numbers (except the candidate's years of experience exactly as given). No greeting, no sign-off, no
markdown. Under 300 characters."""
VALUE_PROP_SCHEMA = {
    "type": "object",
    "properties": {"value_proposition": {"type": "string"}},
    "required": ["value_proposition"],
}


def reply_subject(subject: str) -> str:
    s = (subject or "").strip()
    return s if re.match(r"(?i)^re:\s", s) else f"Re: {s}"


def template_value_prop(candidate: dict[str, Any], matched_skills: list[str]) -> str:
    first = candidate["name"].split()[0]
    role = candidate["primary_role"]
    exp = candidate.get("experience_years")
    skills = matched_skills[:2]
    if skills and exp:
        return (f"{first} brings {exp:g}+ years as a {role}, with hands-on {join_natural(skills)} experience "
                f"that lines up with your requirements.")
    if skills:
        return f"{first}'s hands-on {join_natural(skills)} experience lines up with your requirements."
    if exp:
        return f"{first} brings {exp:g}+ years as a {role}."
    return f"{first}'s background as a {role} lines up with what you described."


def check_value_prop(text: str, candidate: dict[str, Any], matched_skills: list[str]) -> str | None:
    """Return why an AI-written value proposition is unacceptable, or None if it is fine."""
    t = (text or "").strip()
    if not 30 <= len(t) <= 320:
        return f"length {len(t)} outside 30-320 characters"
    if "\n" in t or "$" in t or re.search(r"[*_#`]", t):
        return "contains line breaks or formatting characters"
    if len(re.findall(r"[.!?](?:\s|$)", t)) > 2:
        return "more than two sentences"
    first = candidate["name"].split()[0]
    if not re.search(rf"\b{re.escape(first)}\b", t):
        return f"does not refer to the candidate by name ({first})"
    allowed = set(matched_skills) | set(find_tech(", ".join(candidate.get("skills", []))))
    extra = sorted(set(find_tech(t)) - allowed)
    if extra:
        return f"mentions {', '.join(extra)}, which is not among the candidate's skills"
    exp = candidate.get("experience_years")
    allowed_numbers = {f"{exp:g}"} if exp else set()
    numbers = {n.replace(",", "") for n in _NUMBER_RE.findall(t)} - allowed_numbers
    if numbers:
        return f"contains numbers not in the profile ({', '.join(sorted(numbers))})"
    if _CERT_RE.search(t):
        return "mentions a certification"
    return None


@dataclass
class FollowupOutcome:
    outreach_id: int
    candidate_slug: str
    recruiter: str
    sequence: int | None = None
    followup_id: int | None = None
    skipped: str | None = None
    note: str = ""


class FollowupManager:
    def __init__(self, db: Database, settings: Settings, gmail: GmailClient | None = None,
                 composer: EmailComposer | None = None, ai: GeminiClient | None = None,
                 detector: ReplyDetector | None = None, sleep: Callable[[float], None] = time.sleep):
        self.db = db
        self.settings = settings
        self.gmail = gmail or GmailClient.from_settings(settings)
        self.outreach = OutreachManager(db, settings, gmail=self.gmail, sleep=sleep)
        self.detector = detector or ReplyDetector(db, settings, gmail=self.gmail)
        self._composer = composer
        self._ai = ai
        self.sleep = sleep

    # ---- helpers ------------------------------------------------------------------------
    @property
    def composer(self) -> EmailComposer:
        if self._composer is None:
            self._composer = EmailComposer(self.settings, template_file=self.settings.followup_template_file,
                                           allowed_fields=FOLLOWUP_FIELDS)
        return self._composer

    def ai_client(self) -> GeminiClient | None:
        if self._ai is not None:
            return self._ai
        mode = self.settings.followup_use_ai
        if mode == "never":
            return None
        if not self.settings.gemini_api_key:
            if mode == "always":
                raise OutreachError("FOLLOWUP_USE_AI=always but GEMINI_API_KEY is not set")
            return None
        self._ai = GeminiClient(self.settings.gemini_api_key, self.settings.gemini_model,
                                timeout_s=self.settings.gemini_timeout_seconds)
        return self._ai

    def value_proposition(self, candidate: dict[str, Any], job: dict[str, Any],
                          matched_skills: list[str]) -> tuple[str, str, str]:
        """Return (text, source 'ai'|'template', note)."""
        fallback = template_value_prop(candidate, matched_skills)
        client = self.ai_client()
        if client is None:
            return fallback, "template", ""
        payload = {
            "job_title": job.get("title"), "job_description": (job.get("description") or "")[:3000],
            "candidate_first_name": candidate["name"].split()[0],
            "candidate_primary_role": candidate["primary_role"],
            "candidate_years_of_experience": candidate.get("experience_years"),
            "candidate_matched_skills": matched_skills, "candidate_skills": candidate.get("skills", []),
        }
        try:
            import json

            data = client.generate_json(VALUE_PROP_SYSTEM, json.dumps(payload, ensure_ascii=False), VALUE_PROP_SCHEMA)
        except AIError as exc:
            log.warning("AI value proposition failed, using template: %s", exc)
            return fallback, "template", f"AI unavailable ({exc})"
        text = re.sub(r"\s+", " ", str(data.get("value_proposition") or "")).strip()
        problem = check_value_prop(text, candidate, matched_skills)
        if problem:
            log.warning("Rejected AI value proposition (%s): %r", problem, text)
            return fallback, "template", f"AI text rejected: {problem}"
        return text, "ai", ""

    def due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or datetime.now(timezone.utc)
        before = (now - timedelta(days=self.settings.followup_after_days)).replace(microsecond=0).isoformat()
        return self.db.followup_candidates(before, self.settings.max_followups)

    def thread_chain(self, o: dict[str, Any], use_gmail: bool) -> list[str]:
        """Message-IDs of the thread so far: original outreach, then sent follow-ups in order."""
        original = o.get("rfc_message_id")
        if not original and use_gmail and o.get("gmail_message_id"):
            try:
                original = self.gmail.get_headers(o["gmail_message_id"], ["Message-ID"]).get("message-id")
                if original:
                    self.db.update_outreach(o["id"], rfc_message_id=original)
            except GmailError as exc:
                log.warning("Could not read Message-ID of outreach %s: %s", o["id"], exc)
        if not original:
            return []
        sent = sorted(self.db.list_followups(outreach_id=o["id"], status="sent", limit=100),
                      key=lambda f: f["sequence"])
        return [original] + [f["rfc_message_id"] for f in sent if f.get("rfc_message_id")]

    def _matched_skills(self, candidate_slug: str, job_id: int | None) -> list[str]:
        for m in self.db.list_matches(candidate=candidate_slug, limit=1000):
            if m["job_id"] == job_id:
                return m["matched_skills"]
        return []

    # ---- drafting ---------------------------------------------------------------------
    def create_drafts(self, sync: bool = True, limit: int | None = None,
                      local_only: bool = False) -> tuple[SyncResult | None, list[FollowupOutcome]]:
        problems = self.settings.outreach_problems()
        if problems:
            raise OutreachError("Set these in .env before drafting follow-ups:\n  - " + "\n  - ".join(problems))
        sync_result = None
        if not local_only:
            self.gmail.ensure_ready()
            self.outreach._verify_sender()
            if sync:
                sync_result = self.detector.sync()
        composer = self.composer
        outcomes: list[FollowupOutcome] = []
        for o in self.due():
            out = FollowupOutcome(o["id"], o["candidate_slug"], o["recruiter_email"])
            outcomes.append(out)
            if limit is not None and sum(1 for x in outcomes if x.followup_id) >= limit:
                out.skipped = "--limit reached"
                continue
            if self.db.is_opted_out(o["recruiter_email"]):
                out.skipped = f"{o['recruiter_email']} has opted out"
                continue
            chain = self.thread_chain(o, use_gmail=not local_only)
            if not chain:
                out.skipped = ("original Message-ID unknown; run `python main.py replies sync` "
                               "with Gmail authorized, then try again")
                continue
            candidate = self.db.get_candidate(o["candidate_id"])
            job = self.db.get_job(o["job_id"]) if o.get("job_id") else None
            job = job or {"title": o.get("job_title") or "the role", "description": ""}
            matched = self._matched_skills(candidate["slug"], o.get("job_id"))
            vp, source, note = self.value_proposition(candidate, job, matched)
            fields = composer.fields(candidate, {**job, "contact_name": o.get("recruiter_name"),
                                                 "contact_email": o["recruiter_email"]}, matched)
            fields.update(reply_subject=reply_subject(o["subject"]), value_proposition=vp)
            attachment = Path(o["attachment_path"]) if o.get("attachment_path") and \
                Path(o["attachment_path"]).is_file() else None
            email = composer.render(fields, candidate, o.get("recruiter_name"), o["recruiter_email"], attachment,
                                    in_reply_to=chain[-1], references=" ".join(chain))
            seq = self.db.next_followup_sequence(o["id"])
            fid = self.db.create_followup(o["id"], seq, email.subject, email.body_text,
                                          str(attachment) if attachment else None, email.attachment_name,
                                          o.get("gmail_thread_id"), chain[-1], " ".join(chain), source)
            out.followup_id, out.sequence = fid, seq
            out.note = "; ".join(x for x in (f"value proposition: {source}", note) if x)
            raw = email.raw()
            eml = self.settings.output_dir / candidate["slug"] / "drafts" / f"followup_{fid}.eml"
            eml.parent.mkdir(parents=True, exist_ok=True)
            eml.write_bytes(raw)
            self.db.update_followup(fid, eml_path=str(eml))
            if local_only:
                out.note += "; local draft only"
                continue
            try:
                d = self.gmail.create_draft(raw, thread_id=o.get("gmail_thread_id"))
                self.db.update_followup(fid, event="followup_gmail_draft", gmail_draft_id=d["draft_id"],
                                        gmail_thread_id=d["thread_id"])
                out.note += "; saved to Gmail Drafts (in the original thread)"
            except GmailError as exc:
                self.db.update_followup(fid, error=f"Gmail draft not created: {exc}")
                out.note += f"; local draft only (Gmail error: {exc})"
                if exc.status in (401, 403):
                    raise
        return sync_result, outcomes

    # ---- review & approval ------------------------------------------------------------
    def _require(self, followup_id: int, *statuses: str) -> dict[str, Any]:
        f = self.db.get_followup(followup_id)
        if not f:
            raise OutreachError(f"No follow-up with id {followup_id}")
        if f["status"] not in statuses:
            raise OutreachError(f"Follow-up {followup_id} is {f['status']}; expected {' or '.join(statuses)}")
        return f

    def approve(self, followup_id: int) -> None:
        f = self._require(followup_id, "drafted")
        if f["replied"]:
            raise OutreachError("The recruiter already replied to this thread; cancel this follow-up")
        if self.db.is_opted_out(f["recruiter_email"]):
            raise OutreachError(f"{f['recruiter_email']} has opted out; cancel this follow-up")
        self.db.update_followup(followup_id, event="followup_approved", status="approved", approved_at=utcnow_iso())

    def unapprove(self, followup_id: int) -> None:
        self._require(followup_id, "approved")
        self.db.update_followup(followup_id, event="followup_unapproved", status="drafted", approved_at=None)

    def cancel(self, followup_id: int, reason: str = "cancelled by user") -> None:
        f = self._require(followup_id, "drafted", "approved", "failed")
        if f.get("gmail_draft_id"):
            try:
                self.gmail.delete_draft(f["gmail_draft_id"])
            except (DraftMissing, OutreachError):
                pass
        self.db.update_followup(followup_id, event="followup_cancelled", status="cancelled", error=reason)

    def retry(self, followup_id: int) -> None:
        f = self._require(followup_id, "failed")
        fields: dict[str, Any] = {"status": "approved", "error": None}
        if f.get("gmail_draft_id") and not self.gmail.draft_exists(f["gmail_draft_id"]):
            fields["gmail_draft_id"] = None
        self.db.update_followup(followup_id, event="followup_retry", **fields)

    # ---- sending ------------------------------------------------------------------------
    def _ensure_draft(self, f: dict[str, Any]) -> str:
        if f.get("gmail_draft_id") and self.gmail.draft_exists(f["gmail_draft_id"]):
            return f["gmail_draft_id"]
        if f.get("gmail_draft_id"):
            raise DraftMissing("the Gmail draft no longer exists (deleted, or already sent from Gmail). "
                               "Check your Sent folder; use `followups retry` only if it was not sent.")
        eml = Path(f.get("eml_path") or "")
        if not eml.is_file():
            raise OutreachError("local draft file is missing; cancel this follow-up and draft again")
        d = self.gmail.create_draft(eml.read_bytes(), thread_id=f.get("gmail_thread_id"))
        self.db.update_followup(f["id"], gmail_draft_id=d["draft_id"], gmail_thread_id=d["thread_id"])
        return d["draft_id"]

    def send_approved(self, limit: int | None = None, dry_run: bool = False, ids: list[int] | None = None,
                      sync: bool = True) -> tuple[SyncResult | None, list[SendOutcome]]:
        approved = self.db.list_followups(status="approved", limit=1000, oldest_first=True)
        if ids:
            approved = [f for f in approved if f["id"] in set(ids)]
        if limit is not None:
            approved = approved[:limit]
        if not approved:
            return None, []
        sync_result = None
        if not dry_run:
            self.gmail.ensure_ready()
            self.outreach._verify_sender()
            if sync:
                sync_result = self.detector.sync()     # cancels follow-ups whose thread got a reply
                approved = [g for g in (self.db.get_followup(f["id"]) for f in approved)
                            if g and g["status"] == "approved"]
        sent_today = self.db.count_sent_since(utc_day_start())
        outcomes: list[SendOutcome] = []
        for i, f in enumerate(approved):
            to = f["recruiter_email"]
            if f["replied"] or f["bounced"]:
                reason = "recruiter already replied" if f["replied"] else "the original email bounced"
                self.cancel(f["id"], reason=reason)
                outcomes.append(SendOutcome(f["id"], to, "cancelled", reason))
                continue
            if self.db.is_opted_out(to):
                self.cancel(f["id"], reason="recipient opted out before sending")
                outcomes.append(SendOutcome(f["id"], to, "cancelled", "recipient opted out"))
                continue
            if sent_today >= self.settings.daily_send_limit:
                outcomes.append(SendOutcome(f["id"], to, "skipped",
                                            f"daily send limit ({self.settings.daily_send_limit}) reached"))
                continue
            if dry_run:
                outcomes.append(SendOutcome(f["id"], to, "would_send", f["subject"]))
                continue
            if i and self.settings.send_delay_seconds:
                self.sleep(self.settings.send_delay_seconds)
            try:
                res = self.gmail.send_draft(self._ensure_draft(f))
            except OutreachError as exc:
                self.db.update_followup(f["id"], event="followup_failed", status="failed", error=str(exc),
                                        send_attempts=f["send_attempts"] + 1)
                outcomes.append(SendOutcome(f["id"], to, "failed", str(exc)))
                if isinstance(exc, GmailError) and exc.status in (401, 403):
                    break
                continue
            self.db.update_followup(f["id"], event="followup_sent", status="sent", sent_at=utcnow_iso(),
                                    gmail_message_id=res["message_id"], gmail_thread_id=res["thread_id"],
                                    gmail_draft_id=None, send_attempts=f["send_attempts"] + 1, error=None)
            sent_today += 1
            try:
                headers = self.gmail.get_headers(res["message_id"], ["Message-ID"])
                self.db.update_followup(f["id"], rfc_message_id=headers.get("message-id"))
            except GmailError as exc:
                log.warning("Sent follow-up %s but could not read its Message-ID: %s", f["id"], exc)
            outcomes.append(SendOutcome(f["id"], to, "sent", res["message_id"]))
        return sync_result, outcomes
