"""End-to-end batch pipeline for all (or one) candidates.

Steps, in order; each reports ok / warning / skipped / failed and a failure in
one step does not stop independent later steps:

1. preflight      - settings, candidate file, resumes, Gmail and Gemini status
2. candidates     - load and validate the candidates file, sync to the database
3. discovery      - configured job APIs and RSS/Atom feeds (manual posts are added separately)
4. filter         - filter new jobs and match them to active candidates
5. tailor         - tailored resume for each new match
6. replies        - sync Gmail replies, opt-outs and bounces (needs Gmail)
7. outreach       - draft emails for matches with a tailored resume (Gmail drafts, or local .eml)
8. followups      - draft follow-ups for unanswered threads that are due
9. send           - ONLY when requested: send emails and follow-ups that a person
                    already APPROVED, after the confirmation callback agrees
10. summary       - key numbers and what is waiting for approval

The pipeline never approves anything and never sends a draft that was not
approved by a person.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from analytics import Analytics
from client_config import ConfigError, load_candidates, sync_candidates_to_db
from core.logging_setup import get_logger
from core.settings import Settings
from database import Database
from followup_sender import FollowupManager
from gmail_sender import GmailClient, GmailNotConfigured, OutreachError, OutreachManager
from job_discovery import DiscoveryError, JobDiscovery
from job_filter import JobFilter
from reply_detector import ReplyDetector
from resume_customizer import ResumeCustomizer, ResumeError, TailorEngine

log = get_logger("pipeline")


@dataclass
class StepResult:
    name: str
    status: str                  # ok, warning, skipped, failed
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def line(self) -> str:
        mark = {"ok": "OK  ", "warning": "WARN", "skipped": "SKIP", "failed": "FAIL"}[self.status]
        return f"[{mark}] {self.name:<11} {self.detail}"


@dataclass
class PipelineResult:
    started_at: str
    finished_at: str = ""
    steps: list[StepResult] = field(default_factory=list)

    @property
    def failed(self) -> list[StepResult]:
        return [s for s in self.steps if s.status == "failed"]

    def step(self, name: str) -> StepResult | None:
        return next((s for s in self.steps if s.name == name), None)

    def lines(self) -> list[str]:
        return [s.line() for s in self.steps]


class Pipeline:
    def __init__(self, db: Database, settings: Settings, gmail: GmailClient | None = None,
                 discovery: JobDiscovery | None = None, resume_engine: TailorEngine | None = None,
                 pdf_exporter: Callable | None = None, progress: Callable[[str], None] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.db = db
        self.settings = settings
        self.gmail = gmail or GmailClient.from_settings(settings)
        self.discovery = discovery
        self.resume_engine = resume_engine
        self.pdf_exporter = pdf_exporter
        self.progress = progress or (lambda msg: None)
        self.sleep = sleep

    def _record(self, result: PipelineResult, step: StepResult) -> StepResult:
        result.steps.append(step)
        self.progress(step.line())
        log.info("Pipeline %s", step.line())
        return step

    # ------------------------------------------------------------------ main entry
    def run(self, candidate: str | None = None, discover: bool = True, tailor_limit: int = 50,
            draft_limit: int | None = None, engine: str | None = None, pdf: str | None = None,
            send_approved: bool = False, confirm_send: Callable[[int, int], bool] | None = None) -> PipelineResult:
        result = PipelineResult(started_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        rec = lambda *a, **k: self._record(result, StepResult(*a, **k))  # noqa: E731

        # 1. preflight ------------------------------------------------------------
        notes: list[str] = []
        outreach_blockers = self.settings.outreach_problems()
        if outreach_blockers:
            notes.append("drafting disabled until set: " + ", ".join(p.split(" ")[0] for p in outreach_blockers))
        gmail_ok = False
        try:
            self.gmail.ensure_ready()
            OutreachManager(self.db, self.settings, gmail=self.gmail)._verify_sender()
            gmail_ok = True
        except GmailNotConfigured:
            notes.append("Gmail not set up, drafts stay local (see `python main.py gmail status`)")
        except OutreachError as exc:
            notes.append(f"Gmail not usable, drafts stay local ({str(exc).splitlines()[0]})")
        if not self.settings.gemini_api_key:
            notes.append("no GEMINI_API_KEY, resumes use the basic engine")
        rec("preflight", "warning" if notes else "ok", "; ".join(notes) or "all integrations ready",
            {"gmail": gmail_ok, "drafting": not outreach_blockers})

        # 2. candidates --------------------------------------------------------------
        try:
            profiles = load_candidates(self.settings.candidates_file)
            sync_candidates_to_db(self.db, profiles, self.settings.project_root)
            missing = [f"{p.slug}: {', '.join(p.missing_resumes(self.settings.project_root))}"
                       for p in profiles if p.missing_resumes(self.settings.project_root)]
            active = self.db.list_candidates(active_only=True)
            if candidate:
                active = [c for c in active if c["slug"] == candidate]
                if not active:
                    raise ConfigError(f"No active candidate with slug {candidate!r}")
            if not active:
                # Keep going: replies, follow-ups and approved sends don't need active candidates.
                rec("candidates", "warning", "no active candidates; only reply sync, follow-ups and "
                                             "sending of approved emails will do anything")
            else:
                rec("candidates", "warning" if missing else "ok",
                    f"{len(active)} active" + (f"; missing resumes: {'; '.join(missing)}" if missing else ""))
        except ConfigError as exc:
            rec("candidates", "failed", str(exc).replace("\n", " "))
            return self._finish(result)          # nothing below can work without candidates

        # 3. discovery ---------------------------------------------------------------
        if not discover:
            rec("discovery", "skipped", "disabled for this run")
        elif not active:
            rec("discovery", "skipped", "no active candidates to search for")
        else:
            try:
                disc = self.discovery or JobDiscovery(self.db, self.settings)
                runs = disc.run(active)
                if not runs:
                    rec("discovery", "skipped", "no job APIs or feeds configured; add posts with `discover post`")
                else:
                    new = sum(r.created for r in runs)
                    errors = [e for r in runs for e in r.errors]
                    rec("discovery", "warning" if errors else "ok",
                        f"{new} new job(s) from {len(runs)} request(s)" + (f"; {len(errors)} error(s)" if errors else ""),
                        {"new_jobs": new})
            except DiscoveryError as exc:
                rec("discovery", "failed", str(exc))

        # 4. filter --------------------------------------------------------------------
        summary = JobFilter.from_settings(self.settings).run(self.db)
        rec("filter", "ok", f"{summary.processed} job(s) evaluated: {summary.relevant} relevant, "
                            f"{summary.rejected} rejected; new matches {dict(summary.matches) or 0}")

        # 5. tailor --------------------------------------------------------------------
        try:
            rc = ResumeCustomizer(self.db, self.settings, engine=self.resume_engine,
                                  **({"pdf_exporter": self.pdf_exporter} if self.pdf_exporter else {}))
            tailored = rc.tailor_matches(candidate, limit=tailor_limit, engine=engine, pdf=pdf)
            ok = sum(1 for _, r, _ in tailored if r)
            errs = [e for _, r, e in tailored if not r]
            status = "ok" if not errs else ("failed" if not ok else "warning")
            rec("tailor", status, f"{ok} resume(s) tailored" + (f"; {len(errs)} failed: {errs[0]}" if errs else ""),
                {"tailored": ok})
        except ResumeError as exc:
            rec("tailor", "failed", str(exc))

        # 6. replies ---------------------------------------------------------------------
        if not gmail_ok:
            rec("replies", "skipped", "Gmail not ready")
        else:
            try:
                s = ReplyDetector(self.db, self.settings, gmail=self.gmail).sync()
                rec("replies", "ok", f"{s.matched} new: replies {s.kinds['reply']}, opt-outs {s.kinds['opt_out']}, "
                                     f"auto-replies {s.kinds['auto_reply']}, bounces {s.kinds['bounce']}")
            except OutreachError as exc:
                rec("replies", "failed", str(exc).splitlines()[0])

        # 7. outreach drafts ------------------------------------------------------------
        if outreach_blockers:
            rec("outreach", "skipped", "set GMAIL_SENDER, SENDER_NAME and SENDER_POSTAL_ADDRESS in .env")
        else:
            try:
                outcomes = OutreachManager(self.db, self.settings, gmail=self.gmail, sleep=self.sleep) \
                    .create_drafts(candidate, limit=draft_limit, local_only=not gmail_ok)
                made = sum(1 for o in outcomes if o.outreach_id)
                skipped = len(outcomes) - made
                rec("outreach", "ok", f"{made} draft(s) created ({'Gmail' if gmail_ok else 'local .eml'})"
                                      + (f"; {skipped} skipped" if skipped else ""), {"drafted": made})
            except OutreachError as exc:
                rec("outreach", "failed", str(exc).splitlines()[0])

        # 8. follow-up drafts ------------------------------------------------------------
        if outreach_blockers:
            rec("followups", "skipped", "outreach settings missing")
        else:
            try:
                _, outcomes = FollowupManager(self.db, self.settings, gmail=self.gmail, sleep=self.sleep) \
                    .create_drafts(sync=False, local_only=not gmail_ok)
                made = sum(1 for o in outcomes if o.followup_id)
                rec("followups", "ok", f"{made} follow-up draft(s) created", {"drafted": made})
            except OutreachError as exc:
                rec("followups", "failed", str(exc).splitlines()[0])

        # 9. send (approved only) ------------------------------------------------------------
        if not send_approved:
            rec("send", "skipped", "nothing is sent unless you pass --send-approved")
        elif not gmail_ok:
            rec("send", "skipped", "Gmail not ready")
        else:
            om = OutreachManager(self.db, self.settings, gmail=self.gmail, sleep=self.sleep)
            fm = FollowupManager(self.db, self.settings, gmail=self.gmail, sleep=self.sleep)
            n_out = len(self.db.list_outreach(status="approved", limit=1000))
            n_fu = len(self.db.list_followups(status="approved", limit=1000))
            if not (n_out or n_fu):
                rec("send", "skipped", "no approved emails waiting")
            elif confirm_send is None or not confirm_send(n_out, n_fu):
                rec("send", "skipped", f"{n_out + n_fu} approved email(s) not sent (not confirmed)")
            else:
                try:
                    sent = om.send_approved()
                    _, fsent = fm.send_approved(sync=False)
                    ok = sum(1 for r in sent + fsent if r.status == "sent")
                    bad = sum(1 for r in sent + fsent if r.status == "failed")
                    rec("send", "warning" if bad else "ok", f"{ok} sent, {bad} failed")
                except OutreachError as exc:
                    rec("send", "failed", str(exc).splitlines()[0])

        # 10. summary ----------------------------------------------------------------------
        ov = Analytics(self.db, self.settings).overview(days=None, candidate=candidate)
        waiting = len(self.db.list_outreach(status="drafted", candidate=candidate, limit=1000)) + \
            len([f for f in self.db.list_followups(status="drafted", limit=1000)
                 if not candidate or f["candidate_slug"] == candidate])
        rate = f"{100 * ov.reply_rate:.1f}%" if ov.reply_rate is not None else "n/a"
        rec("summary", "ok", f"waiting for your approval: {waiting}; all time: sent {ov.emails_sent}, "
                             f"replies {ov.replies} (rate {rate}), follow-ups pending {ov.followups_pending}",
            {"waiting_for_approval": waiting})
        return self._finish(result)

    def _finish(self, result: PipelineResult) -> PipelineResult:
        result.finished_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self.db.log_activity("pipeline_run", details={s.name: s.status for s in result.steps})
        return result
