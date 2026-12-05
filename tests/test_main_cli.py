"""End-to-end CLI tests against a temporary database."""
import pytest

import main
from database import discover_migrations


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("GMAIL_TOKEN_FILE", str(tmp_path / "creds" / "token.json"))
    return tmp_path


def test_init_seed_and_status(cli_env, capsys):
    assert main.main(["init"]) == 0
    assert main.main(["seed"]) == 0
    assert main.main(["seed"]) == 0  # idempotent
    out = capsys.readouterr().out
    assert "Sample jobs imported: 8 new" in out
    assert "0 new, 8 already present" in out

    assert main.main(["db", "status"]) == 0
    out = capsys.readouterr().out
    assert f"Schema version: {len(discover_migrations())}" in out
    assert "job_matches             0" in out  # zero counts are printed, not blank


def test_candidate_commands(cli_env, capsys):
    main.main(["seed"])
    capsys.readouterr()
    assert main.main(["candidates", "list"]) == 0
    assert "jane_doe" in capsys.readouterr().out
    assert main.main(["candidates", "deactivate", "jane_doe"]) == 0
    assert "jane_doe is now inactive" in capsys.readouterr().out
    main.main(["candidates", "list", "--active"])
    assert "jane_doe" not in capsys.readouterr().out
    assert main.main(["candidates", "show", "missing_person"]) == 1


def test_optout_commands(cli_env, capsys):
    main.main(["init"])
    assert main.main(["optout", "add", "X@Example.com", "--reason", "asked"]) == 0
    assert main.main(["optout", "add", "x@example.com"]) == 0
    out = capsys.readouterr().out
    assert "Added." in out and "Already on the opt-out list." in out


def test_sync_with_invalid_file_returns_error(cli_env, capsys):
    bad = cli_env / "bad.json"
    bad.write_text('{"candidates": [{"slug": "x"}]}', encoding="utf-8")
    assert main.main(["candidates", "sync", "--file", str(bad)]) == 1
    assert "missing required fields" in capsys.readouterr().err
