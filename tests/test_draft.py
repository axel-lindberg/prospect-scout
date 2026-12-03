"""draft.py with a fake LLM: drafts may only use verified facts (PLAN.md §5.5)."""

import asyncio
import datetime as dt

import pytest

from fakes import FakeLLM
from prospect_scout.config import ICP
from prospect_scout.draft import (
    RETRY_INSTRUCTIONS, SYSTEM_PROMPT, allowed_numbers, check_draft, draft, draft_facts, match_fact,
)
from prospect_scout.llm import LLMError, Usage
from prospect_scout.schemas import CompanyProfile, DraftResponse, Evidence, FitResult, Signal

TODAY = dt.date(2026, 12, 3)
HOME = "https://acme.example/"
BLOG = "https://acme.example/blog"
UNKNOWN = Evidence(value=None, source_url=None, quote=None)
ICP_TEST = ICP.model_validate(
    {"base": 30, "rules": {"signal": {"funding": 10}}, "signals": {"max_age_days": 365}, "tiers": {"A": 70, "B": 45}}
)
FIT_A = FitResult(score=75, tier="A", reasons=["+30 base", "+25 customer_type=b2b", "+20 is_software=yes"], confidence="high")
FIT_C = FitResult(score=35, tier="C", reasons=["+30 base", "-30 customer_type=b2c", "+20 is_software=yes"], confidence="medium")


def ev(value, quote, url=HOME) -> Evidence:
    return Evidence(value=value, source_url=url, quote=quote)


def profile(**overrides) -> CompanyProfile:
    fields = dict(
        domain="acme.example",
        name=ev("Acme Analytics", "Acme Analytics"),
        one_liner=ev("Product analytics software for e-commerce teams", "Acme is product analytics for e-commerce teams"),
        customer_type=ev("b2b", "Built for e-commerce teams"),
        is_software=ev("yes", "Acme is product analytics for e-commerce teams"),
        pricing_model=ev("tiered_subscription", "Starter €49 per month, Growth €199 per month"),
        public_pricing=ev("yes", "Starter €49 per month, Growth €199 per month"),
        markets=ev("Nordics", "Serving teams across the Nordics"),
        signals=[
            Signal(kind="funding", evidence=ev("Raised a €12M Series A", "We raised a €12M Series A", BLOG), date=dt.date(2026, 5, 14)),
            Signal(kind="new_product", evidence=ev("Launched Acme Forecast", "Introducing Acme Forecast", BLOG), date=dt.date(2023, 1, 9)),
            Signal(kind="expansion", evidence=ev("Opened in Germany", "Now open in Germany", BLOG), date=None),
        ],
        pages_used=[HOME, BLOG],
    )
    return CompanyProfile(**(fields | overrides))


def reply(**overrides) -> DraftResponse:
    fields = dict(
        reason_line="B2B analytics SaaS with tiered plans that just raised funding.",
        subject="Pricing after your Series A",
        body=(
            "Hi,\n\nCongratulations on the €12M Series A. Growing teams often revisit their plans after a raise. "
            "We help B2B software companies find out what customers are willing to pay. "
            "Would it be useful to compare notes on how you set your tiers?"
        ),
        fact_used="Raised a €12M Series A",
    )
    return DraftResponse(**(fields | overrides))


def run(llm, settings, p=None, fit=FIT_A):
    return asyncio.run(draft(p or profile(), fit, ICP_TEST, llm, settings, today=TODAY))


def check(resp: DraftResponse, settings, p=None) -> list[str]:
    facts = draft_facts(p or profile(), ICP_TEST, TODAY)
    return check_draft(resp, facts, allowed_numbers(facts, settings.sender_description), FIT_A)


# ------------------------------------------------------------------------------- facts


def test_facts_are_verified_fields_and_recent_signals_only():
    facts = draft_facts(profile(), ICP_TEST, TODAY)
    assert [f.field for f in facts] == ["one_liner", "customer_type", "pricing_model", "markets", "signals[0]:funding"]
    # name is the addressee, yes/no fields say nothing, the 2023 launch is too old, the expansion is undated


def test_unknown_fields_are_not_facts():
    facts = draft_facts(profile(markets=UNKNOWN, one_liner=UNKNOWN, signals=[]), ICP_TEST, TODAY)
    assert [f.field for f in facts] == ["customer_type", "pricing_model"]


def test_prompt_contains_only_verified_facts(settings):
    llm = FakeLLM([reply()])
    run(llm, settings)
    call = llm.calls[0]
    assert call["system"] == SYSTEM_PROMPT
    assert call["schema"] is DraftResponse
    assert call["model"] == settings.draft_model
    assert call["temperature"] == settings.draft_temperature
    user = call["user"]
    assert '- signals[0]:funding (dated 2026-05-14): "Raised a €12M Series A"' in user
    assert '- markets: "Nordics"  evidence: "Serving teams across the Nordics"' in user
    assert settings.sender_description in user
    assert "+25 customer_type=b2b" in user
    for left_out in ("Acme Forecast", "Germany"):  # too old / undated
        assert left_out not in user


# ------------------------------------------------------------------------------- checks


def test_good_draft_passes(settings):
    assert check(reply(), settings) == []


def test_fact_used_must_be_a_verified_value(settings):
    problems = check(reply(fact_used="Raised a €40M Series B"), settings)
    assert any("not the exact value" in p for p in problems)


def test_fact_used_from_a_dropped_field_is_rejected(settings):
    """A fact that verify dropped (now unknown) can't be cited, even if the LLM knows it."""
    p = profile(markets=UNKNOWN)
    resp = reply(fact_used="Nordics", body="Hi,\n\nI saw you serve teams across the Nordics. Worth a chat about pricing?")
    assert any("not the exact value" in x for x in check(resp, settings, p))


def test_fact_used_matching_ignores_case_whitespace_and_trailing_period():
    facts = draft_facts(profile(), ICP_TEST, TODAY)
    assert match_fact("  raised a €12m  series a. ", facts).field == "signals[0]:funding"
    assert match_fact("Raised a Series A", facts) is None


def test_body_must_mention_the_fact(settings):
    resp = reply(fact_used="Nordics")  # body is about the Series A, never mentions the Nordics
    assert any("does not mention" in p for p in check(resp, settings))
    resp = reply(fact_used="Nordics", body="Hi,\n\nI saw Acme serves Nordic e-commerce teams. Open to a chat about pricing?")
    assert check(resp, settings) == []  # "Nordic" counts as a mention of "Nordics"


def test_made_up_numbers_are_caught(settings):
    resp = reply(body=reply().body + " Our customers grow revenue 23% in 3 months.")
    problems = check(resp, settings)
    assert problems == ["email uses numbers not in the facts: 23, 3"]


def test_numbers_from_facts_quotes_and_dates_are_allowed(settings):
    resp = reply(body="Hi,\n\nYour Growth plan is €199 per month, and in May 2026 you raised a €12M Series A. Worth a chat?")
    assert check(resp, settings) == []


def test_reason_line_may_use_the_fit_score_but_not_invented_numbers(settings):
    assert check(reply(reason_line="Tier A at 75/100: B2B SaaS (+25), just raised a Series A."), settings) == []
    problems = check(reply(reason_line="B2B SaaS with 500 employees."), settings)
    assert problems == ["reason_line uses numbers not in the facts: 500"]


def test_length_limits(settings):
    resp = reply(subject="A subject line that is clearly far too long here", body=reply().body + " word" * 60)
    problems = check(resp, settings)
    assert "subject has 10 words (max 8)" in problems
    assert any(p.startswith("body has") and "(max 90)" in p for p in problems)


def test_placeholders_and_empty_fields_are_caught(settings):
    assert "email contains a placeholder such as [Name]" in check(reply(body="Hi [First name],\n\n" + reply().body), settings)
    assert "subject is empty" in check(reply(subject="  "), settings)


# ------------------------------------------------------------------------------- draft()


def test_passing_draft_uses_one_call(settings):
    llm = FakeLLM([reply()], usage=Usage(2_000, 300))
    result = run(llm, settings)
    assert result.llm_calls == 1
    assert result.reason_line == reply().reason_line
    email = result.email
    assert (email.subject, email.fact_used, email.fact_field) == ("Pricing after your Series A", "Raised a €12M Series A", "signals[0]:funding")
    assert email.needs_review is False and email.problems == [] and result.first_problems == []
    assert result.usage == Usage(2_000, 300)
    assert result.cost_usd == pytest.approx((2_000 * 0.40 + 300 * 1.60) / 1e6)
    assert result.model == settings.draft_model and result.skipped is None


def test_failed_draft_is_retried_once_with_the_problems(settings):
    bad = reply(fact_used="Raised a €40M Series B")
    llm = FakeLLM([bad, reply()])
    result = run(llm, settings)
    assert result.llm_calls == 2
    assert result.email.needs_review is False
    assert result.email.fact_used == "Raised a €12M Series A"
    assert len(result.first_problems) == 1
    retry_prompt = llm.calls[1]["user"]
    assert retry_prompt.startswith(llm.calls[0]["user"])
    assert RETRY_INSTRUCTIONS.split("\n")[0] in retry_prompt
    assert "€40M Series B" in retry_prompt and "not the exact value" in retry_prompt
    assert result.usage == Usage(2_000, 400)


def test_draft_that_fails_twice_is_kept_but_needs_review(settings):
    bad = reply(fact_used="Raised a €40M Series B")
    result = run(FakeLLM([bad, bad]), settings)
    assert result.llm_calls == 2
    assert result.email.needs_review is True
    assert result.email.fact_field is None
    assert any("not the exact value" in p for p in result.email.problems)


def test_retry_that_is_worse_keeps_the_first_draft(settings):
    first = reply(fact_used="Raised a €40M Series B")
    worse = reply(fact_used="nothing", subject="", body="Hi [Name], we grow revenue 40%.")
    result = run(FakeLLM([first, worse]), settings)
    assert result.email.fact_used == "Raised a €40M Series B"
    assert result.email.needs_review is True


def test_retry_llm_error_keeps_the_first_draft_for_review(settings):
    bad = reply(fact_used="Raised a €40M Series B")
    result = run(FakeLLM([bad, LLMError("timeout")]), settings)
    assert result.llm_calls == 1
    assert result.email.needs_review is True


def test_first_call_llm_error_is_raised(settings):
    with pytest.raises(LLMError):
        run(FakeLLM([LLMError("down")]), settings)


def test_tier_c_gets_no_draft_and_no_llm_call(settings):
    llm = FakeLLM([])
    result = run(llm, settings, fit=FIT_C)
    assert llm.calls == [] and result.llm_calls == 0
    assert result.email is None and result.skipped == "tier C"
    assert result.reason_line == "Tier C (35/100, not a fit): -30 customer_type=b2c, +20 is_software=yes."


def test_no_citable_fact_gets_no_draft(settings):
    """Tier B on is_software alone: there is nothing concrete to put in an email."""
    p = profile(one_liner=UNKNOWN, customer_type=UNKNOWN, pricing_model=UNKNOWN, markets=UNKNOWN, signals=[])
    fit = FitResult(score=50, tier="B", reasons=["+30 base", "+20 is_software=yes"], confidence="low")
    llm = FakeLLM([])
    result = asyncio.run(draft(p, fit, ICP_TEST, llm, settings, today=TODAY))
    assert llm.calls == [] and result.email is None
    assert result.skipped == "no verified fact to cite"
    assert result.reason_line.startswith("Tier B (50/100, no verified fact to cite)")


def test_letters_with_digits_are_not_numbers(settings):
    resp = reply(body="Hi,\n\nAcme sells B2B analytics for e-commerce teams in the Nordics. Open to a chat about pricing?", fact_used="Nordics")
    assert check(resp, settings.model_copy(update={"sender_description": "We help software companies price."})) == []
