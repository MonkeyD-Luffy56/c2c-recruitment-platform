"""Application settings loaded from environment variables / a .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class SettingsError(ValueError):
    """Raised when an environment variable holds an invalid value."""


def _path(name: str, default: str, root: Path) -> Path:
    raw = os.getenv(name, "").strip() or default
    p = Path(raw)
    return p if p.is_absolute() else (root / p)


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise SettingsError(f"{name} must be >= {minimum}, got {value}")
    return value


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def _choice(name: str, default: str, allowed: set[str]) -> str:
    value = _str(name, default).lower()
    if value not in allowed:
        raise SettingsError(f"{name} must be one of {sorted(allowed)}, got {value!r}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"{name} must be true or false, got {raw!r}")


@dataclass(frozen=True)
class Settings:
    project_root: Path
    db_path: Path
    log_dir: Path
    log_level: str
    output_dir: Path
    candidates_file: Path
    gemini_api_key: str
    gemini_model: str
    gmail_credentials_file: Path
    gmail_token_file: Path
    gmail_sender: str
    followup_after_days: int
    max_followups: int
    daily_draft_limit: int
    send_delay_seconds: int
    sender_postal_address: str
    # Job discovery
    feeds_file: Path
    adzuna_app_id: str
    adzuna_app_key: str
    adzuna_country: str
    remotive_enabled: bool
    discovery_max_days_old: int
    http_user_agent: str
    http_min_interval_seconds: int
    # Filtering & matching
    min_match_score: int
    require_explicit_c2c: bool
    allow_unknown_location: bool
    # Resume customization
    resume_engine: str
    resume_pdf_export: str
    gemini_timeout_seconds: int
    max_ai_items: int
    # Outreach
    sender_name: str
    sender_company: str
    sender_phone: str
    outreach_template_file: Path
    outreach_cc_candidate: bool
    outreach_bcc: str
    recruiter_cooldown_days: int
    max_emails_per_recruiter_per_day: int
    daily_send_limit: int
    # Follow-ups & reply sync
    followup_template_file: Path
    followup_use_ai: str
    reply_sync_default_days: int
    max_sync_messages: int

    @classmethod
    def load(cls, env_file: Path | None = None, root: Path = PROJECT_ROOT) -> "Settings":
        """Load settings. Values already in the environment win over the .env file."""
        load_dotenv(env_file or (root / ".env"), override=False)
        log_level = _str("LOG_LEVEL", "INFO").upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise SettingsError(f"LOG_LEVEL is not a valid level: {log_level!r}")
        return cls(
            project_root=root,
            db_path=_path("DB_PATH", "data/c2c.db", root),
            log_dir=_path("LOG_DIR", "logs", root),
            log_level=log_level,
            output_dir=_path("OUTPUT_DIR", "output", root),
            candidates_file=_path("CANDIDATES_FILE", "data/samples/sample_candidates.json", root),
            gemini_api_key=_str("GEMINI_API_KEY"),
            gemini_model=_str("GEMINI_MODEL", "gemini-3.5-flash"),
            gmail_credentials_file=_path("GMAIL_CREDENTIALS_FILE", "credentials/credentials.json", root),
            gmail_token_file=_path("GMAIL_TOKEN_FILE", "credentials/token.json", root),
            gmail_sender=_str("GMAIL_SENDER"),
            followup_after_days=_int("FOLLOWUP_AFTER_DAYS", 7, minimum=1),
            max_followups=_int("MAX_FOLLOWUPS", 2, minimum=0),
            daily_draft_limit=_int("DAILY_DRAFT_LIMIT", 25, minimum=1),
            send_delay_seconds=_int("SEND_DELAY_SECONDS", 3, minimum=0),
            sender_postal_address=_str("SENDER_POSTAL_ADDRESS"),
            feeds_file=_path("FEEDS_FILE", "data/feeds.json", root),
            adzuna_app_id=_str("ADZUNA_APP_ID"),
            adzuna_app_key=_str("ADZUNA_APP_KEY"),
            adzuna_country=_str("ADZUNA_COUNTRY", "us").lower(),
            remotive_enabled=_bool("REMOTIVE_ENABLED", False),
            discovery_max_days_old=_int("DISCOVERY_MAX_DAYS_OLD", 1, minimum=1),
            http_user_agent=_str("HTTP_USER_AGENT", "C2CRecruitmentPlatform/0.2 (personal recruiting tool)"),
            http_min_interval_seconds=_int("HTTP_MIN_INTERVAL_SECONDS", 1, minimum=0),
            min_match_score=_int("MIN_MATCH_SCORE", 40, minimum=0),
            require_explicit_c2c=_bool("REQUIRE_EXPLICIT_C2C", False),
            allow_unknown_location=_bool("ALLOW_UNKNOWN_LOCATION", True),
            resume_engine=_choice("RESUME_ENGINE", "auto", {"auto", "gemini", "basic"}),
            resume_pdf_export=_choice("RESUME_PDF_EXPORT", "auto", {"auto", "always", "never"}),
            gemini_timeout_seconds=_int("GEMINI_TIMEOUT_SECONDS", 120, minimum=10),
            max_ai_items=_int("MAX_AI_ITEMS", 120, minimum=1),
            sender_name=_str("SENDER_NAME"),
            sender_company=_str("SENDER_COMPANY"),
            sender_phone=_str("SENDER_PHONE"),
            outreach_template_file=_path("OUTREACH_TEMPLATE_FILE", "data/templates/outreach_email.txt", root),
            outreach_cc_candidate=_bool("OUTREACH_CC_CANDIDATE", False),
            outreach_bcc=_str("OUTREACH_BCC"),
            recruiter_cooldown_days=_int("RECRUITER_COOLDOWN_DAYS", 30, minimum=0),
            max_emails_per_recruiter_per_day=_int("MAX_EMAILS_PER_RECRUITER_PER_DAY", 2, minimum=1),
            daily_send_limit=_int("DAILY_SEND_LIMIT", 25, minimum=1),
            followup_template_file=_path("FOLLOWUP_TEMPLATE_FILE", "data/templates/followup_email.txt", root),
            followup_use_ai=_choice("FOLLOWUP_USE_AI", "auto", {"auto", "always", "never"}),
            reply_sync_default_days=_int("REPLY_SYNC_DEFAULT_DAYS", 30, minimum=1),
            max_sync_messages=_int("MAX_SYNC_MESSAGES", 2000, minimum=10),
        )

    def outreach_problems(self) -> list[str]:
        """Settings that must be present before any outreach email is drafted."""
        problems = []
        if not self.gmail_sender:
            problems.append("GMAIL_SENDER (the Gmail address emails are sent from)")
        if not self.sender_name:
            problems.append("SENDER_NAME (your name, used in the signature)")
        if not self.sender_postal_address:
            problems.append("SENDER_POSTAL_ADDRESS (a valid postal address is required by CAN-SPAM)")
        return problems

    def ensure_dirs(self) -> None:
        for d in (self.db_path.parent, self.log_dir, self.output_dir, self.gmail_token_file.parent):
            d.mkdir(parents=True, exist_ok=True)

    def integration_status(self) -> dict[str, str]:
        """Report which external integrations are configured, without exposing secrets."""
        return {
            "Gemini API key": f"configured (model {self.gemini_model})" if self.gemini_api_key
            else "missing (set GEMINI_API_KEY; resume tailoring falls back to the basic engine)",
            "Gmail OAuth client": "found" if self.gmail_credentials_file.is_file()
            else f"missing ({self.gmail_credentials_file})",
            "Gmail OAuth token": "found" if self.gmail_token_file.is_file()
            else "not yet authorized (created on first Gmail login)",
            "Gmail sender": self.gmail_sender or "missing (set GMAIL_SENDER)",
            "Sender name": self.sender_name or "missing (set SENDER_NAME)",
            "Sender postal address": "configured" if self.sender_postal_address
            else "missing (required by CAN-SPAM for outreach)",
            "Adzuna job API": "configured" if (self.adzuna_app_id and self.adzuna_app_key)
            else "not configured (set ADZUNA_APP_ID and ADZUNA_APP_KEY)",
            "Remotive job API": "enabled" if self.remotive_enabled else "disabled (REMOTIVE_ENABLED=false)",
            "Job feeds file": f"found ({self.feeds_file.name})" if self.feeds_file.is_file()
            else f"none ({self.feeds_file})",
        }
