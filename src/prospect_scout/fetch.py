"""Fetch a company's homepage plus up to 3 candidate pages (PLAN.md §5.1).

Deterministic: domain normalisation, robots.txt, link matching, HTML-to-text and a SQLite
page cache with a TTL. No LLM here.
"""

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import trafilatura
from bs4 import BeautifulSoup

from prospect_scout.config import Settings

# Candidate-page keywords by category, in priority order. Matched against whole tokens of the
# link path and link text (prefix match), so "pris" matches "priser" but not "enterprise".
# A keyword with "-" must appear as consecutive tokens ("om-oss" matches "/om-oss" and "Om oss").
KEYWORDS: dict[str, list[str]] = {
    "pricing": ["pricing", "prices", "plans", "priser", "pris"],
    "about": ["about", "om-oss", "company"],
    "news": ["news", "press", "blog"],
}

SKIP_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".zip", ".mp4", ".xml", ".json")
MIN_TRAFILATURA_CHARS = 300  # below this, trafilatura probably missed the content: use the fallback


@dataclass
class Page:
    url: str
    text: str
    from_cache: bool

    @property
    def chars(self) -> int:
        return len(self.text)


@dataclass
class FetchResult:
    domain: str
    status: Literal["ok", "blocked", "error"]
    pages: list[Page] = field(default_factory=list)
    error: str | None = None


@dataclass
class CachedPage:
    text: str
    links: list[str]
    fetched_at: datetime


# --------------------------------------------------------------------------- pure helpers


def normalize_domain(raw: str) -> str:
    """'HTTPS://www.Stripe.com:443/x' -> 'stripe.com'. Raises ValueError if nothing is left."""
    s = raw.strip().lower()
    if "://" not in s:
        s = "//" + s  # so urlsplit puts it in netloc
    host = urlsplit(s).hostname or ""
    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        raise ValueError(f"not a domain: {raw!r}")
    return host


def _site(host: str | None) -> str:
    """Host without 'www.' so www.x.com and x.com count as the same site."""
    host = (host or "").lower()
    return host[4:] if host.startswith("www.") else host


def _tokens(s: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9åäö]+", s.lower()) if t]


def _match_category(path: str, text: str) -> str | None:
    """Return the first category whose keyword matches the link path or link text."""
    for tokens in (_tokens(path), _tokens(text)):
        joined = "-" + "-".join(tokens) + "-"
        for category, words in KEYWORDS.items():
            for kw in words:
                if "-" in kw:
                    if f"-{kw}-" in joined:
                        return category
                elif any(t.startswith(kw) for t in tokens):
                    return category
    return None


def find_candidate_links(html: str, base_url: str, limit: int = 3) -> list[str]:
    """Find up to `limit` same-site links to pricing/about/news pages.

    Picks the best link per category first (pricing, about, news) so the pages cover
    different topics, then fills any free slots. Shorter paths win within a category.
    """
    base = urlsplit(base_url)
    home = urldefrag(base_url)[0].rstrip("/")
    found: dict[str, tuple[int, str]] = {}  # url -> (category index, path)
    categories = list(KEYWORDS)

    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urldefrag(urljoin(base_url, href))[0]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or _site(parts.hostname) != _site(base.hostname):
            continue
        if parts.path.lower().endswith(SKIP_EXTENSIONS) or url.rstrip("/") == home:
            continue
        category = _match_category(parts.path, a.get_text(" ", strip=True))
        if category is None:
            continue
        url = url.rstrip("/") if parts.path not in ("", "/") else url
        idx = categories.index(category)
        if url not in found or idx < found[url][0]:
            found[url] = (idx, parts.path)

    ranked = sorted(found, key=lambda u: (found[u][0], found[u][1].count("/"), len(found[u][1]), u))
    chosen: list[str] = []
    for idx in range(len(categories)):  # one per category first
        best = next((u for u in ranked if found[u][0] == idx), None)
        if best and len(chosen) < limit:
            chosen.append(best)
    for u in ranked:  # then fill the remaining slots
        if len(chosen) >= limit:
            break
        if u not in chosen:
            chosen.append(u)
    return chosen


def is_allowed(robots_txt: str | None, url: str, user_agent: str) -> bool:
    """True if robots.txt allows `user_agent` to fetch `url`. No robots.txt = allowed."""
    if not robots_txt:
        return True
    parser = RobotFileParser()
    parser.parse(robots_txt.splitlines())
    return parser.can_fetch(user_agent, url)


def _soup_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)


def html_to_text(html: str, max_chars: int = 15_000) -> str:
    """Main text of a page: trafilatura first, BeautifulSoup if that finds too little."""
    text = trafilatura.extract(html, include_tables=True, include_comments=False, favor_recall=True) or ""
    if len(text) < MIN_TRAFILATURA_CHARS:
        fallback = _soup_text(html)
        if len(fallback) > len(text):
            text = fallback
    return text[:max_chars].strip()


# --------------------------------------------------------------------------- cache


class PageCache:
    """SQLite cache of (url, fetched_at, text, links). Entries older than `ttl` are ignored."""

    def __init__(
        self,
        db_path: Path | str,
        ttl: timedelta = timedelta(days=7),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.ttl = ttl
        self.now = now
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS pages ("
            " url TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, text TEXT NOT NULL, links TEXT NOT NULL)"
        )

    def get(self, url: str) -> CachedPage | None:
        row = self.conn.execute("SELECT fetched_at, text, links FROM pages WHERE url = ?", (url,)).fetchone()
        if row is None:
            return None
        fetched_at = datetime.fromisoformat(row[0])
        if self.now() - fetched_at > self.ttl:
            return None
        return CachedPage(text=row[1], links=json.loads(row[2]), fetched_at=fetched_at)

    def put(self, url: str, text: str, links: list[str] | None = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO pages (url, fetched_at, text, links) VALUES (?, ?, ?, ?)",
            (url, self.now().isoformat(), text, json.dumps(links or [])),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- fetching


class _Blocked(Exception):
    pass


class _Robots:
    """Fetches robots.txt lazily (only if a page actually needs the network) and once per domain."""

    def __init__(self, client: httpx.AsyncClient, domain: str, user_agent: str) -> None:
        self.client, self.domain, self.user_agent = client, domain, user_agent
        self._txt: str | None = None
        self._loaded = False
        self._lock = asyncio.Lock()  # candidate pages are fetched concurrently

    async def allowed(self, url: str) -> bool:
        async with self._lock:
            if not self._loaded:
                resp = await self.client.get(f"https://{self.domain}/robots.txt")
                if resp.status_code >= 500:
                    raise _Blocked(f"robots.txt returned {resp.status_code}")
                self._txt = resp.text if resp.status_code < 400 else None  # 4xx = no robots.txt
                self._loaded = True
        return is_allowed(self._txt, url, self.user_agent)


async def _get_html(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    """GET a page; None if it isn't a successful HTML response."""
    resp = await client.get(url)
    if resp.status_code != 200 or "html" not in resp.headers.get("content-type", "html"):
        return None
    return resp


async def fetch_domain(domain: str, client: httpx.AsyncClient, cache: PageCache, settings: Settings) -> FetchResult:
    """Fetch the homepage and up to max_pages-1 candidate pages for one domain, using the cache."""
    try:
        domain = normalize_domain(domain)
    except ValueError as e:
        return FetchResult(domain=domain, status="error", error=str(e))
    robots = _Robots(client, domain, settings.user_agent)
    home_url = f"https://{domain}/"

    try:
        cached = cache.get(home_url)
        if cached:
            home = Page(home_url, cached.text, from_cache=True)
            links = cached.links
        else:
            if not await robots.allowed(home_url):
                return FetchResult(domain, "blocked", error="robots.txt disallows the homepage")
            resp = await _get_html(client, home_url)
            if resp is None:
                return FetchResult(domain, "error", error="homepage did not return HTML (status or content-type)")
            text = html_to_text(resp.text, settings.max_chars)
            links = find_candidate_links(resp.text, str(resp.url), limit=settings.max_pages - 1)
            cache.put(home_url, text, links)
            home = Page(home_url, text, from_cache=False)
    except _Blocked as e:
        return FetchResult(domain, "blocked", error=str(e))
    except httpx.HTTPError as e:
        return FetchResult(domain, "error", error=f"{type(e).__name__}: {e}")

    async def fetch_one(url: str) -> Page | None:
        hit = cache.get(url)
        if hit:
            return Page(url, hit.text, from_cache=True)
        try:
            if not await robots.allowed(url):
                return None
            resp = await _get_html(client, url)
        except (_Blocked, httpx.HTTPError):
            return None
        if resp is None:
            return None
        text = html_to_text(resp.text, settings.max_chars)
        cache.put(url, text)
        return Page(url, text, from_cache=False)

    extra = await asyncio.gather(*(fetch_one(u) for u in links[: settings.max_pages - 1]))
    return FetchResult(domain, "ok", pages=[home, *(p for p in extra if p)])


async def fetch_domains(
    domains: list[str], settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> list[FetchResult]:
    """Fetch several domains concurrently with one shared client and cache."""
    cache = PageCache(settings.db_path, timedelta(days=settings.cache_ttl_days))
    async with httpx.AsyncClient(
        headers={"User-Agent": settings.user_agent, "Accept-Language": settings.accept_language},
        timeout=settings.fetch_timeout_s,
        follow_redirects=True,
        transport=transport,
    ) as client:
        try:
            return list(await asyncio.gather(*(fetch_domain(d, client, cache, settings) for d in domains)))
        finally:
            cache.close()
