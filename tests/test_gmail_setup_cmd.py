import hashlib
import json

import pytest

import main

REAL_ENV = main.PROJECT_ROOT / ".env"


def _digest():
    return hashlib.sha256(REAL_ENV.read_bytes()).hexdigest() if REAL_ENV.exists() else None


@pytest.fixture(autouse=True)
def real_env_untouched():
    """Guard: these tests must never modify the project's real .env."""
    before = _digest()
    yield
    assert _digest() == before, "test modified the real .env"


def test_set_env_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# SENDER_NAME=commented\nSENDER_NAME=\nOTHER=1\n", encoding="utf-8")
    main.set_env_values(env, {"SENDER_NAME": "Sam", "NEW_KEY": "x"})
    assert env.read_text(encoding="utf-8").splitlines() == [
        "# SENDER_NAME=commented", "SENDER_NAME=Sam", "OTHER=1", "NEW_KEY=x"]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Settings rooted in tmp_path, so .env and credentials.json live there."""
    for k in ("GMAIL_SENDER", "SENDER_NAME", "SENDER_COMPANY", "SENDER_PHONE", "SENDER_POSTAL_ADDRESS",
              "GMAIL_CREDENTIALS_FILE", "DB_PATH", "LOG_DIR"):
        monkeypatch.setenv(k, "")
    real_load = main.Settings.load
    monkeypatch.setattr(main.Settings, "load", classmethod(
        lambda cls, env_file=None, root=None: real_load(env_file=tmp_path / ".env", root=tmp_path)))
    creds = tmp_path / "credentials" / "credentials.json"
    creds.parent.mkdir()
    creds.write_text(json.dumps({"installed": {"client_id": "1-abc.apps.googleusercontent.com",
                                               "client_secret": "PASTE_CLIENT_SECRET_HERE"}}), encoding="utf-8")
    return tmp_path, creds


def test_gmail_setup_writes_secret_and_env(isolated, monkeypatch, capsys):
    root, creds = isolated
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "GOCSPX-abcdefghijklmnopqrstuv")
    answers = iter(["me@example.com", "Sam Sender", "", "", "1 Main St, Dallas, TX"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main.main(["gmail", "setup"]) == 0
    saved = json.loads(creds.read_text(encoding="utf-8"))["installed"]
    assert saved["client_secret"] == "GOCSPX-abcdefghijklmnopqrstuv"
    assert saved["client_id"] == "1-abc.apps.googleusercontent.com"
    env = (root / ".env").read_text(encoding="utf-8")
    assert "SENDER_NAME=Sam Sender" in env and "SENDER_POSTAL_ADDRESS=1 Main St, Dallas, TX" in env
    out = capsys.readouterr().out
    assert "abcdefghijklmnopqrstuv" not in out               # the secret is never printed


def test_gmail_setup_rejects_bad_secret(isolated, monkeypatch):
    _, creds = isolated
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "not-a-secret")
    assert main.main(["gmail", "setup"]) == 1
    assert "PASTE_CLIENT_SECRET_HERE" in creds.read_text(encoding="utf-8")


def test_gmail_setup_keeps_one_copy_of_a_repeated_paste(isolated, monkeypatch, capsys):
    root, creds = isolated
    one = "GOCSPX-abcdefghijklmnopqrstuvwxyz1"
    monkeypatch.setattr("getpass.getpass", lambda prompt="": one * 3)
    answers = iter(["", "Sam Sender", "", "", "100 Main St, Dallas, TX 75201"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setenv("GMAIL_SENDER", "me@example.com")
    assert main.main(["gmail", "setup"]) == 0
    assert json.loads(creds.read_text(encoding="utf-8"))["installed"]["client_secret"] == one
    assert "pasted 3 times; one copy was kept" in capsys.readouterr().out


@pytest.mark.parametrize("answers, message", [
    (["yes", "Sam Sender", "", "", "100 Main St, Dallas, TX 75201"], "is not an email address"),
    (["me@example.com", "jdoe1234", "", "", "100 Main St, Dallas, TX 75201"], "first and last name"),
    (["me@example.com", "Sam Sender", "1", "1", "100 Main St, Dallas, TX 75201"], "looks like a placeholder"),
    (["me@example.com", "Sam Sender", "", "", "1"], "real mailing address"),
])
def test_gmail_setup_rejects_bad_answers(isolated, monkeypatch, capsys, answers, message):
    root, _ = isolated
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "GOCSPX-abcdefghijklmnopqrstuv")
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    assert main.main(["gmail", "setup"]) == 1
    assert message in capsys.readouterr().out
    assert not (root / ".env").exists()


def test_gmail_setup_requires_sender_fields(isolated, monkeypatch):
    root, _ = isolated
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "GOCSPX-abcdefghijklmnopqrstuv")
    answers = iter(["me@example.com", "", "", "", ""])       # no name, no postal address
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main.main(["gmail", "setup"]) == 1
    assert not (root / ".env").exists()
