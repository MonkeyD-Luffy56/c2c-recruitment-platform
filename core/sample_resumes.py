"""Generate the fictitious sample resumes used by the sample candidates.

Three different layouts exercise the parser:
* Jane Doe   - DOCX, skills in a two-column table, Word list-bullet style.
* Arjun Mehta - DOCX, skills as "Label: items" lines with bold labels, manual "•" bullets.
* Maria Lopez - PDF (converted to DOCX by the customizer).
"""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

NAVY = RGBColor(0x1F, 0x3A, 0x5F)


def _bottom_border(paragraph) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "1F3A5F")):
        bottom.set(qn(k), v)
    borders.append(bottom)
    p_pr.append(borders)


def _heading(doc, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(3)
    r = p.add_run(text.upper())
    r.bold = True
    r.font.size = Pt(11.5)
    r.font.color.rgb = NAVY
    _bottom_border(p)


def _header(doc, name: str, contact: str) -> None:
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(name)
    r.bold = True
    r.font.size = Pt(20)
    r.font.color.rgb = NAVY
    c = doc.add_paragraph()
    c.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cr = c.add_run(contact)
    cr.font.size = Pt(9.5)


def _role(doc, company: str, dates: str, title: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.tab_stops.add_tab_stop(Pt(503), WD_TAB_ALIGNMENT.RIGHT)   # right-align dates at the margin
    r = p.add_run(company)
    r.bold = True
    p.add_run("\t" + dates).italic = True
    t = doc.add_paragraph()
    t.paragraph_format.space_after = Pt(2)
    t.add_run(title).italic = True


def _base_doc() -> Document:
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)
    for s in doc.sections:
        s.left_margin = s.right_margin = Pt(54)
        s.top_margin = s.bottom_margin = Pt(46)
    return doc


def _bullet(doc, text: str, manual: bool) -> None:
    if manual:
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Pt(14)
        p.paragraph_format.first_line_indent = Pt(-10)
        p.add_run("• " + text)
    else:
        doc.add_paragraph(text, style="List Bullet")
    p = doc.paragraphs[-1]
    p.paragraph_format.space_after = Pt(1)


def _environment(doc, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(4)
    p.add_run("Environment: ").bold = True
    p.add_run(text)


def make_jane(path: Path) -> None:
    doc = _base_doc()
    _header(doc, "Jane Doe", "Dallas, TX  |  555-019-2834  |  jane.doe@example.com  |  linkedin.com/in/example-jane-doe")
    _heading(doc, "Professional Summary")
    for t in [
        "Java developer with 8 years of experience building backend services for banking and retail clients.",
        "Designs Spring Boot microservices and REST APIs deployed on AWS with Docker and Kubernetes.",
        "Builds event-driven integrations with Kafka and tunes PostgreSQL queries for high-volume workloads.",
        "Works in Agile teams, mentors junior developers and owns production support rotations.",
    ]:
        _bullet(doc, t, manual=False)
    _heading(doc, "Technical Skills")
    rows = [
        ("Languages", "Java, SQL, JavaScript"),
        ("Frameworks", "Spring Boot, Spring MVC, Hibernate, JUnit"),
        ("Messaging & Data", "Kafka, PostgreSQL, Oracle, Redis"),
        ("Cloud & DevOps", "AWS, Docker, Kubernetes, Jenkins, Git"),
    ]
    table = doc.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for label, items in rows:
        cells = table.add_row().cells
        cells[0].paragraphs[0].add_run(label).bold = True
        cells[1].paragraphs[0].add_run(items)
    _heading(doc, "Professional Experience")
    _role(doc, "First Example Bank, Dallas, TX", "Mar 2021 - Present", "Senior Java Developer")
    for t in [
        "Built 14 Spring Boot microservices for loan origination, exposing REST APIs consumed by web and mobile channels.",
        "Introduced Kafka event streaming between payment and ledger services, cutting batch delays from 6 hours to 15 minutes.",
        "Containerized services with Docker and deployed them to Kubernetes on AWS using Jenkins pipelines.",
        "Optimized PostgreSQL queries and indexes, reducing p95 API latency by 40%.",
    ]:
        _bullet(doc, t, manual=False)
    _environment(doc, "Java 17, Spring Boot, Kafka, PostgreSQL, AWS, Docker, Kubernetes, Jenkins")
    _role(doc, "Retail Example Corp, Plano, TX", "Jun 2018 - Feb 2021", "Java Developer")
    for t in [
        "Developed order-management features in Java with Spring MVC and Hibernate on an Oracle database.",
        "Wrote JUnit tests that raised coverage of the pricing module from 45% to 80%.",
        "Built a Redis cache for product lookups that served 2,000 requests per second during peak sales.",
    ]:
        _bullet(doc, t, manual=False)
    _environment(doc, "Java 8, Spring MVC, Hibernate, Oracle, Redis, JUnit, Git")
    _heading(doc, "Education")
    doc.add_paragraph("B.S. in Computer Science, University of Texas at Dallas, 2018")
    _heading(doc, "Certifications")
    doc.add_paragraph("AWS Certified Developer - Associate (2022)")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def make_arjun(path: Path) -> None:
    doc = _base_doc()
    _header(doc, "Arjun Mehta", "Jersey City, NJ  |  555-014-7720  |  arjun.mehta@example.com")
    _heading(doc, "Summary")
    doc.add_paragraph(
        "Data engineer with 10 years of experience designing batch and streaming pipelines. Builds PySpark "
        "and Databricks jobs orchestrated with Airflow, models warehouse data in Snowflake with dbt, and "
        "moves data from Kafka and AWS sources into analytics platforms."
    )
    _heading(doc, "Technical Skills")
    for label, items in [
        ("Languages", "Python, SQL, Scala"),
        ("Big Data", "Apache Spark, PySpark, Databricks, Kafka, Hive"),
        ("Cloud & Warehousing", "AWS Glue, S3, Redshift, Snowflake"),
        ("Orchestration & Modeling", "Airflow, dbt, Git, Jenkins"),
    ]:
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(1)
        p.add_run(label + ": ").bold = True
        p.add_run(items)
    _heading(doc, "Work Experience")
    _role(doc, "Example Insurance Co, Newark, NJ", "Jan 2020 - Present", "Lead Data Engineer")
    for t in [
        "Migrated 120 legacy ETL jobs to PySpark on Databricks, lowering compute cost by 35%.",
        "Built Airflow DAGs that load policy and claims data into Snowflake every 30 minutes.",
        "Created dbt models and tests for the claims mart used by 60 analysts.",
        "Ingested Kafka clickstream events into Delta tables with Spark Structured Streaming.",
    ]:
        _bullet(doc, t, manual=True)
    _environment(doc, "PySpark, Databricks, Airflow, Snowflake, dbt, Kafka, Python, SQL")
    _role(doc, "Example Health Analytics, Princeton, NJ", "Jul 2015 - Dec 2019", "Data Engineer")
    for t in [
        "Wrote AWS Glue jobs in Python to move EHR extracts from S3 into Redshift.",
        "Tuned Hive and Spark SQL queries on a 200-node Hadoop cluster.",
        "Developed Scala Spark jobs for daily provider-quality metrics.",
    ]:
        _bullet(doc, t, manual=True)
    _environment(doc, "AWS Glue, S3, Redshift, Hive, Spark, Scala, Python")
    _heading(doc, "Education")
    doc.add_paragraph("M.S. in Information Systems, Example State University, 2015")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


_MARIA_HTML = """
<div style="font-family: sans-serif; font-size: 10pt; color: #222;">
<h1 style="text-align:center; color:#1F3A5F; font-size:20pt; margin:0;">Maria Lopez</h1>
<p style="text-align:center; font-size:9pt; margin-top:2px;">Austin, TX | 555-011-4409 | maria.lopez@example.com</p>
<h3 style="color:#1F3A5F; border-bottom:1px solid #1F3A5F;">PROFESSIONAL SUMMARY</h3>
<p>Frontend developer with 6 years of experience building React and TypeScript applications for e-commerce and
fintech products. Focused on accessible, well-tested user interfaces with Redux and Next.js.</p>
<h3 style="color:#1F3A5F; border-bottom:1px solid #1F3A5F;">TECHNICAL SKILLS</h3>
<p><b>Frontend:</b> React, TypeScript, JavaScript, Redux, Next.js, HTML, CSS</p>
<p><b>Backend &amp; Testing:</b> Node.js, GraphQL, Jest</p>
<h3 style="color:#1F3A5F; border-bottom:1px solid #1F3A5F;">EXPERIENCE</h3>
<p><b>Example Fintech, Austin, TX</b> - Senior Frontend Developer (Feb 2022 - Present)</p>
<p>• Rebuilt the account dashboard in React and TypeScript, improving Lighthouse performance from 62 to 91.<br>
• Moved global state to Redux Toolkit and added Jest tests for 30 components.<br>
• Built a GraphQL client layer for transaction history with cursor pagination.</p>
<p><b>Example Shop Inc, Remote</b> - Frontend Developer (Aug 2019 - Jan 2022)</p>
<p>• Developed a Next.js storefront with server-side rendering for 5,000 product pages.<br>
• Created reusable UI components with HTML, CSS and JavaScript for the design system.<br>
• Wrote Node.js scripts that automated image optimization for the catalog.</p>
<h3 style="color:#1F3A5F; border-bottom:1px solid #1F3A5F;">EDUCATION</h3>
<p>B.A. in Computer Science, Example University, 2019</p>
</div>
"""


def make_maria(path: Path) -> None:
    import pymupdf

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_htmlbox(pymupdf.Rect(54, 46, 558, 760), _MARIA_HTML)
    doc.save(path)
    doc.close()


SAMPLES = {
    "clients/jane_doe/Jane_Doe_Resume.docx": make_jane,
    "clients/arjun_mehta/Arjun_Mehta_Resume.docx": make_arjun,
    "clients/maria_lopez/Maria_Lopez_Resume.pdf": make_maria,
}


def create_sample_resumes(root: Path, overwrite: bool = False) -> list[str]:
    """Create any missing sample resumes. Returns the paths created."""
    created = []
    for rel, maker in SAMPLES.items():
        path = root / rel
        if overwrite or not path.exists():
            maker(path)
            created.append(rel)
    return created
