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


def looks_like_amount(text: str) -> bool:
    """True if `text` (normalized) has a digit and a currency marker ("€49", "199 kr")."""
    return bool(re.search(r"\d", text) and _CURRENCY.search(text))


def looks_like_price(text: str) -> bool:
    """True if `text` (normalized) contains something that reads as a price: an amount, or a
    percentage fee ("2.9% per transaction")."""
    return looks_like_amount(text) or bool(_PERCENT_FEE.search(text))


def _name_in_quote(value: str, readings: list[str]) -> Reason | None:
    return None if any(normalize(value) in r for r in readings) else "value_not_in_quote"


def _price_in_quote(value: str, readings: list[str]) -> Reason | None:
    """yes needs a price in its quote; no must not show an amount (its own proof contradicts it).
    For "no" only a currency amount counts: "99.9% uptime per month" is not a price."""
    if value == "yes" and not any(looks_like_price(r) for r in readings):
        return "no_price_in_quote"
    if value == "no" and any(looks_like_amount(r) for r in readings):
        return "price_in_quote"
    return None


# Extra checks that the quote supports the value, not just that it is on the page.
# Each gets the cleaned value and the readings of the quote, one per excerpt: the page text
# each excerpt matched, plus the LLM's own excerpts when the quote has no wildcard (then it has the page's exact characters and
# differs only in spacing; glued cells like "99 krPer" hide a currency word from a regex). Most fields can't be checked like
# this (e.g. customer_type); the M6 eval measures how often those are wrong.
QUOTE_CHECKS: dict[str, Callable[[str, list[str]], Reason | None]] = {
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
        # Control characters that are not whitespace become one placeholder ("\x00").
        **dict.fromkeys([c for c in map(chr, [*range(0x00, 0x20), 0x7F]) if not c.isspace()], "\x00"),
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


# Whitespace-like control characters (\x0b, \x0c, \x1c-\x1f). In page text they are whitespace;
# in an LLM quote they stand for a character the model garbled, so there they are placeholders.
_QUOTE_CONTROL = str.maketrans(dict.fromkeys([c for c in map(chr, range(0x00, 0x20)) if c.isspace() and c not in "\t\n\r "], "\x00"))


def normalize_quote(quote: str) -> str:
    """normalize() for an LLM quote: every control character (except tab, newline, CR) becomes
    the one-character placeholder that match_quote treats as a wildcard."""
    return normalize(quote.translate(_QUOTE_CONTROL))


def _url_key(url: str) -> str:
    """Match URLs exactly except for the scheme, a leading "www.", case in the host, surrounding
    whitespace and a trailing slash. fetch.py treats www.x and x as the same site, and the LLM
    often drops the "www." of a page it was shown."""
    s = url.strip()
    try:
        parts = urlsplit(s if "://" in s else "//" + s)
    except ValueError:  # e.g. "https://[x.com/p": matches no page, so the field is unknown_url
        return s
    host = (parts.hostname or "").removeprefix("www.")
    rest = parts.path + (f"?{parts.query}" if parts.query else "")
    return (host + rest).rstrip("/")


ELLIPSIS = re.compile(r"\s*\.\.\.\s*")  # "…" is "..." after NFKC
# LLM output sometimes has a control character where the page has a non-ASCII one (·, ’, an
# emoji). In a quote, each one matches exactly one character of the page.
_CONTROL = "\x00"  # what normalize() makes of every control character
MIN_LITERALS_PER_WILDCARD = 10  # so a quote of control characters proves nothing


def _squeeze(text: str) -> tuple[str, list[int]]:
    """Text without spaces, and the position in `text` of each kept character. HTML-to-text
    sometimes glues table cells ("99 krPer månad"), so spaces are ignored when matching."""
    keep = [i for i, c in enumerate(text) if c != " "]
    return "".join(text[i] for i in keep), keep


def _search(part: str, squeezed: str, start: int) -> tuple[int, int] | None:
    part = part.replace(" ", "")
    if wildcards := part.count(_CONTROL):
        if len(part) - wildcards < MIN_LITERALS_PER_WILDCARD * wildcards:
            return None
        pattern = "".join("." if c == _CONTROL else re.escape(c) for c in part)
        m = re.compile(pattern, re.S).search(squeezed, start)
        return m.span() if m else None
    i = squeezed.find(part, start)
    return (i, i + len(part)) if i >= 0 and part else None


def match_quote(quote: str, text: str) -> list[tuple[int, int]] | None:
    """Where a normalized quote is in normalized page text: one (start, end) per excerpt, or None.

    Spaces are ignored, and a control character matches any one character (at most one per
    MIN_LITERALS_PER_WILDCARD other characters). The whole quote is tried first. Otherwise it
    is split on "..." (an ellipsis at either end is ignored): one excerpt must be found;
    several must each have >= MIN_SPLIT_PART chars and be found in order, within
    MAX_SPLIT_SPAN chars from the start of the first to the end of the last.

    Accepted risk: since spaces are ignored, "no table" matches "notable". Glued table cells
    ("99 krPer månad") can't be told apart from that by text alone."""
    squeezed, pos = _squeeze(text)

    def span(s: int, e: int) -> tuple[int, int]:  # squeezed -> text positions
        return pos[s], pos[e - 1] + 1

    if not quote.strip():
        return None
    if hit := _search(quote, squeezed, 0):
        return [span(*hit)]
    parts = [p for p in ELLIPSIS.split(quote) if p.strip()]
    if not parts:
        return None
    if len(parts) == 1:
        return [span(*hit)] if (hit := _search(parts[0], squeezed, 0)) else None
    if any(len(p) < MIN_SPLIT_PART for p in parts):
        return None
    first = _search(parts[0], squeezed, 0)
    while first:  # try each place the first excerpt occurs
        hits = [first]
        for p in parts[1:]:
            hit = _search(p, squeezed, hits[-1][1])
            if hit is None or pos[hit[1] - 1] + 1 - pos[first[0]] > MAX_SPLIT_SPAN:
                break
            hits.append(hit)
        else:
            return [span(*h) for h in hits]
        first = _search(parts[0], squeezed, first[0] + 1)
    return None


# What normalize_quote() turns into a placeholder, in an LLM quote as written.
_RAW_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def fill_wildcards(raw_quote: str, quote: str, text: str, spans: list[tuple[int, int]]) -> str:
    """The LLM's quote with each control character replaced by the page character it matched,
    so a stored quote (and the HubSpot note) never shows a garbled character. `quote` is
    normalize_quote(raw_quote) and `spans` is match_quote(quote, text). The filled-in characters
    come from the normalized page, so a letter comes back lowercase. If the characters can't be
    lined up, the matched page excerpts (normalized) are returned instead."""
    if not _RAW_CONTROL.search(raw_quote):
        return raw_quote
    pieces = [page.replace(" ", "") for page in (text[s:e] for s, e in spans)]
    parts = [p for p in ELLIPSIS.split(quote) if p.strip()]
    options = ([[quote]] if len(spans) == 1 else []) + [parts]
    for excerpts in options:
        if len(excerpts) != len(pieces):
            continue
        found: list[str] = []
        for excerpt, piece in zip(excerpts, pieces):
            pattern = "".join("(.)" if c == _CONTROL else re.escape(c) for c in excerpt.replace(" ", ""))
            if not (m := re.fullmatch(pattern, piece, re.S)):
                break
            found += m.groups()
        else:
            if len(found) == len(_RAW_CONTROL.findall(raw_quote)):
                fill = iter(found)
                return _RAW_CONTROL.sub(lambda _: next(fill), raw_quote)
    return " ... ".join(text[s:e] for s, e in spans)


def find_quote(quote: str, text: str) -> tuple[int, int] | None:
    """(start, end) of a normalized quote in normalized page text, from the first excerpt to
    the last, or None. See match_quote."""
    spans = match_quote(quote, text)
    return (spans[0][0], spans[-1][1]) if spans else None


def check_evidence(
    ev: Evidence,
    pages: dict[str, tuple[str, str]],
    allowed: frozenset[str] | None = None,
    quote_check: Callable[[str, list[str]], Reason | None] | None = None,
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
    quote = normalize_quote(ev.quote)
    page, spans = next(((pg, sp) for pg in candidates if (sp := match_quote(quote, pg[1]))), (None, None))
    if page is None:
        return UNKNOWN, "quote_not_found"
    # Extra checks read the page text the excerpts matched, not the LLM's copy of it, which may
    # differ in spaces and wildcards ("Starter \x0049" for "Starter €49").
    # One reading per excerpt, so a name can't "appear" across a " ... " join.
    readings = [page[1][s:e] for s, e in spans]
    if _CONTROL not in quote:
        readings += [p for p in ELLIPSIS.split(quote) if p.strip()]
    if allowed is not None:
        value = value.casefold()
        if value not in allowed:
            return UNKNOWN, "invalid_value"
    if quote_check and (reason := quote_check(value, readings)):
        return UNKNOWN, reason
    stored = fill_wildcards(ev.quote.strip(), quote, page[1], spans)
    return Evidence(value=value, source_url=page[0], quote=stored), None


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
            start, end = find_quote(normalize_quote(ev.quote), page_text)
            signals.append(Signal(kind=sig.kind, evidence=ev, date=find_date(page_text, page_text[start:end])))

    for d in dropped:
        log.info("%s: dropped %s (%s)", profile.domain, d.field, d.reason)
    return VerifyResult(profile.model_copy(update={**updates, "signals": signals}), dropped)
