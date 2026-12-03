"""CLI.

    python scripts/run.py stripe.com klarna.com             # fetch -> extract -> verify
    python scripts/run.py --json stripe.com                 # same, as JSON
    python scripts/run.py --fetch-only stripe.com klarna.com
"""

import argparse
import asyncio
import json
import logging
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import Settings, get_settings  # noqa: E402
from prospect_scout.extract import Extraction, extract  # noqa: E402
from prospect_scout.fetch import FetchResult, fetch_domains  # noqa: E402
from prospect_scout.llm import LLMClient, LLMError, MissingAPIKeyError, make_llm  # noqa: E402
from prospect_scout.verify import EVIDENCE_FIELDS, VerifyResult, verify  # noqa: E402


@dataclass
class DomainReport:
    fetch: FetchResult
    extraction: Extraction | None = None
    verified: VerifyResult | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.verified is not None


async def research(domains: list[str], settings: Settings, llm: LLMClient) -> list[DomainReport]:
    """Fetch all domains, then extract and verify each one that has pages."""
    fetched = await fetch_domains(domains, settings)

    async def one(f: FetchResult) -> DomainReport:
        if f.status != "ok":
            return DomainReport(f, error=f"fetch {f.status}: {f.error}")
        try:
            ex = await extract(f.domain, f.pages, llm, settings)
        except LLMError as e:
            return DomainReport(f, error=f"extract failed: {e}")
        return DomainReport(f, ex, verify(ex.profile, {p.url: p.text for p in f.pages}))

    return list(await asyncio.gather(*(one(f) for f in fetched)))


def _short(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def print_report(r: DomainReport) -> None:
    print(f"\n{r.fetch.domain}  [{'ok' if r.ok else 'error'}]  {len(r.fetch.pages)} page(s)")
    if not r.ok:
        print(f"  {r.error}")
        return
    profile, ex = r.verified.profile, r.extraction
    for name in EVIDENCE_FIELDS:
        ev = getattr(profile, name)
        print(f"  {name:<15} {ev.value if ev.value is not None else '-'}")
        if ev.value is not None:
            print(f"  {'':<15}   \"{_short(ev.quote)}\"  {ev.source_url}")
    print(f"  {'signals':<15} {'-' if not profile.signals else ''}")
    for s in profile.signals:
        print(f"  {'':<15} {s.kind}: {s.evidence.value}")
        print(f"  {'':<15}   \"{_short(s.evidence.quote)}\"  {s.evidence.source_url}")
    dropped = ", ".join(f"{d.field} ({d.reason})" for d in r.verified.dropped) or "-"
    print(textwrap.fill(dropped, 100, initial_indent=f"  {'dropped':<15} ", subsequent_indent=" " * 18))
    print(
        f"  {'usage':<15} {ex.model}: {ex.usage.input_tokens:,} in / {ex.usage.output_tokens:,} out tokens,"
        f" ${ex.cost_usd:.4f}, {ex.latency_s:.1f} s"
    )


def report_json(r: DomainReport) -> dict:
    out: dict = {"domain": r.fetch.domain, "ok": r.ok, "error": r.error, "pages": [p.url for p in r.fetch.pages]}
    if r.ok:
        out |= {
            "profile": r.verified.profile.model_dump(mode="json"),
            "dropped": [{"field": d.field, "reason": d.reason} for d in r.verified.dropped],
            "model": r.extraction.model,
            "input_tokens": r.extraction.usage.input_tokens,
            "output_tokens": r.extraction.usage.output_tokens,
            "cost_usd": r.extraction.cost_usd,
            "latency_s": round(r.extraction.latency_s, 3),
        }
    return out


def print_fetch(results: list[FetchResult]) -> None:
    for r in results:
        print(f"\n{r.domain}  [{r.status}]" + (f"  {r.error}" if r.error else ""))
        for p in r.pages:
            print(f"  {p.url:<60} {p.chars:>6} chars  {'cache' if p.from_cache else 'net'}")


async def run_full(domains: list[str], settings: Settings, as_json: bool) -> int:
    try:
        llm = make_llm(settings)
    except MissingAPIKeyError as e:
        print(f"error: {e}. Use --fetch-only to run without it.", file=sys.stderr)
        return 2
    try:
        reports = await research(domains, settings, llm)
    finally:
        await llm.aclose()
    if as_json:
        print(json.dumps([report_json(r) for r in reports], indent=2, ensure_ascii=False))
    else:
        for r in reports:
            print_report(r)
        total = sum(r.extraction.cost_usd for r in reports if r.extraction)
        print(f"\n{sum(r.ok for r in reports)}/{len(reports)} ok, total ${total:.4f}")
    return 0 if all(r.ok for r in reports) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Research company domains.")
    parser.add_argument("domains", nargs="+", help="company domains, e.g. stripe.com")
    parser.add_argument("--fetch-only", action="store_true", help="only fetch pages and print what was found")
    parser.add_argument("--json", action="store_true", help="print verified profiles as JSON")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every dropped field to stderr")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = get_settings()
    if args.fetch_only:
        results = asyncio.run(fetch_domains(args.domains, settings))
        print_fetch(results)
        return 0 if all(r.status == "ok" for r in results) else 1
    return asyncio.run(run_full(args.domains, settings, args.json))


if __name__ == "__main__":
    raise SystemExit(main())
