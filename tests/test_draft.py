"""draft.py with a fake LLM: drafts may only use verified facts (PLAN.md §5.5)."""

import asyncio
import datetime as dt

import pytest

from fakes import FakeLLM
from prospect_scout.config import ICP
from prospect_scout.draft import (
    RETRY_INSTRUCTIONS, SYSTEM_PROMPT, allowed_numbers, check_draft, draft, draft_facts, match_fact, mentions,
    parse_number,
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
    return check_draft(resp, facts, FIT_A, settings.sender_description, "Acme Analytics acme.example")


# ------------------------------------------------------------------------------- facts


def test_facts_are_verified_fields_and_recent_signals_only():
    facts = draft_facts(profile(), ICP_TEST, TODAY)
    assert [f.field for f in facts] == ["one_liner", "pricing_model", "markets", "signals[0]:funding"]
    # name is the addressee, customer_type and yes/no fields say nothing, the 2023 launch is too old, the expansion is undated


def test_unknown_fields_are_not_facts():
    facts = draft_facts(profile(markets=UNKNOWN, one_liner=UNKNOWN, signals=[]), ICP_TEST, TODAY)
    assert [f.field for f in facts] == ["pricing_model"]


def test_prompt_contains_only_verified_facts(settings):
    llm = FakeLLM([reply()])
    run(llm, settings)
    call = llm.calls[0]
    assert call["system"] == SYSTEM_PROMPT
    assert call["schema"] is DraftResponse
    assert call["model"] == settings.draft_model
    assert call["temperature"] == settings.draft_temperature
    user = call["user"]
    assert '- signals[0]:funding (dated May 2026): "Raised a €12M Series A"' in user
    assert '- markets: "Nordics"  evidence: "Serving teams across the Nordics"' in user
    assert "e-commerce" in user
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
    resp = reply(fact_used="Nordics", subject="Pricing for Nordic teams")  # the subject counts too
    assert check(resp, settings) == []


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
    assert result.llm_calls == 2  # the failed retry is counted, and its time is in latency_s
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
    p = profile(one_liner=UNKNOWN, pricing_model=UNKNOWN, markets=UNKNOWN, signals=[])  # customer_type is known
    fit = FitResult(score=50, tier="B", reasons=["+30 base", "+20 is_software=yes"], confidence="low")
    llm = FakeLLM([])
    result = asyncio.run(draft(p, fit, ICP_TEST, llm, settings, today=TODAY))
    assert llm.calls == [] and result.email is None
    assert result.skipped == "no verified fact to cite"
    assert result.reason_line.startswith("Tier B (50/100, no verified fact to cite)")


def test_letters_with_digits_are_not_numbers(settings):
    resp = reply(body="Hi,\n\nAcme sells B2B analytics for e-commerce teams in the Nordics. Open to a chat about pricing?", fact_used="Nordics")
    assert check(resp, settings.model_copy(update={"sender_description": "We help software companies price."})) == []


# ------------------------------------------------------------------------------- review fixes


@pytest.mark.parametrize("token, value", [
    ("1,000", "1000"), ("1.000", "1000"), ("1 000", "1000"), ("1.000.000", "1000000"),
    ("1.05", "1.05"), ("1,05", "1.05"), ("0.03", "0.03"), ("0.030", "0.03"), ("2.9", "2.9"),
    ("1,234.5", "1234.5"), ("1.234,5", "1234.5"), ("199", "199"), ("007", "7"),
])
def test_parse_number_keeps_the_value(token, value):
    assert parse_number(token) == value


def test_numbers_are_compared_by_value_not_digits(settings):
    p = profile(pricing_model=ev("usage_based", "US$0.03 per request, 2.9% per transaction"))
    ok = "Hi,\n\nYour usage-based pricing starts at US$0.03 per request, plus 2.9% per transaction. Worth a chat?"
    assert check(reply(fact_used="usage_based", body=ok), settings, p) == []
    for wrong, extra in (("$3 per request", "3"), ("29% per transaction", "29"), ("0.3 per request", "0.3")):
        body = f"Hi,\n\nYour usage-based pricing is {wrong}. Worth a chat?"
        assert check(reply(fact_used="usage_based", body=body), settings, p) == [f"email uses numbers not in the facts: {extra}"]


def test_signal_dates_allow_the_year_only(settings):
    """The funding signal is dated 2026-05-14: "2026" is fine, but 5 and 14 are not free numbers."""
    assert check(reply(body=reply().body + " Since May 2026"), settings) == []
    problems = check(reply(body=reply().body + " We cut onboarding to 14 days for 5 teams."), settings)
    assert problems == ["email uses numbers not in the facts: 14, 5"]


def test_digits_after_letters_are_numbers_except_known_terms(settings):
    problems = check(reply(body=reply().body + " Saw your Q4 launch: v2 is 10x faster."), settings)
    assert problems == ["email uses numbers not in the facts: 10, 2, 4"]
    assert check(reply(body=reply().body + " Many B2B and B2C teams ask this."), settings) == []


def test_short_fact_values_must_still_be_mentioned(settings):
    p = profile(markets=ev("US", "Serving teams across the US"))
    generic = "Hi,\n\nWe help software companies find their price. Can you contact us for a chat?"
    assert any("does not mention" in x for x in check(reply(fact_used="US", body=generic), settings, p))
    named = "Hi,\n\nI saw Acme serves teams across the US. Open to a chat about pricing?"
    assert check(reply(fact_used="US", body=named), settings, p) == []


def test_mentions():
    assert mentions("Nordics", "teams in the Nordic countries")
    assert mentions("EU", "customers in the EU")
    assert not mentions("EU", "a new feud")
    assert not mentions("US", "tell us more")


def test_retry_with_an_invented_number_does_not_replace_a_slightly_long_draft(settings):
    long_first = reply(body=reply().body + " word" * 60)  # only problem: too long
    invented = reply(body=reply().body + " Teams like yours grow 40% in a year.")
    result = run(FakeLLM([long_first, invented]), settings)
    assert result.email.body == long_first.body
    assert result.email.needs_review is True
    assert result.email.problems[0].startswith("body has")


# ------------------------------------------------------------------------------- second review


@pytest.mark.parametrize("text, numbers", [
    ("2.0,1.0", {"2", "1"}), ("1.5,2.5 USD", {"1.5", "2.5"}), ("OAuth 2.0,1.0 and v1.2.3.4", {"2", "1", "1234"}),
])
def test_odd_number_tokens_never_crash(text, numbers):
    from prospect_scout.draft import _numbers
    assert _numbers(text) == numbers


def test_odd_numbers_in_a_quote_do_not_crash_the_draft(settings):
    p = profile(markets=ev("Nordics", "Rated 4.5,4.8 by teams across the Nordics"))
    result = run(FakeLLM([reply()]), settings, p)
    assert result.email.needs_review is False


def test_space_separated_numbers_in_a_draft_stay_separate(settings):
    p = profile(pricing_model=ev("per_seat", "From 200 kr per seat, 3 seats included, 10 000 kr per year"))
    body = "Hi,\n\nYour per-seat plans start at 200 kr with 3 seats included, 10 000 kr per year. Worth a chat?"
    assert check(reply(fact_used="per_seat", body=body), settings, p) == []
    body = "Hi,\n\nYour per-seat plans: 3 200-seat teams pay 10,000 kr a year. Worth a chat?"
    assert check(reply(fact_used="per_seat", body=body), settings, p) == []  # 10,000 matches "10 000"


def test_the_senders_own_words_do_not_count_as_a_mention(settings):
    p = profile(one_liner=ev("Payment software for online businesses", "Acme is payment software for online businesses"))
    pitch_only = "Hi,\n\nWe build software that helps B2B software companies set prices. Worth a chat?"
    problems = check(reply(fact_used="Payment software for online businesses", body=pitch_only), settings, p)
    assert any("does not mention" in x for x in problems)
    named = "Hi,\n\nI saw Acme makes payment software for online stores. Worth a chat about pricing?"
    assert check(reply(fact_used="Payment software for online businesses", body=named), settings, p) == []


def test_enum_values_need_their_own_words():
    assert mentions("one_time", "a one-time licence")
    assert not mentions("one_time", "worth your time?")
    assert mentions("usage_based", "your usage-based pricing")


def test_long_values_need_two_shared_words():
    value = "Product analytics software for e-commerce teams"
    assert mentions(value, "Acme's product analytics for online shops")
    assert not mentions(value, "a quick question about your product", ignore={"softw"})


def test_values_with_double_quotes_are_json_in_the_prompt(settings):
    p = profile(one_liner=ev('The "Stripe for X" platform', 'The "Stripe for X" platform'))
    llm = FakeLLM([reply()])
    run(llm, settings, p)
    assert '- one_liner: "The \\"Stripe for X\\" platform"' in llm.calls[0]["user"]
    facts = draft_facts(p, ICP_TEST, TODAY)
    assert match_fact('The \\"Stripe for X\\" platform', facts).field == "one_liner"
    assert match_fact('The "Stripe for X" platform', facts).field == "one_liner"


# ------------------------------------------------------------------------------- third review


def test_digits_in_the_company_name_are_not_invented_numbers(settings):
    p = profile(name=ev("1Password", "1Password"), domain="1password.com")
    facts = draft_facts(p, ICP_TEST, TODAY)
    resp = reply(body=reply().body + " Does 1Password revisit tiers often?")
    assert check_draft(resp, facts, FIT_A, settings.sender_description, "1Password 1password.com") == []
    llm = FakeLLM([resp])
    assert run(llm, settings, p).email.needs_review is False


def test_bare_number_values_are_matched_as_numbers():
    assert mentions("30", "in 30 countries")
    assert not mentions("30", "about 300 teams")
    assert not mentions("2", "since 2026")


def test_decimals_without_a_leading_zero(settings):
    from prospect_scout.draft import _numbers
    assert _numbers("price $.5 and 1.5") == {"0.5", "1.5"}
    p = profile(pricing_model=ev("usage_based", "$0.50 per 1,000 events"))
    body = "Hi,\n\nYour usage-based pricing is $.50 per 1,000 events. Worth a chat?"
    assert check(reply(fact_used="usage_based", body=body), settings, p) == []


def test_fact_used_is_stored_as_the_verified_value(settings):
    resp = reply(fact_used="  raised a €12M series a. ")
    result = run(FakeLLM([resp]), settings)
    assert result.email.fact_used == "Raised a €12M Series A"
    assert result.email.fact_field == "signals[0]:funding"
