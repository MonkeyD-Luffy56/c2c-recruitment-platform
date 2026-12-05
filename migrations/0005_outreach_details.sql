-- 0005_outreach_details: what was drafted and how, for review and auditing.

ALTER TABLE outreach ADD COLUMN cc TEXT;
ALTER TABLE outreach ADD COLUMN bcc TEXT;
ALTER TABLE outreach ADD COLUMN attachment_name TEXT;
ALTER TABLE outreach ADD COLUMN eml_path TEXT;          -- local copy of the drafted message
ALTER TABLE outreach ADD COLUMN send_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE outreach ADD COLUMN updated_at TEXT;
CREATE INDEX ix_outreach_created ON outreach(created_at);
CREATE INDEX ix_outreach_sent ON outreach(sent_at);
CREATE INDEX ix_outreach_recruiter_email ON outreach(recruiter_email);
