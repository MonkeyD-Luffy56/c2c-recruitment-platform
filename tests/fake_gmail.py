"""In-memory stand-in for the googleapiclient Gmail service (users().drafts()... .execute())."""
from __future__ import annotations

import base64
import itertools
import re
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser

import httplib2
from googleapiclient.errors import HttpError


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": str(status)}), b'{"error": {"message": "fake"}}')


class _Req:
    def __init__(self, service, op, fn):
        self.service, self.op, self.fn = service, op, fn

    def execute(self):
        self.service.calls.append(self.op)
        queue = self.service.fail.get(self.op)
        if queue:
            raise queue.pop(0)
        return self.fn()


class _Drafts:
    def __init__(self, s):
        self.s = s

    def create(self, userId, body):
        def run():
            did = f"d{next(self.s.ids)}"
            mid = f"m{next(self.s.ids)}"
            raw = base64.urlsafe_b64decode(body["message"]["raw"])
            tid = body["message"].get("threadId") or f"t{next(self.s.ids)}"
            self.s.drafts[did] = {"raw": raw, "message_id": mid, "thread_id": tid}
            return {"id": did, "message": {"id": mid, "threadId": tid}}
        return _Req(self.s, "drafts.create", run)

    def get(self, userId, id, format=None):
        def run():
            if id not in self.s.drafts:
                raise http_error(404)
            return {"id": id}
        return _Req(self.s, "drafts.get", run)

    def delete(self, userId, id):
        def run():
            if id not in self.s.drafts:
                raise http_error(404)
            del self.s.drafts[id]
            return ""
        return _Req(self.s, "drafts.delete", run)

    def send(self, userId, body):
        def run():
            d = self.s.drafts.pop(body["id"], None)
            if d is None:
                raise http_error(404)
            msg = BytesParser(policy=policy.default).parsebytes(d["raw"])
            mid = f"s{next(self.s.ids)}"
            self.s.sent[mid] = {"raw": d["raw"], "thread_id": d["thread_id"], "msg": msg,
                                "rfc_id": f"<{mid}@mail.gmail.com>"}
            return {"id": mid, "threadId": d["thread_id"], "labelIds": ["SENT"]}
        return _Req(self.s, "drafts.send", run)


class _Messages:
    def __init__(self, s):
        self.s = s

    def get(self, userId, id, format=None, metadataHeaders=None):
        def run():
            if id in self.s.inbox:
                return self.s.inbox_message(id, format or "full")
            m = self.s.sent[id]
            return {"id": id, "threadId": m["thread_id"], "payload": {"headers": [
                {"name": "Message-Id", "value": m["rfc_id"]},
                {"name": "Subject", "value": str(m["msg"]["Subject"])}]}}
        return _Req(self.s, "messages.get", run)

    def list(self, userId, q="", maxResults=100, pageToken=None):
        def run():
            self.s.queries.append(q)
            m = re.search(r"after:(\d+)", q)
            after = int(m.group(1)) if m else 0
            ids = sorted((i for i, msg in self.s.inbox.items() if msg["internal_ms"] // 1000 >= after),
                         key=lambda i: -self.s.inbox[i]["internal_ms"])
            start = int(pageToken or 0)
            page = ids[start:start + maxResults]
            out = {"messages": [{"id": i, "threadId": self.s.inbox[i]["thread_id"]} for i in page]}
            if start + maxResults < len(ids):
                out["nextPageToken"] = str(start + maxResults)
            return out
        return _Req(self.s, "messages.list", run)


class FakeGmailService:
    def __init__(self, email: str = "sender@example.com"):
        self.email = email
        self.drafts_store = {}
        self.sent = {}
        self.inbox: dict[str, dict] = {}
        self.queries: list[str] = []
        self.calls: list[str] = []
        self.fail: dict[str, list[Exception]] = {}
        self.ids = itertools.count(1)

    def add_incoming(self, thread_id: str | None, from_addr: str, subject: str, body: str,
                     headers: dict[str, str] | None = None, when: datetime | None = None,
                     html: bool = False) -> str:
        """Put a message in the inbox (a reply, auto-reply or bounce)."""
        mid = f"in{next(self.ids)}"
        when = when or datetime.now(timezone.utc)
        self.inbox[mid] = {"thread_id": thread_id or f"t{next(self.ids)}", "from": from_addr,
                           "subject": subject, "body": body, "headers": headers or {}, "html": html,
                           "internal_ms": int(when.timestamp() * 1000)}
        return mid

    def inbox_message(self, mid: str, fmt: str) -> dict:
        m = self.inbox[mid]
        headers = [{"name": "From", "value": m["from"]}, {"name": "Subject", "value": m["subject"]}]
        headers += [{"name": k, "value": v} for k, v in m["headers"].items()]
        msg = {"id": mid, "threadId": m["thread_id"], "internalDate": str(m["internal_ms"]),
               "snippet": m["body"][:100], "payload": {"mimeType": "multipart/alternative", "headers": headers}}
        if fmt == "full":
            data = base64.urlsafe_b64encode(m["body"].encode()).decode().rstrip("=")
            mime = "text/html" if m["html"] else "text/plain"
            msg["payload"]["parts"] = [{"mimeType": mime, "body": {"data": data}}]
        return msg

    @property
    def drafts(self):            # dict view used by tests
        return self.drafts_store

    def users(self):
        return _Users(self)


class _Users:
    def __init__(self, s):
        self.s = s

    def getProfile(self, userId):
        return _Req(self.s, "getProfile", lambda: {"emailAddress": self.s.email})

    def drafts(self):
        return _Drafts(self.s)

    def messages(self):
        return _Messages(self.s)
