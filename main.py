"""C2C Recruitment & Outreach Automation Platform - command-line entry point.

``python main.py``          opens the interactive menu.
``python main.py --help``   lists every command.
``python main.py pipeline run`` runs the whole pipeline (drafts only).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Sequence

from client_config import (
    CandidateProfile,
    ConfigError,
    add_candidate_to_file,
    add_resume,
    load_candidates,
    sync_candidates_to_db,
)
from core.logging_setup import get_logger, setup_logging
from core.settings import PROJECT_ROOT, Settings, SettingsError
from database import Database, DatabaseError
from job_discovery import DiscoveryError, JobDiscovery
from job_filter import JobFilter
from followup_sender import FollowupManager
from gmail_sender import GmailClient, OutreachError, OutreachManager, read_eml
from reply_detector import ReplyDetector
from resume_customizer import GeminiClient, ResumeCustomizer, ResumeError, TailorResult

log = get_logger("main")

SAMPLE_CANDIDATES = PROJECT_ROOT / "data" / "samples" / "sample_candidates.json"
SAMPLE_JOBS = PROJECT_ROOT / "data" / "samples" / "sample_jobs.json"


# ---------------------------------------------------------------------- output helpers
def _cell(value) -> str:
    return "" if value is None else str(value)


def print_table(rows: list[dict], columns: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    widths = {c: max(len(c), *(len(_cell(r.get(c))) for r in rows)) for c in columns}
    widths = {c: min(w, 48) for c, w in widths.items()}
    line = "  ".join(c.upper().ljust(widths[c]) for c in columns)
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(_cell(r.get(c))[: widths[c]].ljust(widths[c]) for c in columns))


# ---------------------------------------------------------------------- commands
def cmd_init(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    settings.ensure_dirs()
    applied = db.initialize()
    print(f"Database: {db.path}")
    print(f"Applied migrations: {applied or 'none (already up to date)'}")
    print(f"Schema version: {db.schema_version()}")
    return 0


def cmd_db_status(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    print(f"Database: {db.path} ({'exists' if db.path.exists() else 'not created yet'})")
    print(f"Schema version: {db.schema_version()}")
    pending = db.pending_migrations()
    print("Pending migrations: " + (", ".join(m.path.name for m in pending) if pending else "none"))
    print()
    counts = db.table_counts()
    print_table([{"table": t, "rows": n} for t, n in counts.items()], ["table", "rows"])
    return 0


def cmd_db_migrate(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    applied = db.migrate()
    print(f"Applied: {applied}" if applied else "Already up to date.")
    return 0


def cmd_config_check(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    print(f"Project root:    {settings.project_root}")
    print(f"Database:        {settings.db_path}")
    print(f"Candidates file: {settings.candidates_file}")
    print()
    for name, state in settings.integration_status().items():
        print(f"  {name:<22} {state}")
    print()
    try:
        profiles = load_candidates(settings.candidates_file)
    except ConfigError as exc:
        print(f"Candidate configuration: INVALID\n{exc}")
        return 1
    print(f"Candidate configuration: OK ({len(profiles)} candidates)")
    for p in profiles:
        missing = p.missing_resumes(settings.project_root)
        note = f"missing resume(s): {', '.join(missing)}" if missing else "resumes found"
        print(f"  - {p.slug}: {note}")
    return 0


def cmd_candidates_sync(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    path = Path(args.file) if args.file else settings.candidates_file
    profiles = load_candidates(path)
    ids = sync_candidates_to_db(db, profiles, settings.project_root)
    print(f"Synced {len(ids)} candidate(s) from {path}")
    return 0


def cmd_candidates_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_candidates(active_only=args.active)
    for r in rows:
        r["skills_n"] = len(r["skills"])
        r["status"] = "active" if r["active"] else "inactive"
    print_table(rows, ["id", "slug", "name", "primary_role", "location", "skills_n", "status"])
    return 0


def cmd_candidates_show(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    c = db.get_candidate(args.slug)
    if not c:
        print(f"No candidate with slug {args.slug!r}")
        return 1
    print(json.dumps(c, indent=2, default=str))
    return 0


def cmd_candidates_activate(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    active = args.action == "activate"
    if not db.set_candidate_active(args.slug, active):
        print(f"No candidate with slug {args.slug!r}")
        return 1
    print(f"{args.slug} is now {'active' if active else 'inactive'}")
    return 0


def _ask(prompt: str, required: bool = False, default: str = "") -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        value = input(f"{prompt}{suffix}: ").strip() or default
        if value or not required:
            return value
        print("  This field is required.")


def _ask_list(prompt: str, required: bool = False) -> list[str]:
    raw = _ask(prompt + " (comma-separated)", required)
    return [x.strip() for x in raw.split(",") if x.strip()]


def cmd_candidates_new(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    path = Path(args.file) if args.file else settings.candidates_file
    print(f"Adding a candidate to {path}\nOnly add candidates who have authorized you to market them.\n")
    exp = _ask("Years of experience")
    profile = CandidateProfile(
        slug=_ask("Slug (e.g. jane_doe)", required=True).lower(),
        name=_ask("Full name", required=True),
        email=_ask("Email", required=True),
        phone=_ask("Phone"),
        linkedin_url=_ask("LinkedIn URL"),
        location=_ask("Current location (City, ST)"),
        open_to_relocation=_ask("Open to relocation? (y/n)", default="n").lower().startswith("y"),
        work_authorization=_ask("Work authorization (e.g. H1B, GC, USC)"),
        availability=_ask("Availability", default="Immediate"),
        experience_years=float(exp) if exp.replace(".", "", 1).isdigit() else None,
        primary_role=_ask("Primary role", required=True),
        target_roles=_ask_list("Other target roles"),
        skills=_ask_list("Skills", required=True),
        exclusion_keywords=_ask_list("Extra exclusion keywords"),
    )
    add_candidate_to_file(path, profile)
    sync_candidates_to_db(db, [profile], settings.project_root)
    print(f"\nAdded {profile.slug}. Attach a resume with:\n"
          f"  python main.py candidates add-resume {profile.slug} <path-to-resume.docx>")
    return 0


def cmd_candidates_add_resume(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    path = Path(args.file) if args.file else settings.candidates_file
    rel = add_resume(path, args.slug, Path(args.resume), primary=args.primary, root=settings.project_root)
    profiles = [p for p in load_candidates(path) if p.slug == args.slug]
    sync_candidates_to_db(db, profiles, settings.project_root)
    print(f"Stored {rel} for {args.slug}{' (primary)' if args.primary else ''}")
    return 0


def cmd_candidates_queries(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    c = db.get_candidate(args.slug)
    if not c:
        print(f"No candidate with slug {args.slug!r}")
        return 1
    for q in JobDiscovery.search_queries([c]):
        print(q)
    return 0


# ---------------------------------------------------------------------- discovery & jobs
def _print_results(results) -> int:
    if not results:
        print("Nothing to do: no sources are configured. Run `python main.py discover sources`.")
        return 0
    for r in results:
        print(r.summary())
        for e in r.errors[:5]:
            print(f"    ! {e}")
    total = sum(r.created for r in results)
    print(f"\nNew jobs: {total}")
    return 1 if all(r.errors and not r.fetched for r in results) else 0


def _read_post_text(args: argparse.Namespace) -> str:
    if args.text:
        return args.text
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8")
    if sys.stdin.isatty():
        print("Paste the post text, then press Enter, Ctrl+Z and Enter (Windows) or Ctrl+D (macOS/Linux):")
    return sys.stdin.read()


def cmd_discover_post(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    disc = JobDiscovery(db, settings)
    result = disc.add_manual_post(args.url, _read_post_text(args), title=args.title,
                                  company=args.company, location=args.location,
                                  contact_name=args.contact_name, contact_email=args.contact_email)
    print(result.summary())
    if result.job_ids:
        _print_job(db.get_job(result.job_ids[0]), brief=True)
    return 1 if result.errors else 0


def cmd_discover_url(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    result = JobDiscovery(db, settings).add_url(args.url, render=args.render)
    print(result.summary())
    if result.job_ids:
        _print_job(db.get_job(result.job_ids[0]), brief=True)
    return 1 if result.errors else 0


def cmd_discover_import(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    return _print_results([JobDiscovery(db, settings).import_file(Path(args.path))])


def cmd_discover_feed(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    return _print_results([JobDiscovery(db, settings).fetch_feed(args.location, args.name)])


def cmd_discover_run(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    if args.candidate:
        c = db.get_candidate(args.candidate)
        if not c:
            print(f"No candidate with slug {args.candidate!r}")
            return 1
        candidates = [c]
    else:
        candidates = db.list_candidates(active_only=True)
    if not candidates:
        print("No active candidates. Run `python main.py candidates sync` first.")
        return 1
    disc = JobDiscovery(db, settings)
    print(f"Searching for {len(candidates)} candidate(s): {', '.join(disc.search_queries(candidates))}\n")
    return _print_results(disc.run(candidates, limit_per_query=args.limit))


def cmd_discover_sources(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    disc = JobDiscovery(db, settings)
    status = settings.integration_status()
    for key in ("Adzuna job API", "Remotive job API", "Job feeds file"):
        print(f"  {key:<18} {status[key]}")
    feeds = disc.load_feeds()
    for f in feeds:
        print(f"    - {f.get('name', '')}: {f['url']}")
    print("\n  Manual posts       always available: python main.py discover post <url> --text-file post.txt")
    print("  Files              always available: python main.py discover import jobs.csv|jobs.json")
    print("\nRecent runs:")
    print_table(db.list_discovery_runs(10),
                ["id", "source", "query", "finished_at", "fetched", "created", "duplicates", "errors"])
    return 0


def _print_job(job: dict | None, brief: bool = False) -> None:
    if not job:
        print("(job not found)")
        return
    fields = ["id", "title", "company", "location", "employment_type", "contact_name",
              "contact_email", "url", "source", "posted_at", "filter_status"]
    for f in fields:
        print(f"  {f:<16} {_cell(job.get(f))}")
    if not brief:
        print("\n" + (job.get("description") or ""))


def cmd_jobs_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_jobs(filter_status=args.status, limit=args.limit)
    if args.source:
        rows = [r for r in rows if r["source"].startswith(args.source)]
    print_table(rows, ["id", "title", "company", "location", "employment_type", "contact_email", "source"])
    return 0


def cmd_jobs_show(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    job = db.get_job(args.id)
    if not job:
        print(f"No job with id {args.id}")
        return 1
    _print_job(job)
    return 0


# ---------------------------------------------------------------------- filtering & matches
def cmd_filter_run(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    if not db.list_candidates(active_only=True):
        print("No active candidates; every job would be rejected. Run `python main.py candidates sync` first.")
        return 1
    summary = JobFilter.from_settings(settings).run(db, reprocess=args.all, job_ids=args.job)
    if not summary.processed:
        print("No unprocessed jobs. Use --all to re-evaluate every job.")
        return 0
    print("\n".join(summary.lines()))
    return 0


def cmd_filter_explain(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    job = db.get_job(args.job_id)
    if not job:
        print(f"No job with id {args.job_id}")
        return 1
    jf = JobFilter.from_settings(settings)
    candidates = ([db.get_candidate(args.candidate)] if args.candidate
                  else db.list_candidates(active_only=True))
    if None in candidates:
        print(f"No candidate with slug {args.candidate!r}")
        return 1
    a = jf.assess_job(job)
    yn = {True: "yes", False: "no", None: "unknown"}
    print(f"Job {job['id']}: {job['title']}")
    print(f"  US-based:         {yn[a.is_us_based]}  ({a.location_evidence or 'no location evidence'})")
    print(f"  C2C:              {yn[a.is_c2c]}")
    print(f"  Bench marketing:  {yn[a.is_bench_marketing]}")
    print(f"  Title domains:    {', '.join(sorted(a.domains)) or '(none detected)'}")
    print(f"  Job-level result: {a.status}" + (f" - {'; '.join(a.reasons)}" if a.reasons else ""))
    if a.notes:
        print(f"  Notes:            {'; '.join(a.notes)}")
    if a.status == "rejected" and not args.candidate:
        return 0
    print()
    for c in candidates:
        m = jf.match_candidate(job, c, a)
        b = m.breakdown
        print(f"  {m.slug:<14} score {m.score:>5}  {m.status.upper()}")
        print(f"      matched skills: {', '.join(m.matched_skills) or '-'}")
        print(f"      job skills:     {', '.join(m.job_skills) or '-'}")
        print(f"      coverage={b['coverage']} strength={b['strength']} role={b['role_score']}"
              f" (role match: {b['role_match'] or '-'})")
        for r in m.reasons:
            print(f"      ! {r}")
    return 0


def cmd_matches_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_matches(candidate=args.candidate, status=args.status, min_score=args.min_score,
                           limit=args.limit)
    for r in rows:
        r["skills"] = ", ".join(r["matched_skills"][:5])
        r["job"] = r["job_id"]
    cols = ["job", "candidate_slug", "score", "status", "title", "location", "contact_email", "skills"]
    if args.status == "rejected":
        cols.append("reason")
    print_table(rows, cols)
    return 0


# ---------------------------------------------------------------------- resumes
def cmd_resume_parse(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    c = db.get_candidate(args.slug)
    if not c:
        print(f"No candidate with slug {args.slug!r}")
        return 1
    structure = ResumeCustomizer(db, settings).load(c, args.resume)
    for k, v in structure.summary().items():
        print(f"  {k:<20} {', '.join(v) if isinstance(v, list) else v}")
    if args.verbose:
        print()
        for b in structure.blocks:
            role = f"r{b.role_index}" if b.role_index is not None else "  "
            label = f"[{b.label.strip()}] " if b.label else ""
            print(f"  {b.id:<5} {b.section[:10]:<10} {role:<3} {b.kind:<12} {label}{b.text[:90]}")
    return 0


def _print_tailor_result(r: TailorResult) -> None:
    print(f"  DOCX: {r.docx_path}")
    print(f"  PDF:  {r.pdf_path or '-'}" + (f"  ({r.pdf_note})" if r.pdf_note else ""))
    print(f"  Engine: {r.engine}{f' ({r.model})' if r.model else ''}; {r.changed} block(s) changed, "
          f"{len(r.rejected)} proposal(s) rejected by the guardrails")
    print(f"  Emphasized: {', '.join(r.emphasized) or '-'}")
    if r.gaps:
        print(f"  In the job but not on the resume (not added): {', '.join(r.gaps)}")
    for rej in r.rejected:
        print(f"    ! {rej.block_id}: {rej.reason}")


def cmd_resume_tailor(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rc = ResumeCustomizer(db, settings)
    result = rc.tailor(args.slug, args.job_id, engine=args.engine, pdf="never" if args.no_pdf else None,
                       force=args.force, resume_override=args.resume)
    print(f"Tailored resume for {args.slug}, job {args.job_id}:")
    _print_tailor_result(result)
    return 0


def cmd_resume_tailor_matches(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    results = ResumeCustomizer(db, settings).tailor_matches(
        args.candidate, limit=args.limit, engine=args.engine, pdf="never" if args.no_pdf else None)
    if not results:
        print("No matched jobs waiting for a resume. Run `python main.py filter run` first.")
        return 0
    failures = 0
    for match, result, error in results:
        print(f"\n{match['candidate_slug']} / job {match['job_id']}: {match['title']}")
        if result:
            _print_tailor_result(result)
        else:
            failures += 1
            print(f"  ERROR: {error}")
    print(f"\n{len(results) - failures} tailored, {failures} failed")
    return 1 if failures and failures == len(results) else 0


def cmd_resume_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_tailored_resumes(candidate=args.candidate)
    for r in rows:
        r["changed"] = r["report"].get("changed_blocks")
        r["rejected"] = len(r["report"].get("rejected", []))
        r["file"] = Path(r["output_path"]).name
        r["pdf"] = "yes" if r.get("pdf_path") else "no"
    print_table(rows, ["job_id", "candidate_slug", "title", "engine", "changed", "rejected", "pdf", "file"])
    return 0


def cmd_resume_models(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    client = GeminiClient(settings.gemini_api_key, settings.gemini_model)
    models = client.list_models()
    for name in models:
        print(("* " if name == settings.gemini_model else "  ") + name)
    if settings.gemini_model not in models:
        print(f"\nGEMINI_MODEL={settings.gemini_model} is not in this list; update .env.")
    return 0


# ---------------------------------------------------------------------- gmail & outreach
def cmd_gmail_auth(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    gmail = GmailClient.from_settings(settings)
    print("Opening your browser for Google sign-in and consent (Gmail: compose drafts + read)...")
    gmail.authorize(interactive=True)
    email = gmail.profile_email()
    print(f"Authorized as {email}. Token saved to {settings.gmail_token_file}")
    if settings.gmail_sender and email.lower() != settings.gmail_sender.lower():
        print(f"WARNING: GMAIL_SENDER in .env is {settings.gmail_sender}; set it to {email}.")
    return 0


def set_env_values(env_path: Path, values: dict[str, str]) -> None:
    """Set KEY=value lines in a .env file, replacing existing keys and appending new ones."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    remaining = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in remaining and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={remaining.pop(key)}"
    lines += [f"{k}={v}" for k, v in remaining.items()]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def cmd_gmail_setup(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    """Guided setup: OAuth client secret (hidden input) + sender details, written to the right files."""
    import getpass
    import json as _json

    creds_path = settings.gmail_credentials_file
    print("Gmail setup. Press Enter to keep a value shown in [brackets].\n")

    # 1. OAuth client file
    data = None
    if creds_path.is_file():
        try:
            data = _json.loads(creds_path.read_text(encoding="utf-8"))
        except ValueError:
            data = None
    client = (data or {}).get("installed") or {}
    if not client.get("client_id"):
        client_id = _prompt("OAuth client ID (ends with .apps.googleusercontent.com)")
        if not client_id.endswith(".apps.googleusercontent.com"):
            print("That does not look like an OAuth client ID; nothing was changed.")
            return 1
        client = {"client_id": client_id, "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                  "token_uri": "https://oauth2.googleapis.com/token",
                  "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                  "redirect_uris": ["http://localhost"]}
    secret_ok = str(client.get("client_secret", "")).startswith("GOCSPX-")
    if secret_ok:
        print(f"OAuth client secret: already set in {creds_path.name}")
    else:
        print("Paste the OAuth client secret (starts with GOCSPX-) ONCE, then press Enter.")
        print("Nothing appears on screen while you paste; that is normal (the input is hidden).")
        secret = getpass.getpass("Client secret: ").strip()
        copies = [c for c in secret.split("GOCSPX-") if c]
        if secret.count("GOCSPX-") > 1 and len(set(copies)) == 1:
            secret = "GOCSPX-" + copies[0]           # pasted several times: keep one copy
            print(f"(The secret was pasted {len(copies)} times; one copy was kept.)")
        if not secret.startswith("GOCSPX-") or secret.count("GOCSPX-") != 1 or not 20 <= len(secret) <= 80:
            print("That does not look like a single client secret (expected GOCSPX-...); nothing was changed.")
            return 1
        client["client_secret"] = secret
        creds_path.parent.mkdir(parents=True, exist_ok=True)
        creds_path.write_text(_json.dumps({"installed": client}, indent=2) + "\n", encoding="utf-8")
        print(f"Saved {creds_path} (secret received: {len(secret)} characters, starts GOCSPX-)")

    # 2. Sender details in .env
    print()
    values = {
        "GMAIL_SENDER": _prompt("Gmail address emails are sent from", settings.gmail_sender),
        "SENDER_NAME": _prompt("Your name for the email signature", settings.sender_name),
        "SENDER_COMPANY": _prompt("Company (optional)", settings.sender_company),
        "SENDER_PHONE": _prompt("Phone (optional)", settings.sender_phone),
        "SENDER_POSTAL_ADDRESS": _prompt("Postal address (required by CAN-SPAM)", settings.sender_postal_address),
    }
    missing = [k for k in ("GMAIL_SENDER", "SENDER_NAME", "SENDER_POSTAL_ADDRESS") if not values[k]]
    if missing:
        print(f"Required values missing: {', '.join(missing)}; .env was not changed.")
        return 1
    from core.utils import is_valid_email

    problems = []
    if not is_valid_email(values["GMAIL_SENDER"]):
        problems.append(f"'{values['GMAIL_SENDER']}' is not an email address (press Enter to keep the one shown)")
    if "@" in values["SENDER_NAME"] or len(values["SENDER_NAME"].split()) < 2:
        problems.append("the signature name should be your first and last name, e.g. 'Jane Smith'")
    addr = values["SENDER_POSTAL_ADDRESS"]
    if len(addr) < 10 or not any(ch.isdigit() for ch in addr) or sum(ch.isalpha() for ch in addr) < 5:
        problems.append("the postal address should be a real mailing address, e.g. '100 Main St, Dallas, TX 75201'")
    for key in ("SENDER_COMPANY", "SENDER_PHONE"):
        if values[key] and len(values[key]) < 3:
            problems.append(f"{key.replace('SENDER_', '').lower()} '{values[key]}' looks like a placeholder; "
                            f"leave it empty if you don't want one")
    if problems:
        print("Not saved:\n  - " + "\n  - ".join(problems) + "\nRun `python main.py gmail setup` again.")
        return 1
    env_path = settings.project_root / ".env"
    set_env_values(env_path, values)
    print(f"Saved sender details to {env_path}")
    print("\nNext: python main.py gmail auth")
    return 0


def cmd_gmail_status(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    gmail = GmailClient.from_settings(settings)
    try:
        email = gmail.profile_email()
    except OutreachError as exc:
        print(f"Gmail: not ready.\n{exc}")
        return 1
    print(f"Gmail: authorized as {email}")
    return 0


def cmd_outreach_draft(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    outcomes = OutreachManager(db, settings).create_drafts(args.candidate, limit=args.limit,
                                                           local_only=args.local_only, job_ids=args.job)
    if not outcomes:
        print("No matches with a tailored resume are waiting. Run `python main.py resume tailor-matches`.")
        return 0
    rows = [{"outreach": o.outreach_id or "-", "candidate": o.candidate_slug, "job": o.job_id,
             "title": o.title, "recruiter": o.recruiter, "result": o.note if o.outreach_id else f"skipped: {o.skipped}"}
            for o in outcomes]
    print_table(rows, ["outreach", "candidate", "job", "title", "recruiter", "result"])
    made = sum(1 for o in outcomes if o.outreach_id)
    print(f"\n{made} draft(s) created. Nothing has been sent.")
    if made:
        print("Review them with `python main.py outreach review` (or in Gmail Drafts), then `outreach send`.")
    return 0


def cmd_outreach_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_outreach(status=args.status, candidate=args.candidate, limit=args.limit)
    for r in rows:
        r["gmail"] = "draft" if r.get("gmail_draft_id") else ("sent" if r.get("gmail_message_id") else "local")
        r["when"] = (r.get("sent_at") or r.get("approved_at") or r.get("created_at") or "")[:16]
    print_table(rows, ["id", "status", "candidate_slug", "recruiter_email", "subject", "gmail", "when", "error"])
    return 0


def _show_outreach(o: dict) -> None:
    print(f"Outreach {o['id']}  [{o['status']}]  candidate {o['candidate_slug']}, job {o['job_id']}")
    print(f"  To:      {o.get('recruiter_name') or ''} <{o['recruiter_email']}>")
    if o.get("cc"):
        print(f"  Cc:      {o['cc']}")
    if o.get("bcc"):
        print(f"  Bcc:     {o['bcc']}")
    print(f"  Subject: {o['subject']}")
    print(f"  Attach:  {o.get('attachment_name')}  ({o.get('attachment_path')})")
    if o.get("gmail_draft_id"):
        print("  Gmail:   saved in Drafts (edits you make there are what gets sent)")
    if o.get("error"):
        print(f"  Note:    {o['error']}")
    print("-" * 72)
    print(o["body"].rstrip())
    print("-" * 72)


def cmd_outreach_show(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    o = db.get_outreach(args.id)
    if not o:
        print(f"No outreach with id {args.id}")
        return 1
    _show_outreach(o)
    if args.mime and o.get("eml_path") and Path(o["eml_path"]).is_file():
        msg = read_eml(Path(o["eml_path"]))
        print("MIME parts:", ", ".join(f"{p.get_content_type()}" + (f" ({p.get_filename()})" if p.get_filename() else "")
                                       for p in msg.walk() if not p.is_multipart()))
    return 0


def cmd_outreach_review(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = OutreachManager(db, settings)
    drafts = db.list_outreach(status="drafted", candidate=args.candidate, limit=500, oldest_first=True)
    if not drafts:
        print("No drafts waiting for review.")
        return 0
    approved = 0
    for o in drafts:
        print()
        _show_outreach(o)
        while True:
            choice = input("[a]pprove  [s]kip  [c]ancel draft  [q]uit > ").strip().lower()
            if choice in ("a", "s", "c", "q"):
                break
        if choice == "q":
            break
        if choice == "a":
            mgr.approve(o["id"])
            approved += 1
            print("Approved.")
        elif choice == "c":
            mgr.cancel(o["id"], reason="cancelled during review")
            print("Cancelled.")
    print(f"\n{approved} approved. Send them with `python main.py outreach send`.")
    return 0


def cmd_outreach_state(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = OutreachManager(db, settings)
    action = {"approve": mgr.approve, "unapprove": mgr.unapprove, "cancel": mgr.cancel, "retry": mgr.retry}[args.action]
    failures = 0
    for oid in args.ids:
        try:
            action(oid)
            print(f"{oid}: {args.action} OK")
        except OutreachError as exc:
            failures += 1
            print(f"{oid}: {exc}")
    return 1 if failures else 0


def cmd_outreach_send(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = OutreachManager(db, settings)
    preview = mgr.send_approved(limit=args.limit, dry_run=True, ids=args.id)
    to_send = [p for p in preview if p.status == "would_send"]
    for p in preview:
        print(f"  {p.outreach_id:>4}  {p.recipient:<34} {p.status:<10} {p.detail}")
    if not to_send:
        print("Nothing to send. Approve drafts first: `python main.py outreach review`.")
        return 0
    if args.dry_run:
        print(f"\nDry run: {len(to_send)} email(s) would be sent.")
        return 0
    if not args.yes:
        answer = input(f"\nType SEND to send {len(to_send)} email(s) from {settings.gmail_sender}: ").strip()
        if answer != "SEND":
            print("Not sent.")
            return 1
    if not args.no_sync:
        print("Checking Gmail for replies and opt-outs first...")
        for line in ReplyDetector(db, settings, gmail=mgr.gmail).sync().lines():
            print("  " + line)
    results = mgr.send_approved(limit=args.limit, ids=args.id)
    for r in results:
        print(f"  {r.outreach_id:>4}  {r.recipient:<34} {r.status:<10} {r.detail}")
    sent = sum(1 for r in results if r.status == "sent")
    failed = sum(1 for r in results if r.status == "failed")
    print(f"\n{sent} sent, {failed} failed.")
    return 1 if failed else 0


# ---------------------------------------------------------------------- replies & follow-ups
def cmd_replies_sync(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    result = ReplyDetector(db, settings).sync(days=args.days)
    print("\n".join(result.lines()))
    return 0


def cmd_replies_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_replies(kind=args.kind, limit=args.limit)
    for r in rows:
        r["received"] = (r["received_at"] or "")[:16]
        r["text"] = (r.get("snippet") or "").replace("\n", " ")[:60]
    print_table(rows, ["outreach_id", "kind", "candidate_slug", "from_email", "received", "matched_by", "text"])
    return 0


def _print_sync(result) -> None:
    if result is not None:
        print("Reply sync: " + " | ".join(line.strip() for line in result.lines()))


def cmd_followups_due(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = FollowupManager(db, settings).due()
    for r in rows:
        r["last_contact"] = (r.get("last_followup_at") or r.get("sent_at") or "")[:16]
        r["sent_followups"] = r["followup_count"]
    print_table(rows, ["id", "candidate_slug", "recruiter_email", "job_title", "last_contact", "sent_followups"])
    print(f"\n{len(rows)} thread(s) due (no reply for {settings.followup_after_days}+ days, "
          f"fewer than {settings.max_followups} follow-ups). Local data only: run `replies sync` for fresh replies.")
    return 0


def cmd_followups_draft(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    sync, outcomes = FollowupManager(db, settings).create_drafts(sync=not args.no_sync, limit=args.limit,
                                                                 local_only=args.local_only)
    _print_sync(sync)
    if not outcomes:
        print("No follow-ups are due.")
        return 0
    rows = [{"followup": o.followup_id or "-", "outreach": o.outreach_id, "candidate": o.candidate_slug,
             "recruiter": o.recruiter, "seq": o.sequence or "-",
             "result": o.note if o.followup_id else f"skipped: {o.skipped}"} for o in outcomes]
    print_table(rows, ["followup", "outreach", "candidate", "recruiter", "seq", "result"])
    made = sum(1 for o in outcomes if o.followup_id)
    print(f"\n{made} follow-up draft(s) created. Nothing has been sent. "
          f"Review with `python main.py followups review`.")
    return 0


def cmd_followups_list(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_followups(status=args.status, limit=args.limit)
    for r in rows:
        r["when"] = (r.get("sent_at") or r.get("approved_at") or r.get("created_at") or "")[:16]
    print_table(rows, ["id", "status", "outreach_id", "sequence", "candidate_slug", "recruiter_email",
                       "value_source", "when", "error"])
    return 0


def _show_followup(f: dict) -> None:
    print(f"Follow-up {f['id']}  [{f['status']}]  #{f['sequence']} for outreach {f['outreach_id']} "
          f"({f['candidate_slug']}, job {f['job_id']})")
    print(f"  To:          {f.get('recruiter_name') or ''} <{f['recruiter_email']}>")
    print(f"  Subject:     {f['subject']}")
    print(f"  In-Reply-To: {f.get('in_reply_to')}")
    print(f"  Attach:      {f.get('attachment_name') or '-'}")
    print(f"  Value prop:  {f.get('value_source')}")
    if f.get("error"):
        print(f"  Note:        {f['error']}")
    print("-" * 72)
    print(f["body"].rstrip())
    print("-" * 72)


def cmd_followups_show(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    f = db.get_followup(args.id)
    if not f:
        print(f"No follow-up with id {args.id}")
        return 1
    _show_followup(f)
    return 0


def cmd_followups_review(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = FollowupManager(db, settings)
    drafts = db.list_followups(status="drafted", limit=500, oldest_first=True)
    if not drafts:
        print("No follow-up drafts waiting for review.")
        return 0
    approved = 0
    for f in drafts:
        print()
        _show_followup(f)
        while True:
            choice = input("[a]pprove  [s]kip  [c]ancel draft  [q]uit > ").strip().lower()
            if choice in ("a", "s", "c", "q"):
                break
        if choice == "q":
            break
        if choice == "a":
            mgr.approve(f["id"])
            approved += 1
            print("Approved.")
        elif choice == "c":
            mgr.cancel(f["id"], reason="cancelled during review")
            print("Cancelled (this thread will not be followed up again unless you draft it explicitly).")
    print(f"\n{approved} approved. Send them with `python main.py followups send`.")
    return 0


def cmd_followups_state(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = FollowupManager(db, settings)
    action = {"approve": mgr.approve, "unapprove": mgr.unapprove, "cancel": mgr.cancel, "retry": mgr.retry}[args.action]
    failures = 0
    for fid in args.ids:
        try:
            action(fid)
            print(f"{fid}: {args.action} OK")
        except OutreachError as exc:
            failures += 1
            print(f"{fid}: {exc}")
    return 1 if failures else 0


def cmd_followups_send(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    mgr = FollowupManager(db, settings)
    _, preview = mgr.send_approved(limit=args.limit, dry_run=True, ids=args.id)
    to_send = [p for p in preview if p.status == "would_send"]
    for p in preview:
        print(f"  {p.outreach_id:>4}  {p.recipient:<34} {p.status:<10} {p.detail}")
    if not to_send:
        print("Nothing to send. Approve follow-ups first: `python main.py followups review`.")
        return 0
    if args.dry_run:
        print(f"\nDry run: {len(to_send)} follow-up(s) would be sent.")
        return 0
    if not args.yes:
        answer = input(f"\nType SEND to send {len(to_send)} follow-up(s) from {settings.gmail_sender}: ").strip()
        if answer != "SEND":
            print("Not sent.")
            return 1
    sync, results = mgr.send_approved(limit=args.limit, ids=args.id, sync=not args.no_sync)
    _print_sync(sync)
    for r in results:
        print(f"  {r.outreach_id:>4}  {r.recipient:<34} {r.status:<10} {r.detail}")
    sent = sum(1 for r in results if r.status == "sent")
    failed = sum(1 for r in results if r.status == "failed")
    print(f"\n{sent} sent, {failed} failed.")
    return 1 if failed else 0


# ---------------------------------------------------------------------- analytics
def _analytics_report(settings: Settings, db: Database, args: argparse.Namespace):
    from analytics import Analytics

    days = None if args.period == 0 else args.period
    try:
        return Analytics(db, settings).report(days, args.candidate)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def cmd_analytics_summary(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from analytics import summary_lines

    rep = _analytics_report(settings, db, args)
    print("\n".join(summary_lines(rep)))
    print("\nCandidate performance:")
    print_table(rep.candidates, ["slug", "matches", "avg_match_score", "resumes", "drafted", "sent", "replies",
                                 "reply_rate", "followups_sent", "followups_pending"])
    return 0


def cmd_analytics_export(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from analytics import export_candidates_csv, export_html

    rep = _analytics_report(settings, db, args)
    out = Path(args.out) if args.out else settings.output_dir / "analytics_report.html"
    export_html(rep, out)
    print(f"HTML report: {out}")
    if args.csv:
        csv_path = out.with_name("candidate_performance.csv")
        export_candidates_csv(rep, csv_path)
        print(f"CSV:         {csv_path}")
    return 0


def cmd_dashboard(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    import subprocess

    cmd = [sys.executable, "-m", "streamlit", "run", str(PROJECT_ROOT / "dashboard.py"),
           "--server.port", str(args.port)]
    print(f"Starting the dashboard at http://localhost:{args.port}  (Ctrl+C to stop)")
    return subprocess.call(cmd, cwd=str(PROJECT_ROOT))


# ---------------------------------------------------------------------- pipeline
def cmd_pipeline_run(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from dataclasses import replace

    from pipeline import Pipeline

    if args.daily_limit:
        settings = replace(settings, daily_draft_limit=args.daily_limit, daily_send_limit=args.daily_limit)
    settings.ensure_dirs()

    def confirm(n_outreach: int, n_followups: int) -> bool:
        if args.yes:
            return True
        answer = input(f"\n{n_outreach} approved email(s) and {n_followups} approved follow-up(s) are ready. "
                       f"Type SEND to send them from {settings.gmail_sender}: ").strip()
        return answer == "SEND"

    scope = f"candidate {args.candidate}" if args.candidate else "all active candidates"
    print(f"Running the pipeline for {scope}"
          f"{' (sending approved emails)' if args.send_approved else ' (drafts only, nothing is sent)'}\n")
    result = Pipeline(db, settings, progress=print).run(
        candidate=args.candidate, discover=not args.skip_discovery, tailor_limit=args.tailor_limit,
        draft_limit=args.limit, engine=args.engine, pdf="never" if args.no_pdf else None,
        send_approved=args.send_approved, confirm_send=confirm)
    if result.failed:
        print(f"\n{len(result.failed)} step(s) failed; details are in {settings.log_dir / 'app.log'}")
        return 1
    print("\nNext: `python main.py outreach review` and `python main.py followups review` to approve drafts.")
    return 0


# ---------------------------------------------------------------------- interactive menu
MENU = [
    ("1", "Status and setup check", [["config-check"], ["db", "status"], ["gmail", "status"]]),
    ("2", "Authorize Gmail (one-time browser sign-in)", [["gmail", "auth"]]),
    ("3", "Candidates", None),
    ("4", "Discover jobs", None),
    ("5", "Filter and match jobs", [["filter", "run"], ["matches", "list"]]),
    ("6", "Tailor resumes for matched jobs", [["resume", "tailor-matches"]]),
    ("7", "Outreach: draft, review, send", None),
    ("8", "Run full pipeline for ALL candidates (batch, drafts only)", [["pipeline", "run"]]),
    ("9", "Replies and follow-ups", None),
    ("10", "Analytics", None),
    ("0", "Exit", None),
]


def _prompt(text: str, default: str = "") -> str:
    value = input(f"{text}{f' [{default}]' if default else ''}: ").strip()
    return value or default


def _submenu(title: str, options: list[tuple[str, str, Callable[[], list[str] | None]]]) -> list[str] | None:
    print(f"\n{title}")
    for key, label, _ in options:
        print(f"  {key}. {label}")
    choice = _prompt("Choose", "0")
    for key, _, build in options:
        if choice == key:
            return build()
    return None


def _menu_command(choice: str) -> list[list[str]]:
    fixed = {k: cmds for k, _, cmds in MENU if cmds}
    if choice in fixed:
        return fixed[choice]
    if choice == "3":
        cmd = _submenu("Candidates", [
            ("1", "List candidates", lambda: ["candidates", "list"]),
            ("2", "Add a candidate", lambda: ["candidates", "new"]),
            ("3", "Add a resume to a candidate", lambda: ["candidates", "add-resume", _prompt("Slug"),
                                                          _prompt("Path to .docx or .pdf")]),
            ("4", "Sync candidates file to the database", lambda: ["candidates", "sync"]),
            ("0", "Back", lambda: None)])
    elif choice == "4":
        cmd = _submenu("Discover jobs", [
            ("1", "Paste a LinkedIn (or other) post", lambda: ["discover", "post", _prompt("Post URL")]),
            ("2", "Import a JSON/CSV file", lambda: ["discover", "import", _prompt("File path")]),
            ("3", "Run job APIs and feeds", lambda: ["discover", "run"]),
            ("4", "Show sources", lambda: ["discover", "sources"]),
            ("0", "Back", lambda: None)])
    elif choice == "7":
        cmd = _submenu("Outreach", [
            ("1", "Draft emails (sends nothing)", lambda: ["outreach", "draft"]),
            ("2", "Review and approve drafts", lambda: ["outreach", "review"]),
            ("3", "List emails", lambda: ["outreach", "list"]),
            ("4", "Send APPROVED emails", lambda: ["outreach", "send"]),
            ("0", "Back", lambda: None)])
    elif choice == "9":
        cmd = _submenu("Replies and follow-ups", [
            ("1", "Sync replies from Gmail", lambda: ["replies", "sync"]),
            ("2", "List replies", lambda: ["replies", "list"]),
            ("3", "Draft follow-ups", lambda: ["followups", "draft"]),
            ("4", "Review and approve follow-ups", lambda: ["followups", "review"]),
            ("5", "Send APPROVED follow-ups", lambda: ["followups", "send"]),
            ("0", "Back", lambda: None)])
    elif choice == "10":
        cmd = _submenu("Analytics", [
            ("1", "Summary", lambda: ["analytics", "summary"]),
            ("2", "Export HTML report", lambda: ["analytics", "export", "--csv"]),
            ("3", "Open the dashboard", lambda: ["dashboard"]),
            ("0", "Back", lambda: None)])
    else:
        return []
    return [cmd] if cmd else []


def interactive_menu() -> int:
    print("C2C Recruitment & Outreach Automation Platform")
    while True:
        print()
        for key, label, _ in MENU:
            print(f"  {key:>2}. {label}")
        try:
            choice = _prompt("Choose an option", "0")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice == "0":
            return 0
        commands = _menu_command(choice)
        if not commands and choice not in {k for k, _, _ in MENU}:
            print("Unknown option.")
        for argv in commands:
            print(f"\n> python main.py {' '.join(argv)}")
            try:
                main(argv)
            except SystemExit:          # argparse errors (e.g. an empty answer to a prompt)
                print("That command needs different input; nothing was changed.")
            except (EOFError, KeyboardInterrupt):
                print("\nCancelled.")


def cmd_seed(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from core.sample_resumes import create_sample_resumes

    settings.ensure_dirs()
    db.initialize()
    made = create_sample_resumes(settings.project_root)
    if made:
        print(f"Sample resumes created: {', '.join(made)}")
    profiles = load_candidates(SAMPLE_CANDIDATES)
    ids = sync_candidates_to_db(db, profiles, settings.project_root)
    jobs = json.loads(SAMPLE_JOBS.read_text(encoding="utf-8"))["jobs"]
    result = JobDiscovery(db, settings).ingest(jobs, source="sample", query=SAMPLE_JOBS.name)
    print(f"Sample candidates synced: {len(ids)}")
    print(f"Sample jobs imported: {result.created} new, {result.duplicates} already present")
    return 1 if result.errors else 0


def cmd_optout(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    if args.optout_cmd == "add":
        added = db.add_opt_out(args.email, args.reason or "")
        print("Added." if added else "Already on the opt-out list.")
    else:
        print_table(db.list_opt_outs(), ["email", "reason", "created_at"])
    return 0


def cmd_activity(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    print_table(db.recent_activity(args.limit), ["id", "ts", "event", "entity_type", "entity_id", "details"])
    return 0


# ---------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="main.py", description="C2C Recruitment & Outreach Automation Platform")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create folders and the database, apply migrations").set_defaults(func=cmd_init)

    dbp = sub.add_parser("db", help="Database maintenance")
    dbs = dbp.add_subparsers(dest="db_cmd", required=True)
    dbs.add_parser("status", help="Schema version and row counts").set_defaults(func=cmd_db_status)
    dbs.add_parser("migrate", help="Apply pending migrations").set_defaults(func=cmd_db_migrate)

    sub.add_parser("config-check", help="Validate .env and candidate configuration").set_defaults(
        func=cmd_config_check)

    cp = sub.add_parser("candidates", help="Manage candidate profiles")
    cs = cp.add_subparsers(dest="cand_cmd", required=True)
    s = cs.add_parser("sync", help="Load profiles from the candidates JSON file into the database")
    s.add_argument("--file", help="Path to a candidates JSON file (default: CANDIDATES_FILE)")
    s.set_defaults(func=cmd_candidates_sync)
    s = cs.add_parser("list", help="List candidates")
    s.add_argument("--active", action="store_true", help="Only active candidates")
    s.set_defaults(func=cmd_candidates_list)
    s = cs.add_parser("show", help="Show one candidate")
    s.add_argument("slug")
    s.set_defaults(func=cmd_candidates_show)
    for action in ("activate", "deactivate"):
        s = cs.add_parser(action, help=f"{action.capitalize()} a candidate")
        s.add_argument("slug")
        s.set_defaults(func=cmd_candidates_activate, action=action)
    s = cs.add_parser("new", help="Add a candidate interactively (writes the candidates JSON file)")
    s.add_argument("--file", help="Candidates JSON file (default: CANDIDATES_FILE)")
    s.set_defaults(func=cmd_candidates_new)
    s = cs.add_parser("add-resume", help="Copy a resume into clients/<slug>/ and register it")
    s.add_argument("slug")
    s.add_argument("resume", help="Path to a .docx or .pdf resume")
    s.add_argument("--primary", action="store_true", help="Make it the primary resume")
    s.add_argument("--file", help="Candidates JSON file (default: CANDIDATES_FILE)")
    s.set_defaults(func=cmd_candidates_add_resume)
    s = cs.add_parser("queries", help="Show the job-search queries for a candidate")
    s.add_argument("slug")
    s.set_defaults(func=cmd_candidates_queries)

    dp = sub.add_parser("discover", help="Discover jobs from permitted sources")
    ds = dp.add_subparsers(dest="disc_cmd", required=True)
    s = ds.add_parser("post", help="Import a post whose text you copied (e.g. a LinkedIn post)")
    s.add_argument("url", nargs="?", help="Post URL (tracking parameters are removed)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--text", help="Post text")
    g.add_argument("--text-file", help="File containing the post text")
    for opt in ("title", "company", "location", "contact-name", "contact-email"):
        s.add_argument(f"--{opt}", help=f"Override the detected {opt.replace('-', ' ')}")
    s.set_defaults(func=cmd_discover_post)
    s = ds.add_parser("url", help="Fetch one job page (robots.txt respected; LinkedIn etc. refused)")
    s.add_argument("url")
    s.add_argument("--render", action="store_true", help="Render JavaScript with Playwright first")
    s.set_defaults(func=cmd_discover_url)
    s = ds.add_parser("import", help="Import jobs from a .json or .csv file")
    s.add_argument("path")
    s.set_defaults(func=cmd_discover_import)
    s = ds.add_parser("feed", help="Import an RSS/Atom feed (URL or local file)")
    s.add_argument("location")
    s.add_argument("--name", help="Short name for the feed")
    s.set_defaults(func=cmd_discover_feed)
    s = ds.add_parser("run", help="Search configured APIs for each candidate's roles, then read feeds")
    s.add_argument("--candidate", help="Only this candidate (slug)")
    s.add_argument("--limit", type=int, default=25, help="Max results per query (default 25)")
    s.set_defaults(func=cmd_discover_run)
    ds.add_parser("sources", help="Show configured sources and recent runs").set_defaults(
        func=cmd_discover_sources)

    jp = sub.add_parser("jobs", help="Browse imported jobs")
    js = jp.add_subparsers(dest="jobs_cmd", required=True)
    s = js.add_parser("list", help="List jobs (newest first)")
    s.add_argument("--status", choices=["unprocessed", "relevant", "rejected"])
    s.add_argument("--source", help="Filter by source prefix, e.g. api:adzuna or linkedin_manual")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_jobs_list)
    s = js.add_parser("show", help="Show one job with its full description")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_jobs_show)

    fp = sub.add_parser("filter", help="Filter jobs and match them to candidates")
    fs = fp.add_subparsers(dest="filter_cmd", required=True)
    s = fs.add_parser("run", help="Evaluate unprocessed jobs (or all with --all)")
    s.add_argument("--all", action="store_true", help="Re-evaluate every job, e.g. after adding a candidate")
    s.add_argument("--job", type=int, action="append", help="Only this job id (repeatable)")
    s.set_defaults(func=cmd_filter_run)
    s = fs.add_parser("explain", help="Show why a job is relevant or rejected (nothing is saved)")
    s.add_argument("job_id", type=int)
    s.add_argument("--candidate", help="Only this candidate (slug)")
    s.set_defaults(func=cmd_filter_explain)

    rp = sub.add_parser("resume", help="Parse and tailor resumes")
    rs = rp.add_subparsers(dest="resume_cmd", required=True)
    s = rs.add_parser("parse", help="Show how a candidate's resume is read")
    s.add_argument("slug")
    s.add_argument("--resume", help="Use this resume file instead of the primary one")
    s.add_argument("-v", "--verbose", action="store_true", help="List every recognized block")
    s.set_defaults(func=cmd_resume_parse)
    engines = ["auto", "gemini", "basic"]
    s = rs.add_parser("tailor", help="Create a tailored resume for one candidate and job")
    s.add_argument("slug")
    s.add_argument("job_id", type=int)
    s.add_argument("--engine", choices=engines, help="Default: RESUME_ENGINE (auto)")
    s.add_argument("--resume", help="Use this resume file instead of the primary one")
    s.add_argument("--no-pdf", action="store_true", help="Skip PDF export")
    s.add_argument("--force", action="store_true", help="Regenerate if it already exists")
    s.set_defaults(func=cmd_resume_tailor)
    s = rs.add_parser("tailor-matches", help="Tailor resumes for matched jobs that have none yet")
    s.add_argument("--candidate", help="Only this candidate (slug)")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--engine", choices=engines)
    s.add_argument("--no-pdf", action="store_true")
    s.set_defaults(func=cmd_resume_tailor_matches)
    s = rs.add_parser("list", help="List tailored resumes")
    s.add_argument("--candidate")
    s.set_defaults(func=cmd_resume_list)
    rs.add_parser("models", help="List Gemini models available to GEMINI_API_KEY").set_defaults(
        func=cmd_resume_models)

    gp = sub.add_parser("gmail", help="Gmail OAuth setup")
    gs = gp.add_subparsers(dest="gmail_cmd", required=True)
    gs.add_parser("setup", help="Enter the OAuth client secret (hidden) and sender details").set_defaults(
        func=cmd_gmail_setup)
    gs.add_parser("auth", help="Authorize Gmail in your browser (one time)").set_defaults(func=cmd_gmail_auth)
    gs.add_parser("status", help="Check Gmail authorization").set_defaults(func=cmd_gmail_status)

    op2 = sub.add_parser("outreach", help="Draft, review, approve and send recruiter emails")
    os2 = op2.add_subparsers(dest="outreach_cmd", required=True)
    s = os2.add_parser("draft", help="Create drafts for matches that have a tailored resume (sends nothing)")
    s.add_argument("--candidate")
    s.add_argument("--limit", type=int)
    s.add_argument("--local-only", action="store_true", help="Save .eml drafts locally; do not use Gmail")
    s.add_argument("--job", type=int, action="append", help="Only this job id (repeatable)")
    s.set_defaults(func=cmd_outreach_draft)
    s = os2.add_parser("list", help="List outreach emails")
    s.add_argument("--status", choices=["drafted", "approved", "sent", "failed", "cancelled"])
    s.add_argument("--candidate")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_outreach_list)
    s = os2.add_parser("show", help="Show one email in full")
    s.add_argument("id", type=int)
    s.add_argument("--mime", action="store_true", help="Also list the MIME parts of the local draft")
    s.set_defaults(func=cmd_outreach_show)
    s = os2.add_parser("review", help="Review drafts one by one: approve, skip or cancel")
    s.add_argument("--candidate")
    s.set_defaults(func=cmd_outreach_review)
    for action, help_text in (("approve", "Approve drafts for sending"), ("unapprove", "Move back to drafted"),
                              ("cancel", "Cancel (deletes the Gmail draft)"),
                              ("retry", "Move a failed email back to approved (check Gmail Sent first)")):
        s = os2.add_parser(action, help=help_text)
        s.add_argument("ids", type=int, nargs="+")
        s.set_defaults(func=cmd_outreach_state, action=action)
    s = os2.add_parser("send", help="Send APPROVED emails (asks you to type SEND)")
    s.add_argument("--limit", type=int)
    s.add_argument("--id", type=int, action="append", help="Only these outreach ids (repeatable)")
    s.add_argument("--dry-run", action="store_true", help="Show what would be sent")
    s.add_argument("--yes", action="store_true", help="Skip the typed confirmation (for scheduled runs)")
    s.add_argument("--no-sync", action="store_true", help="Do not check Gmail for replies/opt-outs first")
    s.set_defaults(func=cmd_outreach_send)

    rp2 = sub.add_parser("replies", help="Sync and browse recruiter replies")
    rs2 = rp2.add_subparsers(dest="replies_cmd", required=True)
    s = rs2.add_parser("sync", help="Check Gmail for replies, opt-outs, auto-replies and bounces")
    s.add_argument("--days", type=int, help="Look back this many days instead of the automatic window")
    s.set_defaults(func=cmd_replies_sync)
    s = rs2.add_parser("list", help="List detected replies")
    s.add_argument("--kind", choices=["reply", "opt_out", "auto_reply", "bounce"])
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_replies_list)

    fp2 = sub.add_parser("followups", help="Draft, review, approve and send threaded follow-ups")
    fs2 = fp2.add_subparsers(dest="followups_cmd", required=True)
    fs2.add_parser("due", help="Show threads that are due for a follow-up").set_defaults(func=cmd_followups_due)
    s = fs2.add_parser("draft", help="Sync replies, then draft follow-ups for due threads (sends nothing)")
    s.add_argument("--limit", type=int)
    s.add_argument("--no-sync", action="store_true", help="Skip the reply sync (not recommended)")
    s.add_argument("--local-only", action="store_true", help="Save .eml drafts locally; do not use Gmail")
    s.set_defaults(func=cmd_followups_draft)
    s = fs2.add_parser("list", help="List follow-ups")
    s.add_argument("--status", choices=["drafted", "approved", "sent", "failed", "cancelled"])
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_followups_list)
    s = fs2.add_parser("show", help="Show one follow-up in full")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_followups_show)
    fs2.add_parser("review", help="Review follow-up drafts one by one").set_defaults(func=cmd_followups_review)
    for action, help_text in (("approve", "Approve follow-ups for sending"), ("unapprove", "Move back to drafted"),
                              ("cancel", "Cancel (deletes the Gmail draft)"),
                              ("retry", "Move a failed follow-up back to approved (check Gmail Sent first)")):
        s = fs2.add_parser(action, help=help_text)
        s.add_argument("ids", type=int, nargs="+")
        s.set_defaults(func=cmd_followups_state, action=action)
    s = fs2.add_parser("send", help="Sync replies, then send APPROVED follow-ups (asks you to type SEND)")
    s.add_argument("--limit", type=int)
    s.add_argument("--id", type=int, action="append", help="Only these follow-up ids (repeatable)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true", help="Skip the typed confirmation (for scheduled runs)")
    s.add_argument("--no-sync", action="store_true", help="Skip the reply sync (not recommended)")
    s.set_defaults(func=cmd_followups_send)

    ap = sub.add_parser("analytics", help="Pipeline statistics and reports")
    as_ = ap.add_subparsers(dest="analytics_cmd", required=True)
    for name, func, help_text in (("summary", cmd_analytics_summary, "Print the key numbers"),
                                  ("export", cmd_analytics_export, "Write a dark HTML report (and optional CSV)")):
        s = as_.add_parser(name, help=help_text)
        s.add_argument("--period", type=int, default=30, help="Days to include; 0 = all time (default 30)")
        s.add_argument("--candidate", help="Only this candidate (slug)")
        if name == "export":
            s.add_argument("--out", help="Output path (default output/analytics_report.html)")
            s.add_argument("--csv", action="store_true", help="Also write candidate_performance.csv")
        s.set_defaults(func=func)
    pp = sub.add_parser("pipeline", help="Run the whole pipeline in one go")
    ps = pp.add_subparsers(dest="pipeline_cmd", required=True)
    s = ps.add_parser("run", help="Discover, filter, tailor, sync replies, draft outreach and follow-ups")
    s.add_argument("--candidate", help="Only this candidate (slug); default all active candidates")
    s.add_argument("--skip-discovery", action="store_true", help="Do not call job APIs/feeds this run")
    s.add_argument("--engine", choices=["auto", "gemini", "basic"], help="Resume engine (default RESUME_ENGINE)")
    s.add_argument("--no-pdf", action="store_true", help="Tailored resumes as DOCX only")
    s.add_argument("--tailor-limit", type=int, default=50, help="Max resumes tailored per run (default 50)")
    s.add_argument("--limit", type=int, help="Max new outreach drafts this run")
    s.add_argument("--daily-limit", type=int, help="Override DAILY_DRAFT_LIMIT and DAILY_SEND_LIMIT for this run")
    s.add_argument("--send-approved", action="store_true",
                   help="Also send emails and follow-ups a person already approved (asks you to type SEND)")
    s.add_argument("--yes", action="store_true", help="With --send-approved: skip the typed confirmation")
    s.set_defaults(func=cmd_pipeline_run)

    s = sub.add_parser("dashboard", help="Open the Streamlit dashboard in your browser")
    s.add_argument("--port", type=int, default=8501)
    s.set_defaults(func=cmd_dashboard)

    mp = sub.add_parser("matches", help="Browse candidate-job matches")
    ms = mp.add_subparsers(dest="matches_cmd", required=True)
    s = ms.add_parser("list", help="List matches, best first")
    s.add_argument("--candidate", help="Candidate slug")
    s.add_argument("--status", choices=["matched", "rejected", "resume_ready", "drafted"], default="matched")
    s.add_argument("--min-score", type=float)
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_matches_list)

    sub.add_parser("seed", help="Load the sample candidates and sample jobs").set_defaults(func=cmd_seed)

    op = sub.add_parser("optout", help="Manage the do-not-contact list")
    os_ = op.add_subparsers(dest="optout_cmd", required=True)
    s = os_.add_parser("add", help="Add an address to the opt-out list")
    s.add_argument("email")
    s.add_argument("--reason")
    os_.add_parser("list", help="Show the opt-out list")
    op.set_defaults(func=cmd_optout)

    s = sub.add_parser("activity", help="Show the recent activity log")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(func=cmd_activity)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return interactive_menu()
    args = build_parser().parse_args(argv)
    try:
        settings = Settings.load()
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_dir, settings.log_level)
    db = Database(settings.db_path)
    try:
        if args.func not in (cmd_init, cmd_seed, cmd_config_check, cmd_db_status, cmd_db_migrate):
            db.migrate()  # keep the schema current for every data command
        return args.func(settings, db, args)
    except (ConfigError, DatabaseError, DiscoveryError, ResumeError, OutreachError, OSError) as exc:
        log.error("%s", exc, extra={"file_only": True})
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
    except Exception:
        log.exception("Unexpected error running %s", args.command)
        print(f"Unexpected error; see {settings.log_dir / 'app.log'}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
