"""Deterministic fit score (PLAN.md §5.4). No LLM: the same profile, ICP and day always
give the same FitResult.

score = base + one weight per known field value + one weight per recent signal kind,
clipped to 0-100. Every number that went into the score is listed in `reasons`, so before
clipping the reasons add up to the score.
"""

import calendar
import datetime as dt

from prospect_scout.config import ICP
from prospect_scout.schemas import CompanyProfile, FitResult, Signal

# Fields that carry ICP weights, in the order their reasons are listed.
SCORED_FIELDS = ("customer_type", "is_software", "pricing_model", "public_pricing")
# The 6 core fields that confidence is based on (`name` is left out: it is nearly always
# known, so it says nothing about how much we learned).
CORE_FIELDS = ("one_liner", "customer_type", "is_software", "pricing_model", "public_pricing", "markets")


def confidence(profile: CompanyProfile) -> str:
    """high: 5-6 core fields known, medium: 3-4, low: 0-2."""
    known = sum(getattr(profile, f).value is not None for f in CORE_FIELDS)
    return "high" if known >= 5 else "medium" if known >= 3 else "low"


def tier(score: int, icp: ICP) -> str:
    return "A" if score >= icp.tiers.A else "B" if score >= icp.tiers.B else "C"


def _latest_possible(day: dt.date) -> dt.date:
    """A date on the 1st may be a month-only date ("March 2025" is stored as 2025-03-01),
    so age it from the end of that month. A real 1 March gets up to 30 days' grace."""
    return day.replace(day=calendar.monthrange(day.year, day.month)[1]) if day.day == 1 else day


def _signal_age_problem(sig: Signal, icp: ICP, today: dt.date) -> str | None:
    """Why a signal does not count, or None if it does. Future dates (announced events,
    offers that run until a date) count as recent."""
    if sig.date is None:
        return None if icp.signals.count_undated else "no date found"
    if (today - _latest_possible(sig.date)).days > icp.signals.max_age_days:
        return f"{sig.date.isoformat()}, older than {icp.signals.max_age_days} days"
    return None


def _newest_first(sig: Signal) -> dt.date:
    return sig.date or dt.date.min


def _signal_reasons(signals: list[Signal], icp: ICP, today: dt.date) -> tuple[int, list[str]]:
    """Each weighted signal kind counts once, using its most recent counting signal.
    Signals that would have scored but are too old or undated get a +0 reason."""
    points, reasons = 0, []
    for kind, weight in icp.rules.signal.items():
        of_kind = [s for s in signals if s.kind == kind]
        if not weight or not of_kind:
            continue
        counting = [s for s in of_kind if _signal_age_problem(s, icp, today) is None]
        if counting:
            best = max(counting, key=_newest_first)
            when = f" ({best.date.isoformat()})" if best.date else ""
            points += weight
            reasons.append(f"{weight:+d} signal {kind}{when}")
        else:
            newest = max(of_kind, key=_newest_first)
            reasons.append(f"+0 signal {kind} ({_signal_age_problem(newest, icp, today)})")
    return points, reasons


def score(profile: CompanyProfile, icp: ICP, today: dt.date | None = None) -> FitResult:
    """Score a verified profile against the ICP. `today` is a parameter so tests are fixed in time."""
    today = today or dt.date.today()
    total, reasons = icp.base, [f"{icp.base:+d} base"]

    for field in SCORED_FIELDS:
        value = getattr(profile, field).value
        weight = getattr(icp.rules, field).get(value, 0) if value is not None else 0
        if weight:
            total += weight
            reasons.append(f"{weight:+d} {field}={value}")

    points, signal_reasons = _signal_reasons(profile.signals, icp, today)
    total += points
    reasons += signal_reasons

    clipped = max(0, min(100, total))
    if clipped != total:
        reasons.append(f"= {total}, clipped to {clipped}")
    return FitResult(score=clipped, tier=tier(clipped, icp), reasons=reasons, confidence=confidence(profile))
