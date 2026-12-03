import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import fixture
from prospect_scout.fetch import (
    PageCache,
    fetch_domain,
    fetch_domains,
    find_candidate_links,
    html_to_text,
    is_allowed,
    normalize_domain,
)

UA = "prospect-scout (+https://github.com/x/prospect-scout)"

# ----------------------------------------------------------------------- normalize_domain


@pytest.mark.parametrize(
    "raw",
    [
        "stripe.com",
        "Stripe.COM",
        "https://stripe.com",
        "http://www.stripe.com/",
        "https://www.stripe.com/pricing?x=1#top",
        "  www.stripe.com.  ",
        "stripe.com:443",
    ],
)
def test_normalize_domain(raw):
    assert normalize_domain(raw) == "stripe.com"


def test_normalize_keeps_subdomains_other_than_www():
    assert normalize_domain("https://shop.example.se/") == "shop.example.se"


@pytest.mark.parametrize("raw", ["", "   ", "localhost", "https://"])
def test_normalize_rejects_non_domains(raw):
    with pytest.raises(ValueError):
        normalize_domain(raw)


# ----------------------------------------------------------------------- candidate links


def test_candidate_links_english():
    links = find_candidate_links(fixture("homepage_en.html"), "https://acme.io/")
    assert links == [
        "https://acme.io/pricing",  # beats the deeper /plans/compare
        "https://www.acme.io/about-us",  # www. counts as the same site; trailing slash dropped
        "https://acme.io/newsroom",  # beats the long blog post
    ]


def test_candidate_links_ignore_noise():
    links = find_candidate_links(fixture("homepage_en.html"), "https://acme.io/", limit=10)
    joined = " ".join(links)
    assert "enterprise" not in joined  # "pris" must not match inside "enterprise"
    assert "twitter.com" not in joined and "docs.acme.io" not in joined  # other hosts
    assert ".pdf" not in joined and "#" not in joined and "mailto" not in joined
    assert "https://acme.io/plans/compare" in links  # extra slots get filled


def test_candidate_links_swedish():
    links = find_candidate_links(fixture("homepage_sv.html"), "https://bokforing.se/sv/")
    assert links == [
        "https://bokforing.se/sv/priser",
        "https://bokforing.se/sv/om-oss",  # matched as consecutive tokens
        "https://bokforing.se/sv/press",
    ]


def test_candidate_links_match_link_text():
    links = find_candidate_links(fixture("homepage_sv.html"), "https://bokforing.se/sv/", limit=4)
    assert "https://bokforing.se/sv/kontakt" in links  # link text "Pris och offert"


def test_candidate_links_limit():
    assert len(find_candidate_links(fixture("homepage_en.html"), "https://acme.io/", limit=2)) == 2


# ----------------------------------------------------------------------- robots.txt

ROBOTS = """
User-agent: *
Disallow: /private/

User-agent: prospect-scout
Disallow: /pricing
"""


def test_robots_disallow_path():
    assert not is_allowed(ROBOTS, "https://acme.io/private/x", "SomeBot")
    assert is_allowed(ROBOTS, "https://acme.io/about", "SomeBot")


def test_robots_user_agent_specific_block():
    assert not is_allowed(ROBOTS, "https://acme.io/pricing", UA)
    assert is_allowed(ROBOTS, "https://acme.io/pricing", "SomeBot")


def test_robots_missing_or_empty_allows():
    assert is_allowed(None, "https://acme.io/pricing", UA)
    assert is_allowed("", "https://acme.io/pricing", UA)


# ----------------------------------------------------------------------- html_to_text


def test_html_to_text_extracts_and_drops_scripts():
    text = html_to_text(fixture("article.html"))
    assert "Starter costs 49 EUR per month" in text
    assert "color:red" not in text


def test_html_to_text_caps_length():
    assert len(html_to_text(fixture("article.html"), max_chars=100)) <= 100


def test_html_to_text_falls_back_when_trafilatura_finds_little(monkeypatch):
    monkeypatch.setattr("prospect_scout.fetch.trafilatura.extract", lambda *a, **k: None)
    text = html_to_text(fixture("homepage_en.html"))
    assert "Billing software for B2B SaaS companies" in text
    assert "var x" not in text


# ----------------------------------------------------------------------- cache


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t


def test_cache_hit_within_ttl(tmp_path):
    clock = Clock()
    cache = PageCache(tmp_path / "c.db", timedelta(days=7), now=clock)
    cache.put("https://acme.io/", "hello", ["https://acme.io/pricing"])
    clock.t += timedelta(days=6, hours=23)
    hit = cache.get("https://acme.io/")
    assert hit is not None and hit.text == "hello" and hit.links == ["https://acme.io/pricing"]


def test_cache_expires_after_ttl(tmp_path):
    clock = Clock()
    cache = PageCache(tmp_path / "c.db", timedelta(days=7), now=clock)
    cache.put("https://acme.io/", "hello")
    clock.t += timedelta(days=7, seconds=1)
    assert cache.get("https://acme.io/") is None
    assert cache.get("https://never-stored.io/") is None


# ----------------------------------------------------------------------- fetch_domain (mocked HTTP)


def make_site(robots: str | None = "", robots_status: int = 200):
    """A fake acme.io. Returns (transport, list of requested URLs)."""
    pages = {
        "https://acme.io/": fixture("homepage_en.html"),
        "https://acme.io/pricing": fixture("article.html"),
        "https://www.acme.io/about-us": "<html><body><p>About Acme.</p></body></html>",
        "https://acme.io/newsroom": "<html><body><p>News from Acme.</p></body></html>",
        "https://acme.io/plans/compare": "<html><body><p>Compare plans.</p></body></html>",
    }
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == "https://acme.io/robots.txt":
            return httpx.Response(robots_status, text=robots or "")
        if url in pages:
            return httpx.Response(200, html=pages[url])
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler), calls


async def _fetch(transport, settings, cache, domain="https://www.acme.io"):
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        return await fetch_domain(domain, client, cache, settings)


def test_fetch_domain_happy_path(settings):
    transport, calls = make_site()
    cache = PageCache(settings.db_path)
    result = asyncio.run(_fetch(transport, settings, cache))

    assert result.status == "ok" and result.domain == "acme.io"
    assert [p.url for p in result.pages] == [
        "https://acme.io/",
        "https://acme.io/pricing",
        "https://www.acme.io/about-us",
        "https://acme.io/newsroom",
    ]
    assert len(result.pages) <= settings.max_pages
    assert not any(p.from_cache for p in result.pages)
    assert "Starter costs 49 EUR" in result.pages[1].text
    assert calls.count("https://acme.io/robots.txt") == 1


def test_fetch_domain_respects_max_pages(settings):
    settings.max_pages = 2
    transport, _ = make_site()
    result = asyncio.run(_fetch(transport, settings, PageCache(settings.db_path)))
    assert [p.url for p in result.pages] == ["https://acme.io/", "https://acme.io/pricing"]


def test_fetch_domain_blocked_by_robots(settings):
    transport, calls = make_site(robots="User-agent: *\nDisallow: /\n")
    result = asyncio.run(_fetch(transport, settings, PageCache(settings.db_path)))
    assert result.status == "blocked" and result.pages == []
    assert calls == ["https://acme.io/robots.txt"]  # nothing else requested


def test_fetch_domain_skips_disallowed_candidate(settings):
    transport, calls = make_site(robots="User-agent: *\nDisallow: /pricing\n")
    result = asyncio.run(_fetch(transport, settings, PageCache(settings.db_path)))
    assert result.status == "ok"
    assert "https://acme.io/pricing" not in [p.url for p in result.pages]
    assert "https://acme.io/pricing" not in calls


def test_fetch_domain_robots_404_means_allowed(settings):
    transport, _ = make_site(robots_status=404)
    result = asyncio.run(_fetch(transport, settings, PageCache(settings.db_path)))
    assert result.status == "ok" and len(result.pages) == 4


def test_fetch_domain_robots_5xx_blocks(settings):
    transport, calls = make_site(robots_status=503)
    result = asyncio.run(_fetch(transport, settings, PageCache(settings.db_path)))
    assert result.status == "blocked"
    assert calls == ["https://acme.io/robots.txt"]


def test_second_fetch_uses_cache_without_network(settings):
    transport, calls = make_site()
    cache = PageCache(settings.db_path)
    asyncio.run(_fetch(transport, settings, cache))
    calls.clear()

    again = asyncio.run(_fetch(transport, settings, cache))
    assert calls == []  # not even robots.txt
    assert again.status == "ok" and len(again.pages) == 4
    assert all(p.from_cache for p in again.pages)


def test_fetch_domains_sends_user_agent_and_accept_language(settings):
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(404 if request.url.path == "/robots.txt" else 200, html="<p>Hi</p>")

    asyncio.run(fetch_domains(["acme.io"], settings, transport=httpx.MockTransport(handler)))
    assert seen and all(h["user-agent"] == settings.user_agent for h in seen)
    assert all(h["accept-language"] == "en-US,en;q=0.9" for h in seen)


def test_fetch_domains_end_to_end(settings):
    transport, _ = make_site()
    results = asyncio.run(fetch_domains(["acme.io", "not a domain"], settings, transport=transport))
    assert [r.status for r in results] == ["ok", "error"]
    assert settings.db_path.exists()
