"""extract.py with a fake LLM, plus extract -> verify end to end."""

import asyncio

import pytest

from fakes import FakeLLM
from prospect_scout.extract import SYSTEM_PROMPT, ExtractError, extract
from prospect_scout.fetch import Page
from prospect_scout.llm import Usage
from prospect_scout.schemas import Evidence, ExtractedProfile, Signal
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
            Signal(kind="funding", evidence=Evidence(value="€12M Series A", source_url=HOME, quote="raised a €12M Series A")),
            Signal(kind="hiring_pricing_role", evidence=Evidence(value="Pricing manager", source_url=HOME, quote="We are hiring a Head of Pricing")),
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
