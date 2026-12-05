-- 0002_discovery_runs: audit trail of each job-discovery request.

CREATE TABLE discovery_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT    NOT NULL,
    query        TEXT,
    started_at   TEXT    NOT NULL,
    finished_at  TEXT    NOT NULL,
    fetched      INTEGER NOT NULL DEFAULT 0,
    created      INTEGER NOT NULL DEFAULT 0,
    duplicates   INTEGER NOT NULL DEFAULT 0,
    errors       INTEGER NOT NULL DEFAULT 0,
    error_detail TEXT              -- JSON array of messages
);
CREATE INDEX ix_discovery_runs_started ON discovery_runs(started_at);
CREATE INDEX ix_jobs_source ON jobs(source);
