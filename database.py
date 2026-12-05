"""SQLite database access, schema migrations and repository helpers.

Migrations live in ``migrations/NNNN_name.sql``. Each pending file is applied
inside one transaction together with its ``schema_migrations`` record, so a
failing migration leaves the database unchanged. Applied migrations are
checksummed; editing one after it has run is reported as an error.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from core.logging_setup import get_logger
from core.settings import PROJECT_ROOT
from core.utils import content_hash, normalize_email, utcnow_iso

log = get_logger("database")

MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_FORBIDDEN_TX_RE = re.compile(r"^\s*(BEGIN|COMMIT|ROLLBACK|END)\b", re.IGNORECASE | re.MULTILINE)

TABLES = (
    "candidates", "candidate_skills", "candidate_target_roles", "candidate_resumes",
    "jobs", "job_matches", "tailored_resumes", "outreach", "followups",
    "replies", "opt_outs", "activity_log", "discovery_runs", "sync_state",
)


class DatabaseError(Exception):
    """Base class for database failures."""


class MigrationError(DatabaseError):
    """A migration file is invalid or failed to apply."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    if not directory.is_dir():
        raise MigrationError(f"Migrations directory not found: {directory}")
    found: dict[int, Migration] = {}
    for path in sorted(directory.glob("*.sql")):
        m = _MIGRATION_RE.match(path.name)
        if not m:
            raise MigrationError(f"Bad migration file name {path.name!r}; expected NNNN_name.sql")
        version = int(m.group(1))
        if version in found:
            raise MigrationError(f"Duplicate migration version {version}: {path.name}")
        if _FORBIDDEN_TX_RE.search(path.read_text(encoding="utf-8")):
            raise MigrationError(f"{path.name} must not contain BEGIN/COMMIT/ROLLBACK")
        found[version] = Migration(version, m.group(2), path)
    return [found[v] for v in sorted(found)]


class Database:
    """Thin wrapper around sqlite3. Opens a short-lived connection per operation."""

    def __init__(self, path: Path | str, migrations_dir: Path = MIGRATIONS_DIR):
        self.path = Path(path)
        self.migrations_dir = migrations_dir

    # ------------------------------------------------------------------ connections
    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=15)
        except sqlite3.Error as exc:
            raise DatabaseError(f"Cannot open database {self.path}: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run statements atomically; rolls back on any exception."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ migrations
    def _ensure_migrations_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version    INTEGER PRIMARY KEY,
                   name       TEXT NOT NULL,
                   checksum   TEXT NOT NULL,
                   applied_at TEXT NOT NULL)"""
        )

    def applied_migrations(self) -> dict[int, sqlite3.Row]:
        with self.reader() as conn:
            self._ensure_migrations_table(conn)
            rows = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
        return {r["version"]: r for r in rows}

    def schema_version(self) -> int:
        applied = self.applied_migrations()
        return max(applied) if applied else 0

    def pending_migrations(self) -> list[Migration]:
        applied = self.applied_migrations()
        migrations = discover_migrations(self.migrations_dir)
        for m in migrations:
            row = applied.get(m.version)
            if row is not None and row["checksum"] != m.checksum:
                raise MigrationError(
                    f"Migration {m.path.name} was modified after it was applied. "
                    "Create a new migration instead of editing an applied one."
                )
        return [m for m in migrations if m.version not in applied]

    def migrate(self) -> list[int]:
        """Apply all pending migrations in order. Returns the versions applied."""
        applied_now: list[int] = []
        for m in self.pending_migrations():
            script = (
                "BEGIN IMMEDIATE;\n"
                f"{m.sql}\n;\n"
                "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                f"VALUES ({m.version}, '{m.name}', '{m.checksum}', '{utcnow_iso()}');\n"
                "COMMIT;"
            )
            conn = self.connect()
            try:
                conn.executescript(script)
            except sqlite3.Error as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise MigrationError(f"Migration {m.path.name} failed: {exc}") from exc
            finally:
                conn.close()
            log.info("Applied migration %04d_%s", m.version, m.name)
            applied_now.append(m.version)
        return applied_now

    def initialize(self) -> list[int]:
        """Create the database file if needed and bring the schema up to date."""
        applied = self.migrate()
        with self.reader() as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise DatabaseError(f"Integrity check failed: {result}")
        return applied

    def table_counts(self) -> dict[str, int]:
        with self.reader() as conn:
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in TABLES if t in existing
            }

    # ------------------------------------------------------------------ activity log
    @staticmethod
    def _log_activity(conn: sqlite3.Connection, event: str, entity_type: str | None = None,
                      entity_id: int | None = None, details: dict[str, Any] | None = None) -> None:
        conn.execute(
            "INSERT INTO activity_log (ts, event, entity_type, entity_id, details) VALUES (?,?,?,?,?)",
            (utcnow_iso(), event, entity_type, entity_id, json.dumps(details or {})),
        )

    def log_activity(self, event: str, entity_type: str | None = None,
                     entity_id: int | None = None, details: dict[str, Any] | None = None) -> None:
        with self.transaction() as conn:
            self._log_activity(conn, event, entity_type, entity_id, details)

    def recent_activity(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.reader() as conn:
            rows = conn.execute(
                "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ candidates
    def upsert_candidate(self, profile: dict[str, Any]) -> int:
        """Insert or update a candidate and replace its skills, roles and resumes.

        ``profile`` keys: slug, name, email, primary_role (required); phone,
        linkedin_url, location, open_to_relocation, work_authorization,
        availability, experience_years, exclusion_keywords, active, notes,
        skills, target_roles, resumes (list of paths; first is primary).
        """
        for key in ("slug", "name", "email", "primary_role"):
            if not profile.get(key):
                raise DatabaseError(f"Candidate field {key!r} is required")
        now = utcnow_iso()
        params = {
            "slug": profile["slug"],
            "name": profile["name"],
            "email": normalize_email(profile["email"]),
            "phone": profile.get("phone"),
            "linkedin_url": profile.get("linkedin_url"),
            "location": profile.get("location"),
            "open_to_relocation": int(bool(profile.get("open_to_relocation", False))),
            "work_authorization": profile.get("work_authorization"),
            "availability": profile.get("availability"),
            "experience_years": profile.get("experience_years"),
            "primary_role": profile["primary_role"],
            "exclusion_keywords": json.dumps(profile.get("exclusion_keywords", [])),
            "active": int(bool(profile.get("active", True))),
            "notes": profile.get("notes"),
            "now": now,
        }
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO candidates (slug, name, email, phone, linkedin_url, location,
                       open_to_relocation, work_authorization, availability, experience_years,
                       primary_role, exclusion_keywords, active, notes, created_at, updated_at)
                   VALUES (:slug, :name, :email, :phone, :linkedin_url, :location,
                       :open_to_relocation, :work_authorization, :availability, :experience_years,
                       :primary_role, :exclusion_keywords, :active, :notes, :now, :now)
                   ON CONFLICT(slug) DO UPDATE SET
                       name=excluded.name, email=excluded.email, phone=excluded.phone,
                       linkedin_url=excluded.linkedin_url, location=excluded.location,
                       open_to_relocation=excluded.open_to_relocation,
                       work_authorization=excluded.work_authorization,
                       availability=excluded.availability,
                       experience_years=excluded.experience_years,
                       primary_role=excluded.primary_role,
                       exclusion_keywords=excluded.exclusion_keywords,
                       active=excluded.active, notes=excluded.notes,
                       updated_at=excluded.updated_at""",
                params,
            )
            cid = conn.execute("SELECT id FROM candidates WHERE slug=?", (params["slug"],)).fetchone()[0]

            conn.execute("DELETE FROM candidate_skills WHERE candidate_id=?", (cid,))
            conn.executemany(
                "INSERT OR IGNORE INTO candidate_skills (candidate_id, skill) VALUES (?, ?)",
                [(cid, s.strip()) for s in profile.get("skills", []) if s and s.strip()],
            )
            conn.execute("DELETE FROM candidate_target_roles WHERE candidate_id=?", (cid,))
            conn.executemany(
                "INSERT OR IGNORE INTO candidate_target_roles (candidate_id, role) VALUES (?, ?)",
                [(cid, r.strip()) for r in profile.get("target_roles", []) if r and r.strip()],
            )
            conn.execute("DELETE FROM candidate_resumes WHERE candidate_id=?", (cid,))
            for i, path in enumerate(profile.get("resumes", [])):
                fmt = Path(path).suffix.lower().lstrip(".")
                if fmt not in ("docx", "pdf"):
                    raise DatabaseError(f"Resume must be .docx or .pdf: {path}")
                conn.execute(
                    "INSERT OR IGNORE INTO candidate_resumes (candidate_id, path, format, is_primary) "
                    "VALUES (?, ?, ?, ?)",
                    (cid, str(path), fmt, int(i == 0)),
                )
            self._log_activity(conn, "candidate_upserted", "candidate", cid, {"slug": params["slug"]})
        return cid

    def _candidate_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        c = dict(row)
        cid = c["id"]
        c["exclusion_keywords"] = json.loads(c["exclusion_keywords"] or "[]")
        c["open_to_relocation"] = bool(c["open_to_relocation"])
        c["active"] = bool(c["active"])
        c["skills"] = [r[0] for r in conn.execute(
            "SELECT skill FROM candidate_skills WHERE candidate_id=? ORDER BY skill", (cid,))]
        c["target_roles"] = [r[0] for r in conn.execute(
            "SELECT role FROM candidate_target_roles WHERE candidate_id=? ORDER BY role", (cid,))]
        c["resumes"] = [dict(r) for r in conn.execute(
            "SELECT path, format, is_primary FROM candidate_resumes WHERE candidate_id=? "
            "ORDER BY is_primary DESC, id", (cid,))]
        return c

    def get_candidate(self, slug_or_id: str | int) -> dict[str, Any] | None:
        col = "id" if isinstance(slug_or_id, int) else "slug"
        with self.reader() as conn:
            row = conn.execute(f"SELECT * FROM candidates WHERE {col}=?", (slug_or_id,)).fetchone()
            return self._candidate_dict(conn, row) if row else None

    def list_candidates(self, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM candidates" + (" WHERE active=1" if active_only else "") + " ORDER BY name"
        with self.reader() as conn:
            return [self._candidate_dict(conn, r) for r in conn.execute(sql).fetchall()]

    def set_candidate_active(self, slug: str, active: bool) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE candidates SET active=?, updated_at=? WHERE slug=?",
                (int(active), utcnow_iso(), slug),
            )
            if cur.rowcount:
                self._log_activity(conn, "candidate_active_changed", "candidate", None,
                                   {"slug": slug, "active": active})
            return cur.rowcount > 0

    # ------------------------------------------------------------------ jobs
    @staticmethod
    def job_hash(job: dict[str, Any]) -> str:
        return content_hash(job.get("title"), job.get("company"), job.get("description"),
                            normalize_email(job.get("contact_email")))

    def insert_job(self, job: dict[str, Any]) -> tuple[int, bool]:
        """Insert a job unless it already exists (by URL or content hash).

        Returns ``(job_id, created)``.
        """
        if not job.get("title"):
            raise DatabaseError("Job 'title' is required")
        if not job.get("source"):
            raise DatabaseError("Job 'source' is required")
        url = (job.get("url") or "").strip() or None
        digest = self.job_hash(job)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM jobs WHERE content_hash=? OR (url IS NOT NULL AND url=?)",
                (digest, url),
            ).fetchone()
            if existing:
                return existing[0], False
            cur = conn.execute(
                """INSERT INTO jobs (source, external_id, url, title, company, location, description,
                       employment_type, contact_name, contact_email, posted_at, imported_at,
                       content_hash, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job["source"], job.get("external_id"), url, job["title"].strip(),
                    job.get("company"), job.get("location"), job.get("description") or "",
                    job.get("employment_type"), job.get("contact_name"),
                    normalize_email(job.get("contact_email")), job.get("posted_at"),
                    utcnow_iso(), digest, json.dumps(job.get("raw")) if job.get("raw") else None,
                ),
            )
            job_id = cur.lastrowid
            self._log_activity(conn, "job_imported", "job", job_id, {"source": job["source"]})
        return job_id, True

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.reader() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(self, filter_status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM jobs", []
        if filter_status:
            sql += " WHERE filter_status=?"
            args.append(filter_status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    # ------------------------------------------------------------------ filtering & matches
    def jobs_for_filtering(self, reprocess: bool = False,
                           job_ids: list[int] | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM jobs", []
        clauses = []
        if job_ids:
            clauses.append(f"id IN ({','.join('?' * len(job_ids))})")
            args += job_ids
        elif not reprocess:
            clauses.append("filter_status = 'unprocessed'")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def save_filter_result(self, job_id: int, status: str, reason: str | None,
                           is_us_based: bool | None, is_c2c: bool | None,
                           matches: list[tuple[int, float, list[str], str, str | None, str | None]]) -> None:
        """Store a job's assessment and its candidate matches atomically.

        ``matches`` items: (candidate_id, score, matched_skills, status, reason, breakdown_json).
        A match that has progressed past matching (resume_ready / drafted) keeps its status.
        Matches from an earlier run for candidates no longer evaluated are marked rejected.
        """
        def tri(v: bool | None) -> int | None:
            return None if v is None else int(v)

        now = utcnow_iso()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET filter_status=?, filter_reason=?, is_us_based=?, is_c2c=? WHERE id=?",
                (status, reason, tri(is_us_based), tri(is_c2c), job_id),
            )
            evaluated = []
            for cand_id, score, skills, m_status, m_reason, breakdown in matches:
                evaluated.append(cand_id)
                conn.execute(
                    """INSERT INTO job_matches (job_id, candidate_id, score, matched_skills, status,
                           reason, breakdown, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(job_id, candidate_id) DO UPDATE SET
                           score=excluded.score, matched_skills=excluded.matched_skills,
                           reason=excluded.reason, breakdown=excluded.breakdown,
                           updated_at=excluded.updated_at,
                           status=CASE WHEN job_matches.status IN ('matched', 'rejected')
                                       THEN excluded.status ELSE job_matches.status END""",
                    (job_id, cand_id, score, json.dumps(skills), m_status, m_reason, breakdown, now, now),
                )
            stale_sql = ("UPDATE job_matches SET status='rejected', reason=?, updated_at=? "
                         "WHERE job_id=? AND status='matched'")
            stale_args: list[Any] = [f"job {status}: {reason}" if status == "rejected" else
                                     "candidate not evaluated (inactive)", now, job_id]
            if evaluated:
                stale_sql += f" AND candidate_id NOT IN ({','.join('?' * len(evaluated))})"
                stale_args += evaluated
            conn.execute(stale_sql, stale_args)
            self._log_activity(conn, "job_filtered", "job", job_id,
                               {"status": status, "matched": sum(1 for m in matches if m[3] == "matched")})

    def list_matches(self, candidate: str | None = None, status: str | None = None,
                     min_score: float | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = """SELECT m.*, c.slug AS candidate_slug, c.name AS candidate_name, c.active AS candidate_active,
                        j.title, j.company, j.location, j.contact_email, j.contact_name, j.url,
                        j.filter_status AS job_status
                 FROM job_matches m
                 JOIN candidates c ON c.id = m.candidate_id
                 JOIN jobs j ON j.id = m.job_id"""
        clauses, args = [], []
        if candidate:
            clauses.append("c.slug = ?")
            args.append(candidate)
        if status:
            clauses.append("m.status = ?")
            args.append(status)
        if min_score is not None:
            clauses.append("m.score >= ?")
            args.append(min_score)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY m.score DESC, m.id LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            rows = [dict(r) for r in conn.execute(sql, args)]
        for r in rows:
            r["matched_skills"] = json.loads(r["matched_skills"] or "[]")
            r["breakdown"] = json.loads(r["breakdown"]) if r.get("breakdown") else {}
        return rows

    # ------------------------------------------------------------------ tailored resumes
    def get_tailored_resume(self, candidate_id: int, job_id: int) -> dict[str, Any] | None:
        with self.reader() as conn:
            row = conn.execute("SELECT * FROM tailored_resumes WHERE candidate_id=? AND job_id=?",
                               (candidate_id, job_id)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["report"] = json.loads(d["report"]) if d.get("report") else {}
        return d

    def save_tailored_resume(self, candidate_id: int, job_id: int, source_resume: str, output_path: str,
                             pdf_path: str | None, engine: str, model: str | None,
                             report: dict[str, Any]) -> int:
        """Upsert the tailored resume and move the candidate's match to 'resume_ready'."""
        now = utcnow_iso()
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO tailored_resumes (candidate_id, job_id, source_resume, output_path, pdf_path,
                       engine, model, report, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(candidate_id, job_id) DO UPDATE SET
                       source_resume=excluded.source_resume, output_path=excluded.output_path,
                       pdf_path=excluded.pdf_path, engine=excluded.engine, model=excluded.model,
                       report=excluded.report, updated_at=excluded.updated_at""",
                (candidate_id, job_id, source_resume, output_path, pdf_path, engine, model,
                 json.dumps(report), now, now),
            )
            rid = conn.execute("SELECT id FROM tailored_resumes WHERE candidate_id=? AND job_id=?",
                               (candidate_id, job_id)).fetchone()[0]
            conn.execute(
                "UPDATE job_matches SET status='resume_ready', updated_at=? "
                "WHERE candidate_id=? AND job_id=? AND status='matched'", (now, candidate_id, job_id))
            self._log_activity(conn, "resume_tailored", "tailored_resume", rid,
                               {"job_id": job_id, "engine": engine, "changed": report.get("changed_blocks")})
        return rid

    def list_tailored_resumes(self, candidate: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = """SELECT t.*, c.slug AS candidate_slug, j.title, j.company
                 FROM tailored_resumes t JOIN candidates c ON c.id=t.candidate_id JOIN jobs j ON j.id=t.job_id"""
        args: list[Any] = []
        if candidate:
            sql += " WHERE c.slug=?"
            args.append(candidate)
        sql += " ORDER BY t.id DESC LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            rows = [dict(r) for r in conn.execute(sql, args)]
        for r in rows:
            r["report"] = json.loads(r["report"]) if r.get("report") else {}
        return rows

    # ------------------------------------------------------------------ outreach
    _OUTREACH_UPDATABLE = {
        "status", "subject", "body", "attachment_path", "attachment_name", "eml_path", "cc", "bcc",
        "gmail_draft_id", "gmail_message_id", "gmail_thread_id", "rfc_message_id", "error",
        "approved_at", "sent_at", "replied", "replied_at", "followup_count", "last_followup_at",
        "send_attempts",
    }

    def create_outreach(self, candidate_id: int, job_id: int, recruiter_name: str | None,
                        recruiter_email: str, subject: str, body: str, attachment_path: str,
                        attachment_name: str, cc: str | None, bcc: str | None) -> int:
        """Create a drafted outreach row and mark the candidate's match as drafted."""
        now = utcnow_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO outreach (candidate_id, job_id, recruiter_name, recruiter_email, subject, body,
                       attachment_path, attachment_name, cc, bcc, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,'drafted',?,?)""",
                (candidate_id, job_id, recruiter_name, normalize_email(recruiter_email), subject, body,
                 attachment_path, attachment_name, cc, bcc, now, now),
            )
            oid = cur.lastrowid
            conn.execute("UPDATE job_matches SET status='drafted', updated_at=? "
                         "WHERE candidate_id=? AND job_id=?", (now, candidate_id, job_id))
            self._log_activity(conn, "outreach_drafted", "outreach", oid,
                               {"job_id": job_id, "recruiter": normalize_email(recruiter_email)})
        return oid

    def update_outreach(self, outreach_id: int, event: str | None = None, **fields: Any) -> None:
        bad = set(fields) - self._OUTREACH_UPDATABLE
        if bad:
            raise DatabaseError(f"Cannot update outreach fields {sorted(bad)}")
        fields["updated_at"] = utcnow_iso()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.transaction() as conn:
            cur = conn.execute(f"UPDATE outreach SET {sets} WHERE id=?", [*fields.values(), outreach_id])
            if not cur.rowcount:
                raise DatabaseError(f"No outreach with id {outreach_id}")
            if event:
                detail = {k: v for k, v in fields.items() if k in ("status", "error", "gmail_message_id")}
                self._log_activity(conn, event, "outreach", outreach_id, detail)

    _OUTREACH_SELECT = """SELECT o.*, c.slug AS candidate_slug, c.name AS candidate_name,
                                 c.email AS candidate_email, j.title AS job_title, j.company AS job_company
                          FROM outreach o JOIN candidates c ON c.id=o.candidate_id
                          LEFT JOIN jobs j ON j.id=o.job_id"""

    def get_outreach(self, outreach_id: int) -> dict[str, Any] | None:
        with self.reader() as conn:
            row = conn.execute(self._OUTREACH_SELECT + " WHERE o.id=?", (outreach_id,)).fetchone()
        return dict(row) if row else None

    def list_outreach(self, status: str | None = None, candidate: str | None = None,
                      limit: int = 100, oldest_first: bool = False) -> list[dict[str, Any]]:
        sql, args = self._OUTREACH_SELECT, []
        clauses = []
        if status:
            clauses.append("o.status=?")
            args.append(status)
        if candidate:
            clauses.append("c.slug=?")
            args.append(candidate)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY o.id {'ASC' if oldest_first else 'DESC'} LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def outreach_exists(self, candidate_id: int, job_id: int) -> bool:
        with self.reader() as conn:
            return conn.execute("SELECT 1 FROM outreach WHERE candidate_id=? AND job_id=?",
                                (candidate_id, job_id)).fetchone() is not None

    def recently_contacted(self, candidate_id: int, recruiter_email: str, since: str) -> bool:
        """Has this candidate been pitched to this recruiter (drafted/approved/sent) since ``since``?"""
        with self.reader() as conn:
            return conn.execute(
                "SELECT 1 FROM outreach WHERE candidate_id=? AND recruiter_email=? "
                "AND status IN ('drafted','approved','sent') AND created_at>=?",
                (candidate_id, normalize_email(recruiter_email), since)).fetchone() is not None

    def count_recruiter_outreach_since(self, recruiter_email: str, since: str) -> int:
        with self.reader() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM outreach WHERE recruiter_email=? AND status!='cancelled' AND created_at>=?",
                (normalize_email(recruiter_email), since)).fetchone()[0]

    def count_outreach_created_since(self, since: str) -> int:
        with self.reader() as conn:
            return conn.execute("SELECT COUNT(*) FROM outreach WHERE created_at>=?", (since,)).fetchone()[0]

    def count_sent_since(self, since: str) -> int:
        """Outreach emails and follow-ups sent since ``since``."""
        with self.reader() as conn:
            a = conn.execute("SELECT COUNT(*) FROM outreach WHERE sent_at>=?", (since,)).fetchone()[0]
            b = conn.execute("SELECT COUNT(*) FROM followups WHERE sent_at>=?", (since,)).fetchone()[0]
        return a + b

    # ------------------------------------------------------------------ sync state
    def get_state(self, key: str) -> str | None:
        with self.reader() as conn:
            row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO sync_state (key, value, updated_at) VALUES (?,?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                         (key, value, utcnow_iso()))

    # ------------------------------------------------------------------ replies
    def reply_seen(self, gmail_message_id: str) -> bool:
        with self.reader() as conn:
            return conn.execute("SELECT 1 FROM replies WHERE gmail_message_id=?",
                                (gmail_message_id,)).fetchone() is not None

    def record_reply(self, outreach_id: int, gmail_message_id: str, thread_id: str | None, from_email: str,
                     subject: str, snippet: str, received_at: str, kind: str, matched_by: str) -> int | None:
        """Store a classified incoming message and update the outreach. Returns the reply id (None if seen)."""
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO replies (outreach_id, gmail_message_id, gmail_thread_id, from_email, subject,
                       snippet, received_at, is_opt_out, kind, matched_by)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (outreach_id, gmail_message_id, thread_id, normalize_email(from_email), subject, snippet[:500],
                 received_at, int(kind == "opt_out"), kind, matched_by))
            if not cur.rowcount:
                return None
            rid = cur.lastrowid
            now = utcnow_iso()
            if kind in ("reply", "opt_out"):
                conn.execute("UPDATE outreach SET replied=1, replied_at=COALESCE(replied_at, ?), updated_at=? "
                             "WHERE id=?", (received_at, now, outreach_id))
            elif kind == "bounce":
                conn.execute("UPDATE outreach SET bounced=1, error='bounced: address rejected the email', "
                             "updated_at=? WHERE id=?", (now, outreach_id))
            self._log_activity(conn, f"reply_{kind}", "outreach", outreach_id,
                               {"from": normalize_email(from_email), "matched_by": matched_by})
        return rid

    def list_replies(self, kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = """SELECT r.*, o.candidate_id, c.slug AS candidate_slug, j.title AS job_title
                 FROM replies r JOIN outreach o ON o.id=r.outreach_id JOIN candidates c ON c.id=o.candidate_id
                 LEFT JOIN jobs j ON j.id=o.job_id"""
        args: list[Any] = []
        if kind:
            sql += " WHERE r.kind=?"
            args.append(kind)
        sql += " ORDER BY r.received_at DESC LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def sent_outreach_by_thread(self) -> dict[str, int]:
        """gmail_thread_id -> outreach id for every sent outreach."""
        with self.reader() as conn:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT gmail_thread_id, id FROM outreach WHERE status='sent' AND gmail_thread_id IS NOT NULL")}

    def sent_outreach_to(self, email: str) -> list[dict[str, Any]]:
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(
                self._OUTREACH_SELECT + " WHERE o.status='sent' AND o.recruiter_email=? ORDER BY o.sent_at DESC",
                (normalize_email(email),))]

    def oldest_unreplied_sent_at(self) -> str | None:
        with self.reader() as conn:
            return conn.execute("SELECT MIN(sent_at) FROM outreach WHERE status='sent' AND replied=0 "
                                "AND bounced=0").fetchone()[0]

    # ------------------------------------------------------------------ follow-ups
    _FOLLOWUP_UPDATABLE = {
        "status", "subject", "body", "gmail_draft_id", "gmail_message_id", "gmail_thread_id", "rfc_message_id",
        "error", "approved_at", "sent_at", "eml_path", "send_attempts",
    }
    _FOLLOWUP_SELECT = """SELECT f.*, o.recruiter_email, o.recruiter_name, o.candidate_id, o.job_id,
                                 o.replied, o.bounced, c.slug AS candidate_slug, j.title AS job_title
                          FROM followups f JOIN outreach o ON o.id=f.outreach_id
                          JOIN candidates c ON c.id=o.candidate_id LEFT JOIN jobs j ON j.id=o.job_id"""

    def followup_candidates(self, before: str, max_followups: int) -> list[dict[str, Any]]:
        """Sent, unanswered, unbounced outreach whose last email is older than ``before``, with no
        follow-up waiting for review/sending and none cancelled by the user since the last email."""
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(
                self._OUTREACH_SELECT + """
                 WHERE o.status='sent' AND o.replied=0 AND o.bounced=0 AND o.followup_count < ? AND c.active=1
                   AND COALESCE(o.last_followup_at, o.sent_at) <= ?
                   AND NOT EXISTS (SELECT 1 FROM followups f WHERE f.outreach_id=o.id
                                   AND (f.status IN ('drafted','approved','failed')
                                        OR (f.status='cancelled'
                                            AND f.created_at >= COALESCE(o.last_followup_at, o.sent_at))))
                 ORDER BY o.sent_at""", (max_followups, before))]

    def next_followup_sequence(self, outreach_id: int) -> int:
        with self.reader() as conn:
            return (conn.execute("SELECT MAX(sequence) FROM followups WHERE outreach_id=?",
                                 (outreach_id,)).fetchone()[0] or 0) + 1

    def create_followup(self, outreach_id: int, sequence: int, subject: str, body: str, attachment_path: str | None,
                        attachment_name: str | None, thread_id: str | None, in_reply_to: str,
                        references_ids: str, value_source: str) -> int:
        now = utcnow_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO followups (outreach_id, sequence, subject, body, status, attachment_path,
                       attachment_name, gmail_thread_id, in_reply_to, references_ids, value_source,
                       created_at, updated_at)
                   VALUES (?,?,?,?,'drafted',?,?,?,?,?,?,?,?)""",
                (outreach_id, sequence, subject, body, attachment_path, attachment_name, thread_id, in_reply_to,
                 references_ids, value_source, now, now))
            fid = cur.lastrowid
            self._log_activity(conn, "followup_drafted", "followup", fid, {"outreach_id": outreach_id,
                                                                           "sequence": sequence})
        return fid

    def update_followup(self, followup_id: int, event: str | None = None, **fields: Any) -> None:
        bad = set(fields) - self._FOLLOWUP_UPDATABLE
        if bad:
            raise DatabaseError(f"Cannot update follow-up fields {sorted(bad)}")
        fields["updated_at"] = utcnow_iso()
        sets = ", ".join(f"{k}=?" for k in fields)
        with self.transaction() as conn:
            cur = conn.execute(f"UPDATE followups SET {sets} WHERE id=?", [*fields.values(), followup_id])
            if not cur.rowcount:
                raise DatabaseError(f"No follow-up with id {followup_id}")
            if fields.get("status") == "sent":
                conn.execute("UPDATE outreach SET followup_count=followup_count+1, last_followup_at=?, updated_at=? "
                             "WHERE id=(SELECT outreach_id FROM followups WHERE id=?)",
                             (fields.get("sent_at") or fields["updated_at"], fields["updated_at"], followup_id))
            if event:
                detail = {k: v for k, v in fields.items() if k in ("status", "error", "gmail_message_id")}
                self._log_activity(conn, event, "followup", followup_id, detail)

    def get_followup(self, followup_id: int) -> dict[str, Any] | None:
        with self.reader() as conn:
            row = conn.execute(self._FOLLOWUP_SELECT + " WHERE f.id=?", (followup_id,)).fetchone()
        return dict(row) if row else None

    def list_followups(self, status: str | None = None, outreach_id: int | None = None, limit: int = 100,
                       oldest_first: bool = False) -> list[dict[str, Any]]:
        sql, args, clauses = self._FOLLOWUP_SELECT, [], []
        if status:
            clauses.append("f.status=?")
            args.append(status)
        if outreach_id:
            clauses.append("f.outreach_id=?")
            args.append(outreach_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY f.id {'ASC' if oldest_first else 'DESC'} LIMIT ?"
        args.append(limit)
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def count_jobs_by_source(self) -> dict[str, int]:
        with self.reader() as conn:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT source, COUNT(*) FROM jobs GROUP BY source ORDER BY 2 DESC")}

    # ------------------------------------------------------------------ discovery runs
    def record_discovery_run(self, source: str, query: str | None, started_at: str,
                             fetched: int, created: int, duplicates: int,
                             errors: list[str]) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO discovery_runs (source, query, started_at, finished_at, fetched,
                       created, duplicates, errors, error_detail)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (source, query, started_at, utcnow_iso(), fetched, created, duplicates,
                 len(errors), json.dumps(errors[:50]) if errors else None),
            )
            return cur.lastrowid

    def list_discovery_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.reader() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM discovery_runs ORDER BY id DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ opt-outs
    def add_opt_out(self, email: str, reason: str = "") -> bool:
        addr = normalize_email(email)
        if not addr:
            raise DatabaseError("Opt-out email is required")
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO opt_outs (email, reason, created_at) VALUES (?,?,?)",
                (addr, reason, utcnow_iso()),
            )
            if cur.rowcount:
                self._log_activity(conn, "opt_out_added", "opt_out", None, {"email": addr})
            return cur.rowcount > 0

    def is_opted_out(self, email: str | None) -> bool:
        addr = normalize_email(email)
        if not addr:
            return False
        with self.reader() as conn:
            return conn.execute("SELECT 1 FROM opt_outs WHERE email=?", (addr,)).fetchone() is not None

    def list_opt_outs(self) -> list[dict[str, Any]]:
        with self.reader() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM opt_outs ORDER BY created_at")]
