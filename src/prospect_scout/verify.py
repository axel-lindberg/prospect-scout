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
from urllib.parse import urlsplit

from prospect_scout.dates import find_date
from prospect_scout.schemas import CompanyProfile, CustomerType, Evidence, PricingModel, Signal

log = logging.getLogger(__name__)

EVIDENCE_FIELDS = ("name", "one_liner", "customer_type", "is_software", "pricing_model", "public_pricing", "markets")
MAX_QUOTE_CHARS = 300
# A quote shortened with "..." passes if every part is on the page, in order, within
# MAX_SPLIT_SPAN chars from the start of the first part to the end of the last, and each part
# has at least MIN_SPLIT_PART chars. Pricing facts sit in tables, so the LLM quotes several
# cells joined by "..."; the M6 eval measured this (NOTES.md). MAX_QUOTE_CHARS still applies.
MIN_SPLIT_PART = 12
MAX_SPLIT_SPAN = 1500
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
    "price_in_quote",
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
    """yes needs a price in its quote; no must not have one (its own proof contradicts it)."""
    if value == "yes" and not looks_like_price(quote):
        return "no_price_in_quote"
    if value == "no" and looks_like_price(quote):
        return "price_in_quote"
    return None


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
    """Match URLs exactly except for the scheme, a leading "www.", case in the host, surrounding
    whitespace and a trailing slash. fetch.py treats www.x and x as the same site, and the LLM
    often drops the "www." of a page it was shown."""
    s = url.strip()
    parts = urlsplit(s if "://" in s else "//" + s)
    host = (parts.hostname or "").removeprefix("www.")
    rest = parts.path + (f"?{parts.query}" if parts.query else "")
    return (host + rest).rstrip("/")


_ELLIPSIS = re.compile(r"\s*\.\.\.\s*")  # "…" is "..." after NFKC


def find_quote(quote: str, text: str) -> tuple[int, int] | None:
    """(start, end) of a normalized quote in normalized page text, or None.

    An exact match first. Otherwise, if the quote is shortened with "...", every part must be
    found in order (see MIN_SPLIT_PART, MAX_SPLIT_SPAN); the span covers first to last part."""
    if not quote:
        return None
    if (i := text.find(quote)) >= 0:
        return i, i + len(quote)
    parts = [p for p in _ELLIPSIS.split(quote) if p.strip()]
    if len(parts) < 2 or any(len(p) < MIN_SPLIT_PART for p in parts):
        return None
    start = text.find(parts[0])
    while start >= 0:  # try each place the first part occurs
        pos = start + len(parts[0])
        for p in parts[1:]:
            pos = text.find(p, pos)
            if pos < 0 or pos + len(p) - start > MAX_SPLIT_SPAN:
                break
            pos += len(p)
        else:
            return start, pos
        start = text.find(parts[0], start + 1)
    return None


def check_evidence(
    ev: Evidence,
    pages: dict[str, tuple[str, str]],
    allowed: frozenset[str] | None = None,
    quote_check: Callable[[str, str], Reason | None] | None = None,
) -> tuple[Evidence, Reason | None]:
    """Check one Evidence against `pages` ({url_key: [(url, normalized_text), ...]}).

    Returns the cleaned Evidence and None if it passes or is simply unknown, or
    (UNKNOWN, reason) if it was dropped.
    """
    value = (ev.value or "").strip()
    if value.casefold() in UNKNOWN_VALUES:
        return UNKNOWN, None
    if not ev.quote or not ev.quote.strip() or not ev.source_url or not ev.source_url.strip():
        return UNKNOWN, "missing_proof"
    candidates = pages.get(_url_key(ev.source_url))
    if not candidates:
        return UNKNOWN, "unknown_url"
    if len(ev.quote) > MAX_QUOTE_CHARS:
        return UNKNOWN, "quote_too_long"
    quote = normalize(ev.quote)
    page = next((pg for pg in candidates if find_quote(quote, pg[1])), None)
    if page is None:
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
    index: dict[str, list[tuple[str, str]]] = {}
    for url, text in pages.items():  # two fetched URLs can share a key (x/p and www.x/p)
        index.setdefault(_url_key(url), []).append((url, normalize(text)))
    texts = {url: text for pages_ in index.values() for url, text in pages_}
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
            page_text = texts[ev.source_url]  # check_evidence set it to the page the quote was found on
            start, end = find_quote(normalize(ev.quote), page_text)
            signals.append(Signal(kind=sig.kind, evidence=ev, date=find_date(page_text, page_text[start:end])))

    for d in dropped:
        log.info("%s: dropped %s (%s)", profile.domain, d.field, d.reason)
    return VerifyResult(profile.model_copy(update={**updates, "signals": signals}), dropped)
