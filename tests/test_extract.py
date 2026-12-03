"""extract.py with a fake LLM, plus extract -> verify end to end."""

import asyncio

import pytest

from fakes import FakeLLM
from prospect_scout.extract import REPAIR_INSTRUCTIONS, SYSTEM_PROMPT, ExtractError, extract, extract_verified
from prospect_scout.fetch import Page
from prospect_scout.llm import LLMError, Usage
from prospect_scout.schemas import Evidence, ExtractedProfile, ExtractedSignal, FieldFix, RepairResponse
from prospect_scout.verify import verify

from conftest import fixture

HOME = "https://acme.example/"
PRICING = "https://acme.example/pricing"
PAGES = [Page(HOME, fixture("acme_home.txt"), from_cache=True), Page(PRICING, fixture("acme_pricing.txt"), from_cache=False)]
NULL = Evidence(value=None, source_url=None, quote=None)


def llm_output(**overrides) -> ExtractedProfile:
    fields = dict(
        name=Evidence(value="Acme Analytics", source_url=HOME, quote="Acme Analytics"),
        one_liner=NULL, customer_type=NULL, is_software=NULL, pricing_model=NULL, public_pricing=NULL, markets=NULL,
        signals=[],
    )
    return ExtractedProfile(**(fields | overrides))


def run(llm, settings, pages=PAGES):
    return asyncio.run(extract("acme.example", pages, llm, settings))


def test_prompt_contains_every_page_with_its_url(settings):
    llm = FakeLLM([llm_output()])
    run(llm, settings)
    call = llm.calls[0]
    assert call["system"] == SYSTEM_PROMPT
    assert call["schema"] is ExtractedProfile
    assert call["model"] == settings.extract_model
    assert call["temperature"] == settings.extract_temperature == 0.0
    for page in PAGES:
        assert f"=== PAGE: {page.url} ===\n{page.text}\n=== END PAGE ===" in call["user"]
    assert "acme.example" in call["user"]


def test_prompts_state_the_verifier_limits():
    """The prompts tell the model the same quote rules verify.py enforces."""
    from prospect_scout.verify import MAX_QUOTE_CHARS, MIN_SPLIT_PART

    for prompt in (SYSTEM_PROMPT, REPAIR_INSTRUCTIONS):
        assert f"at least {MIN_SPLIT_PART} characters" in prompt
        assert f"at most {MAX_QUOTE_CHARS} characters" in prompt
        assert '" ... "' in prompt


def test_domain_and_pages_used_are_set_by_code(settings):
    result = run(FakeLLM([llm_output()]), settings)
    assert result.profile.domain == "acme.example"
    assert result.profile.pages_used == [HOME, PRICING]
    assert result.profile.name.value == "Acme Analytics"


def test_usage_cost_and_latency_are_recorded(settings):
    settings = settings.model_copy(update={"extract_input_usd_per_mtok": 0.40, "extract_output_usd_per_mtok": 1.60})
    result = run(FakeLLM([llm_output()], usage=Usage(10_000, 2_000)), settings)
    assert result.usage == Usage(10_000, 2_000)
    assert result.cost_usd == pytest.approx(0.0072)
    assert result.latency_s >= 0
    assert result.model == settings.extract_model


def test_no_pages_raises_without_calling_the_llm(settings):
    llm = FakeLLM([])
    with pytest.raises(ExtractError):
        run(llm, settings, pages=[])
    assert llm.calls == []


def test_extract_then_verify_drops_only_the_hallucinations(settings):
    """A realistic mix: two supported fields, one invented quote, one wrong page, one invented signal."""
    output = llm_output(
        pricing_model=Evidence(value="tiered_subscription", source_url=PRICING, quote="Starter €49 per month"),
        markets=Evidence(value="global", source_url=HOME, quote="Used by companies all over the world"),
        public_pricing=Evidence(value="yes", source_url=HOME, quote="€199 per month"),
        signals=[
            ExtractedSignal(kind="funding", evidence=Evidence(value="€12M Series A", source_url=HOME, quote="raised a €12M Series A")),
            ExtractedSignal(kind="hiring_pricing_role", evidence=Evidence(value="Pricing manager", source_url=HOME, quote="We are hiring a Head of Pricing")),
        ],
    )
    extraction = run(FakeLLM([output]), settings)
    result = verify(extraction.profile, {p.url: p.text for p in PAGES})

    assert {d.field: d.reason for d in result.dropped} == {
        "markets": "quote_not_found",
        "public_pricing": "quote_not_found",  # real quote, but cited on the wrong page
        "signals[1]:hiring_pricing_role": "quote_not_found",
    }
    assert result.profile.name.value == "Acme Analytics"
    assert result.profile.pricing_model.value == "tiered_subscription"
    assert result.profile.markets.value is None
    assert [s.kind for s in result.profile.signals] == ["funding"]


# --------------------------------------------------------------------------- repair


STITCHED = Evidence(value="Nordics", source_url=HOME, quote="across the Nordics... and Germany")
FIXED = Evidence(value="Nordics and Germany", source_url=HOME, quote="across the Nordics and Germany")


def run_verified(llm, settings):
    return asyncio.run(extract_verified("acme.example", PAGES, llm, settings))


def test_repair_recovers_a_stitched_quote(settings):
    llm = FakeLLM(
        [llm_output(markets=STITCHED), RepairResponse(fixes=[FieldFix(field="markets", evidence=FIXED)])],
        usage=Usage(1000, 100, 0),
    )
    result = run_verified(llm, settings)

    assert result.profile.markets == FIXED
    assert [d.field for d in result.first_dropped] == ["markets"]
    assert result.repaired == ["markets"] and result.dropped == []
    assert result.llm_calls == 2 and result.usage == Usage(2000, 200, 0)
    repair = llm.calls[1]
    assert repair["schema"] is RepairResponse and repair["system"] == SYSTEM_PROMPT
    assert repair["user"].startswith(llm.calls[0]["user"])  # same prefix: provider prompt cache can reuse it
    assert REPAIR_INSTRUCTIONS in repair["user"]
    assert "- markets: problem: the quote does not appear word for word on that page." in repair["user"]
    assert "across the Nordics... and Germany" in repair["user"]


def test_repair_can_withdraw_a_field(settings):
    null_fix = RepairResponse(fixes=[FieldFix(field="markets", evidence=NULL)])
    result = run_verified(FakeLLM([llm_output(markets=STITCHED), null_fix]), settings)
    assert result.profile.markets == NULL
    assert result.repaired == []
    assert [(d.field, d.reason) for d in result.dropped] == [("markets", "quote_not_found")]


def test_a_failed_repair_stays_dropped_with_the_new_reason(settings):
    wrong_page = Evidence(value="Nordics and Germany", source_url="https://acme.example/about", quote="Nordics")
    fix = RepairResponse(fixes=[FieldFix(field="markets", evidence=wrong_page)])
    result = run_verified(FakeLLM([llm_output(markets=STITCHED), fix]), settings)
    assert result.profile.markets == NULL
    assert [(d.field, d.reason) for d in result.dropped] == [("markets", "unknown_url")]


def test_repair_cannot_change_fields_that_passed(settings):
    sneaky = RepairResponse(fixes=[
        FieldFix(field="markets", evidence=FIXED),
        FieldFix(field="name", evidence=Evidence(value="Acme", source_url=HOME, quote="Acme")),
    ])
    result = run_verified(FakeLLM([llm_output(markets=STITCHED), sneaky]), settings)
    assert result.profile.name.value == "Acme Analytics"


def test_repair_cannot_flip_an_enum_value(settings):
    """Stripe, real run: public_pricing=yes failed the price check; the repair answered "no"."""
    claim = Evidence(value="yes", source_url=PRICING, quote="Plans and pricing")
    flip = Evidence(value="no", source_url=PRICING, quote="Contact sales for a custom quote.")
    fix = RepairResponse(fixes=[FieldFix(field="public_pricing", evidence=flip)])
    result = run_verified(FakeLLM([llm_output(public_pricing=claim), fix]), settings)
    assert result.profile.public_pricing == NULL
    assert [(d.field, d.reason) for d in result.dropped] == [("public_pricing", "no_price_in_quote")]


def test_repair_may_keep_an_enum_value_with_better_proof(settings):
    claim = Evidence(value="yes", source_url=PRICING, quote="Plans and pricing")
    proof = Evidence(value="Yes", source_url=PRICING, quote="€49 per month")
    fix = RepairResponse(fixes=[FieldFix(field="public_pricing", evidence=proof)])
    result = run_verified(FakeLLM([llm_output(public_pricing=claim), fix]), settings)
    assert result.repaired == ["public_pricing"] and result.profile.public_pricing.value == "yes"


def test_repair_fixes_signals_by_index(settings):
    bad = ExtractedSignal(kind="expansion", evidence=Evidence(value="UK", source_url=HOME, quote="expand to the UK"))
    good = ExtractedSignal(kind="funding", evidence=Evidence(value="Series A", source_url=HOME, quote="raised a €12M Series A"))
    fix = RepairResponse(fixes=[FieldFix(
        field="signals[0]:expansion",
        evidence=Evidence(value="UK expansion", source_url=HOME, quote="expand into the UK"),
    )])
    result = run_verified(FakeLLM([llm_output(signals=[bad, good]), fix]), settings)
    assert result.repaired == ["signals[0]:expansion"]
    assert [(s.kind, s.evidence.value) for s in result.profile.signals] == [("expansion", "UK expansion"), ("funding", "Series A")]


def test_no_repair_call_when_nothing_failed(settings):
    llm = FakeLLM([llm_output()])
    result = run_verified(llm, settings)
    assert len(llm.calls) == 1 and result.llm_calls == 1 and result.first_dropped == result.dropped == []


def test_repair_can_be_switched_off(settings):
    llm = FakeLLM([llm_output(markets=STITCHED)])
    result = run_verified(llm, settings.model_copy(update={"extract_repair": False}))
    assert len(llm.calls) == 1
    assert result.dropped_fields == ["markets"]


def test_repair_error_keeps_the_first_result(settings):
    result = run_verified(FakeLLM([llm_output(markets=STITCHED), LLMError("boom")]), settings)
    assert result.llm_calls == 1
    assert result.dropped_fields == ["markets"] and result.profile.name.value == "Acme Analytics"
