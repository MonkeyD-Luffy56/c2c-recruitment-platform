-- 0006_followups_and_replies: threaded follow-ups, reply classification, sync state.

ALTER TABLE followups ADD COLUMN attachment_path TEXT;
ALTER TABLE followups ADD COLUMN attachment_name TEXT;
ALTER TABLE followups ADD COLUMN eml_path TEXT;
ALTER TABLE followups ADD COLUMN gmail_thread_id TEXT;
ALTER TABLE followups ADD COLUMN rfc_message_id TEXT;
ALTER TABLE followups ADD COLUMN in_reply_to TEXT;      -- Message-ID this follow-up replies to
ALTER TABLE followups ADD COLUMN references_ids TEXT;   -- full References header
ALTER TABLE followups ADD COLUMN value_source TEXT;     -- 'ai' or 'template'
ALTER TABLE followups ADD COLUMN send_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE followups ADD COLUMN updated_at TEXT;
CREATE INDEX ix_followups_status ON followups(status);

ALTER TABLE replies ADD COLUMN kind TEXT NOT NULL DEFAULT 'reply';   -- reply, opt_out, auto_reply, bounce
ALTER TABLE replies ADD COLUMN matched_by TEXT;                      -- thread or address
ALTER TABLE replies ADD COLUMN gmail_thread_id TEXT;
CREATE INDEX ix_replies_outreach ON replies(outreach_id);

ALTER TABLE outreach ADD COLUMN bounced INTEGER NOT NULL DEFAULT 0;

CREATE TABLE sync_state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL
);
