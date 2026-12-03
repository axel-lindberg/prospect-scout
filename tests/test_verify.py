"""verify.py: a quote must appear word for word in its own source page (PLAN.md §5.3)."""

import datetime as dt

import pytest

from prospect_scout.schemas import CompanyProfile, Evidence, Signal
from prospect_scout.verify import MAX_QUOTE_CHARS, UNKNOWN, looks_like_price, normalize, verify

from conftest import fixture

HOME = "https://acme.example/"
PRICING = "https://acme.example/pricing"
PAGES = {HOME: fixture("acme_home.txt"), PRICING: fixture("acme_pricing.txt")}


def ev(value, url=HOME, quote=None) -> Evidence:
    return Evidence(value=value, source_url=url, quote=quote)


def profile(**overrides) -> CompanyProfile:
    """A profile where every field is correctly supported by the fixture pages."""
    fields = dict(
        domain="acme.example",
        name=ev("Acme Analytics", quote="Acme Analytics"),
        one_liner=ev("Pricing intelligence for B2B software teams", quote="Pricing intelligence for B2B software teams."),
        customer_type=ev("b2b", quote="Pricing intelligence for B2B software teams"),
        is_software=ev("yes", quote="Trusted by 400+ software companies"),
        pricing_model=ev("tiered_subscription", PRICING, "Starter\n€49 per month"),
        public_pricing=ev("yes", PRICING, "€199 per month"),
        markets=ev("Nordics and Germany", quote="across the Nordics and Germany"),
        signals=[Signal(kind="funding", evidence=ev("Series A, €12M", quote="We’ve raised a €12M Series A"), date=None)],
        pages_used=[HOME, PRICING],
    )
    return CompanyProfile(**(fields | overrides))


NULL_EV = Evidence(value=None, source_url=None, quote=None)


def reasons(result) -> dict[str, str]:
    return {d.field: d.reason for d in result.dropped}


# --- the three required cases -----------------------------------------------------------


def test_real_quotes_pass():
    result = verify(profile(), PAGES)
    assert result.dropped == []
    assert result.profile == profile()


def test_paraphrased_quote_fails():
    p = profile(one_liner=ev("Pricing tool", quote="A pricing intelligence tool for B2B software teams"))
    result = verify(p, PAGES)
    assert reasons(result) == {"one_liner": "quote_not_found"}
    assert result.profile.one_liner == UNKNOWN


def test_quote_from_another_page_fails():
    """The quote exists, but on the pricing page, not the cited homepage."""
    p = profile(pricing_model=ev("tiered_subscription", HOME, "Starter\n€49 per month"))
    assert reasons(verify(p, PAGES)) == {"pricing_model": "quote_not_found"}


def test_url_that_was_not_fetched_fails():
    p = profile(markets=ev("global", "https://acme.example/about", "across the Nordics and Germany"))
    assert reasons(verify(p, PAGES)) == {"markets": "unknown_url"}


# --- normalisation ------------------------------------------------------------------------


def test_case_whitespace_and_typography_are_ignored():
    p = profile(
        name=ev("Acme Analytics", quote="  ACME   analytics "),
        pricing_model=ev("tiered_subscription", PRICING, "starter €49 per month"),  # newline in page
        public_pricing=ev("yes", PRICING, "€199 per month"),  # page has a non-breaking space
        signals=[Signal(kind="funding", evidence=ev("Series A", quote="We've raised a €12M Series A"), date=None)],  # straight '
        one_liner=ev("Pricing intelligence", quote="willing to pay - and turn it into tiered plans"),  # - vs —
    )
    assert verify(p, PAGES).dropped == []


def test_trailing_slash_in_url_is_tolerated_and_canonicalised():
    p = profile(name=ev("Acme Analytics", "https://acme.example", "Acme Analytics"))
    result = verify(p, PAGES)
    assert result.dropped == []
    assert result.profile.name.source_url == HOME


def test_www_and_scheme_in_url_are_tolerated_and_canonicalised():
    """fetch.py treats www.x and x as one site; the LLM often drops or adds the "www."."""
    for url in ("https://www.acme.example/pricing", "http://acme.example/pricing/", "https://WWW.Acme.example/pricing"):
        result = verify(profile(pricing_model=ev("tiered_subscription", url, "Starter\n€49 per month")), PAGES)
        assert result.dropped == [] and result.profile.pricing_model.source_url == PRICING
    other_path = profile(pricing_model=ev("tiered_subscription", "https://www.acme.example/prices", "Starter"))
    assert reasons(verify(other_path, PAGES)) == {"pricing_model": "unknown_url"}


def test_two_fetched_urls_with_one_key_are_both_checked():
    pages = {"https://acme.example/p": "Page one text here.", "https://www.acme.example/p": "Starter plan €49 per month"}
    result = verify(profile(public_pricing=ev("yes", "https://acme.example/p", "€49 per month")), pages | PAGES)
    assert result.profile.public_pricing.source_url == "https://www.acme.example/p"


# --- quotes shortened with "..." ------------------------------------------------------------


def test_split_quote_passes_when_every_part_is_in_order_and_close():
    p = profile(
        pricing_model=ev("tiered_subscription", PRICING, "Starter €49 per month ... Growth €199 per month"),
        public_pricing=ev("yes", PRICING, "Starter €49 per month… Contact sales for a custom quote"),
    )
    assert verify(p, PAGES).dropped == []


@pytest.mark.parametrize("quote", [
    "Growth €199 per month ... Starter €49 per month",  # out of order
    "Starter ... Growth €199 per month",  # a part shorter than MIN_SPLIT_PART
    "Starter €49 per month ... Enterprise plan is free",  # a part not on the page
    "Starter €49 per month ... Growth ...",  # a short part at the end
])
def test_split_quote_fails(quote):
    assert reasons(verify(profile(pricing_model=ev("tiered_subscription", PRICING, quote)), PAGES)) == {
        "pricing_model": "quote_not_found"
    }


def test_spaces_glued_by_html_to_text_are_ignored():
    """Table cells often lose the space between them in the page text ("99 krPer månad")."""
    pages = PAGES | {PRICING: "Start\n99 krPer användare/månad\nBuild\n174 krPer användare/månad"}
    p = profile(pricing_model=ev("per_seat", PRICING, "99 kr Per användare/månad ... 174 kr Per användare/månad"),
                public_pricing=ev("yes", PRICING, "99 kr Per användare/månad"))
    assert verify(p, pages).dropped == []


def test_an_ellipsis_at_either_end_is_ignored():
    p = profile(markets=ev("Nordics and Germany", quote="... across the Nordics and Germany..."))
    assert verify(p, PAGES).dropped == []


def test_a_control_character_matches_one_character():
    """LLM output sometimes has e.g. \\x00 where the page has a curly apostrophe."""
    p = profile(signals=[Signal(kind="funding", evidence=ev("Series A", quote="We\x00ve raised a €12M Series A"), date=None)])
    assert verify(p, PAGES).dropped == []
    wrong = profile(signals=[Signal(kind="funding", evidence=ev("Series A", quote="We\x00\x00ve raised a €12M Series A"), date=None)])
    assert reasons(verify(wrong, PAGES)) == {"signals[0]:funding": "quote_not_found"}


def test_a_malformed_url_is_unknown_url_not_a_crash():
    p = profile(markets=ev("global", "https://[acme.example/pricing", "across the Nordics and Germany"))
    assert reasons(verify(p, PAGES)) == {"markets": "unknown_url"}


def test_a_quote_of_control_characters_proves_nothing():
    for quote in ("\x01\x01\x01\x01", "Acme\x01\x01\x01", "B2B\x00"):
        p = profile(customer_type=ev("b2b", quote=quote))
        assert reasons(verify(p, PAGES)) == {"customer_type": "quote_not_found"}, quote


def test_quote_checks_read_the_page_not_the_llm_copy():
    """A wildcard can't hide the € that makes public_pricing=no a contradiction."""
    p = profile(public_pricing=ev("no", PRICING, "Growth\n\x00199 per month"))
    assert reasons(verify(p, PAGES)) == {"public_pricing": "price_in_quote"}
    hidden_name = profile(name=ev("Acme Analytics", quote="\x00cme Analytics"))  # name check reads the page
    assert verify(hidden_name, PAGES).dropped == []


def test_whitespace_like_control_characters_are_wildcards_too():
    p = profile(signals=[Signal(kind="funding", evidence=ev("Series A", quote="We\x1fve raised a €12M Series A"), date=None)])
    assert verify(p, PAGES).dropped == []


def test_whitespace_control_characters_in_page_text_are_still_whitespace():
    """Only the LLM's quote treats \\x0c as a garbled character; on the page it is a space."""
    pages = PAGES | {PRICING: "Plans\x0cfrom €49 per month"}
    p = profile(pricing_model=ev("tiered_subscription", PRICING, "Plans from €49 per month"),
                public_pricing=ev("yes", PRICING, "Plans from €49 per month"))
    assert verify(p, pages).dropped == []


def test_a_percentage_is_not_an_amount_for_public_pricing_no():
    pages = PAGES | {PRICING: "Contact sales for enterprise plans with 99.9% uptime per month."}
    p = profile(pricing_model=ev("contact_sales", PRICING, "Contact sales for enterprise plans"),
                public_pricing=ev("no", PRICING, "Contact sales for enterprise plans with 99.9% uptime per month."))
    assert verify(p, pages).dropped == []


def test_name_must_be_inside_one_excerpt_not_across_the_join():
    pages = {HOME: "Welcome to Acme. Our product: Analytics dashboards for teams.", PRICING: fixture("acme_pricing.txt")}
    p = profile(name=ev("Acme Analytics", quote="Welcome to Acme ... Analytics dashboards for teams"),
                one_liner=NULL_EV, customer_type=NULL_EV, is_software=NULL_EV, markets=NULL_EV, signals=[])
    assert reasons(verify(p, pages)) == {"name": "value_not_in_quote"}


def test_stored_quote_gets_the_page_character_for_a_control_character():
    pages = PAGES | {HOME: "We’ve raised a €12M Series A to grow across Europe. Acme Analytics"}
    sig = Signal(kind="funding", evidence=ev("Series A", quote="We\x01ve raised a €12M Series A"), date=None)
    kept = verify(profile(signals=[sig]), pages).profile.signals[0].evidence.quote
    assert kept == "We've raised a €12M Series A"  # normalize() makes ’ a plain '


def test_stored_quote_is_filled_per_excerpt():
    from prospect_scout.verify import fill_wildcards, match_quote, normalize, normalize_quote

    page = normalize("Starter plan · €49 per month for small teams. Growth plan · €199 per month for larger teams.")
    raw = "Starter plan \x01 €49 per month ... Growth plan \x01 €199 per month"
    quote = normalize_quote(raw)
    spans = match_quote(quote, page)
    assert fill_wildcards(raw, quote, page, spans) == "Starter plan · €49 per month ... Growth plan · €199 per month"
    assert fill_wildcards("No controls", "no controls", page, spans) == "No controls"


def test_find_quote_returns_positions_in_the_page_text():
    from prospect_scout.verify import find_quote

    text = normalize("Plans\nBasic$10/user/mo for small teams\nPremium$17/user/mo")
    start, end = find_quote(normalize("Basic $10/user/mo for small teams"), text)
    assert text[start:end] == "basic$10/user/mo for small teams"
    assert find_quote("", text) is None and find_quote("...", text) is None


def test_split_quote_parts_must_be_close_together():
    far = {PRICING: "Starter €49 per month\n" + "feature line\n" * 200 + "Growth €199 per month"}
    p = profile(pricing_model=ev("tiered_subscription", PRICING, "Starter €49 per month ... Growth €199 per month"))
    assert reasons(verify(p, PAGES | far))["pricing_model"] == "quote_not_found"


def test_split_signal_quote_gets_the_date_inside_its_span():
    page = "News\nWe raised a €12M Series A to expand.\n14 March 2026\nThe round was led by Example Ventures."
    sig = Signal(kind="funding", evidence=ev("Series A", "https://acme.example/news", "We raised a €12M Series A ... The round was led by Example"), date=None)
    result = verify(profile(signals=[sig]), PAGES | {"https://acme.example/news": page})
    assert result.dropped == [] and result.profile.signals[0].date == dt.date(2026, 3, 14)


def test_normalize():
    assert normalize("  We’ve raised\n\n— A ") == "we've raised - a"


# --- other drop reasons ---------------------------------------------------------------------


def test_name_must_appear_in_its_quote():
    """Klarna, real run: name "Klarna" backed by a real quote that never says Klarna."""
    p = profile(name=ev("Acme Analytics", quote="Pricing intelligence for B2B software teams"))
    assert reasons(verify(p, PAGES)) == {"name": "value_not_in_quote"}
    assert verify(profile(name=ev("ACME analytics", quote="Acme Analytics")), PAGES).dropped == []


def test_public_pricing_yes_needs_a_price_in_the_quote():
    p = profile(public_pricing=ev("yes", PRICING, "Plans and pricing"))
    assert reasons(verify(p, PAGES)) == {"public_pricing": "no_price_in_quote"}
    # "no" is not checked: hidden pricing has no shape to look for
    p = profile(public_pricing=ev("no", PRICING, "Contact sales for a custom quote."))
    assert verify(p, PAGES).dropped == []



def test_public_pricing_no_with_a_price_in_its_quote_is_dropped():
    """Seen in the M6 eval: "no" proven by a quote with "från 6 995 kr/mån" in it."""
    p = profile(public_pricing=ev("no", PRICING, "Growth\n€199 per month"))
    assert reasons(verify(p, PAGES)) == {"public_pricing": "price_in_quote"}
    ok = profile(public_pricing=ev("no", PRICING, "Contact sales for a custom quote."))
    assert verify(ok, PAGES).dropped == []

@pytest.mark.parametrize(
    "text",
    ["€49 per month", "49 EUR/month", "from 199 kr", "99:-", "$1,200 billed yearly", "2.9% + 30¢",
     "1,5 % + 1,80 kr", "1.4% per transaction", "£10", "1.05kr", "US$0.03", "10SEK"],
)
def test_looks_like_price(text):
    assert looks_like_price(normalize(text))


@pytest.mark.parametrize(
    "text",
    ["Plans and pricing", "Contact sales", "Trusted by 400+ companies", "50 % av Fortune 100-företagen",
     "Founded in 2015", "Start your free trial", "Euro-ready since 2002", "Klarnakortet 2 gånger", "Trusted by 2 Okrafters"],
)
def test_does_not_look_like_price(text):
    assert not looks_like_price(normalize(text))


def test_value_without_quote_or_url_is_dropped():
    p = profile(name=ev("Acme", quote=None), markets=ev("global", url=None, quote="across the Nordics"))
    assert reasons(verify(p, PAGES)) == {"name": "missing_proof", "markets": "missing_proof"}


def test_quote_too_long_is_dropped():
    long_quote = fixture("acme_home.txt")
    assert len(long_quote) > MAX_QUOTE_CHARS
    p = profile(one_liner=ev("Pricing intelligence", quote=long_quote))
    assert reasons(verify(p, PAGES)) == {"one_liner": "quote_too_long"}


def test_invalid_enum_values_are_dropped():
    p = profile(
        customer_type=ev("enterprise", quote="B2B software teams"),
        pricing_model=ev("subscription", PRICING, "€49 per month"),
        is_software=ev("probably", quote="software companies"),
    )
    assert reasons(verify(p, PAGES)) == {
        "customer_type": "invalid_value",
        "pricing_model": "invalid_value",
        "is_software": "invalid_value",
    }


def test_enum_values_are_case_normalised():
    p = profile(customer_type=ev("B2B", quote="B2B software teams"), is_software=ev("Yes", quote="software companies"))
    result = verify(p, PAGES)
    assert result.dropped == []
    assert (result.profile.customer_type.value, result.profile.is_software.value) == ("b2b", "yes")


def test_unknown_is_not_a_drop():
    p = profile(
        markets=ev(None, url=None, quote=None),
        pricing_model=ev("unknown", PRICING, "something the page does not say"),
        public_pricing=ev("  ", url=None),
    )
    result = verify(p, PAGES)
    assert result.dropped == []
    assert result.profile.markets == result.profile.pricing_model == result.profile.public_pricing == UNKNOWN


# --- signals and immutability -----------------------------------------------------------


def test_signals_are_checked_one_by_one():
    p = profile(
        signals=[
            Signal(kind="funding", evidence=ev("Series A", quote="raised a €12M Series A"), date=None),
            Signal(kind="expansion", evidence=ev("Opening in the US", quote="expand into the US"), date=None),
            Signal(kind="new_product", evidence=ev(None, url=None), date=None),
            Signal(kind="expansion", evidence=ev("UK expansion", quote="expand into the UK"), date=None),
        ]
    )
    result = verify(p, PAGES)
    assert result.dropped_fields == ["signals[1]:expansion"]
    assert [s.evidence.value for s in result.profile.signals] == ["Series A", "UK expansion"]


def test_verified_signals_get_a_date_from_the_page_not_the_llm():
    blog = "https://acme.example/blog"
    pages = PAGES | {blog: fixture("acme_blog.txt")}
    llm_date = dt.date(2020, 1, 1)  # whatever came in is replaced
    p = profile(
        signals=[
            Signal(kind="expansion", evidence=ev("Berlin office", blog, "Acme opens an office in Berlin"), date=llm_date),
            Signal(kind="funding", evidence=ev("Series A", quote="raised a €12M Series A"), date=llm_date),
        ]
    )
    result = verify(p, pages)
    assert [s.date for s in result.profile.signals] == [dt.date(2025, 12, 17), None]


def test_input_profile_is_not_modified():
    p = profile(name=ev("Acme", quote="made up"))
    before = p.model_copy(deep=True)
    result = verify(p, PAGES)
    assert p == before
    assert result.profile.name == UNKNOWN
    assert result.profile.domain == p.domain and result.profile.pages_used == p.pages_used
