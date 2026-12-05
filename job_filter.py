"""Job relevance filtering and candidate matching.

Two stages:

1. **Job-level assessment** (:meth:`JobFilter.assess_job`), independent of candidates:
   * bench-marketing / hotlist posts are rejected (negated mentions like
     "no bench sales please" are ignored);
   * C2C status is classified as yes / no / not stated; explicit W2-only,
     full-time-only or "no C2C" requirements are rejected;
   * US location is decided from the location field, then the text; clearly
     non-US postings are rejected.

2. **Candidate matching** (:meth:`JobFilter.match_candidate`) for every active candidate:
   * the job title's domain (QA, DevOps, Salesforce, frontend, data...) must be
     compatible with one of the candidate's target roles;
   * the candidate's own exclusion keywords must not appear;
   * a 0-100 score combines skill coverage, number of matched skills and
     title/role similarity. Matches below ``MIN_MATCH_SCORE`` are rejected.

A job is ``relevant`` when it passes stage 1 and matches at least one active
candidate; otherwise it is ``rejected`` with the reasons recorded.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

from client_config import (
    BENCH_MARKETING_PHRASES,
    C2C_INDICATORS,
    NON_C2C_PHRASES,
    PERMANENT_ROLE_PHRASES,
)
from core.logging_setup import get_logger
from core.settings import Settings
from database import Database
from job_discovery import US_STATES

log = get_logger("job_filter")


# ============================================================================ phrase helpers
def phrase_regex(phrases: Iterable[str]) -> re.Pattern[str]:
    """Compile plain phrases into one case-insensitive, boundary-aware regex.

    Spaces/hyphens in a phrase match any run of spaces or hyphens (or none),
    and a plural "s" is optional at the end.
    """
    parts = []
    for p in sorted({p.strip().lower() for p in phrases if p.strip()}, key=len, reverse=True):
        words = [re.escape(w) for w in re.split(r"[\s\-]+", p)]
        parts.append(r"[\s\-]*".join(words) + (r"s?" if p[-1].isalpha() else ""))
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(parts) + r")(?![a-z0-9])", re.IGNORECASE)


_BENCH_RE = phrase_regex(BENCH_MARKETING_PHRASES)
_NON_C2C_RE = phrase_regex(NON_C2C_PHRASES)
_PERMANENT_RE = phrase_regex(PERMANENT_ROLE_PHRASES)
_C2C_RE = phrase_regex(C2C_INDICATORS + ["corp-to-corp"])
_NEGATED_BENCH_RE = re.compile(
    r"\b(?:no|not|without|avoid|strictly\s+no|please\s+no|don'?t\s+(?:send|share))\s+(?:any\s+)?"
    r"(?:bench\w*(?:[\s\-]+(?:sales|marketing|marketers?|profiles?|resumes?|consultants?))?|hot[\s\-]*lists?)",
    re.IGNORECASE,
)
_FULLTIME_TYPE_RE = re.compile(r"full[\s_\-]?time|permanent", re.IGNORECASE)
_CONTRACT_RE = re.compile(r"\bcontract\w*|\bc2h\b|\b1099\b|\bc2c\b", re.IGNORECASE)


# ============================================================================ location data
US_STATE_NAMES = [
    "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware",
    "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky",
    "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota", "Mississippi",
    "Missouri", "Montana", "Nebraska", "Nevada", "New Hampshire", "New Jersey", "New Mexico",
    "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania",
    "Rhode Island", "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah", "Vermont",
    "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming",
]
MAJOR_US_CITIES = [
    "New York City", "NYC", "Los Angeles", "Chicago", "Houston", "Phoenix", "Philadelphia",
    "San Antonio", "San Diego", "Dallas", "San Jose", "Austin", "Jacksonville", "Fort Worth",
    "Columbus", "Charlotte", "San Francisco", "Indianapolis", "Seattle", "Denver", "Boston",
    "Nashville", "Detroit", "Portland", "Las Vegas", "Atlanta", "Miami", "Minneapolis", "Tampa",
    "Raleigh", "Pittsburgh", "Cincinnati", "Cleveland", "St. Louis", "Kansas City", "Salt Lake City",
    "Irving", "Plano", "Frisco", "Jersey City", "Newark", "Princeton", "Richmond", "Reston",
    "Herndon", "McLean", "Baltimore", "Sunnyvale", "Mountain View", "Palo Alto", "Santa Clara",
    "Redmond", "Bellevue", "Alpharetta", "Durham", "Hartford", "Milwaukee", "Omaha", "Orlando",
    "Sacramento", "Scottsdale", "Tempe", "Chandler", "Bentonville", "Wilmington",
]
NON_US_INDICATORS = [
    "India", "Pune", "Noida", "Bangalore", "Bengaluru", "Hyderabad", "Chennai", "Mumbai", "Delhi",
    "New Delhi", "Gurgaon", "Gurugram", "Kolkata", "Ahmedabad", "Kochi", "Trivandrum", "Mohali",
    "Canada", "Toronto", "Ontario", "Vancouver", "Montreal", "Calgary", "Ottawa", "Mississauga",
    "United Kingdom", "UK", "London", "England", "Scotland", "Ireland", "Dublin", "Germany",
    "Berlin", "Munich", "Netherlands", "Amsterdam", "Poland", "Warsaw", "Spain", "France", "Paris",
    "Europe", "EMEA", "APAC", "LATAM", "Mexico", "Brazil", "Argentina", "Colombia", "Philippines",
    "Manila", "Australia", "Sydney", "Melbourne", "Singapore", "Malaysia", "Dubai", "UAE",
    "Saudi Arabia", "Qatar", "South Africa", "Nigeria", "Pakistan", "Karachi", "Lahore",
    "Sri Lanka", "Bangladesh", "Vietnam", "Japan", "China",
]

_CITY_STATE_RE = re.compile(
    r"\b[A-Z][a-zA-Z.]+(?:\s[A-Z][a-zA-Z.]+){0,2},\s*(?:" + "|".join(US_STATES) + r")\b")
_US_TERMS_RE = re.compile(
    r"\b(?:usa|u\.s\.a\.?|united\s+states|anywhere\s+in\s+(?:the\s+)?(?:us|u\.s\.)|"
    r"(?:in|across|within)\s+the\s+(?:us|u\.s\.)\b|us[\s\-]+(?:only|based|citizens?|remote)\b|"
    r"remote[\s,\-–(]+(?:us|u\.s\.)\b)|\(\s*us\s*\)",
    re.IGNORECASE,
)
_STATE_NAMES_RE = phrase_regex(US_STATE_NAMES)
_US_CITIES_RE = phrase_regex(MAJOR_US_CITIES)
_NON_US_RE = phrase_regex(NON_US_INDICATORS)


def _us_evidence(text: str) -> str | None:
    for regex in (_CITY_STATE_RE, _US_TERMS_RE, _US_CITIES_RE, _STATE_NAMES_RE):
        m = regex.search(text)
        if m:
            return m.group(0).strip()
    return None


def _non_us_evidence(text: str) -> str | None:
    # Remove US state names first so "New Mexico" does not count as Mexico.
    m = _NON_US_RE.search(_STATE_NAMES_RE.sub(" ", text))
    return m.group(0).strip() if m else None


# ============================================================================ role domains
_DOMAIN_PATTERNS: dict[str, str] = {
    "qa": r"qa|quality\s+(?:assurance|engineer\w*|analyst)|tester|testing|sdet|"
          r"test\s+(?:engineer|analyst|lead|automation|architect)|automation\s+(?:test\w*|qa)",
    "devops": r"devops|devsecops|sre|site\s+reliability|platform\s+engineer\w*|infrastructure|"
              r"cloud\s+(?:engineer|architect|ops|administrator)|release\s+engineer|build\s+engineer",
    "salesforce": r"salesforce|sfdc|apex|veeva",
    "servicenow": r"servicenow",
    "data_engineering": r"data\s+engineer\w*|etl|big\s+data|data\s+pipelines?|data\s+warehous\w*|"
                        r"databricks|snowflake|data\s+architect|informatica",
    "data_science": r"data\s+scien\w+|machine\s+learning|ml\s+engineer|ai\s+engineer|ai/ml|mlops|nlp|"
                    r"computer\s+vision|gen\s*ai|llm",
    "data_analytics": r"data\s+analyst|bi\s+developer|power\s+bi|tableau|business\s+intelligence",
    "frontend": r"frontend|ui\s+(?:developer|engineer)|react(?:\.?js)?(?!\s*native)|angular(?:js)?|"
                r"vue(?:\.?js)?|javascript\s+developer|web\s+developer",
    "fullstack": r"fullstack",
    "backend": r"backend|api\s+developer|server[\s\-]side",
    "java": r"java(?!\s*script)|j2ee|spring[\s\-]*boot",
    "dotnet": r"\.net|dotnet|c#|asp\.net",
    "python": r"python|django|flask",
    "node": r"node(?:\.?js)?",
    "golang": r"golang|go\s+(?:developer|engineer)",
    "mobile": r"android|ios|mobile|flutter|react\s+native|swift",
    "sap": r"sap|abap|s/4\s*hana|hana",
    "mainframe": r"mainframe|cobol|jcl",
    "security": r"security|cyber\w*|soc\s+analyst|iam|penetration",
    "network": r"network\s+(?:engineer|admin\w*|architect)|ccnp|ccie",
    "dba": r"dba|database\s+administrator|database\s+admin",
    "project_management": r"project\s+manager|program\s+manager|scrum\s+master|product\s+owner|"
                          r"product\s+manager|delivery\s+manager",
    "business_analysis": r"business\s+analyst|business\s+systems\s+analyst|ba",
}
_DOMAIN_RES = {d: re.compile(r"(?<![a-z0-9])(?:" + p + r")(?![a-z0-9])", re.IGNORECASE)
               for d, p in _DOMAIN_PATTERNS.items()}

# Domains that can serve each other (symmetric).
_COMPATIBLE = {
    frozenset(p) for p in [
        ("fullstack", "frontend"), ("fullstack", "backend"), ("fullstack", "java"),
        ("fullstack", "dotnet"), ("fullstack", "python"), ("fullstack", "node"),
        ("backend", "java"), ("backend", "dotnet"), ("backend", "python"), ("backend", "node"),
        ("backend", "golang"), ("frontend", "node"),
    ]
}


def _normalize_title(title: str) -> str:
    t = (title or "").lower()
    t = re.sub(r"front[\s\-]?end", "frontend", t)
    t = re.sub(r"back[\s\-]?end", "backend", t)
    t = re.sub(r"full[\s\-]?stack", "fullstack", t)
    return t


def title_domains(title: str) -> set[str]:
    t = _normalize_title(title)
    return {d for d, rx in _DOMAIN_RES.items() if rx.search(t)}


def domains_compatible(job_domains: set[str], candidate_domains: set[str]) -> bool:
    if not job_domains or not candidate_domains:
        return True
    if job_domains & candidate_domains:
        return True
    return any(frozenset((j, c)) in _COMPATIBLE for j in job_domains for c in candidate_domains)


_ROLE_STOPWORDS = {
    "senior", "sr", "jr", "junior", "lead", "principal", "staff", "mid", "level", "i", "ii", "iii",
    "iv", "the", "a", "an", "of", "and", "with", "for", "c2c", "remote", "hybrid", "onsite",
    "contract", "w2", "1099", "role", "position", "urgent", "consultant", "need", "hiring",
}
_ROLE_SYNONYMS = {"engineer": "developer", "dev": "developer", "programmer": "developer"}


def role_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9+#.]+", _normalize_title(text))
    return {_ROLE_SYNONYMS.get(w, w) for w in (w.strip(".") for w in words)
            if w and w not in _ROLE_STOPWORDS}


# ============================================================================ skills vocabulary
# canonical name -> regex alternatives (matched case-insensitively on word boundaries).
TECH_VOCABULARY: dict[str, str] = {
    "Java": r"java(?!\s*script)|j2ee|core\s+java",
    "Spring Boot": r"spring[\s\-]*boot",
    "Spring": r"spring(?![\s\-]*boot)(?:\s+(?:mvc|framework|cloud|security))?",
    "Hibernate": r"hibernate|jpa",
    "Microservices": r"micro[\s\-]?services?",
    "REST APIs": r"rest(?:ful)?\s+(?:apis?|services?|web\s+services?|endpoints?)|restful|rest\s*/\s*soap",
    "Kafka": r"(?:apache\s+)?kafka",
    "RabbitMQ": r"rabbitmq",
    "PostgreSQL": r"postgre(?:s|sql)",
    "MySQL": r"mysql",
    "Oracle": r"oracle(?:\s+db)?|pl/sql",
    "SQL Server": r"sql\s+server|mssql|t-sql",
    "MongoDB": r"mongo(?:db)?",
    "Cassandra": r"cassandra",
    "Redis": r"redis",
    "SQL": r"sql",
    "AWS": r"aws|amazon\s+web\s+services",
    "Azure": r"azure",
    "GCP": r"gcp|google\s+cloud",
    "Docker": r"docker|containers?",
    "Kubernetes": r"kubernetes|k8s|openshift",
    "Terraform": r"terraform",
    "Ansible": r"ansible",
    "Jenkins": r"jenkins",
    "CI/CD": r"ci\s*/\s*cd|cicd",
    "Git": r"git(?:hub|lab)?",
    "Linux": r"linux|unix",
    "Python": r"python",
    "Django": r"django",
    "Flask": r"flask",
    "FastAPI": r"fastapi",
    "Pandas": r"pandas",
    "PySpark": r"pyspark",
    "Apache Spark": r"(?:apache\s+)?spark(?:\s+sql)?",
    "Scala": r"scala",
    "Hadoop": r"hadoop|hdfs",
    "Hive": r"hive",
    "Airflow": r"(?:apache\s+)?airflow",
    "Snowflake": r"snowflake",
    "Databricks": r"databricks",
    "dbt": r"dbt",
    "AWS Glue": r"(?:aws\s+)?glue",
    "Redshift": r"redshift",
    "BigQuery": r"bigquery|big\s+query",
    "ETL": r"etl|elt",
    "Informatica": r"informatica",
    "Tableau": r"tableau",
    "Power BI": r"power\s*bi",
    "JavaScript": r"javascript|es6",
    "TypeScript": r"typescript",
    "React": r"react(?:\.?js)?(?!\s*native)",
    "Redux": r"redux(?:\s+toolkit)?",
    "Angular": r"angular(?:js)?",
    "Vue.js": r"vue(?:\.?js)?",
    "Next.js": r"next\.?js",
    "Node.js": r"node\.?js|node(?=\s+(?:developer|engineer|backend|server))",
    "HTML": r"html5?",
    "CSS": r"css3?|scss|sass|tailwind",
    "GraphQL": r"graphql",
    "Jest": r"jest",
    "Selenium": r"selenium",
    "Cucumber": r"cucumber|bdd",
    ".NET": r"\.net(?:\s+core)?|dotnet|asp\.net",
    "C#": r"c#|c\s+sharp",
    "Go": r"golang|go(?=\s+(?:developer|engineer|programming|lang))",
    "Kotlin": r"kotlin",
    "Swift": r"swift",
    "Android": r"android",
    "iOS": r"ios",
    "React Native": r"react\s+native",
    "Salesforce": r"salesforce|sfdc",
    "Apex": r"apex",
    "ServiceNow": r"servicenow",
    "SAP": r"sap",
    "Machine Learning": r"machine\s+learning|ml",
    "TensorFlow": r"tensorflow",
    "PyTorch": r"pytorch",
    "LLM": r"llms?|large\s+language\s+models?",
    "Generative AI": r"gen(?:erative)?\s*ai|genai",
    "Agile": r"agile|scrum",
    "JUnit": r"junit\s*\d?",
    "Mockito": r"mockito",
    "S3": r"s3",
    "AWS Lambda": r"(?:aws\s+)?lambda",
    "DynamoDB": r"dynamo\s*db",
    "Kinesis": r"kinesis",
    "Delta Lake": r"delta\s+(?:lake|tables?)",
    "Elasticsearch": r"elastic\s*search|opensearch|elk",
    "Prometheus": r"prometheus",
    "Grafana": r"grafana",
    "Splunk": r"splunk",
    "Microfrontends": r"micro[\s\-]?front[\s\-]?ends?",
    "Webpack": r"webpack|vite",
    "Rust": r"rust(?=\s|,|\.|/|$)",
    "Ruby": r"ruby(?!\s+on\s+rails)",
    "Ruby on Rails": r"ruby\s+on\s+rails|rails",
    "PHP": r"php|laravel",
    "C++": r"c\+\+",
    "Perl": r"perl",
    "Elixir": r"elixir",
    "Haskell": r"haskell",
    "R": r"r(?=\s+(?:programming|language|studio))|rstudio",
    "MATLAB": r"matlab",
    "COBOL": r"cobol",
}
_B, _A = r"(?<![a-z0-9])", r"(?![a-z0-9+#])"
_VOCAB_RES = {name: re.compile(_B + "(?:" + pat + ")" + _A, re.IGNORECASE)
              for name, pat in TECH_VOCABULARY.items()}


def canonical_skill(skill: str) -> tuple[str, re.Pattern[str]]:
    """Map a candidate skill to a vocabulary entry, or build a literal pattern for it."""
    s = skill.strip()
    for name, rx in _VOCAB_RES.items():
        if name.lower() == s.lower() or rx.fullmatch(s):
            return name, rx
    literal = r"[\s\-]*".join(re.escape(w) for w in re.split(r"[\s\-]+", s))
    return s, re.compile(_B + "(?:" + literal + ")" + _A, re.IGNORECASE)


def find_tech(text: str, extra: dict[str, re.Pattern[str]] | None = None) -> list[str]:
    """Technologies mentioned in text, ordered by first appearance."""
    hits: list[tuple[int, str]] = []
    patterns = dict(_VOCAB_RES)
    patterns.update(extra or {})
    for name, rx in patterns.items():
        m = rx.search(text)
        if m:
            hits.append((m.start(), name))
    return [name for _, name in sorted(hits)]


# ============================================================================ results
@dataclass
class JobAssessment:
    status: str                      # "relevant" or "rejected" (job-level only)
    reasons: list[str]
    notes: list[str]
    is_us_based: bool | None
    is_c2c: bool | None
    is_bench_marketing: bool
    domains: set[str]
    location_evidence: str | None = None


@dataclass
class MatchResult:
    candidate_id: int
    slug: str
    score: float
    status: str                      # "matched" or "rejected"
    reasons: list[str]
    matched_skills: list[str]
    job_skills: list[str]
    breakdown: dict[str, Any] = field(default_factory=dict)


@dataclass
class FilterSummary:
    processed: int = 0
    relevant: int = 0
    rejected: int = 0
    reasons: Counter = field(default_factory=Counter)
    matches: Counter = field(default_factory=Counter)

    def lines(self) -> list[str]:
        out = [f"Processed {self.processed} job(s): {self.relevant} relevant, {self.rejected} rejected"]
        if self.reasons:
            out.append("Rejection reasons:")
            out += [f"  {n:>3}  {r}" for r, n in self.reasons.most_common()]
        if self.matches:
            out.append("Matches per candidate:")
            out += [f"  {n:>3}  {slug}" for slug, n in self.matches.most_common()]
        return out


# ============================================================================ filter
class JobFilter:
    def __init__(self, min_score: float = 40, require_explicit_c2c: bool = False,
                 allow_unknown_location: bool = True):
        self.min_score = min_score
        self.require_explicit_c2c = require_explicit_c2c
        self.allow_unknown_location = allow_unknown_location

    @classmethod
    def from_settings(cls, settings: Settings) -> "JobFilter":
        return cls(settings.min_match_score, settings.require_explicit_c2c, settings.allow_unknown_location)

    # ---------------------------------------------------------------- job level
    @staticmethod
    def _text(job: dict[str, Any]) -> str:
        return f"{job.get('title') or ''}\n{job.get('description') or ''}"

    @staticmethod
    def detect_bench(text: str) -> str | None:
        m = _BENCH_RE.search(_NEGATED_BENCH_RE.sub(" ", text))
        return m.group(0) if m else None

    @staticmethod
    def classify_c2c(text: str, employment_type: str | None = None) -> tuple[bool | None, str | None]:
        """Return (is_c2c, evidence). False = explicitly not C2C / permanent."""
        m = _NON_C2C_RE.search(text)
        if m:
            return False, m.group(0)
        if _C2C_RE.search(_NON_C2C_RE.sub(" ", text)):
            return True, "C2C mentioned"
        et = employment_type or ""
        has_contract = bool(_CONTRACT_RE.search(f"{et}\n{text}"))
        m = _PERMANENT_RE.search(text)
        if m and not has_contract:
            return False, m.group(0)
        if _FULLTIME_TYPE_RE.search(et) and not has_contract:
            return False, f"employment type '{et}'"
        return None, ("mixed: contract and " + m.group(0)) if m else None

    @staticmethod
    def classify_location(job: dict[str, Any]) -> tuple[bool | None, str | None]:
        loc = job.get("location") or ""
        if loc:
            us, non = _us_evidence(loc), _non_us_evidence(loc)
            if us:
                return True, f"location field: {us}"
            if non:
                return False, f"location field: {non}"
        text = JobFilter._text(job)
        us, non = _us_evidence(text), _non_us_evidence(text)
        if us and not non:
            return True, f"text: {us}"
        if non and not us:
            return False, f"text: {non}"
        if us and non:
            strong = _CITY_STATE_RE.search(text)
            return (True, f"text: {strong.group(0)} (also mentions {non})") if strong \
                else (False, f"text: mentions {non} and {us}")
        return None, None

    def assess_job(self, job: dict[str, Any]) -> JobAssessment:
        text = self._text(job)
        reasons, notes = [], []

        bench = self.detect_bench(text)
        if bench:
            reasons.append(f"bench marketing post ('{bench}')")

        is_c2c, c2c_ev = self.classify_c2c(text, job.get("employment_type"))
        if is_c2c is False:
            reasons.append(f"not C2C ({c2c_ev})")
        elif is_c2c is None:
            label = "C2C not stated" + (f" ({c2c_ev})" if c2c_ev else "")
            if self.require_explicit_c2c:
                reasons.append(label)
            else:
                notes.append(label)

        is_us, loc_ev = self.classify_location(job)
        if is_us is False:
            reasons.append(f"non-US location ({loc_ev})")
        elif is_us is None:
            if self.allow_unknown_location:
                notes.append("location unknown")
            else:
                reasons.append("location unknown")

        if not job.get("contact_email"):
            notes.append("no contact email in posting")

        return JobAssessment(
            status="rejected" if reasons else "relevant", reasons=reasons, notes=notes,
            is_us_based=is_us, is_c2c=is_c2c, is_bench_marketing=bool(bench),
            domains=title_domains(job.get("title") or ""), location_evidence=loc_ev,
        )

    # ---------------------------------------------------------------- candidate level
    def match_candidate(self, job: dict[str, Any], candidate: dict[str, Any],
                        assessment: JobAssessment | None = None) -> MatchResult:
        assessment = assessment or self.assess_job(job)
        text = self._text(job)
        roles = list(dict.fromkeys([candidate["primary_role"], *candidate.get("target_roles", [])]))
        reasons: list[str] = []

        cand_domains: set[str] = set().union(*(title_domains(r) for r in roles)) if roles else set()
        if not domains_compatible(assessment.domains, cand_domains):
            reasons.append(f"role mismatch (job: {', '.join(sorted(assessment.domains))}; "
                           f"candidate: {', '.join(sorted(cand_domains))})")

        for kw in candidate.get("exclusion_keywords", []):
            if kw.strip() and phrase_regex([kw]).search(text):
                reasons.append(f"candidate exclusion keyword '{kw}'")

        # Skills
        cand_skills: dict[str, re.Pattern[str]] = {}
        for s in candidate.get("skills", []):
            name, rx = canonical_skill(s)
            cand_skills[name] = rx
        extra = {n: rx for n, rx in cand_skills.items() if n not in _VOCAB_RES}
        job_skills = find_tech(text, extra)
        matched = [s for s in job_skills if s in cand_skills]
        coverage = len(matched) / len(job_skills) if job_skills else None
        strength = min(len(matched) / 3, 1.0)

        # Role similarity
        title_tok = role_tokens(job.get("title") or "")
        exact_role = next((r for r in roles if role_tokens(r) and role_tokens(r) <= title_tok), None)
        if exact_role:
            role_score = 1.0
        elif assessment.domains and cand_domains and domains_compatible(assessment.domains, cand_domains):
            role_score = 0.6
        else:
            role_score = 0.3

        if coverage is None:
            score = 100 * (0.6 * strength + 0.4 * role_score)
        else:
            score = 100 * (0.4 * coverage + 0.3 * strength + 0.3 * role_score)
        score = round(score, 1)

        if job_skills and not matched:
            reasons.append("no matching skills")
        if score < self.min_score:
            reasons.append(f"score {score} below minimum {self.min_score}")

        breakdown = {
            "coverage": None if coverage is None else round(coverage, 2),
            "strength": round(strength, 2), "role_score": role_score, "role_match": exact_role,
            "job_domains": sorted(assessment.domains), "candidate_domains": sorted(cand_domains),
        }
        return MatchResult(
            candidate_id=candidate["id"], slug=candidate["slug"], score=score,
            status="rejected" if reasons else "matched", reasons=reasons,
            matched_skills=matched, job_skills=job_skills, breakdown=breakdown,
        )

    # ---------------------------------------------------------------- orchestration
    def evaluate(self, job: dict[str, Any], candidates: list[dict[str, Any]]
                 ) -> tuple[JobAssessment, list[MatchResult]]:
        assessment = self.assess_job(job)
        if assessment.status == "rejected":
            return assessment, []
        matches = [self.match_candidate(job, c, assessment) for c in candidates]
        if not any(m.status == "matched" for m in matches):
            assessment.status = "rejected"
            best = max(matches, key=lambda m: m.score, default=None)
            assessment.reasons.append(
                "no candidate match" + (f" (best: {best.slug} {best.score}: {best.reasons[0]})" if best else
                                        " (no active candidates)"))
        return assessment, matches

    def run(self, db: Database, reprocess: bool = False, job_ids: list[int] | None = None) -> FilterSummary:
        candidates = db.list_candidates(active_only=True)
        jobs = db.jobs_for_filtering(reprocess=reprocess, job_ids=job_ids)
        summary = FilterSummary()
        for job in jobs:
            assessment, matches = self.evaluate(job, candidates)
            reason = "; ".join(assessment.reasons + assessment.notes) or None
            db.save_filter_result(
                job["id"], assessment.status, reason, assessment.is_us_based, assessment.is_c2c,
                [(m.candidate_id, m.score, m.matched_skills, m.status, "; ".join(m.reasons) or None,
                  json.dumps(m.breakdown)) for m in matches],
            )
            summary.processed += 1
            if assessment.status == "relevant":
                summary.relevant += 1
            else:
                summary.rejected += 1
                summary.reasons[_reason_key(assessment.reasons[0])] += 1
            for m in matches:
                if m.status == "matched":
                    summary.matches[m.slug] += 1
        log.info("Filter run: %s", summary.lines()[0])
        return summary


def _reason_key(reason: str) -> str:
    """Group a detailed reason into its category for the summary."""
    return re.split(r"\s*\(", reason, maxsplit=1)[0]
