import json

import pytest

from client_config import (
    DEFAULT_EXCLUSION_KEYWORDS,
    CandidateProfile,
    ConfigError,
    load_candidates,
    sync_candidates_to_db,
)
from main import SAMPLE_CANDIDATES


def write(tmp_path, data):
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


BASE = {
    "slug": "jane_doe", "name": "Jane Doe", "email": "jane@example.com",
    "primary_role": "Java Developer", "skills": ["Java"],
}


def test_sample_candidates_file_is_valid():
    profiles = load_candidates(SAMPLE_CANDIDATES)
    assert len(profiles) == 3
    assert {p.slug for p in profiles} == {"jane_doe", "arjun_mehta", "maria_lopez"}


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_candidates(tmp_path / "nope.json")


def test_invalid_json(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_candidates(path)


def test_wrong_shape(tmp_path):
    with pytest.raises(ConfigError, match="'candidates' list"):
        load_candidates(write(tmp_path, [BASE]))


@pytest.mark.parametrize("override, message", [
    ({"email": "not-an-email"}, "not a valid address"),
    ({"slug": "Bad Slug!"}, "slug"),
    ({"skills": []}, "skill"),
    ({"resumes": ["resume.txt"]}, ".docx or .pdf"),
    ({"experience_years": 99}, "between 0 and 60"),
])
def test_validation_errors(tmp_path, override, message):
    with pytest.raises(ConfigError, match=message):
        load_candidates(write(tmp_path, {"candidates": [{**BASE, **override}]}))


def test_missing_required_and_unknown_fields(tmp_path):
    entry = {k: v for k, v in BASE.items() if k != "name"}
    entry["favourite_colour"] = "blue"
    with pytest.raises(ConfigError) as exc:
        load_candidates(write(tmp_path, {"candidates": [entry]}))
    assert "unknown fields" in str(exc.value)


def test_duplicate_slugs(tmp_path):
    with pytest.raises(ConfigError, match="duplicate slug"):
        load_candidates(write(tmp_path, {"candidates": [BASE, BASE]}))


def test_profile_helpers():
    p = CandidateProfile.from_dict({**BASE, "target_roles": ["Backend Engineer"],
                                    "exclusion_keywords": ["Android", "hotlist"]})
    assert p.all_roles == ["Java Developer", "Backend Engineer"]
    excl = p.effective_exclusions
    assert "android" in excl
    assert excl.count("hotlist") == 1
    assert len(excl) == len(DEFAULT_EXCLUSION_KEYWORDS) + 1


def test_sync_to_db(db, tmp_path):
    profiles = load_candidates(SAMPLE_CANDIDATES)
    ids = sync_candidates_to_db(db, profiles)
    assert len(ids) == 3
    jane = db.get_candidate("jane_doe")
    assert "Java Developer" in jane["target_roles"]
    assert "Spring Boot" in jane["skills"]
    # Re-sync is idempotent
    assert sync_candidates_to_db(db, profiles) == ids
