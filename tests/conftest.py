from pathlib import Path

import pytest

from prospect_scout.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings that never read a real .env and use a throwaway database."""
    return Settings(_env_file=None, db_path=tmp_path / "test.db", openai_api_key=None)
