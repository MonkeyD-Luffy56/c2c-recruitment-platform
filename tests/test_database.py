import sqlite3

import pytest

from database import Database, DatabaseError, MigrationError, discover_migrations

LATEST = len(discover_migrations())


# ---------------------------------------------------------------- migrations
def test_initialize_creates_all_tables(db):
    counts = db.table_counts()
    for table in ("candidates", "jobs", "outreach", "followups", "replies", "opt_outs", "activity_log"):
        assert table in counts
    assert db.schema_version() == LATEST


def test_migrate_is_idempotent(db):
    assert db.migrate() == []
    assert db.schema_version() == LATEST


def test_new_migration_is_applied(tmp_path, migrations_copy):
    database = Database(tmp_path / "m.db", migrations_dir=migrations_copy)
    database.migrate()
    (migrations_copy / "0099_add_column.sql").write_text(
        "ALTER TABLE jobs ADD COLUMN rate TEXT;", encoding="utf-8")
    assert database.migrate() == [99]
    with database.reader() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert "rate" in cols


def test_failed_migration_rolls_back(tmp_path, migrations_copy):
    database = Database(tmp_path / "m.db", migrations_dir=migrations_copy)
    database.migrate()
    (migrations_copy / "0099_broken.sql").write_text(
        "CREATE TABLE partial (id INTEGER);\nTHIS IS NOT SQL;", encoding="utf-8")
    with pytest.raises(MigrationError):
        database.migrate()
    assert database.schema_version() == LATEST
    with database.reader() as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='partial'").fetchone() is None


def test_edited_applied_migration_is_detected(tmp_path, migrations_copy):
    database = Database(tmp_path / "m.db", migrations_dir=migrations_copy)
    database.migrate()
    f = migrations_copy / "0001_initial.sql"
    f.write_text(f.read_text(encoding="utf-8") + "\n-- edited\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="modified"):
        database.migrate()


def test_migration_with_transaction_statement_is_rejected(migrations_copy):
    (migrations_copy / "0099_tx.sql").write_text("BEGIN;\nSELECT 1;\nCOMMIT;", encoding="utf-8")
    with pytest.raises(MigrationError, match="BEGIN"):
        discover_migrations(migrations_copy)


def test_bad_migration_filename_is_rejected(migrations_copy):
    (migrations_copy / "add_stuff.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationError, match="name"):
        discover_migrations(migrations_copy)


def test_foreign_keys_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO job_matches (job_id, candidate_id, score, created_at) VALUES (999, 999, 1, 'x')")


# ---------------------------------------------------------------- candidates
def test_upsert_and_get_candidate(db, sample_profile):
    cid = db.upsert_candidate(sample_profile)
    c = db.get_candidate("test_candidate")
    assert c["id"] == cid
    assert c["email"] == "test.candidate@example.com"  # normalized
    assert c["skills"] == ["Java", "Kafka", "Spring Boot"]
    assert set(c["target_roles"]) == {"Java Developer", "Backend Engineer"}
    assert c["resumes"][0]["format"] == "docx" and c["resumes"][0]["is_primary"] == 1
    assert c["exclusion_keywords"] == ["android"]
    assert db.get_candidate(cid)["slug"] == "test_candidate"


def test_upsert_updates_and_replaces_children(db, sample_profile):
    cid = db.upsert_candidate(sample_profile)
    sample_profile.update(name="Renamed", skills=["Python"])
    assert db.upsert_candidate(sample_profile) == cid
    c = db.get_candidate("test_candidate")
    assert c["name"] == "Renamed"
    assert c["skills"] == ["Python"]
    assert len(db.list_candidates()) == 1


def test_upsert_rejects_missing_fields(db, sample_profile):
    del sample_profile["email"]
    with pytest.raises(DatabaseError, match="email"):
        db.upsert_candidate(sample_profile)


def test_upsert_rejects_bad_resume_format_and_rolls_back(db, sample_profile):
    sample_profile["resumes"] = ["resume.txt"]
    with pytest.raises(DatabaseError):
        db.upsert_candidate(sample_profile)
    assert db.list_candidates() == []


def test_activate_deactivate(db, sample_profile):
    db.upsert_candidate(sample_profile)
    assert db.set_candidate_active("test_candidate", False)
    assert db.list_candidates(active_only=True) == []
    assert not db.set_candidate_active("nobody", True)


def test_delete_candidate_cascades(db, sample_profile):
    cid = db.upsert_candidate(sample_profile)
    with db.transaction() as conn:
        conn.execute("DELETE FROM candidates WHERE id=?", (cid,))
    counts = db.table_counts()
    assert counts["candidate_skills"] == 0
    assert counts["candidate_resumes"] == 0


# ---------------------------------------------------------------- jobs
JOB = {
    "source": "test",
    "url": "https://jobs.example.com/1",
    "title": "Java Developer",
    "company": "Acme",
    "description": "C2C Java role in Dallas, TX",
    "contact_email": "Recruiter@Example.com",
}


def test_insert_job_and_dedupe_by_url(db):
    job_id, created = db.insert_job(JOB)
    assert created
    again_id, created_again = db.insert_job({**JOB, "description": "different text"})
    assert (again_id, created_again) == (job_id, False)
    assert db.get_job(job_id)["contact_email"] == "recruiter@example.com"


def test_insert_job_dedupe_by_content_without_url(db):
    job = {k: v for k, v in JOB.items() if k != "url"}
    first, _ = db.insert_job(job)
    second, created = db.insert_job({**job, "description": "  C2C   JAVA role in Dallas, TX "})
    assert second == first and not created


def test_insert_job_requires_title(db):
    with pytest.raises(DatabaseError):
        db.insert_job({"source": "test", "title": ""})


def test_list_jobs_filter(db):
    db.insert_job(JOB)
    assert len(db.list_jobs(filter_status="unprocessed")) == 1
    assert db.list_jobs(filter_status="relevant") == []


# ---------------------------------------------------------------- opt-outs & activity
def test_opt_out(db):
    assert db.add_opt_out("Someone@Example.com", "asked to stop")
    assert not db.add_opt_out("someone@example.com")
    assert db.is_opted_out("SOMEONE@example.com")
    assert not db.is_opted_out("other@example.com")
    assert not db.is_opted_out(None)


def test_activity_logged(db, sample_profile):
    db.upsert_candidate(sample_profile)
    db.insert_job(JOB)
    events = [a["event"] for a in db.recent_activity()]
    assert "candidate_upserted" in events and "job_imported" in events
