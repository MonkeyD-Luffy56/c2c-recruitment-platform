# C2C Recruitment & Outreach Automation Platform

A modular Python application for managing authorized candidate profiles, C2C job
opportunities, AI-tailored resumes and recruiter outreach, with a human
approval step before any email is sent.

> **Status: all 8 phases complete.** Features:
> - candidate management;
> - job discovery: manual posts, job pages, Adzuna/Remotive APIs, RSS/Atom
>   feeds, JSON/CSV import;
> - job filtering and candidate matching;
> - AI resume customization with fabrication guardrails and format
>   preservation;
> - Gmail OAuth outreach: drafts, review, explicit approval, sending;
> - reply sync (replies, opt-outs, auto-replies, bounces) and threaded
>   follow-ups;
> - analytics: CLI summary, dark HTML report, Streamlit dashboard;
> - a one-command batch pipeline and an interactive menu.
>
> 249 automated tests cover it.

## Quick start (Windows PowerShell)

```powershell
cd D:\Study\c2c-recruitment-platform
```
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
```powershell
.\.venv\Scripts\Activate.ps1
```
```powershell
python main.py seed
```
```powershell
python main.py
```

`setup.ps1` does the following, and is safe to run again:
- creates `.venv` with Python 3.11 or newer;
- installs `requirements.txt` and Playwright's Chromium;
- creates `.env` from `.env.example`;
- initializes the database and runs `config-check`.

`seed` loads three fictitious sample candidates, with resumes and jobs, so you
can try everything before adding real candidates. `python main.py` with no
arguments opens the interactive menu.

**Typical day:**

```powershell
python main.py discover post "<linkedin post url>" --text-file post.txt
```
```powershell
python main.py pipeline run
```
```powershell
python main.py outreach review
```
```powershell
python main.py outreach send
```
```powershell
python main.py followups review
```
```powershell
python main.py followups send
```
```powershell
python main.py dashboard
```

1. Add the recruiter posts you found, one `discover post` per post.
2. `pipeline run` discovers, filters, tailors, syncs replies and drafts. It sends nothing.
3. Approve emails with `outreach review`, then `outreach send` (you type SEND).
4. Do the same for follow-ups with `followups review` and `followups send`.
5. See the results with `dashboard`.

## How this differs from the original specification

The source specification (`C2C_project_documentation.pdf`) describes a design
that this project changes where the original approach breaks platform terms or
removes human oversight:

| Specification | This implementation | Why |
|---|---|---|
| Playwright logs in to LinkedIn, stores `session.json`, scrapes search results and intercepts the clipboard to get post links | Job discovery takes **LinkedIn post URLs that you paste in**, public RSS/Atom feeds, permitted job APIs and JSON/CSV imports | LinkedIn's User Agreement prohibits automated scraping and login automation. Playwright is used only to render a page you are allowed to open. |
| Gmail SMTP with an app password; emails sent automatically | **Gmail API with OAuth 2.0**; outreach is saved as **Gmail drafts** and sent only after you approve it | Safer credentials (revocable, scoped) and a human check before anything leaves the mailbox |
| IMAP polling for replies | Gmail API thread sync | Same OAuth token; matches on thread ID, not just sender address |
| CSV files as the database | **SQLite** with versioned, checksummed migrations | Transactions, constraints and de-duplication |
| Microsoft Word COM for DOCX→PDF | python-docx output; optional PDF via Word (Phase 4) | Works without Word; Word is used only if installed |
| Groq / OpenRouter fallbacks | Google Gemini | As requested |

Outreach also enforces an opt-out list, includes an unsubscribe line and your
postal address (CAN-SPAM), and never invents skills or experience in resumes.

## Requirements

- Windows 10/11
- Python 3.11 or newer (tested with 3.14.2)
- Optional: Microsoft Word, for PDF export of tailored resumes (Phase 4)
- Optional: a Google Cloud project with the Gmail API enabled (Phase 5)
- Optional: a Gemini API key (Phase 4)

## Manual installation (PowerShell)

`setup.ps1` does all of this for you. These are the same steps done by hand;
run each command from the project folder.

```powershell
cd D:\Study\c2c-recruitment-platform
```

```powershell
py -3 -m venv .venv
```

```powershell
.\.venv\Scripts\Activate.ps1
```

If activation is blocked by the execution policy, run this once and then retry:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

```powershell
python -m pip install --upgrade pip
```

```powershell
pip install -r requirements.txt
```

```powershell
playwright install chromium
```

```powershell
Copy-Item .env.example .env
```

Then edit `.env` (see the comments in it).

## Usage

```powershell
python main.py init
```
Creates the `data`, `logs` and `output` folders and the SQLite database, and applies migrations.

```powershell
python main.py seed
```
Creates the three sample resumes (two DOCX, one PDF) under `clients/`, and loads the three fictitious sample candidates and eight sample jobs.

| Command | What it does |
|---|---|
| `python main.py config-check` | Shows which integrations are configured and validates the candidate file |
| `python main.py db status` | Shows the schema version, pending migrations and row counts |
| `python main.py db migrate` | Applies pending migrations |
| `python main.py candidates sync [--file path.json]` | Loads candidate profiles from JSON into the database |
| `python main.py candidates list [--active]` | Lists candidates |
| `python main.py candidates show <slug>` | Shows one candidate with skills, roles and resumes |
| `python main.py candidates activate <slug>` / `deactivate <slug>` | Includes or excludes a candidate from pipeline runs |
| `python main.py candidates new` | Adds a candidate interactively (writes the candidates JSON file, then syncs) |
| `python main.py candidates add-resume <slug> <file> [--primary]` | Copies a resume into `clients/<slug>/` and registers it |
| `python main.py candidates queries <slug>` | Shows the job-search queries used for a candidate |
| `python main.py discover post <url> --text-file post.txt` | Imports a post whose text you copied (LinkedIn etc.). Also `--text "..."`, or paste into the console |
| `python main.py discover url <url> [--render]` | Fetches one job page if robots.txt allows; `--render` uses Playwright for JavaScript pages |
| `python main.py discover import <file.json\|file.csv>` | Imports jobs from a file |
| `python main.py discover feed <url-or-file> [--name n]` | Imports an RSS/Atom feed |
| `python main.py discover run [--candidate slug] [--limit N]` | Searches configured APIs for every active candidate's roles, then reads `FEEDS_FILE` |
| `python main.py discover sources` | Shows configured sources and recent discovery runs |
| `python main.py jobs list [--status s] [--source prefix] [--limit N]` | Lists imported jobs |
| `python main.py jobs show <id>` | Shows one job with its full description |
| `python main.py filter run [--all] [--job ID]` | Filters unprocessed jobs and matches them to active candidates (`--all` re-evaluates everything, e.g. after adding a candidate) |
| `python main.py filter explain <job_id> [--candidate slug]` | Shows why a job was kept or rejected, with each candidate's score breakdown (saves nothing) |
| `python main.py matches list [--candidate slug] [--status s] [--min-score N]` | Lists candidate–job matches, best first |
| `python main.py resume parse <slug> [-v]` | Shows how a resume is read: sections, roles, bullets, skills, technologies. `-v` lists every block. |
| `python main.py resume tailor <slug> <job_id> [--engine auto\|gemini\|basic] [--no-pdf] [--force]` | Creates a tailored resume for one job |
| `python main.py resume tailor-matches [--candidate slug] [--limit N]` | Tailors resumes for every matched job that doesn't have one yet |
| `python main.py resume list [--candidate slug]` | Lists tailored resumes with change counts |
| `python main.py resume models` | Lists the Gemini models your API key can use |
| `python main.py gmail auth` | One-time Google sign-in and consent in your browser; saves `credentials/token.json` |
| `python main.py gmail status` | Checks Gmail authorization |
| `python main.py outreach draft [--candidate slug] [--limit N] [--local-only]` | Drafts emails for matches that have a tailored resume. **Sends nothing.** |
| `python main.py outreach review [--candidate slug]` | Shows each draft in turn: approve, skip or cancel |
| `python main.py outreach list [--status s]` / `show <id> [--mime]` | Browse emails / read one in full |
| `python main.py outreach approve\|unapprove\|cancel\|retry <id> [<id> …]` | Change the state of specific emails |
| `python main.py outreach send [--dry-run] [--limit N] [--id ID]` | Sends **approved** emails after you type `SEND` |
| `python main.py replies sync [--days N]` | Checks Gmail for replies, opt-outs, auto-replies and bounces |
| `python main.py replies list [--kind k]` | Lists detected replies |
| `python main.py followups due` | Shows threads due for a follow-up (local data only) |
| `python main.py followups draft [--limit N] [--local-only]` | Syncs replies, then drafts threaded follow-ups. **Sends nothing.** |
| `python main.py followups review` / `list` / `show <id>` | Review and browse follow-ups |
| `python main.py followups approve\|unapprove\|cancel\|retry <id> [<id> …]` | Change the state of specific follow-ups |
| `python main.py followups send [--dry-run] [--limit N]` | Syncs replies, then sends **approved** follow-ups after you type `SEND` |
| `python main.py` | Opens the interactive menu: setup check, Gmail auth, candidates, discovery, filtering, resumes, outreach, full pipeline, replies and follow-ups, analytics |
| `python main.py pipeline run [--candidate slug] [--skip-discovery] [--no-pdf] [--limit N] [--daily-limit N]` | Runs every step for all active candidates. **Drafts only.** |
| `python main.py pipeline run --send-approved [--yes]` | Also sends emails and follow-ups that a person already approved, after you type SEND (or with `--yes`) |
| `python main.py analytics summary [--period 30] [--candidate slug]` | Prints the key numbers and per-candidate performance (`--period 0` = all time) |
| `python main.py analytics export [--period N] [--candidate slug] [--csv]` | Writes `output/analytics_report.html` (dark, self-contained, works offline) and optionally `candidate_performance.csv` |
| `python main.py dashboard [--port 8501]` | Opens the Streamlit dashboard at http://localhost:8501 |
| `python main.py optout add <email> [--reason text]` | Adds an address to the do-not-contact list |
| `python main.py optout list` | Shows the do-not-contact list |
| `python main.py activity [--limit N]` | Shows the recent activity log |

## Job discovery

| Source | How to use it | Notes |
|---|---|---|
| LinkedIn and other job boards | Open the post in your browser, copy the text into a file, then run `discover post <url> --text-file post.txt` | These pages are **never** fetched automatically (LinkedIn, Indeed, Glassdoor, ZipRecruiter, Dice, Monster). Tracking parameters are removed from the URL, and the LinkedIn activity ID is kept for de-duplication. |
| Company career pages | `discover url <url>` | Checks robots.txt first. Requests are throttled per host and sent with an honest User-Agent. |
| Adzuna API | Get a free key at https://developer.adzuna.com/, then set `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` | Searches contract postings for each candidate role (`max_days_old` comes from `DISCOVERY_MAX_DAYS_OLD`). Adzuna returns short description snippets without recruiter emails. |
| Remotive API | `REMOTIVE_ENABLED=true` | Public; mostly full-time remote roles. Fetched **once** per run and matched locally, because Remotive asks clients to limit how often they call it. Keep runs to a few per day. |
| RSS/Atom feeds | Put feed URLs in `data/feeds.json` (format in `data/samples/sample_feeds.json`) | Feeds are read on every `discover run`. |
| Files | `discover import jobs.csv` / `jobs.json` | CSV columns: `url,title,company,location,description,contact_name,contact_email,posted_at,employment_type`. Only `title` or `description` is required. |

From each posting, the importer extracts the title, location, employment type
(C2C, No C2C, W2, 1099, Contract, Full-time) and any recruiter name and email
**published in the posting**. No contact details are looked up anywhere else.
Every request is recorded in the `discovery_runs` table.

## Filtering and matching

`filter run` evaluates each job in two stages.

**1. Job-level checks.** These don't depend on any candidate. A job is rejected if:

| Check | Rejected when | Notes |
|---|---|---|
| Bench marketing | Matches a phrase in `BENCH_MARKETING_PHRASES` (hotlist, "consultants available", "on my bench"…) | Negated mentions such as "No bench sales please" are ignored |
| C2C | Says W2 only, no C2C, full-time only, no third party… (`NON_C2C_PHRASES`) | Explicit exclusions win over a C2C mention. "Direct hire" or "permanent role" rejects only when the post has no contract signal. |
| Location | Clearly outside the US (`NON_US_INDICATORS`: India, Canada, UK…) | Uses the location field first, then the text. "City, ST", US states, major US cities and terms like "USA" or "US only" count as US. "New Mexico" is not Mexico. |

When something can't be determined ("C2C not stated", "location unknown"), the
job is kept with a note. Set `REQUIRE_EXPLICIT_C2C=true` or
`ALLOW_UNKNOWN_LOCATION=false` to reject these instead.

**2. Candidate matching.** This runs for every active candidate:

- **Role domain:** the job title's domain (QA, DevOps, Salesforce, data engineering,
  frontend, Java, .NET, mobile, SAP…) must be compatible with one of the
  candidate's target roles. A full-stack candidate can take frontend or backend
  jobs, and a backend candidate can take Java, .NET, Python, Node or Go jobs.
- **Exclusions:** none of the candidate's own `exclusion_keywords` may appear in the title or description.
- **Score (0–100):**
  - 40% coverage: how many of the technologies named in the posting the candidate has
  - 30% strength: number of matched skills, full credit at 3
  - 30% role similarity: 1.0 if all words of a target role appear in the title, 0.6 if only the domain matches

  Skills are recognised through a vocabulary of 80+ technologies with aliases
  (k8s → Kubernetes, Postgres → PostgreSQL, Java vs JavaScript, C#, .NET…).
  Skills outside the vocabulary are matched literally.
- A match needs at least one shared skill and a score of `MIN_MATCH_SCORE` (default 40) or more.

A job ends up `relevant` when it passes stage 1 and at least one active
candidate matches. Otherwise it is `rejected`, and the reasons are stored in
`jobs.filter_reason`. Re-running never resets a match that has moved on to
`resume_ready` or `drafted`. Matches for candidates who have since been
deactivated are marked `rejected`.

## Resume customization

`resume tailor` creates `output/<slug>/<Name>_Resume_job<ID>_<Company>.docx`,
plus a `.pdf` when Microsoft Word is installed.

**Reading the resume.** DOCX files are read directly. PDF files are converted
with `pdf2docx` and then normalized: bullets the converter packed into one
paragraph are split apart, and PDF font names such as "Nimbus Sans" or
"Helvetica" are mapped to installed fonts (Arial and so on). The parser
recognises these sections: header, summary, skills (a table, "Label: items"
lines or a list), experience (role headers, bullets, descriptions,
"Environment:" lines), education and certifications. Check how a resume was
read with `python main.py resume parse <slug> -v`.

**What can change.** Summary text, the order of items within each skills line,
and experience bullets. Names, contact details, employers, job titles, dates,
education and certifications are never sent to the AI and never changed.

**Engines.**
- `gemini` (used automatically when `GEMINI_API_KEY` is set): rewrites the summary
  and bullets to lead with the candidate's real experience that matches the
  job, and reorders skills. It uses structured JSON output and retries on rate
  limits and server errors.
- `basic` (offline, no key): only reorders skills and bullets by relevance to the job. Wording is unchanged.

**Guardrails.** These run on every proposed change, whichever engine made it.
A change that breaks any rule is discarded and the original text is kept.

| Rule | Example of a rejected change |
|---|---|
| No technology the resume doesn't show for that role | Adding "Kafka" to a bullet from a job where Kafka was never used, or "GraphQL" anywhere when the resume never mentions it |
| No new numbers or metrics | "reduced latency by 40%" becoming "by 60%" |
| No new certification or licensing claims | "…as a certified Redis architect" |
| Skills lines may only be reordered | Adding or removing a skill |
| Length within roughly 0.5×–1.6× of the original | A bullet shrunk to one word |

Every tailoring run reports what changed, every rejected proposal with its
reason, the job technologies that were emphasized, and the job technologies the
candidate lacks. Those gaps are shown to you and never added to the resume.

**Formatting.** New text is written back run by run, so these are preserved:
paragraph styles, list numbering, fonts, sizes, colors, bold skill labels and
manual bullet characters. Each paragraph takes the formatting of its main text
run. In converted PDFs, an edited paragraph loses the fixed line-wrap indent
pdf2docx adds, so the new text wraps naturally.

**PDF export.** Microsoft Word converts the DOCX to PDF through COM. Conversions
are serialized by a cross-process file lock (`output/.word_com.lock`) and run
in a private Word instance. Word windows you already have open are never
touched: the original design's `taskkill /f /im winword.exe` is deliberately
not used, because it would close them and lose unsaved work. Set
`RESUME_PDF_EXPORT=never` for DOCX only, or `always` to fail when Word is missing.

**Limitations**
- The skills list (`TECH_VOCABULARY` in `job_filter.py`) decides what counts as a technology. A tool that isn't on it can't be detected if the AI adds it. Add entries for your candidates' domains.
- PDF conversion depends on the source PDF. Scanned or image-only PDFs have no text to convert; ask the candidate for a DOCX.
- Because each paragraph takes the formatting of its main text run, bullets with mixed formatting inside (for example a bold lead-in word) lose that inner formatting when rewritten.

## Gmail outreach

### One-time Gmail setup

1. In the [Google Cloud Console](https://console.cloud.google.com/), create or select a project.
2. Go to **APIs & Services → Library** and enable the **Gmail API**.
3. Under **OAuth consent screen**, choose *External* and add your Gmail address as a test user.
4. Under **Credentials → Create credentials → OAuth client ID**, choose *Desktop app* and download the JSON file.
5. Save it as `credentials\credentials.json`.
6. Set `GMAIL_SENDER`, `SENDER_NAME` and `SENDER_POSTAL_ADDRESS` in `.env`. `SENDER_COMPANY` and `SENDER_PHONE` are optional.
7. Run:

```powershell
python main.py gmail auth
```

The app requests two scopes, `gmail.compose` (create and send drafts) and
`gmail.readonly` (read reply and sent-message headers for Phase 6). It never
asks for your Gmail password, and you can revoke access at any time at
https://myaccount.google.com/permissions. The token file in `credentials/` is git-ignored.

### Workflow

1. **Draft:**
   ```powershell
   python main.py outreach draft
   ```
   Creates a draft for each match whose tailored resume is ready. Each draft is
   saved locally as `output\<slug>\drafts\outreach_<id>.eml` and in your Gmail
   **Drafts** folder. Use `--local-only` to skip Gmail.
2. **Review:** in the terminal, `python main.py outreach review` shows each email
   with its attachment and lets you approve, skip or cancel it. You can also edit
   a draft in Gmail; whatever is in the Gmail draft at send time is what gets sent.
3. **Send:**
   ```powershell
   python main.py outreach send
   ```
   Lists the approved emails and sends them only after you type `SEND`. Only
   emails in the `approved` state are ever sent.

### Email content

The template is in `data/templates/outreach_email.txt` and you can edit it.
Its first line is `Subject: …`; placeholders look like `$job_title`.

- **Subject:** the cleaned job title, the candidate's name and a headline, e.g.
  *"Java Microservices Developer - Jane Doe (Java Developer, 8+ yrs, H1B) | C2C"*.
  Fragments such as "C2C", "Remote" and "Irving, TX" are removed from posting titles.
- **Keyword hook:** names the top three skills that appear in **both** the job
  post and the candidate's profile, so it never claims a skill the candidate
  doesn't have.
- **Attachment:** the tailored resume (the PDF if there is one), named
  `First_Last_Resume_<timestamp>.pdf` in ASCII only. The timestamp stops Gmail
  showing a cached preview of an earlier attachment.
- **Footer (required):** your postal address and an opt-out line. If you edit the
  template and remove `$postal_address` or `$optout_line`, drafting is refused.

### Safety rules

| Rule | Setting |
|---|---|
| Never drafts or sends to an address on the opt-out list. It is checked again just before each send. | `optout add` |
| One email per candidate and job | Enforced by the database |
| Doesn't pitch the same candidate to the same recruiter again within N days | `RECRUITER_COOLDOWN_DAYS=30` |
| At most N emails per recruiter per day, across all candidates | `MAX_EMAILS_PER_RECRUITER_PER_DAY=2` |
| Daily caps on new drafts and on sent emails | `DAILY_DRAFT_LIMIT=25`, `DAILY_SEND_LIMIT=25` |
| Delay between sends | `SEND_DELAY_SECONDS=3` |
| The authorized Gmail account must match `GMAIL_SENDER` | Checked before drafting and sending |
| If a Gmail draft disappears (deleted, or sent by hand from Gmail), it is never re-sent automatically. Check Sent, then use `outreach retry <id>`. | n/a |
| An authorization error (401/403) stops the whole send batch | n/a |

The email address the platform contacts is the one the recruiter published in
their posting. Unsubscribe replies are added to the opt-out list automatically
in Phase 6. These safeguards support CAN-SPAM compliance but are not legal
advice; review your obligations for your use.

## Replies and follow-ups

### Reply sync

```powershell
python main.py replies sync
```

This command reads Gmail through the API, not IMAP. It also runs
automatically before `outreach send`, `followups draft` and `followups send`.

- **Window:** the first sync looks back to the oldest unanswered sent email,
  or `REPLY_SYNC_DEFAULT_DAYS` (30) if there is none. Later syncs resume one day
  before the previous sync. The query is `after:<time> -from:me -in:drafts`, and
  at most `MAX_SYNC_MESSAGES` messages are examined per sync.
- **Matching:** a message is first matched by **Gmail thread**, which covers
  replies to the outreach or any of its follow-ups. A message in a new thread is
  matched by **sender address** to the latest outreach sent to that recruiter
  before the message arrived. If the subject or preview names one of your
  candidates, that candidate's outreach is preferred.
- **Classification and actions:**

  | Kind | Detected by | Action |
  |---|---|---|
  | `reply` | A human reply | Outreach marked replied; pending follow-ups for the thread are cancelled |
  | `opt_out` | "unsubscribe", "remove me", "stop emailing", "take me off your list"… found in the new text, not the quoted history | Marked replied; address added to the opt-out list; every pending draft and follow-up to it is cancelled |
  | `auto_reply` | `Auto-Submitted` / `X-Autoreply` / `Precedence` headers, or "Automatic reply" / "Out of Office" subjects | Recorded only; it does **not** count as a reply |
  | `bounce` | mailer-daemon/postmaster sender or a delivery-failure subject, matched by thread or by the failed recipient | Outreach marked bounced; address suppressed; no follow-ups |

  Quoted history is stripped before looking for opt-out phrases, because every
  reply quotes the footer of our own email, which contains "unsubscribe".

### Follow-ups

A thread is due for a follow-up when all of these hold:
- the email was sent and has had no reply;
- it didn't bounce, and the recruiter hasn't opted out;
- fewer than `MAX_FOLLOWUPS` (2) follow-ups have been sent;
- the last email in the thread is at least `FOLLOWUP_AFTER_DAYS` (7) days old;
- no follow-up for the thread is waiting for review or sending;
- you haven't cancelled a follow-up for the thread since its last email.

```powershell
python main.py followups draft
```
```powershell
python main.py followups review
```
```powershell
python main.py followups send
```

- **Threading:** the draft is created in the original Gmail thread, with
  `Subject: Re: <original>`. `In-Reply-To` points to the latest message, and
  `References` lists the whole chain, so second follow-ups thread correctly too.
- **Content:** the template is in `data/templates/followup_email.txt` and you can edit it.
  - It re-attaches the tailored resume and adds a one- or two-sentence value proposition.
  - With `FOLLOWUP_USE_AI=auto` and a Gemini key, Gemini writes that sentence.
    It is accepted only if it uses the candidate's first name, mentions no
    technology outside the candidate's skills, contains no number other than
    their years of experience, and makes no certification claim.
  - Otherwise, a template sentence built from the matched skills is used.
- **Approval:** the same approve, review and typed-`SEND` flow as first emails.
  Replies are synced right before sending, so anyone who answered in the
  meantime is skipped and their follow-up is cancelled.

## Analytics and dashboard

```powershell
python main.py dashboard
```
This starts the dashboard at http://localhost:8501. You can also run it
directly with `streamlit run dashboard.py`.

The dashboard is **read-only**: approving and sending stay in the CLI, behind
the typed `SEND`. Its layout, from top to bottom:

1. **Filters:** one row above the charts, with Period (7, 30 or 90 days, or all
   time), Candidate, and Refresh. Data is cached for 60 seconds.
2. **KPI tiles:** jobs imported (and relevant), candidate matches (and tailored
   resumes), emails drafted (and awaiting approval), emails sent (and failed),
   replies (and reply rate), and follow-ups pending (and sent).
3. **Pipeline funnel:** jobs imported → relevant → matches → tailored resumes →
   drafted → sent → replies.
4. **Emails sent and replies per day:** two lines on one shared axis, with a
   legend and end labels. A table view of the same numbers is in the expander
   at the bottom.
5. **Jobs by source, rejection reasons, and response types:** replies,
   opt-outs, auto-replies and bounces.
6. **Candidate performance table:** matches, average match score, resumes,
   drafted, sent, replies, reply %, opt-outs, bounces, and follow-ups sent and
   pending.
7. **Waiting for your approval:** drafted outreach emails and follow-ups.

**How the numbers are counted.** Each metric uses its own event time: jobs by
import time, drafts by creation, emails by send time (follow-ups included in
the daily chart), replies by when they arrived. All times are UTC. The reply
rate is the share of emails sent in the period that later got a reply or an
opt-out; auto-replies and bounces don't count. *Follow-ups pending* is threads
due now plus follow-ups drafted or approved. With a candidate selected, "Jobs
imported" and "Relevant jobs" still count every candidate's jobs, because jobs
are shared; the funnel says so.

**Theme.** `.streamlit/config.toml` sets the dark theme. The charts use the
dark steps of a colorblind-checked palette: blue `#338ced` and orange
`#e76624` on a `#191919` surface. Both pass the lightness, chroma,
CVD-separation and contrast checks. Bars are a single hue with values printed
on them, and gridlines are recessive. `analytics export` writes the same charts
and tables into one self-contained HTML file. It's about 4.6 MB, because
Plotly is embedded so the report opens offline.

## Batch pipeline

```powershell
python main.py pipeline run
```

This runs the following steps in order and prints one line per step
(`OK`, `WARN`, `SKIP` or `FAIL`). A failed step doesn't stop the steps after
it that don't depend on it.

| Step | What it does | Skipped when |
|---|---|---|
| preflight | Checks the `.env` sender settings, Gmail authorization (and that it matches `GMAIL_SENDER`) and the Gemini key | never; problems are warnings |
| candidates | Loads and validates the candidates file and syncs it to the database. **If this fails, the run stops.** | never |
| discovery | Queries the configured job APIs and RSS/Atom feeds for every candidate role | no APIs or feeds are configured (`--skip-discovery` also skips it) |
| filter | Filters new jobs and matches them to active candidates | never |
| tailor | Creates a tailored resume for each new match (`--tailor-limit`, default 50) | never |
| replies | Syncs Gmail replies, opt-outs and bounces | Gmail isn't authorized |
| outreach | Drafts emails, in Gmail Drafts or as local `.eml` files when Gmail isn't ready | the sender settings are missing |
| followups | Drafts follow-ups for silent threads that are due | the sender settings are missing |
| send | Sends **already-approved** emails and follow-ups, only with `--send-approved` and a typed `SEND` (or `--yes`) | by default |
| summary | Shows how many items are waiting for your approval, plus all-time totals | never |

This replaces the original design's "Test/Live mode", in which Live sent
automatically. Here a person approves every email, and `--send-approved` only
sends what was already approved.

### Automation (Windows Task Scheduler)

`scripts\run_pipeline.ps1` runs the pipeline unattended and appends every run
to `logs\pipeline_runs.log`. Two tasks live in Task Scheduler under the
**C2C Outreach** folder:

| Task | When | Runs | Sends? |
|---|---|---|---|
| **Morning drafts** | daily 9:00 AM | `pipeline run`: discovery (job APIs/feeds), filter, tailor, reply sync, draft emails and follow-ups | Never |
| **Evening send** | daily 6:00 PM | `pipeline run --send-approved --yes`: same steps, then sends **only what you approved** that day | Approved items only |

Both tasks:
- run as you, only while you're logged in, which Word needs to make PDFs;
- catch up at next login if the PC was off at the scheduled time;
- stop after 2 hours;
- never run twice at once.

**Your daily part** (about 5 minutes):
1. Paste any new recruiter posts:
   ```powershell
   python main.py discover post "<url>" --text-file post.txt
   ```
   Posts you add before 9 AM are processed in the morning run; later ones in the evening run (or run `python main.py pipeline run` yourself).
2. Approve the morning's drafts:
   ```powershell
   python main.py outreach review
   ```
   ```powershell
   python main.py followups review
   ```
3. The 6 PM run sends what you approved. To send right away instead:
   ```powershell
   python main.py outreach send
   ```

**Inactive candidates** get no tailoring, no outreach drafts and no follow-ups,
even if they have older matches. Set `"active": false` in your candidates file
(`data\candidates.json`) to pause someone. The file is the source of truth, so
a CLI `candidates deactivate` is overwritten on the next sync.

**Managing the tasks** (run each command on its own):
```powershell
Get-ScheduledTask -TaskPath "\C2C Outreach\" | Get-ScheduledTaskInfo
```
```powershell
Start-ScheduledTask -TaskPath "\C2C Outreach\" -TaskName "Morning drafts"
```
```powershell
Disable-ScheduledTask -TaskPath "\C2C Outreach\" -TaskName "Evening send"
```
```powershell
Get-Content logs\pipeline_runs.log -Tail 30
```

The commands check last results, run a task now, pause the auto-send, and show
the latest runs.

**Gmail sign-in renewal:** while the Google app is in *Testing* mode, the
sign-in expires after 7 days. The scheduled runs then report
`preflight … Gmail not usable`: drafts are saved locally only, and replies
aren't synced. Run `python main.py gmail auth` weekly, or publish the app to
remove the limit.

## Compliance and safety summary

- **No scraping of LinkedIn or other job boards, and no login automation.**
  Posts are pasted in by you. Other pages are fetched only when robots.txt
  allows it, with an honest User-Agent and per-host rate limiting.
- **No invented qualifications.** Resume and follow-up AI output is checked for
  each of these, and rejected if it fails:
  - technologies the candidate doesn't show (checked per role);
  - new numbers or metrics;
  - certification claims;
  - changed skill lists;
  - the wrong candidate name.
- **A human approves every email.** Drafting never sends. Sending needs an
  approval per email and a typed `SEND`.
- **Anti-spam:**
  - your postal address and an opt-out line are in every email;
  - unsubscribe replies are detected automatically;
  - opt-outs and bounces are suppressed;
  - per-recruiter cooldowns and daily caps apply;
  - each email goes only to the address the recruiter published.
- **Least-privilege Gmail access:** OAuth with the `gmail.compose` and
  `gmail.readonly` scopes. There is no password, and you can revoke access at
  any time. Tokens and `.env` are git-ignored.

This is engineering guidance, not legal advice.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, or run `.\.venv\Scripts\python.exe main.py ...` directly |
| `Gmail is not set up` | Follow *One-time Gmail setup* above, then `python main.py gmail auth` |
| `Gmail is authorized as X, but GMAIL_SENDER is Y` | Set `GMAIL_SENDER` to the account you authorized, or re-run `gmail auth` with the right account |
| `Gemini model ... was not found` | `python main.py resume models`, then set `GEMINI_MODEL` to a listed model |
| `No summary, skills or experience sections were recognized` | `python main.py resume parse <slug> -v` shows how the resume was read; use standard section headings, or supply a DOCX instead of a scanned PDF |
| `Cannot write ... is it open in Word?` | Close the tailored resume in Word and run again with `--force` |
| PDF export skipped | Microsoft Word isn't installed. DOCX output still works; set `RESUME_PDF_EXPORT=never` to silence the note |
| A follow-up wasn't drafted | `python main.py followups due` shows eligibility; replies, bounces, opt-outs, `MAX_FOLLOWUPS` or a cancelled follow-up stop it |
| Anything else | Details are in `logs\app.log` |

## Tests

```powershell
python -m pytest
```

## Adding a candidate

1. Copy `data/samples/sample_candidates.json` to `data/candidates.json`.
2. Set `CANDIDATES_FILE=data/candidates.json` in `.env`.
3. Add an entry. Required fields: `slug` (lowercase, a-z 0-9 _), `name`,
   `email`, `primary_role`, `skills`. Optional fields: `phone`, `linkedin_url`,
   `location`, `open_to_relocation`, `work_authorization`, `availability`,
   `experience_years`, `target_roles`, `resumes` (.docx/.pdf paths, first is
   primary), `exclusion_keywords`, `active`, `notes`.
4. Put the resume under `clients/<slug>/`.
5. Run `python main.py config-check`, then `python main.py candidates sync`.

Only add candidates who have authorized you to market their profile.

## Project layout

```
c2c-recruitment-platform/
├── main.py                 CLI entry point, interactive menu
├── pipeline.py             Batch pipeline (all steps, drafts only unless --send-approved)
├── setup.ps1               One-time Windows setup
├── client_config.py        Candidate profiles, validation, keyword lists
├── database.py             SQLite access, migrations, repositories
├── job_discovery.py        Manual posts, page fetch, APIs, feeds, file import
├── job_filter.py           Bench/C2C/US filters, role domains, skill matching, scoring
├── resume_customizer.py    Resume parsing, Gemini/basic tailoring, guardrails, DOCX writer
├── gmail_sender.py         Gmail OAuth client, email composer, outreach draft/approve/send
├── reply_detector.py       Gmail reply sync: match, classify, suppress opt-outs and bounces
├── followup_sender.py      Threaded follow-up drafting, approval and sending
├── analytics.py            Metrics, per-candidate performance, charts, HTML/CSV export
├── dashboard.py            Streamlit dashboard (read-only, dark theme)
├── .streamlit/config.toml  Dashboard theme
├── data/templates/         Editable outreach email template
├── core/word_pdf.py        Word COM PDF export with cross-process lock
├── core/sample_resumes.py  Generates the three sample resumes
├── core/
│   ├── settings.py         .env loading and validation
│   ├── logging_setup.py    Console + rotating file logs (logs/app.log)
│   └── utils.py            Hashing, e-mail normalization, timestamps
├── migrations/             Versioned SQL migrations (NNNN_name.sql)
├── data/samples/           Sample candidates and jobs
├── clients/<slug>/         Candidate resumes
├── output/                 Tailored resumes (generated)
├── credentials/            Gmail OAuth files (git-ignored)
├── logs/                   Application logs
└── tests/                  pytest suite
```


## Database

Tables: `candidates`, `candidate_skills`, `candidate_target_roles`,
`candidate_resumes`, `jobs`, `job_matches`, `tailored_resumes`, `outreach`,
`followups`, `replies`, `opt_outs`, `activity_log`, `discovery_runs`, `sync_state`, `schema_migrations`.

- Jobs are de-duplicated by URL and by a content hash of title, company,
  description and contact email (whitespace and case are ignored).
- Each outreach row is unique per (candidate, job).
- To change the schema, add a new file such as `migrations/0002_add_rate.sql`.
  Never edit an applied migration: the runner checksums applied files and
  refuses to run if one has changed. Migration files must not contain
  `BEGIN`/`COMMIT`, because the runner wraps each one in a transaction.

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1 | Project setup and database | Done |
| 2 | Candidate management and job discovery | Done |
| 3 | Job filtering and matching | Done |
| 4 | AI resume customization | Done |
| 5 | Gmail integration (drafts + approval) | Done |
| 6 | Follow-ups and reply sync | Done |
| 7 | Analytics dashboard (Streamlit, dark theme) | Done |
| 8 | Integration and end-to-end testing | Done |
