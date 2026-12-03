"""Pydantic models (PLAN.md §4).

Written for OpenAI strict structured outputs: every field is required, optional values are
`X | None` with no default, and enums are StrEnum.
"""

import datetime as dt
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel


class Evidence(BaseModel):
    """One extracted fact and its proof. value=None means unknown."""

    value: str | None
    source_url: str | None
    quote: str | None  # from the page: one span, or excerpts joined with "..."; <= 300 chars (verify.py)


class PricingModel(StrEnum):
    tiered_subscription = "tiered_subscription"
    per_seat = "per_seat"
    usage_based = "usage_based"
    contact_sales = "contact_sales"
    freemium = "freemium"
    one_time = "one_time"
    unknown = "unknown"


class CustomerType(StrEnum):
    b2b = "b2b"
    b2c = "b2c"
    both = "both"
    unknown = "unknown"


SignalKind = Literal["pricing_change", "new_product", "expansion", "funding", "hiring_pricing_role", "other"]


class ExtractedSignal(BaseModel):
    """A signal as the LLM returns it. Its date is found by code (see Signal)."""

    kind: SignalKind
    evidence: Evidence


class Signal(BaseModel):
    """A pricing-related signal worth mentioning in outreach.

    `date` is never filled by the LLM: verify.py takes it from the page text next to the
    verified quote (dates.find_date). None = no date found."""

    kind: SignalKind
    evidence: Evidence
    date: dt.date | None


class ExtractedProfile(BaseModel):
    """What the LLM fills in: CompanyProfile without domain and pages_used, which code sets."""

    name: Evidence
    one_liner: Evidence
    customer_type: Evidence
    is_software: Evidence
    pricing_model: Evidence
    public_pricing: Evidence
    markets: Evidence
    signals: list[ExtractedSignal]


class FieldFix(BaseModel):
    """Corrected evidence for one field that failed verification (repair step)."""

    field: str  # field id exactly as given, e.g. "markets" or "signals[1]:expansion"
    evidence: Evidence


class RepairResponse(BaseModel):
    fixes: list[FieldFix]


class CompanyProfile(BaseModel):
    domain: str
    name: Evidence
    one_liner: Evidence  # what they sell, in one sentence
    customer_type: Evidence  # value is a CustomerType
    is_software: Evidence  # "yes"/"no"
    pricing_model: Evidence  # value is a PricingModel
    public_pricing: Evidence  # "yes"/"no": prices visible on the site
    markets: Evidence  # e.g. "Nordics", "global"
    signals: list[Signal]
    pages_used: list[str]


class FitResult(BaseModel):
    score: int  # 0-100
    tier: Literal["A", "B", "C"]
    reasons: list[str]  # from rules, e.g. "+20 B2B", "-30 B2C"
    confidence: Literal["high", "medium", "low"]


class DraftResponse(BaseModel):
    """What the LLM fills in for draft.py. Code checks it and builds the EmailDraft."""

    reason_line: str  # one sentence for the sales rep: why this company fits
    subject: str
    body: str
    fact_used: str  # the value of one provided fact, copied exactly


class EmailDraft(BaseModel):
    """First-touch email draft. Never sent; saved as a HubSpot note."""

    subject: str  # <= 8 words
    body: str  # <= 90 words
    fact_used: str  # must match the value of a verified field
    fact_field: str | None  # which verified field it matched, e.g. "markets" or "signals[0]:funding"
    needs_review: bool  # True if a check still failed after one retry
    problems: list[str]  # the checks that failed on the kept draft (empty if it passed)


class RunResult(BaseModel):
    profile: CompanyProfile
    fit: FitResult
    reason_line: str
    email_draft: EmailDraft | None  # None for tier C (no draft)
    dropped_fields: list[str]
    cost_usd: float
    latency_s: float
    hubspot_company_id: str | None
