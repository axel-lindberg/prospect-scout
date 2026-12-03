"""Settings from .env and the ICP config from config/icp.yaml."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from prospect_scout.schemas import CustomerType, PricingModel, SignalKind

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
    # Draft step (M4): reason line + first email, from verified facts only.
    draft_temperature: float | None = 0.0
    draft_input_usd_per_mtok: float = 0.40  # USD per 1M tokens for draft_model
    draft_output_usd_per_mtok: float = 1.60
    draft_cached_input_usd_per_mtok: float = 0.10
    # Who the email is from. Kept generic; set your own in .env. The LLM may use only this
    # and the verified facts, so any claim about the sender must be written here.
    sender_description: str = (
        "We build software that helps B2B software companies find out what their customers are "
        "willing to pay, so they can set and test prices with data instead of guesses."
    )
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


YesNo = Literal["yes", "no"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)  # a typo in icp.yaml is an error


class ICPRules(_Strict):
    """Points per field value. A value that is not listed (or unknown) scores 0."""

    customer_type: dict[CustomerType, int] = {}
    is_software: dict[YesNo, int] = {}
    pricing_model: dict[PricingModel, int] = {}
    public_pricing: dict[YesNo, int] = {}
    signal: dict[SignalKind, int] = {}  # per signal kind, counted once per kind

    @field_validator("is_software", "public_pricing", mode="before")
    @classmethod
    def _yaml_booleans(cls, v):
        """YAML reads an unquoted `yes:` as True; accept it as "yes"."""
        if isinstance(v, dict):
            return {({True: "yes", False: "no"}.get(k, k) if isinstance(k, bool) else k): w for k, w in v.items()}
        return v

    @field_validator("customer_type", "pricing_model")
    @classmethod
    def _no_unknown(cls, v: dict):
        if "unknown" in v:
            raise ValueError("unknown never scores: unknown fields are left out, not weighted")
        return v


class SignalPolicy(_Strict):
    max_age_days: int = Field(365, gt=0)  # older signals don't score
    count_undated: bool = False  # score signals with no date found next to their quote


class Tiers(_Strict):
    A: int = Field(ge=0, le=100)  # score >= A -> tier A
    B: int = Field(ge=0, le=100)  # score >= B -> tier B, else C

    @model_validator(mode="after")
    def _ordered(self):
        if self.A <= self.B:
            raise ValueError(f"tier A threshold ({self.A}) must be above B ({self.B})")
        return self


class ICP(_Strict):
    """The target-customer profile from config/icp.yaml (PLAN.md §5.4)."""

    base: int
    rules: ICPRules
    signals: SignalPolicy = SignalPolicy()
    tiers: Tiers


def load_icp(path: Path = ROOT / "config" / "icp.yaml") -> ICP:
    """Load and validate the target-customer profile. Raises pydantic.ValidationError on a bad file."""
    with open(path, encoding="utf-8") as f:
        return ICP.model_validate(yaml.safe_load(f))
