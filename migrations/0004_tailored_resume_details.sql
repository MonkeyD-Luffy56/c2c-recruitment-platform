-- 0004_tailored_resume_details: PDF output, engine and change report per tailored resume.

ALTER TABLE tailored_resumes ADD COLUMN pdf_path TEXT;
ALTER TABLE tailored_resumes ADD COLUMN engine TEXT;
ALTER TABLE tailored_resumes ADD COLUMN report TEXT;      -- JSON: changes, rejected proposals, gaps
ALTER TABLE tailored_resumes ADD COLUMN updated_at TEXT;
