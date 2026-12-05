import shutil
from pathlib import Path

import pytest

from core import settings as settings_module
from database import MIGRATIONS_DIR, Database

REAL_ENV = settings_module.PROJECT_ROOT / ".env"
# Every setting the real .env can hold; cleared so tests never inherit the user's configuration
# (real API keys, real candidates file, real Gmail sender...).
_ENV_KEYS = [line.split("=", 1)[0].strip()
             for line in (settings_module.PROJECT_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
             if "=" in line and not line.lstrip().startswith("#")]


@pytest.fixture(autouse=True)
def hermetic_settings(monkeypatch):
    """Tests never read the project's real .env: it holds live credentials and the user's own data."""
    real_load = settings_module.load_dotenv

    def load_dotenv_except_real(dotenv_path=None, *args, **kwargs):
        if dotenv_path is not None and Path(dotenv_path).resolve() == REAL_ENV.resolve():
            return False
        return real_load(dotenv_path, *args, **kwargs)

    monkeypatch.setattr(settings_module, "load_dotenv", load_dotenv_except_real)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "test.db")
    database.initialize()
    return database


@pytest.fixture
def migrations_copy(tmp_path: Path) -> Path:
    """A writable copy of the real migrations folder."""
    dest = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, dest)
    return dest


@pytest.fixture
def sample_profile() -> dict:
    return {
        "slug": "test_candidate",
        "name": "Test Candidate",
        "email": "Test.Candidate@Example.com",
        "primary_role": "Java Developer",
        "target_roles": ["Java Developer", "Backend Engineer"],
        "skills": ["Java", "Spring Boot", "Kafka"],
        "resumes": ["clients/test/resume.docx"],
        "exclusion_keywords": ["android"],
    }
