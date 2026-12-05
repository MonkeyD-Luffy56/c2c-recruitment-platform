import json
import shutil

import pytest

import main
from client_config import CandidateProfile, ConfigError, add_candidate_to_file, add_resume, load_candidates

SAMPLE = main.SAMPLE_CANDIDATES


@pytest.fixture
def cand_file(tmp_path):
    dest = tmp_path / "candidates.json"
    shutil.copy(SAMPLE, dest)
    return dest


def new_profile(**kw):
    base = dict(slug="new_person", name="New Person", email="new@example.com",
                primary_role="Go Developer", skills=["Go", "gRPC"])
    base.update(kw)
    return CandidateProfile(**base)


def test_add_candidate_preserves_file(cand_file):
    add_candidate_to_file(cand_file, new_profile())
    data = json.loads(cand_file.read_text(encoding="utf-8"))
    assert "_comment" in data
    assert [c.slug for c in load_candidates(cand_file)][-1] == "new_person"
    with pytest.raises(ConfigError, match="already exists"):
        add_candidate_to_file(cand_file, new_profile())
    with pytest.raises(ConfigError, match="valid address"):
        add_candidate_to_file(cand_file, new_profile(slug="other", email="nope"))


def test_add_candidate_creates_missing_file(tmp_path):
    path = tmp_path / "sub" / "c.json"
    add_candidate_to_file(path, new_profile())
    assert len(load_candidates(path)) == 1


def test_add_resume(cand_file, tmp_path):
    root = tmp_path / "proj"
    src = tmp_path / "Jane_New.docx"
    src.write_bytes(b"fake docx")
    rel = add_resume(cand_file, "jane_doe", src, primary=True, root=root)
    assert rel == "clients/jane_doe/Jane_New.docx"
    assert (root / rel).read_bytes() == b"fake docx"
    jane = [p for p in load_candidates(cand_file) if p.slug == "jane_doe"][0]
    assert jane.resumes[0] == rel and len(jane.resumes) == 2
    # Adding again does not duplicate
    add_resume(cand_file, "jane_doe", src, root=root)
    jane = [p for p in load_candidates(cand_file) if p.slug == "jane_doe"][0]
    assert jane.resumes.count(rel) == 1


def test_add_resume_errors(cand_file, tmp_path):
    txt = tmp_path / "r.txt"
    txt.write_text("x")
    with pytest.raises(ConfigError, match=".docx or .pdf"):
        add_resume(cand_file, "jane_doe", txt, root=tmp_path)
    with pytest.raises(ConfigError, match="not found"):
        add_resume(cand_file, "jane_doe", tmp_path / "missing.pdf", root=tmp_path)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    with pytest.raises(ConfigError, match="No candidate"):
        add_resume(cand_file, "ghost", pdf, root=tmp_path)


@pytest.fixture
def cli_env(tmp_path, monkeypatch, cand_file):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("CANDIDATES_FILE", str(cand_file))
    monkeypatch.setenv("FEEDS_FILE", str(tmp_path / "no-feeds.json"))
    return tmp_path


def test_cli_candidates_new(cli_env, cand_file, monkeypatch, capsys):
    answers = iter(["7", "sam_lee", "Sam Lee", "sam@example.com", "", "", "Denver, CO", "y", "USC", "",
                    "DevOps Engineer", "SRE, Platform Engineer", "Terraform, AWS, Kubernetes", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main.main(["candidates", "new"]) == 0
    sam = [p for p in load_candidates(cand_file) if p.slug == "sam_lee"][0]
    assert sam.open_to_relocation and sam.experience_years == 7.0 and sam.availability == "Immediate"
    assert sam.target_roles == ["SRE", "Platform Engineer"]
    capsys.readouterr()
    main.main(["candidates", "queries", "sam_lee"])
    assert capsys.readouterr().out.split() == ["DevOps", "Engineer", "Platform", "Engineer", "SRE"]


def test_cli_discover_post_and_jobs(cli_env, capsys):
    post = main.PROJECT_ROOT / "data" / "samples" / "sample_linkedin_post.txt"
    url = "https://www.linkedin.com/posts/daniel-kim-12ab_hiring-activity-7265999999999999999-xY"
    assert main.main(["discover", "post", url, "--text-file", str(post)]) == 0
    out = capsys.readouterr().out
    assert "1 new" in out and "daniel.kim@example.com" in out
    assert main.main(["discover", "url", url]) == 1
    assert "does not permit automated access" in capsys.readouterr().err
    assert main.main(["jobs", "list"]) == 0
    assert "Senior React Developer" in capsys.readouterr().out
    assert main.main(["jobs", "show", "1"]) == 0
    assert "Redux Toolkit" in capsys.readouterr().out


def test_cli_discover_run_without_sources(cli_env, capsys):
    main.main(["seed"])
    capsys.readouterr()
    assert main.main(["discover", "run"]) == 0
    assert "no sources are configured" in capsys.readouterr().out
