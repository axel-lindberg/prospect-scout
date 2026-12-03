"""Deterministic fact check (PLAN.md §5.3): every kept value must be backed by a quote that
appears word for word in the fetched text of its source page. No LLM here.

A field that fails is set to unknown (all-None Evidence) and recorded as dropped, with a reason.
"""

import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from prospect_scout.dates import find_date
from prospect_scout.schemas import CompanyProfile, CustomerType, Evidence, PricingModel, Signal

log = logging.getLogger(__name__)

EVIDENCE_FIELDS = ("name", "one_liner", "customer_type", "is_software", "pricing_model", "public_pricing", "markets")
MAX_QUOTE_CHARS = 300
UNKNOWN_VALUES = {"", "unknown", "null", "none", "n/a"}
YES_NO = frozenset({"yes", "no"})

# Allowed values for the enum-like fields; free-text fields are not listed.
ALLOWED: dict[str, frozenset[str]] = {
    "customer_type": frozenset(c.value for c in CustomerType) - {"unknown"},
    "pricing_model": frozenset(p.value for p in PricingModel) - {"unknown"},
    "is_software": YES_NO,
    "public_pricing": YES_NO,
}

Reason = Literal[
    "missing_proof",
    "unknown_url",
    "quote_too_long",
    "quote_not_found",
    "invalid_value",
    "value_not_in_quote",
    "no_price_in_quote",
]

# A price: a digit plus a currency marker ("€49", "49 EUR", "199 kr", "99:-", "30¢"),
# or a percentage fee ("2.9% per transaction").
_CURRENCY = re.compile(r"[$€£¥¢]|(?<![a-z])(usd|eur|gbp|sek|nok|dkk|chf|kr|kronor|kroner)\b|\d\s*:-")
_PERCENT_FEE = re.compile(r"\d\s*%.{0,40}\b(per|each|transaction|transaktion|avgift|fee)")


def looks_like_price(text: str) -> bool:
    """True if `text` (normalized) contains something that reads as a price."""
    return bool(re.search(r"\d", text) and _CURRENCY.search(text)) or bool(_PERCENT_FEE.search(text))


def _name_in_quote(value: str, quote: str) -> Reason | None:
    return None if normalize(value) in quote else "value_not_in_quote"


def _price_in_quote(value: str, quote: str) -> Reason | None:
    return "no_price_in_quote" if value == "yes" and not looks_like_price(quote) else None


# Extra checks that the quote supports the value, not just that it is on the page.
# Each gets the cleaned value and the normalized quote. Most fields can't be checked like
# this (e.g. customer_type); the M6 eval measures how often those are wrong.
QUOTE_CHECKS: dict[str, Callable[[str, str], Reason | None]] = {
    "name": _name_in_quote,
    "public_pricing": _price_in_quote,
}
UNKNOWN = Evidence(value=None, source_url=None, quote=None)

# Typographic characters the LLM may swap for plain ones (or the other way round).
_CHAR_MAP = str.maketrans(
    {
        **dict.fromkeys("‘’‚‛′", "'"),
        **dict.fromkeys("“”„‟″", '"'),
        **dict.fromkeys("‐‑‒–—―−", "-"),
        **dict.fromkeys("​‌‍⁠﻿­", ""),
    }
)
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Dropped:
    field: str  # e.g. "pricing_model" or "signals[1]:funding"
    reason: Reason


@dataclass
class VerifyResult:
    profile: CompanyProfile
    dropped: list[Dropped]

    @property
    def dropped_fields(self) -> list[str]:
        return [d.field for d in self.dropped]


def normalize(text: str) -> str:
    """Unicode NFKC, plain quotes/dashes, collapsed whitespace, case-folded."""
    text = unicodedata.normalize("NFKC", text).translate(_CHAR_MAP)
    return _WS.sub(" ", text).strip().casefold()


def _url_key(url: str) -> str:
    """Match URLs exactly except for surrounding whitespace and a trailing slash."""
    return url.strip().rstrip("/")


def check_evidence(
    ev: Evidence,
    pages: dict[str, tuple[str, str]],
    allowed: frozenset[str] | None = None,
    quote_check: Callable[[str, str], Reason | None] | None = None,
) -> tuple[Evidence, Reason | None]:
    """Check one Evidence against `pages` ({url_key: (url, normalized_text)}).

    Returns the cleaned Evidence and None if it passes or is simply unknown, or
    (UNKNOWN, reason) if it was dropped.
    """
    value = (ev.value or "").strip()
    if value.casefold() in UNKNOWN_VALUES:
        return UNKNOWN, None
    if not ev.quote or not ev.quote.strip() or not ev.source_url or not ev.source_url.strip():
        return UNKNOWN, "missing_proof"
    page = pages.get(_url_key(ev.source_url))
    if page is None:
        return UNKNOWN, "unknown_url"
    if len(ev.quote) > MAX_QUOTE_CHARS:
        return UNKNOWN, "quote_too_long"
    quote = normalize(ev.quote)
    if quote not in page[1]:
        return UNKNOWN, "quote_not_found"
    if allowed is not None:
        value = value.casefold()
        if value not in allowed:
            return UNKNOWN, "invalid_value"
    if quote_check and (reason := quote_check(value, quote)):
        return UNKNOWN, reason
    return Evidence(value=value, source_url=page[0], quote=ev.quote.strip()), None


def verify(profile: CompanyProfile, pages: dict[str, str]) -> VerifyResult:
    """Check every field of `profile` against `pages` ({url: text}, as fetched and shown to the LLM).

    Returns a new profile with unsupported fields set to unknown and unsupported signals
    removed. Each kept signal gets the date found next to its quote on the page (or None).
    The input profile is not modified.
    """
    index = {_url_key(url): (url, normalize(text)) for url, text in pages.items()}
    dropped: list[Dropped] = []
    updates: dict[str, Evidence] = {}

    for name in EVIDENCE_FIELDS:
        ev, reason = check_evidence(getattr(profile, name), index, ALLOWED.get(name), QUOTE_CHECKS.get(name))
        updates[name] = ev
        if reason:
            dropped.append(Dropped(name, reason))

    signals: list[Signal] = []
    for i, sig in enumerate(profile.signals):
        ev, reason = check_evidence(sig.evidence, index)
        if reason:
            dropped.append(Dropped(f"signals[{i}]:{sig.kind}", reason))
        elif ev.value is not None:  # an "unknown" signal says nothing: leave it out silently
            page_text = index[_url_key(ev.source_url)][1]
            signals.append(Signal(kind=sig.kind, evidence=ev, date=find_date(page_text, normalize(ev.quote))))

    for d in dropped:
        log.info("%s: dropped %s (%s)", profile.domain, d.field, d.reason)
    return VerifyResult(profile.model_copy(update={**updates, "signals": signals}), dropped)
