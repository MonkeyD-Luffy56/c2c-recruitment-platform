"""Small helpers shared across modules."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_WS_RE = re.compile(r"\s+")


def utcnow_iso() -> str:
    """Current UTC time as 'YYYY-MM-DDTHH:MM:SS+00:00'."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_email(email: str | None) -> str | None:
    if email is None:
        return None
    email = email.strip().lower()
    return email or None


def is_valid_email(email: str | None) -> bool:
    return bool(email) and bool(EMAIL_RE.match(email))


def normalize_text(text: str | None) -> str:
    return _WS_RE.sub(" ", (text or "")).strip().lower()


def content_hash(*parts: str | None) -> str:
    """Stable SHA-256 over whitespace/case-normalized parts (for de-duplication)."""
    joined = "\x1f".join(normalize_text(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()
