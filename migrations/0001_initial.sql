-- 0001_initial: core schema.
-- Migration files must NOT contain BEGIN/COMMIT; the runner wraps each file
-- in a single transaction together with its schema_migrations record.

CREATE TABLE candidates (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    slug              TEXT    NOT NULL UNIQUE,
    name              TEXT    NOT NULL,
    email             TEXT    NOT NULL,
    phone             TEXT,
    linkedin_url      TEXT,
    location          TEXT,
    open_to_relocation INTEGER NOT NULL DEFAULT 0 CHECK (open_to_relocation IN (0, 1)),
    work_authorization TEXT,
    availability      TEXT,
    experience_years  REAL,
    primary_role      TEXT    NOT NULL,
    exclusion_keywords TEXT   NOT NULL DEFAULT '[]',   -- JSON array
    active            INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    notes             TEXT,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL
);

CREATE TABLE candidate_skills (
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    skill        TEXT    NOT NULL,
    PRIMARY KEY (candidate_id, skill)
);

CREATE TABLE candidate_target_roles (
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    role         TEXT    NOT NULL,
    PRIMARY KEY (candidate_id, role)
);

CREATE TABLE candidate_resumes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    path         TEXT    NOT NULL,
    format       TEXT    NOT NULL CHECK (format IN ('docx', 'pdf')),
    is_primary   INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    UNIQUE (candidate_id, path)
);

CREATE TABLE jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT    NOT NULL,          -- manual_url, rss, api:<name>, json, sample ...
    external_id     TEXT,
    url             TEXT,
    title           TEXT    NOT NULL,
    company         TEXT,
    location        TEXT,
    description     TEXT    NOT NULL DEFAULT '',
    employment_type TEXT,
    contact_name    TEXT,
    contact_email   TEXT,
    posted_at       TEXT,
    imported_at     TEXT    NOT NULL,
    content_hash    TEXT    NOT NULL UNIQUE,
    is_us_based     INTEGER CHECK (is_us_based IN (0, 1)),   -- NULL = not evaluated
    is_c2c          INTEGER CHECK (is_c2c IN (0, 1)),
    filter_status   TEXT    NOT NULL DEFAULT 'unprocessed'
                    CHECK (filter_status IN ('unprocessed', 'relevant', 'rejected')),
    filter_reason   TEXT,
    raw_json        TEXT
);
CREATE UNIQUE INDEX ux_jobs_url ON jobs(url) WHERE url IS NOT NULL;
CREATE INDEX ix_jobs_filter_status ON jobs(filter_status);
CREATE INDEX ix_jobs_contact_email ON jobs(contact_email);

CREATE TABLE job_matches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    candidate_id   INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    score          REAL    NOT NULL,
    matched_skills TEXT    NOT NULL DEFAULT '[]',   -- JSON array
    status         TEXT    NOT NULL DEFAULT 'matched'
                   CHECK (status IN ('matched', 'rejected', 'resume_ready', 'drafted')),
    reason         TEXT,
    created_at     TEXT    NOT NULL,
    UNIQUE (job_id, candidate_id)
);

CREATE TABLE tailored_resumes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id  INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_resume TEXT    NOT NULL,
    output_path   TEXT    NOT NULL,
    model         TEXT,
    created_at    TEXT    NOT NULL,
    UNIQUE (candidate_id, job_id)
);

CREATE TABLE outreach (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id     INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    job_id           INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    recruiter_name   TEXT,
    recruiter_email  TEXT    NOT NULL,
    subject          TEXT    NOT NULL,
    body             TEXT    NOT NULL,
    attachment_path  TEXT,
    status           TEXT    NOT NULL DEFAULT 'drafted'
                     CHECK (status IN ('drafted', 'approved', 'sent', 'failed', 'cancelled')),
    gmail_draft_id   TEXT,
    gmail_message_id TEXT,
    gmail_thread_id  TEXT,
    rfc_message_id   TEXT,          -- RFC 822 Message-ID header, used for threading
    error            TEXT,
    created_at       TEXT    NOT NULL,
    approved_at      TEXT,
    sent_at          TEXT,
    replied          INTEGER NOT NULL DEFAULT 0 CHECK (replied IN (0, 1)),
    replied_at       TEXT,
    followup_count   INTEGER NOT NULL DEFAULT 0,
    last_followup_at TEXT,
    UNIQUE (candidate_id, job_id)
);
CREATE INDEX ix_outreach_status ON outreach(status);
CREATE INDEX ix_outreach_recruiter ON outreach(candidate_id, recruiter_email);
CREATE INDEX ix_outreach_thread ON outreach(gmail_thread_id);

CREATE TABLE followups (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    outreach_id      INTEGER NOT NULL REFERENCES outreach(id) ON DELETE CASCADE,
    sequence         INTEGER NOT NULL,
    subject          TEXT    NOT NULL,
    body             TEXT    NOT NULL,
    status           TEXT    NOT NULL DEFAULT 'drafted'
                     CHECK (status IN ('drafted', 'approved', 'sent', 'failed', 'cancelled')),
    gmail_draft_id   TEXT,
    gmail_message_id TEXT,
    error            TEXT,
    created_at       TEXT    NOT NULL,
    approved_at      TEXT,
    sent_at          TEXT,
    UNIQUE (outreach_id, sequence)
);

CREATE TABLE replies (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    outreach_id      INTEGER NOT NULL REFERENCES outreach(id) ON DELETE CASCADE,
    gmail_message_id TEXT    NOT NULL UNIQUE,
    from_email       TEXT    NOT NULL,
    subject          TEXT,
    snippet          TEXT,
    received_at      TEXT    NOT NULL,
    is_opt_out       INTEGER NOT NULL DEFAULT 0 CHECK (is_opt_out IN (0, 1))
);

CREATE TABLE opt_outs (
    email      TEXT PRIMARY KEY,
    reason     TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE activity_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    event       TEXT    NOT NULL,
    entity_type TEXT,
    entity_id   INTEGER,
    details     TEXT            -- JSON object
);
CREATE INDEX ix_activity_event ON activity_log(event);
