-- 0003_match_tracking: track when a match was last evaluated; faster candidate lookups.

ALTER TABLE job_matches ADD COLUMN updated_at TEXT;
ALTER TABLE job_matches ADD COLUMN breakdown TEXT;   -- JSON: score components
CREATE INDEX ix_job_matches_candidate ON job_matches(candidate_id, status);
CREATE INDEX ix_job_matches_score ON job_matches(score);
