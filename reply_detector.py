"""Reply synchronization through the Gmail API.

For every incoming message since the sync window started, the detector:

1. **Matches** it to an outreach record - by Gmail thread ID first (exact:
   replies to the outreach or its follow-ups), then by sender address for
   replies that started a new thread (the most recent outreach sent to that
   recruiter before the message, preferring one whose candidate is named in
   the subject or snippet). Bounces are matched by thread or by the failed
   recipient address.
2. **Classifies** it:
   * ``bounce``     - delivery failure (mailer-daemon / postmaster / DSN subject)
   * ``auto_reply`` - out-of-office and other automatic replies (RFC 3834
     ``Auto-Submitted`` and common vendor headers / subjects); NOT a reply
   * ``opt_out``    - the recipient asks not to be contacted (quoted text is
     ignored, because our own footer quoted back contains "unsubscribe")
   * ``reply``      - a human reply
3. **Acts**: replies and opt-outs mark the outreach as replied and cancel any
   pending follow-up; opt-outs and bounces add the address to the opt-out
   (suppression) list and cancel every pending draft to it.

The window starts at the oldest unanswered sent email (default
``REPLY_SYNC_DEFAULT_DAYS`` back) and later syncs resume one day before the
previous sync, so messages are not re-examined indefinitely.
"""
from __future__ import annotations

import base64
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parseaddr
from typing import Any

from bs4 import BeautifulSoup

from core.logging_setup import get_logger
from core.settings import Settings
from core.utils import normalize_email, utcnow_iso
from database import Database
from gmail_sender import DraftMissing, GmailClient, GmailNotConfigured, OutreachManager

log = get_logger("reply_detector")

STATE_KEY = "reply_sync_last"

OPT_OUT_RE = re.compile(
    r"\b(?:unsubscribe|remove me|take me off|opt[\s-]?out|stop (?:emailing|sending|contacting|messaging)|"
    r"do not (?:email|contact|send)|don'?t (?:email|contact|send)|no longer (?:wish|want) to receive|"
    r"not interested,? (?:please )?(?:remove|stop))\b",
    re.IGNORECASE,
)
_AUTO_SUBJECT_RE = re.compile(
    r"^\s*(?:automatic reply|auto(?:matic)?[\s-]?(?:reply|response)|out of (?:the )?office|ooo\b|auto:|"
    r"away from (?:the )?office|vacation (?:reply|response)|i am (?:currently )?out)",
    re.IGNORECASE,
)
_BOUNCE_FROM_RE = re.compile(r"^(?:mailer-daemon|postmaster|mail-daemon)@", re.IGNORECASE)
_BOUNCE_SUBJECT_RE = re.compile(
    r"delivery status notification \(failure\)|undeliverable|undelivered mail|mail delivery (?:failed|subsystem)|"
    r"delivery (?:has )?failed|returned mail|address not found|failure notice",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


# ============================================================================ message helpers
def _b64(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def headers_of(msg: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}


def message_text(msg: dict[str, Any]) -> str:
    """Plain text of a Gmail API message (text/plain preferred, HTML stripped otherwise)."""
    plain: list[str] = []
    html: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_b64(data))
        elif data and mime == "text/html":
            html.append(_b64(data))
        for child in part.get("parts") or []:
            walk(child)

    walk(msg.get("payload", {}))
    if plain:
        return "\n".join(plain)
    if html:
        return BeautifulSoup("\n".join(html), "html.parser").get_text("\n")
    return msg.get("snippet", "")


def strip_quoted(text: str) -> str:
    """Remove quoted history: '>' lines and everything after 'On ... wrote:' / Outlook headers."""
    lines = text.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        s = line.strip()
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if s.startswith("On ") and (s.endswith("wrote:") or nxt.endswith("wrote:")):
            break
        if s.startswith("-----Original Message-----") or s.startswith("________________________________"):
            break
        if out and re.match(r"^(?:From|Sent|De|Von):\s", s) and any(
                re.match(r"^(?:Sent|To|Subject|Date):\s", l.strip()) for l in lines[i + 1:i + 4]):
            break
        if s.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()


def classify(from_email: str, subject: str, headers: dict[str, str], body: str) -> str:
    if _BOUNCE_FROM_RE.match(from_email) or _BOUNCE_SUBJECT_RE.search(subject):
        return "bounce"
    auto_submitted = headers.get("auto-submitted", "no").strip().lower()
    is_auto = (
        auto_submitted not in ("", "no")                                   # RFC 3834
        or "x-autoreply" in headers or "x-autorespond" in headers
        or headers.get("precedence", "").strip().lower() in ("auto_reply", "bulk", "junk")
        or bool(_AUTO_SUBJECT_RE.match(subject))
    )
    if is_auto:
        return "auto_reply"
    if OPT_OUT_RE.search(strip_quoted(body)):
        return "opt_out"
    return "reply"


def failed_recipients(headers: dict[str, str], body: str, sender: str) -> list[str]:
    found = [a for _, a in getaddresses([headers.get("x-failed-recipients", "")]) if a]
    found += _EMAIL_RE.findall(body)
    out = []
    for a in found:
        a = normalize_email(a)
        if a and a != sender and not _BOUNCE_FROM_RE.match(a) and a not in out:
            out.append(a)
    return out


def _iso_from_ms(ms: str | int | None) -> str:
    if not ms:
        return utcnow_iso()
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(microsecond=0).isoformat()


# ============================================================================ pending-item cancellation
def cancel_pending_followups(db: Database, gmail: GmailClient | None, outreach_id: int, reason: str) -> int:
    n = 0
    for f in db.list_followups(outreach_id=outreach_id, limit=50):
        if f["status"] not in ("drafted", "approved", "failed"):
            continue
        if f.get("gmail_draft_id") and gmail is not None:
            try:
                gmail.delete_draft(f["gmail_draft_id"])
            except (DraftMissing, GmailNotConfigured):
                pass
        db.update_followup(f["id"], event="followup_cancelled", status="cancelled", error=reason)
        n += 1
    return n


# ============================================================================ detector
@dataclass
class SyncResult:
    window_start: str
    scanned: int = 0
    matched: int = 0
    kinds: Counter = field(default_factory=Counter)
    opted_out: list[str] = field(default_factory=list)
    cancelled_followups: int = 0
    cancelled_outreach: int = 0

    def lines(self) -> list[str]:
        k = self.kinds
        out = [f"Scanned {self.scanned} message(s) since {self.window_start[:16]}: {self.matched} matched to outreach",
               f"  replies {k['reply']}, opt-outs {k['opt_out']}, auto-replies {k['auto_reply']}, bounces {k['bounce']}"]
        if self.opted_out:
            out.append(f"  added to opt-out list: {', '.join(self.opted_out)}")
        if self.cancelled_followups or self.cancelled_outreach:
            out.append(f"  cancelled pending follow-ups: {self.cancelled_followups}, "
                       f"pending outreach: {self.cancelled_outreach}")
        return out


class ReplyDetector:
    def __init__(self, db: Database, settings: Settings, gmail: GmailClient | None = None):
        self.db = db
        self.settings = settings
        self.gmail = gmail or GmailClient.from_settings(settings)

    def window_start(self, days: int | None = None, now: datetime | None = None) -> datetime:
        now = now or datetime.now(timezone.utc)
        if days:
            return now - timedelta(days=days)
        default = now - timedelta(days=self.settings.reply_sync_default_days)
        oldest = self.db.oldest_unreplied_sent_at()
        start = datetime.fromisoformat(oldest) if oldest else default
        last = self.db.get_state(STATE_KEY)
        if last:
            start = max(start, datetime.fromisoformat(last) - timedelta(days=1))
        return start

    def _match_by_address(self, from_email: str, received_at: str, subject: str, snippet: str) -> int | None:
        candidates = [o for o in self.db.sent_outreach_to(from_email) if (o["sent_at"] or "") <= received_at]
        if not candidates:
            return None
        text = f"{subject}\n{snippet}".lower()
        named = [o for o in candidates if o["candidate_name"].lower() in text
                 or o["candidate_name"].split()[0].lower() in text.split()]
        return (named or candidates)[0]["id"]

    def _suppress(self, address: str, reason: str, result: SyncResult) -> None:
        if self.db.add_opt_out(address, reason):
            result.opted_out.append(address)
        mgr = OutreachManager(self.db, self.settings, gmail=self.gmail)
        for o in self.db.list_outreach(limit=1000):
            if o["recruiter_email"] == address:
                if o["status"] in ("drafted", "approved", "failed"):
                    mgr.cancel(o["id"], reason=reason)
                    result.cancelled_outreach += 1
                result.cancelled_followups += cancel_pending_followups(self.db, self.gmail, o["id"], reason)

    def sync(self, days: int | None = None) -> SyncResult:
        self.gmail.ensure_ready()
        sender = normalize_email(self.settings.gmail_sender)
        started = datetime.now(timezone.utc).replace(microsecond=0)
        since = self.window_start(days, started)
        result = SyncResult(window_start=since.isoformat())
        query = f"after:{int(since.timestamp())} -from:me -in:drafts"
        refs = self.gmail.list_messages(query, max_total=self.settings.max_sync_messages)
        threads = self.db.sent_outreach_by_thread()

        for ref in refs:
            result.scanned += 1
            if self.db.reply_seen(ref["id"]):
                continue
            meta = self.gmail.get_message(ref["id"], fmt="metadata")
            headers = headers_of(meta)
            from_email = normalize_email(parseaddr(headers.get("from", ""))[1]) or ""
            if from_email == sender:
                continue
            subject = headers.get("subject", "")
            received = _iso_from_ms(meta.get("internalDate"))
            outreach_id = threads.get(ref.get("threadId") or meta.get("threadId"))
            matched_by = "thread" if outreach_id else None
            full = None
            if outreach_id is None:
                if _BOUNCE_FROM_RE.match(from_email) or _BOUNCE_SUBJECT_RE.search(subject):
                    full = self.gmail.get_message(ref["id"], fmt="full")
                    for addr in failed_recipients(headers_of(full), message_text(full), sender):
                        outreach_id = self._match_by_address(addr, received, "", "")
                        if outreach_id:
                            break
                else:
                    outreach_id = self._match_by_address(from_email, received, subject, meta.get("snippet", ""))
                matched_by = "address" if outreach_id else None
            if outreach_id is None:
                continue                                   # unrelated mail

            full = full or self.gmail.get_message(ref["id"], fmt="full")
            body = message_text(full)
            kind = classify(from_email, subject, headers_of(full) or headers, body)
            rid = self.db.record_reply(outreach_id, ref["id"], ref.get("threadId"), from_email, subject,
                                       strip_quoted(body)[:500] or meta.get("snippet", ""), received, kind,
                                       matched_by)
            if rid is None:
                continue
            result.matched += 1
            result.kinds[kind] += 1
            outreach = self.db.get_outreach(outreach_id)
            if kind == "reply":
                result.cancelled_followups += cancel_pending_followups(
                    self.db, self.gmail, outreach_id, "recruiter replied")
            elif kind == "opt_out":
                self._suppress(from_email, "replied asking not to be contacted", result)
                if from_email != outreach["recruiter_email"]:
                    self._suppress(outreach["recruiter_email"], "replied asking not to be contacted", result)
            elif kind == "bounce":
                self._suppress(outreach["recruiter_email"], "email bounced", result)
            log.info("Reply %s for outreach %s (%s, matched by %s)", kind, outreach_id, from_email, matched_by)

        self.db.set_state(STATE_KEY, started.isoformat())
        return result
