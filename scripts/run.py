"""CLI.

    python scripts/run.py stripe.com klarna.com             # fetch -> extract -> verify -> score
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

import yaml
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import ICP, Settings, get_settings, load_icp  # noqa: E402
from prospect_scout.extract import VerifiedExtraction, extract_verified  # noqa: E402
from prospect_scout.fetch import FetchResult, fetch_domains  # noqa: E402
from prospect_scout.llm import LLMClient, LLMError, MissingAPIKeyError, make_llm  # noqa: E402
from prospect_scout.schemas import FitResult  # noqa: E402
from prospect_scout.score import score  # noqa: E402
from prospect_scout.verify import EVIDENCE_FIELDS  # noqa: E402


@dataclass
class DomainReport:
    fetch: FetchResult
    result: VerifiedExtraction | None = None
    fit: FitResult | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.result is not None


async def research(domains: list[str], settings: Settings, llm: LLMClient, icp: ICP) -> list[DomainReport]:
    """Fetch all domains, then extract, verify, repair and score each one that has pages."""
    fetched = await fetch_domains(domains, settings)

    async def one(f: FetchResult) -> DomainReport:
        if f.status != "ok":
            return DomainReport(f, error=f"fetch {f.status}: {f.error}")
        try:
            result = await extract_verified(f.domain, f.pages, llm, settings)
            return DomainReport(f, result, score(result.profile, icp))
        except LLMError as e:
            return DomainReport(f, error=f"extract failed: {e}")

    return list(await asyncio.gather(*(one(f) for f in fetched)))


def _short(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def print_report(r: DomainReport) -> None:
    print(f"\n{r.fetch.domain}  [{'ok' if r.ok else 'error'}]  {len(r.fetch.pages)} page(s)")
    if not r.ok:
        print(f"  {r.error}")
        return
    res = r.result
    profile = res.profile
    for name in EVIDENCE_FIELDS:
        ev = getattr(profile, name)
        print(f"  {name:<15} {ev.value if ev.value is not None else '-'}")
        if ev.value is not None:
            print(f"  {'':<15}   \"{_short(ev.quote)}\"  {ev.source_url}")
    print(f"  {'signals':<15} {'-' if not profile.signals else ''}")
    for s in profile.signals:
        print(f"  {'':<15} {s.kind} ({s.date or 'no date'}): {s.evidence.value}")
        print(f"  {'':<15}   \"{_short(s.evidence.quote)}\"  {s.evidence.source_url}")
    for label, items in (
        ("repaired", res.repaired),
        ("dropped", [f"{d.field} ({d.reason})" for d in res.dropped]),
    ):
        print(textwrap.fill(", ".join(items) or "-", 100, initial_indent=f"  {label:<15} ", subsequent_indent=" " * 18))
    fit = r.fit
    print(f"  {'fit':<15} tier {fit.tier}, score {fit.score}/100, {fit.confidence} confidence")
    print(textwrap.fill(", ".join(fit.reasons), 100, initial_indent=f"  {'reasons':<15} ", subsequent_indent=" " * 18))
    u = res.usage
    print(
        f"  {'usage':<15} {res.model}, {res.llm_calls} call(s): {u.input_tokens:,} in ({u.cached_input_tokens:,} cached)"
        f" / {u.output_tokens:,} out tokens, ${res.cost_usd:.4f}, {res.latency_s:.1f} s"
    )


def report_json(r: DomainReport) -> dict:
    out: dict = {"domain": r.fetch.domain, "ok": r.ok, "error": r.error, "pages": [p.url for p in r.fetch.pages]}
    if r.ok:
        res = r.result
        out |= {
            "profile": res.profile.model_dump(mode="json"),
            "fit": r.fit.model_dump(mode="json"),
            "first_dropped": [{"field": d.field, "reason": d.reason} for d in res.first_dropped],
            "repaired": res.repaired,
            "dropped": [{"field": d.field, "reason": d.reason} for d in res.dropped],
            "model": res.model,
            "llm_calls": res.llm_calls,
            "input_tokens": res.usage.input_tokens,
            "cached_input_tokens": res.usage.cached_input_tokens,
            "output_tokens": res.usage.output_tokens,
            "cost_usd": res.cost_usd,
            "latency_s": round(res.latency_s, 3),
        }
    return out


def print_fetch(results: list[FetchResult]) -> None:
    for r in results:
        print(f"\n{r.domain}  [{r.status}]" + (f"  {r.error}" if r.error else ""))
        for p in r.pages:
            print(f"  {p.url:<60} {p.chars:>6} chars  {'cache' if p.from_cache else 'net'}")


async def run_full(domains: list[str], settings: Settings, as_json: bool) -> int:
    try:
        icp = load_icp()  # fail on a bad icp.yaml before spending tokens
    except (OSError, yaml.YAMLError, ValidationError) as e:
        print(f"error: invalid config/icp.yaml: {e}", file=sys.stderr)
        return 2
    try:
        llm = make_llm(settings)
    except MissingAPIKeyError as e:
        print(f"error: {e}. Use --fetch-only to run without it.", file=sys.stderr)
        return 2
    try:
        reports = await research(domains, settings, llm, icp)
    finally:
        await llm.aclose()
    if as_json:
        print(json.dumps([report_json(r) for r in reports], indent=2, ensure_ascii=False))
    else:
        for r in reports:
            print_report(r)
        total = sum(r.result.cost_usd for r in reports if r.result)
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
