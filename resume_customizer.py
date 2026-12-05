"""AI-assisted resume customization that preserves formatting and never invents facts.

Pipeline for one candidate + job:

1. **Load** the candidate's resume. A PDF is converted to DOCX with ``pdf2docx``
   and normalized (bullets that the converter packed into one paragraph are
   split apart). The converted copy is cached under ``output/<slug>/_source``.
2. **Parse** the DOCX into blocks: header, summary, skills lines, experience
   role headers / bullets / environment lines, education, certifications.
   Only summary text, skills lines and experience bullets/descriptions are
   ever edited; names, contact details, employers, titles, dates, education
   and certifications are never sent for rewriting and never changed.
3. **Tailor** with an engine:
   * ``gemini`` - Google Gemini rewrites the editable blocks to emphasize the
     job's technologies, with a JSON schema for the response.
   * ``basic``  - no AI: reorders skills within each line and bullets within
     each role by relevance to the job. Wording is unchanged.
4. **Guard** every proposed change (:func:`validate_changes`): a change is
   rejected (the original text is kept) if it introduces a technology the
   resume does not show for that role, adds a number or metric that was not
   there, adds a certification claim, changes a skills line's items (only
   reordering is allowed) or changes length drastically.
5. **Write** accepted text back run-by-run so paragraph styles, fonts, sizes,
   colors, bold labels and numbering are preserved, save a new DOCX per job
   and optionally export a PDF through Microsoft Word.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import logging
import re
import time
import warnings
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from docx import Document
from docx.document import Document as DocxDocument
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from core.logging_setup import get_logger
from core.settings import Settings
from core.utils import utcnow_iso
from core.word_pdf import PdfExportError, docx_to_pdf, word_available
from database import Database
from job_filter import find_tech

log = get_logger("resume_customizer")


class ResumeError(Exception):
    """The resume could not be read, parsed or written."""


class AIError(ResumeError):
    """The AI provider failed or is misconfigured."""


# ============================================================================ constants
BULLET_GLYPHS = "•●▪■◦○➢➤►‣⁃∙·*–-"
_BULLET_RE = re.compile(r"^\s*([" + re.escape(BULLET_GLYPHS) + r"])\s+")
_ENV_RE = re.compile(r"^\s*(?:environment|tech(?:nologies|nology)?(?:\s+stack)?|tools(?:\s+used)?)\s*[:\-–]",
                     re.IGNORECASE)
SECTION_ALIASES: dict[str, list[str]] = {
    "summary": ["professional summary", "summary", "profile", "professional profile", "career summary",
                "objective", "career objective", "about me", "overview", "executive summary",
                "summary of qualifications", "professional overview"],
    "skills": ["technical skills", "skills", "core competencies", "technical expertise", "key skills",
               "technologies", "skills summary", "technical proficiencies", "tools and technologies",
               "technical summary", "skill set", "technical skill set"],
    "experience": ["professional experience", "experience", "work experience", "employment history",
                   "work history", "project experience", "projects", "relevant experience",
                   "career history", "professional projects", "employment"],
    "education": ["education", "academic background", "educational qualifications", "academics"],
    "certifications": ["certifications", "certification", "licenses and certifications", "certificates",
                       "awards", "achievements", "awards and certifications", "training",
                       "certifications and training"],
}
_ALIAS_LOOKUP = {alias: section for section, aliases in SECTION_ALIASES.items() for alias in aliases}
EDITABLE_KINDS = {"summary", "skills_line", "bullet", "description"}
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CERT_RE = re.compile(r"\b(?:certif\w*|licensed|accredited|chartered)\b", re.IGNORECASE)


# ============================================================================ structure
@dataclass
class Block:
    id: str
    kind: str              # header, heading, summary, skills_line, role_header, bullet, description, environment, text
    section: str           # header, summary, skills, experience, education, certifications, other
    text: str              # without the leading manual bullet glyph
    bullet: str = ""       # manual bullet prefix kept as-is, e.g. "• "
    role_index: int | None = None
    label: str = ""        # skills label ("Languages: " inline, or the label cell of a skills table)
    in_table: bool = False
    paragraph: Paragraph | None = field(default=None, repr=False, compare=False)


@dataclass
class ResumeStructure:
    path: Path
    source_format: str
    converted: bool
    blocks: list[Block]
    document: DocxDocument = field(repr=False)

    def by_id(self) -> dict[str, Block]:
        return {b.id: b for b in self.blocks}

    def of_kind(self, *kinds: str) -> list[Block]:
        return [b for b in self.blocks if b.kind in kinds]

    @property
    def full_text(self) -> str:
        return "\n".join(b.label + b.text for b in self.blocks)

    @property
    def sections(self) -> list[str]:
        return list(dict.fromkeys(b.section for b in self.blocks if b.kind == "heading"))

    def role_blocks(self, role_index: int) -> list[Block]:
        return [b for b in self.blocks if b.role_index == role_index]

    def role_header(self, role_index: int) -> str:
        return " | ".join(b.text for b in self.role_blocks(role_index) if b.kind == "role_header")[:200]

    def resume_techs(self) -> set[str]:
        return set(find_tech(self.full_text))

    def role_techs(self, role_index: int) -> set[str]:
        return set(find_tech("\n".join(b.text for b in self.role_blocks(role_index))))

    def summary(self) -> dict[str, Any]:
        kinds = Counter(b.kind for b in self.blocks)
        return {
            "file": str(self.path), "format": self.source_format, "converted_from_pdf": self.converted,
            "sections": self.sections, "roles": len({b.role_index for b in self.blocks if b.role_index is not None}),
            "summary_paragraphs": kinds["summary"], "skills_lines": kinds["skills_line"],
            "bullets": kinds["bullet"] + kinds["description"], "technologies": sorted(self.resume_techs()),
        }


def _heading_section(text: str) -> str | None:
    norm = re.sub(r"\s+", " ", re.sub(r"[^a-z& ]", " ", text.lower().replace("&", " and "))).strip()
    return _ALIAS_LOOKUP.get(norm)


def _is_list_paragraph(p: Paragraph) -> bool:
    p_pr = p._p.pPr
    if p_pr is not None and p_pr.numPr is not None:
        return True
    style = (p.style.name if p.style is not None else "") or ""
    return "list" in style.lower()


def _looks_like_other_heading(p: Paragraph, text: str) -> bool:
    """A heading for a section we do not edit (e.g. 'LANGUAGES', 'VOLUNTEER WORK').

    Heading-styled, or a short all-caps, all-bold line without digits or commas, so an
    all-caps employer line such as 'ACME CORP, DALLAS TX  2019-2021' is not mistaken for one.
    """
    if len(text) > 40 or len(text.split()) > 4 or _BULLET_RE.match(text):
        return False
    style = (p.style.name if p.style is not None else "") or ""
    if style.lower().startswith("heading"):
        return True
    letters = re.sub(r"[^A-Za-z]", "", text)
    runs = [r for r in p.runs if r.text.strip()]
    all_bold = bool(runs) and all(r.bold for r in runs)
    return len(letters) >= 4 and letters.isupper() and all_bold and not re.search(r"[\d,]", text)


def _iter_body(doc: DocxDocument):
    """Yield (paragraph, in_table, table_label) in document order, including table cells."""
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc), False, ""
        elif child.tag == qn("w:tbl"):
            seen: set[int] = set()
            for row in Table(child, doc).rows:
                cells = []
                for cell in row.cells:
                    if id(cell._tc) not in seen:
                        seen.add(id(cell._tc))
                        cells.append(cell)
                label = cells[0].text.strip() if len(cells) >= 2 else ""
                for ci, cell in enumerate(cells):
                    for p in cell.paragraphs:
                        yield p, True, (label if ci > 0 else "")


def parse_docx(doc: DocxDocument, path: Path, source_format: str = "docx",
               converted: bool = False) -> ResumeStructure:
    blocks: list[Block] = []
    section = "header"
    role_index = -1
    last_kind = None
    for i, (p, in_table, table_label) in enumerate(_iter_body(doc)):
        raw = p.text.replace(" ", " ")
        text = raw.strip()
        if not text:
            continue
        bid = f"b{i}"
        heading = _heading_section(text.rstrip(":"))
        if heading and not in_table:
            section = heading
            blocks.append(Block(bid, "heading", section, text, paragraph=p))
            last_kind = "heading"
            continue
        if not in_table and section != "header" and _looks_like_other_heading(p, text):
            section = "other"
            blocks.append(Block(bid, "heading", section, text, paragraph=p))
            last_kind = "heading"
            continue

        m = _BULLET_RE.match(raw)
        bullet = raw[: m.end()].lstrip() if m else ""
        body = raw[m.end():].strip() if m else text
        is_bullet = bool(m) or _is_list_paragraph(p)

        if section == "summary":
            kind = "summary"
        elif section == "skills":
            if in_table and not table_label:
                kind = "text"           # the label cell itself
            else:
                kind = "skills_line"
        elif section == "experience":
            if _ENV_RE.match(body):
                kind = "environment"
            elif is_bullet:
                kind = "bullet"
            elif len(body) >= 100 and body.rstrip().endswith("."):
                kind = "description"
            else:
                kind = "role_header"
                if last_kind not in ("role_header",):
                    role_index += 1
        elif section == "header":
            kind = "header"
        else:
            kind = "text"

        label = ""
        if kind == "skills_line":
            if in_table:
                label = table_label
            else:
                lm = re.match(r"^([^:]{1,40}:\s*)", body)
                if lm:
                    label, body = lm.group(1), body[lm.end():]
        blocks.append(Block(
            bid, kind, section, body, bullet=bullet,
            role_index=role_index if section == "experience" and role_index >= 0 else None,
            label=label, in_table=in_table, paragraph=p,
        ))
        last_kind = kind
    return ResumeStructure(path, source_format, converted, blocks, doc)


# ============================================================================ loading
def _split_packed_bullets(doc: DocxDocument) -> int:
    """pdf2docx often puts several bullet lines in one paragraph, one run per line.
    Split such paragraphs so every bullet is its own paragraph (same properties)."""
    splits = 0
    for p in list(doc.paragraphs):
        runs = p._p.findall(qn("w:r"))
        starts = [i for i, r in enumerate(runs) if _BULLET_RE.match("".join(t.text or "" for t in r.iter(qn("w:t"))))]
        if len(starts) < 2 or starts[0] != 0:
            continue
        groups = [runs[s:e] for s, e in zip(starts, starts[1:] + [len(runs)])]
        anchor = p._p
        for group in groups[1:]:
            new_p = copy.deepcopy(p._p)
            for r in new_p.findall(qn("w:r")):
                new_p.remove(r)
            # These were lines inside one paragraph: no extra space above them.
            spacing = new_p.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
            if spacing is not None and spacing.get(qn("w:before")):
                spacing.set(qn("w:before"), "0")
            for r in group:
                p._p.remove(r)
                new_p.append(r)
            anchor.addnext(new_p)
            anchor = new_p
            splits += 1
    return splits


def _join_line_runs(doc: DocxDocument) -> None:
    """Converted runs are visual lines; make sure words at line joins stay separated."""
    for p in doc.paragraphs:
        texts = [t for r in p._p.findall(qn("w:r")) for t in r.findall(qn("w:t"))]
        for a, b in zip(texts, texts[1:]):
            if a.text and b.text and not a.text[-1].isspace() and not b.text[0].isspace() \
                    and a.text[-1] not in "-/(" and not _BULLET_RE.match(b.text):
                a.text += " "
                a.set(qn("xml:space"), "preserve")


# PDF font names (base-14 and common Linux substitutes) -> fonts installed with Windows/Office.
_FONT_MAP = [
    (re.compile(r"helvetica|nimbus\s*sans|liberation\s*sans|arimo|arial", re.I), "Arial"),
    (re.compile(r"times|nimbus\s*rom|liberation\s*serif|tinos", re.I), "Times New Roman"),
    (re.compile(r"courier|nimbus\s*mono|liberation\s*mono|cousine", re.I), "Courier New"),
    (re.compile(r"calibri|carlito", re.I), "Calibri"),
    (re.compile(r"cambria|caladea", re.I), "Cambria"),
    (re.compile(r"georgia", re.I), "Georgia"),
    (re.compile(r"garamond", re.I), "Garamond"),
    (re.compile(r"verdana|dejavu\s*sans", re.I), "Verdana"),
    (re.compile(r"tahoma", re.I), "Tahoma"),
]


def _normalize_fonts(doc: DocxDocument) -> int:
    """Replace PDF-internal font names (e.g. 'Nimbus Sans Regular', 'ABCDEF+Helvetica-Bold')
    with installed font families so Word does not substitute an unrelated font."""
    changed = 0
    attrs = [qn("w:ascii"), qn("w:hAnsi"), qn("w:eastAsia"), qn("w:cs")]
    for rfonts in doc.element.iter(qn("w:rFonts")):
        for attr in attrs:
            name = rfonts.get(attr)
            if not name:
                continue
            for rx, family in _FONT_MAP:
                if rx.search(name):
                    if name != family:
                        rfonts.set(attr, family)
                        changed += 1
                    break
    return changed


def convert_pdf(pdf_path: Path, cache_dir: Path) -> Path:
    """Convert a PDF resume to DOCX with pdf2docx (cached until the PDF changes)."""
    out = cache_dir / (pdf_path.stem + ".docx")
    if out.is_file() and out.stat().st_mtime >= pdf_path.stat().st_mtime:
        return out
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)   # pdf2docx imports the deprecated `fitz` alias
            from pdf2docx import Converter
    except ImportError as exc:
        raise ResumeError("pdf2docx is required to customize PDF resumes: pip install pdf2docx") from exc
    cache_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.WARNING)            # pdf2docx logs every page at INFO
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cv = Converter(str(pdf_path))
            try:
                cv.convert(str(out))
            finally:
                cv.close()
    except Exception as exc:  # pdf2docx raises many exception types
        raise ResumeError(f"Could not convert {pdf_path.name} to DOCX: {exc}") from exc
    finally:
        root.setLevel(old_level)
    doc = Document(str(out))
    n = _split_packed_bullets(doc)
    _join_line_runs(doc)
    fonts = _normalize_fonts(doc)
    doc.save(str(out))
    log.info("Converted %s to DOCX (%d packed bullets split, %d font names mapped)", pdf_path.name, n, fonts)
    return out


def load_resume(path: Path, cache_dir: Path) -> ResumeStructure:
    if not path.is_file():
        raise ResumeError(f"Resume not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        docx_path, converted = convert_pdf(path, cache_dir), True
    elif suffix == ".docx":
        docx_path, converted = path, False
    else:
        raise ResumeError(f"Unsupported resume format {suffix}; use .docx or .pdf")
    try:
        doc = Document(str(docx_path))
    except Exception as exc:
        raise ResumeError(f"Cannot open {docx_path.name}: {exc}") from exc
    structure = parse_docx(doc, path, suffix.lstrip("."), converted)
    if not structure.of_kind(*EDITABLE_KINDS):
        raise ResumeError(
            f"No summary, skills or experience sections were recognized in {path.name}. "
            f"Run `python main.py resume parse <slug>` to inspect how it was read.")
    return structure


def extract_text(path: Path) -> str:
    """Plain text of a DOCX or PDF resume (PyMuPDF, falling back to pypdf)."""
    suffix = path.suffix.lower()
    if suffix == ".docx":
        doc = Document(str(path))
        return "\n".join(p.text for p, _, _ in _iter_body(doc) if p.text.strip())
    if suffix == ".pdf":
        try:
            import pymupdf

            with pymupdf.open(path) as pdf:
                return "\n".join(page.get_text() for page in pdf)
        except Exception as exc:  # fall back to pypdf
            log.warning("PyMuPDF failed on %s (%s); trying pypdf", path.name, exc)
            from pypdf import PdfReader

            return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    raise ResumeError(f"Unsupported resume format {suffix}")


# ============================================================================ guardrails
@dataclass
class Rejection:
    block_id: str
    reason: str
    proposed: str


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUMBER_RE.findall(text)}


def _split_items(text: str) -> tuple[list[str], str]:
    for sep in (";", "|", "•", ","):
        if sep in text:
            return [x.strip() for x in text.split(sep) if x.strip()], sep
    return [text.strip()], ","


def validate_changes(structure: ResumeStructure, proposed: dict[str, str]
                     ) -> tuple[dict[str, str], list[Rejection]]:
    """Accept only truthful, format-safe changes. Returns (accepted, rejected)."""
    blocks = structure.by_id()
    resume_techs = structure.resume_techs()
    summary_numbers = set().union(*(_numbers(b.text) for b in structure.of_kind("summary"))) \
        if structure.of_kind("summary") else set()
    accepted: dict[str, str] = {}
    rejected: list[Rejection] = []

    for bid, new in proposed.items():
        block = blocks.get(bid)
        if block is None or block.kind not in EDITABLE_KINDS:
            rejected.append(Rejection(bid, "not an editable block", new))
            continue
        new = re.sub(r"\s+", " ", (new or "")).strip()
        new = _BULLET_RE.sub("", new) if block.bullet else new
        old = block.text
        if new == old:
            continue
        if not new:
            rejected.append(Rejection(bid, "empty text", new))
            continue

        if block.kind == "skills_line":
            if new.startswith(block.label.strip()) and block.label.strip():
                new = new[len(block.label.strip()):].lstrip(": ").strip()
            old_items, _ = _split_items(old)
            new_items, _ = _split_items(new)
            if Counter(i.lower() for i in old_items) != Counter(i.lower() for i in new_items):
                added = sorted(set(map(str.lower, new_items)) - set(map(str.lower, old_items)))
                removed = sorted(set(map(str.lower, old_items)) - set(map(str.lower, new_items)))
                rejected.append(Rejection(bid, f"skills may only be reordered (added {added}, removed {removed})", new))
                continue
            accepted[bid] = new
            continue

        # Pure reordering of original sentences within the same role/section is always safe.
        siblings = [b.text for b in structure.blocks
                    if b.kind == block.kind and b.section == block.section and b.role_index == block.role_index]
        if new in siblings:
            accepted[bid] = new
            continue

        if block.section == "experience" and block.role_index is not None:
            allowed_techs = structure.role_techs(block.role_index)
            allowed_numbers = _numbers(old)
            scope = "this role"
        else:
            allowed_techs = resume_techs
            allowed_numbers = summary_numbers | _numbers(old)
            scope = "the resume"
        introduced = sorted(set(find_tech(new)) - allowed_techs)
        if introduced:
            rejected.append(Rejection(bid, f"introduces {', '.join(introduced)} not shown in {scope}", new))
            continue
        new_numbers = sorted(_numbers(new) - allowed_numbers)
        if new_numbers:
            rejected.append(Rejection(bid, f"adds numbers/metrics not in the original ({', '.join(new_numbers)})", new))
            continue
        if _CERT_RE.search(new) and not _CERT_RE.search(old):
            rejected.append(Rejection(bid, "adds a certification/licensing claim", new))
            continue
        if not (0.5 * len(old) - 10 <= len(new) <= 1.6 * len(old) + 40):
            rejected.append(Rejection(bid, f"length changed too much ({len(old)} -> {len(new)} chars)", new))
            continue
        accepted[bid] = new
    return accepted, rejected


# ============================================================================ engines
@dataclass
class JobContext:
    title: str
    company: str
    description: str
    techs: list[str]               # technologies in the JD, in order of appearance

    @classmethod
    def from_job(cls, job: dict[str, Any]) -> "JobContext":
        text = f"{job.get('title') or ''}\n{job.get('description') or ''}"
        return cls(job.get("title") or "", job.get("company") or "", job.get("description") or "", find_tech(text))


class TailorEngine(Protocol):
    name: str
    model: str | None

    def propose(self, structure: ResumeStructure, job: JobContext, candidate: dict[str, Any]
                ) -> tuple[dict[str, str], str]: ...


def _relevance(text: str, job: JobContext) -> float:
    found = set(find_tech(text))
    n = len(job.techs)
    # Earlier JD technologies weigh more.
    return sum((n - i) / n for i, t in enumerate(job.techs) if t in found) if n else 0.0


class BasicEngine:
    """Deterministic, offline tailoring: reorders, never rewords."""

    name = "basic"
    model = None

    def propose(self, structure: ResumeStructure, job: JobContext, candidate: dict[str, Any]
                ) -> tuple[dict[str, str], str]:
        proposed: dict[str, str] = {}
        for b in structure.of_kind("skills_line"):
            items, sep = _split_items(b.text)
            ranked = sorted(items, key=lambda it: -_relevance(it, job))   # stable: ties keep order
            if ranked != items:
                joiner = {",": ", ", ";": "; ", "|": " | ", "•": " • "}[sep]
                proposed[b.id] = joiner.join(ranked)
        groups: dict[tuple, list[Block]] = {}
        for b in structure.blocks:
            if b.kind in ("bullet", "summary") and (b.kind == "bullet" or b.bullet or _is_list_paragraph(b.paragraph)):
                groups.setdefault((b.kind, b.role_index), []).append(b)
        for group in groups.values():
            ranked = sorted(group, key=lambda b: -_relevance(b.text, job))
            for slot, src in zip(group, ranked):
                if slot.text != src.text:
                    proposed[slot.id] = src.text
        return proposed, "Reordered skills and bullets by relevance to the job (no rewording)."


SYSTEM_PROMPT = """You tailor resumes for US Corp-to-Corp (C2C) contract roles.
Rewrite the provided resume text so the candidate's REAL experience that is relevant to the job stands out.

Hard rules - violations are discarded automatically:
1. Truthfulness: never add a technology, tool, skill, employer, project, certification, degree, title, date,
   number or metric that is not already in the item (for experience bullets: in the same role's text).
   Technologies the job wants but the candidate does not show must NOT be added anywhere.
2. Keep every number exactly as written. Do not invent percentages, counts or durations.
3. Experience bullets: rephrase to lead with the most job-relevant technologies and outcomes that the bullet
   or its role already mentions. Keep it one sentence, similar length (+/-30%), past tense for past roles.
4. Summary: emphasize the parts of the candidate's real background that match the job. Same length or shorter.
5. Skills lines: only REORDER the comma-separated items so job-relevant ones come first. Same items, same spelling.
6. Plain text only: no markdown, no bullet characters, no labels you were not given.
7. Return every id you were given exactly once, unchanged if no truthful improvement is possible."""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "rewritten_summary": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "text": {"type": "string"}}, "required": ["id", "text"]}},
        "rewritten_paragraphs": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "text": {"type": "string"}}, "required": ["id", "text"]}},
        "rewritten_skills": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "text": {"type": "string"}}, "required": ["id", "text"]}},
        "notes": {"type": "string"},
    },
    "required": ["rewritten_summary", "rewritten_paragraphs", "rewritten_skills"],
}


class GeminiClient:
    """Thin wrapper over google-genai with retries and clear errors."""

    RETRY_CODES = {408, 429, 500, 502, 503, 504}

    def __init__(self, api_key: str, model: str, timeout_s: int = 120, max_retries: int = 3,
                 client: Any = None, sleep: Callable[[float], None] = time.sleep):
        if not api_key and client is None:
            raise AIError("GEMINI_API_KEY is not set. Add it to .env or use --engine basic.")
        self.model = model
        self.max_retries = max_retries
        self.sleep = sleep
        if client is None:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_s * 1000))
        self.client = client

    def generate_json(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            system_instruction=system, temperature=0.2, response_mime_type="application/json",
            response_json_schema=schema,
        )
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.client.models.generate_content(model=self.model, contents=prompt, config=config)
                text = resp.text or ""
                return json.loads(text)
            except errors.APIError as exc:
                code = getattr(exc, "code", None)
                if code == 404:
                    raise AIError(f"Gemini model {self.model!r} was not found. Run `python main.py resume models` "
                                  "and set GEMINI_MODEL to one of the listed models.") from exc
                if code in (400, 401, 403) and "API key" in str(exc):
                    raise AIError("Gemini rejected the API key (check GEMINI_API_KEY).") from exc
                if code not in self.RETRY_CODES:
                    raise AIError(f"Gemini request failed ({code}): {exc}") from exc
                last = exc
            except json.JSONDecodeError as exc:
                last = exc
                log.warning("Gemini returned invalid JSON (attempt %d)", attempt + 1)
            if attempt < self.max_retries:
                self.sleep(min(2 ** attempt * 2, 30))
        raise AIError(f"Gemini failed after {self.max_retries + 1} attempts: {last}")

    def list_models(self) -> list[str]:
        names = []
        for m in self.client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if not actions or "generateContent" in actions:
                names.append(m.name.removeprefix("models/"))
        return sorted(names)


class GeminiEngine:
    name = "gemini"

    def __init__(self, client: GeminiClient, max_items: int = 120):
        self.client = client
        self.model = client.model
        self.max_items = max_items

    def build_payload(self, structure: ResumeStructure, job: JobContext,
                      candidate: dict[str, Any]) -> dict[str, Any]:
        resume_techs = structure.resume_techs()
        bullets = structure.of_kind("bullet", "description")[: self.max_items]
        return {
            "job": {"title": job.title, "company": job.company, "description": job.description[:6000]},
            "job_technologies_the_candidate_has": [t for t in job.techs if t in resume_techs],
            "job_technologies_NOT_on_resume_do_not_add": [t for t in job.techs if t not in resume_techs],
            "candidate": {"name": candidate.get("name"), "primary_role": candidate.get("primary_role")},
            "summary": [{"id": b.id, "text": b.text} for b in structure.of_kind("summary")],
            "experience": [{"id": b.id, "role": structure.role_header(b.role_index) if b.role_index is not None else "",
                            "role_technologies": sorted(structure.role_techs(b.role_index)) if b.role_index is not None else [],
                            "text": b.text} for b in bullets],
            "skills": [{"id": b.id, "label": b.label.strip(), "text": b.text} for b in structure.of_kind("skills_line")],
        }

    def propose(self, structure: ResumeStructure, job: JobContext, candidate: dict[str, Any]
                ) -> tuple[dict[str, str], str]:
        payload = self.build_payload(structure, job, candidate)
        prompt = ("Tailor this resume content to the job. Input JSON:\n"
                  + json.dumps(payload, ensure_ascii=False, indent=1)
                  + "\n\nReturn JSON with rewritten_summary (summary ids), rewritten_paragraphs (experience ids) "
                    "and rewritten_skills (skills ids).")
        data = self.client.generate_json(SYSTEM_PROMPT, prompt, RESPONSE_SCHEMA)
        proposed: dict[str, str] = {}
        for key in ("rewritten_summary", "rewritten_paragraphs", "rewritten_skills"):
            for item in data.get(key) or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("text"), str):
                    proposed[item["id"]] = item["text"]
        return proposed, str(data.get("notes") or "")


# ============================================================================ writer
_TEXT_CHILDREN = (qn("w:t"), qn("w:tab"), qn("w:br"), qn("w:cr"))


def _run_text(r) -> str:
    return "".join(t.text or "" for t in r.findall(qn("w:t")))


def _set_run_text(r, text: str) -> None:
    for child in list(r):
        if child.tag in _TEXT_CHILDREN:
            r.remove(child)
    if text:
        t = r.makeelement(qn("w:t"), {})
        t.text = text
        t.set(qn("xml:space"), "preserve")
        r.append(t)


def set_paragraph_text(p: Paragraph, text: str, keep_prefix: str = "") -> None:
    """Replace a paragraph's text, keeping its paragraph properties and the dominant run formatting.

    ``keep_prefix`` (e.g. a bold "Languages: " label or a manual "• ") is preserved
    in its original runs when it ends exactly on a run boundary.
    """
    runs = [r for r in p._p.iter(qn("w:r")) if r.find(qn("w:t")) is not None]
    if not runs:
        p.add_run(keep_prefix + text)
        return
    prefix_runs: list = []
    if keep_prefix:
        want = keep_prefix.rstrip()
        acc = ""
        for r in runs:
            if len(acc.rstrip()) >= len(want):
                break
            acc += _run_text(r)
            prefix_runs.append(r)
        if acc.strip() != want.strip():
            prefix_runs = []                # prefix shares a run with body text
    body_runs = [r for r in runs if r not in prefix_runs]
    if not body_runs:                      # paragraph held only the prefix; append a run in its style
        body_runs = [copy.deepcopy(runs[-1])]
        runs[-1].addnext(body_runs[0])
    target = max(body_runs, key=lambda r: len(_run_text(r)))
    for r in body_runs:
        _set_run_text(r, "")
    if prefix_runs:
        prefix_text = "".join(_run_text(r) for r in prefix_runs)
        _set_run_text(target, text if prefix_text.endswith((" ", "\t")) else " " + text)
    else:
        _set_run_text(target, keep_prefix + text)


def _clear_fixed_right_indent(p: Paragraph) -> None:
    p_pr = p._p.pPr
    ind = p_pr.find(qn("w:ind")) if p_pr is not None else None
    if ind is not None and ind.get(qn("w:right")):
        ind.set(qn("w:right"), "0")


def apply_changes(structure: ResumeStructure, accepted: dict[str, str]) -> None:
    blocks = structure.by_id()
    for bid, text in accepted.items():
        b = blocks[bid]
        prefix = b.bullet or (b.label if (b.kind == "skills_line" and not b.in_table) else "")
        set_paragraph_text(b.paragraph, text, keep_prefix=prefix)
        if structure.converted:
            _clear_fixed_right_indent(b.paragraph)
        b.text = text


# ============================================================================ orchestration
@dataclass
class TailorResult:
    candidate_slug: str
    job_id: int
    engine: str
    model: str | None
    docx_path: Path
    pdf_path: Path | None
    changed: int
    rejected: list[Rejection]
    emphasized: list[str]
    gaps: list[str]
    notes: str = ""
    pdf_note: str = ""

    def report(self) -> dict[str, Any]:
        return {
            "engine": self.engine, "model": self.model, "changed_blocks": self.changed,
            "rejected": [{"block": r.block_id, "reason": r.reason, "proposed": r.proposed[:300]} for r in self.rejected],
            "emphasized": self.emphasized, "gaps_not_added": self.gaps, "notes": self.notes,
            "pdf_note": self.pdf_note,
        }


def _safe(s: str, limit: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")[:limit] or "x"


class ResumeCustomizer:
    def __init__(self, db: Database, settings: Settings, engine: TailorEngine | None = None,
                 pdf_exporter: Callable[[Path, Path, Path], Path] | None = None):
        self.db = db
        self.settings = settings
        self._engine = engine
        self.pdf_exporter = pdf_exporter or docx_to_pdf

    # ---- engine selection ------------------------------------------------------
    def engine(self, choice: str | None = None) -> TailorEngine:
        if self._engine is not None:
            return self._engine
        choice = (choice or self.settings.resume_engine).lower()
        if choice == "auto":
            choice = "gemini" if self.settings.gemini_api_key else "basic"
        if choice == "basic":
            return BasicEngine()
        if choice == "gemini":
            client = GeminiClient(self.settings.gemini_api_key, self.settings.gemini_model,
                                  timeout_s=self.settings.gemini_timeout_seconds)
            return GeminiEngine(client, max_items=self.settings.max_ai_items)
        raise ResumeError(f"Unknown engine {choice!r}; use auto, gemini or basic")

    # ---- paths -------------------------------------------------------------------
    def candidate_dir(self, slug: str) -> Path:
        return self.settings.output_dir / slug

    def resolve_resume(self, candidate: dict[str, Any], override: str | None = None) -> Path:
        rel = override or next((r["path"] for r in candidate.get("resumes", []) if r["is_primary"]), None) \
            or (candidate["resumes"][0]["path"] if candidate.get("resumes") else None)
        if not rel:
            raise ResumeError(f"Candidate {candidate['slug']} has no resume. Run "
                              f"`python main.py candidates add-resume {candidate['slug']} <file>`.")
        p = Path(rel)
        return p if p.is_absolute() else self.settings.project_root / p

    def load(self, candidate: dict[str, Any], override: str | None = None) -> ResumeStructure:
        path = self.resolve_resume(candidate, override)
        return load_resume(path, self.candidate_dir(candidate["slug"]) / "_source")

    # ---- main entry point ---------------------------------------------------------------
    def tailor(self, candidate_slug: str, job_id: int, engine: str | None = None, pdf: str | None = None,
               force: bool = False, resume_override: str | None = None) -> TailorResult:
        candidate = self.db.get_candidate(candidate_slug)
        if not candidate:
            raise ResumeError(f"No candidate with slug {candidate_slug!r}")
        job = self.db.get_job(job_id)
        if not job:
            raise ResumeError(f"No job with id {job_id}")
        existing = self.db.get_tailored_resume(candidate["id"], job_id)
        if existing and not force and Path(existing["output_path"]).is_file():
            raise ResumeError(f"Already tailored: {existing['output_path']} (use --force to regenerate)")

        structure = self.load(candidate, resume_override)
        ctx = JobContext.from_job(job)
        eng = self.engine(engine)
        proposed, notes = eng.propose(structure, ctx, candidate)
        accepted, rejected = validate_changes(structure, proposed)
        for r in rejected:
            log.warning("Rejected change to %s for %s/job %s: %s", r.block_id, candidate_slug, job_id, r.reason)
        apply_changes(structure, accepted)

        out_dir = self.candidate_dir(candidate_slug)
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{_safe(candidate['name'])}_Resume_job{job_id}_{_safe(job.get('company') or job['title'], 30)}"
        docx_path = out_dir / f"{stem}.docx"
        try:
            structure.document.save(str(docx_path))
        except PermissionError as exc:
            raise ResumeError(f"Cannot write {docx_path.name}; is it open in Word?") from exc

        pdf_path, pdf_note = self._export_pdf(docx_path, pdf or self.settings.resume_pdf_export)
        resume_techs = structure.resume_techs()
        result = TailorResult(
            candidate_slug=candidate_slug, job_id=job_id, engine=eng.name, model=eng.model,
            docx_path=docx_path, pdf_path=pdf_path, changed=len(accepted), rejected=rejected,
            emphasized=[t for t in ctx.techs if t in resume_techs],
            gaps=[t for t in ctx.techs if t not in resume_techs], notes=notes, pdf_note=pdf_note,
        )
        self.db.save_tailored_resume(candidate["id"], job_id, str(structure.path), str(docx_path),
                                     str(pdf_path) if pdf_path else None, eng.name, eng.model, result.report())
        return result

    def _export_pdf(self, docx_path: Path, mode: str) -> tuple[Path | None, str]:
        mode = (mode or "auto").lower()
        if mode == "never":
            return None, "PDF export disabled"
        if mode == "auto" and self.pdf_exporter is docx_to_pdf and not word_available():
            return None, "Microsoft Word not found; DOCX only"
        try:
            return self.pdf_exporter(docx_path, docx_path.with_suffix(".pdf"),
                                     self.settings.output_dir / ".word_com.lock"), ""
        except PdfExportError as exc:
            if mode == "always":
                raise ResumeError(str(exc)) from exc
            log.warning("PDF export failed: %s", exc)
            return None, f"PDF export failed: {exc}"

    def tailor_matches(self, candidate_slug: str | None = None, limit: int = 10, engine: str | None = None,
                       pdf: str | None = None) -> list[tuple[dict[str, Any], TailorResult | None, str]]:
        """Tailor resumes for matched jobs that do not have one yet. Returns (match, result, error)."""
        out = []
        matches = [m for m in self.db.list_matches(candidate=candidate_slug, status="matched", limit=1000)
                   if m.get("candidate_active", 1)][:limit]
        for m in matches:
            try:
                out.append((m, self.tailor(m["candidate_slug"], m["job_id"], engine=engine, pdf=pdf), ""))
            except ResumeError as exc:
                out.append((m, None, str(exc)))
                if isinstance(exc, AIError):
                    break                       # configuration problem: stop instead of failing every job
        return out
