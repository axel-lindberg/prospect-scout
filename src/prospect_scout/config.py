"""Settings from .env and the ICP config from config/icp.yaml."""

from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """App settings. Every secret is optional so a missing key never crashes the app;
    the module that needs a key checks for it when it is used."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_parse_none_str="none")

    openai_api_key: str | None = None
    extract_model: str = "gpt-4.1-mini"
    draft_model: str = "gpt-4.1-mini"
    # USD per 1M tokens for extract_model (gpt-4.1-mini list price, checked 2026-12-03)
    extract_temperature: float | None = 0.0  # None = provider default (needed for reasoning models)
    extract_input_usd_per_mtok: float = 0.40
    extract_output_usd_per_mtok: float = 1.60
    extract_cached_input_usd_per_mtok: float = 0.10
    # After verify, send failed fields back once for an exact quote (or null), then verify again.
    extract_repair: bool = True
    hubspot_token: str | None = None
    slack_webhook_url: str | None = None
    webhook_secret: str | None = None

    user_agent: str = "prospect-scout (+https://github.com/axel-lindberg/prospect-scout)"
    # Ask for English pages. Many sites honour this over IP geolocation; some (e.g. Klarna) don't.
    accept_language: str = "en-US,en;q=0.9"
    db_path: Path = ROOT / "data" / "cache" / "prospect_scout.db"
    cache_ttl_days: int = 7
    fetch_timeout_s: float = 10.0
    max_pages: int = 4
    max_chars: int = 15_000


def get_settings() -> Settings:
    """Load settings from the environment and .env (if present)."""
    return Settings()


def load_icp(path: Path = ROOT / "config" / "icp.yaml") -> dict[str, Any]:
    """Load the target-customer profile. Returned raw for now; validated in M3."""
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)
