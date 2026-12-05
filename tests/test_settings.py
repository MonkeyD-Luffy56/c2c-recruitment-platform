import pytest

from core.settings import Settings, SettingsError

ENV_KEYS = ("DB_PATH", "FOLLOWUP_AFTER_DAYS", "LOG_LEVEL", "GEMINI_API_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    # setenv-then-delenv makes monkeypatch remove anything load_dotenv adds during the test.
    for k in ENV_KEYS:
        monkeypatch.setenv(k, "placeholder")
        monkeypatch.delenv(k)


def test_defaults_resolve_relative_to_root(tmp_path):
    s = Settings.load(env_file=tmp_path / "missing.env", root=tmp_path)
    assert s.db_path == tmp_path / "data" / "c2c.db"
    assert s.followup_after_days == 7
    assert s.gemini_api_key == ""


def test_env_file_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DB_PATH=custom/x.db\nFOLLOWUP_AFTER_DAYS=3\nGEMINI_API_KEY=abc\n", encoding="utf-8")
    s = Settings.load(env_file=env, root=tmp_path)
    assert s.db_path == tmp_path / "custom" / "x.db"
    assert s.followup_after_days == 3
    assert s.integration_status()["Gemini API key"].startswith("configured")
    assert "abc" not in str(s.integration_status())


@pytest.mark.parametrize("line, msg", [
    ("FOLLOWUP_AFTER_DAYS=soon", "integer"),
    ("FOLLOWUP_AFTER_DAYS=0", ">= 1"),
    ("LOG_LEVEL=LOUD", "LOG_LEVEL"),
])
def test_invalid_values(tmp_path, line, msg):
    env = tmp_path / ".env"
    env.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(SettingsError, match=msg):
        Settings.load(env_file=env, root=tmp_path)
