"""Candidate (client) configuration.

Candidate profiles live in a JSON file (``CANDIDATES_FILE`` in .env) so new
candidates can be added without editing code::

    {"candidates": [{"slug": "jane_doe", "name": "Jane Doe", ...}]}

Only add candidates who have authorized you to market their profile.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.logging_setup import get_logger
from core.settings import PROJECT_ROOT
from core.utils import is_valid_email

log = get_logger("client_config")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,49}$")

# Keyword lists used by job_filter.py. Phrases are matched case-insensitively
# on word boundaries; spaces also match hyphens or no space ("full time" ==
# "full-time" == "fulltime") and a trailing plural "s" is optional.

# A post that is marketing consultants ("bench sales") rather than an open
# requirement. Negated mentions such as "no bench sales please" are ignored.
BENCH_MARKETING_PHRASES: list[str] = [
    "hotlist", "hot list", "bench sales", "bench marketing", "bench marketer",
    "bench consultant", "bench profile", "on my bench", "on our bench", "our bench",
    "available consultant", "consultants available", "consultant available",
    "candidate available", "candidates available", "available candidate",
    "marketing my consultant", "marketing our consultant", "available for c2c",
    "looking for c2c requirement", "looking for c2c project", "share your requirement",
    "send me your requirement", "share c2c requirement",
]

# The requirement explicitly excludes Corp-to-Corp: always rejected.
NON_C2C_PHRASES: list[str] = [
    "w2 only", "only w2", "no c2c", "c2c not allowed", "c2c not accepted", "not open to c2c",
    "no corp to corp", "no third party", "full time only", "fte only",
]

# Permanent-employment wording: rejected only when the post has no contract/C2C
# signal (some posts offer both, e.g. "Contract: ... / Direct hire: ...").
PERMANENT_ROLE_PHRASES: list[str] = ["permanent role", "permanent position", "direct hire", "full time permanent"]

# Terms that indicate a Corp-to-Corp friendly requirement.
C2C_INDICATORS: list[str] = ["c2c", "corp to corp", "corp2corp", "1099 or c2c"]

# Applied to every candidate in addition to their own exclusion_keywords.
DEFAULT_EXCLUSION_KEYWORDS: list[str] = BENCH_MARKETING_PHRASES + NON_C2C_PHRASES + PERMANENT_ROLE_PHRASES

_PROFILE_FIELDS = {
    "slug", "name", "email", "phone", "linkedin_url", "location", "open_to_relocation",
    "work_authorization", "availability", "experience_years", "primary_role", "target_roles",
    "skills", "resumes", "exclusion_keywords", "active", "notes",
}


class ConfigError(ValueError):
    """Candidate configuration is missing or invalid."""


@dataclass
class CandidateProfile:
    slug: str
    name: str
    email: str
    primary_role: str
    target_roles: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    resumes: list[str] = field(default_factory=list)
    phone: str = ""
    linkedin_url: str = ""
    location: str = ""
    open_to_relocation: bool = False
    work_authorization: str = ""
    availability: str = ""
    experience_years: float | None = None
    exclusion_keywords: list[str] = field(default_factory=list)
    active: bool = True
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CandidateProfile":
        if not isinstance(data, dict):
            raise ConfigError(f"Candidate entry must be an object, got {type(data).__name__}")
        unknown = set(data) - _PROFILE_FIELDS
        if unknown:
            raise ConfigError(f"Candidate {data.get('slug', '?')!r}: unknown fields {sorted(unknown)}")
        missing = [k for k in ("slug", "name", "email", "primary_role") if not data.get(k)]
        if missing:
            raise ConfigError(f"Candidate {data.get('slug', '?')!r}: missing required fields {missing}")
        for key in ("target_roles", "skills", "resumes", "exclusion_keywords"):
            if key in data and not (isinstance(data[key], list) and all(isinstance(x, str) for x in data[key])):
                raise ConfigError(f"Candidate {data['slug']!r}: {key!r} must be a list of strings")
        exp = data.get("experience_years")
        if exp is not None and not isinstance(exp, (int, float)):
            raise ConfigError(f"Candidate {data['slug']!r}: experience_years must be a number")
        return cls(**data)

    def errors(self) -> list[str]:
        """Return validation errors (empty list if valid)."""
        errs = []
        if not _SLUG_RE.match(self.slug):
            errs.append(f"slug {self.slug!r} must be 2-50 chars of a-z, 0-9 or _")
        if not is_valid_email(self.email):
            errs.append(f"email {self.email!r} is not a valid address")
        if not self.skills:
            errs.append("at least one skill is required for job matching")
        if self.experience_years is not None and not (0 <= self.experience_years <= 60):
            errs.append("experience_years must be between 0 and 60")
        for r in self.resumes:
            if Path(r).suffix.lower() not in (".docx", ".pdf"):
                errs.append(f"resume {r!r} must be a .docx or .pdf file")
        return errs

    def missing_resumes(self, root: Path = PROJECT_ROOT) -> list[str]:
        return [r for r in self.resumes if not resolve_path(r, root).is_file()]

    @property
    def all_roles(self) -> list[str]:
        roles = [self.primary_role] + [r for r in self.target_roles if r != self.primary_role]
        return roles

    @property
    def effective_exclusions(self) -> list[str]:
        seen, out = set(), []
        for kw in DEFAULT_EXCLUSION_KEYWORDS + self.exclusion_keywords:
            k = kw.strip().lower()
            if k and k not in seen:
                seen.add(k)
                out.append(k)
        return out

    def to_db_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["target_roles"] = self.all_roles
        return d


def resolve_path(path: str, root: Path = PROJECT_ROOT) -> Path:
    p = Path(path)
    return p if p.is_absolute() else root / p


def load_candidates(path: Path) -> list[CandidateProfile]:
    """Load and validate all candidate profiles from a JSON file."""
    if not path.is_file():
        raise ConfigError(f"Candidates file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid JSON (line {exc.lineno}): {exc.msg}") from exc
    entries = data.get("candidates") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ConfigError(f"{path.name} must contain an object with a 'candidates' list")

    profiles, problems, seen = [], [], set()
    for entry in entries:
        try:
            profile = CandidateProfile.from_dict(entry)
        except (ConfigError, TypeError) as exc:
            problems.append(str(exc))
            continue
        if profile.slug in seen:
            problems.append(f"duplicate slug {profile.slug!r}")
        seen.add(profile.slug)
        problems.extend(f"{profile.slug}: {e}" for e in profile.errors())
        profiles.append(profile)
    if problems:
        raise ConfigError("Invalid candidate configuration:\n  - " + "\n  - ".join(problems))
    return profiles


def _read_raw(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"candidates": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid JSON (line {exc.lineno}): {exc.msg}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), list):
        raise ConfigError(f"{path.name} must contain an object with a 'candidates' list")
    return data


def _write_raw(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)  # atomic on the same volume


def add_candidate_to_file(path: Path, profile: CandidateProfile) -> None:
    """Validate and append a new candidate to the JSON file (other content is preserved)."""
    errs = profile.errors()
    if errs:
        raise ConfigError(f"Invalid candidate {profile.slug!r}:\n  - " + "\n  - ".join(errs))
    data = _read_raw(path)
    if any(c.get("slug") == profile.slug for c in data["candidates"]):
        raise ConfigError(f"A candidate with slug {profile.slug!r} already exists in {path.name}")
    entry = {k: v for k, v in asdict(profile).items() if v not in ("", None, [])}
    entry.setdefault("active", profile.active)
    data["candidates"].append(entry)
    _write_raw(path, data)


def add_resume(path: Path, slug: str, source_file: Path, primary: bool = False,
               root: Path = PROJECT_ROOT) -> str:
    """Copy a resume into clients/<slug>/ and register it in the candidates file.

    Returns the stored path relative to the project root.
    """
    if source_file.suffix.lower() not in (".docx", ".pdf"):
        raise ConfigError("Resume must be a .docx or .pdf file")
    if not source_file.is_file():
        raise ConfigError(f"Resume file not found: {source_file}")
    data = _read_raw(path)
    entry = next((c for c in data["candidates"] if c.get("slug") == slug), None)
    if entry is None:
        raise ConfigError(f"No candidate with slug {slug!r} in {path.name}")

    dest_dir = root / "clients" / slug
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / source_file.name
    if source_file.resolve() != dest.resolve():
        shutil.copy2(source_file, dest)
    rel = dest.relative_to(root).as_posix()

    resumes = [r for r in entry.get("resumes", []) if r != rel]
    resumes = [rel] + resumes if primary or not resumes else resumes + [rel]
    entry["resumes"] = resumes
    _write_raw(path, data)
    return rel


def sync_candidates_to_db(db, profiles: list[CandidateProfile], root: Path = PROJECT_ROOT) -> dict[str, int]:
    """Upsert profiles into the database. Returns {slug: candidate_id}."""
    ids: dict[str, int] = {}
    for p in profiles:
        missing = p.missing_resumes(root)
        if missing:
            log.warning("Candidate %s: resume file(s) not found yet: %s", p.slug, ", ".join(missing))
        ids[p.slug] = db.upsert_candidate(p.to_db_dict())
        log.info("Synced candidate %s (id=%s)", p.slug, ids[p.slug])
    return ids
