"""CLI.

    python scripts/run.py stripe.com klarna.com             # fetch -> extract -> verify -> score -> draft
    python scripts/run.py --no-draft stripe.com             # stop after the score (no draft LLM call)
    python scripts/run.py --json stripe.com                 # same, as JSON
    python scripts/run.py --hubspot stripe.com              # also upsert the company + a note in HubSpot
    python scripts/run.py --fetch-only stripe.com klarna.com
"""

import argparse
import asyncio
import contextlib
import json
import logging
import sys
import textwrap
from pathlib import Path

import yaml
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import Settings, get_settings, load_icp  # noqa: E402
from prospect_scout.fetch import FetchResult, fetch_domains  # noqa: E402
from prospect_scout.hubspot import MissingTokenError, make_hubspot  # noqa: E402
from prospect_scout.llm import MissingAPIKeyError, Usage, make_llm  # noqa: E402
from prospect_scout.pipeline import DomainReport, report_json, research, sync_hubspot_db  # noqa: E402
from prospect_scout.verify import EVIDENCE_FIELDS  # noqa: E402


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
    print_draft(r)
    if r.hubspot:
        h = r.hubspot
        print(f"  {'hubspot':<15} {'created' if h.created else 'updated'} company {h.company_id}, note {h.note_id or '-'}")
    if r.hubspot_error:
        print(f"  {'hubspot':<15} {r.hubspot_error}")
    _print_usage("usage", res.model, res.llm_calls, res.usage, res.cost_usd, res.latency_s)
    if r.drafting and r.drafting.llm_calls:
        d = r.drafting
        _print_usage("draft usage", d.model, d.llm_calls, d.usage, d.cost_usd, d.latency_s)


def _print_usage(label: str, model: str, calls: int, u: Usage, cost: float, latency: float) -> None:
    print(
        f"  {label:<15} {model}, {calls} call(s): {u.input_tokens:,} in ({u.cached_input_tokens:,} cached)"
        f" / {u.output_tokens:,} out tokens, ${cost:.4f}, {latency:.1f} s"
    )


def print_draft(r: DomainReport) -> None:
    if r.draft_error:
        print(f"  {'draft':<15} {r.draft_error}")
    d = r.drafting
    if d is None:
        return
    print(textwrap.fill(d.reason_line, 100, initial_indent=f"  {'reason line':<15} ", subsequent_indent=" " * 18))
    if d.email is None:
        print(f"  {'draft':<15} none ({d.skipped})")
        return
    e = d.email
    status = "NEEDS REVIEW: " + "; ".join(e.problems) if e.needs_review else "passed checks"
    if d.first_problems and not e.needs_review:
        status += " after one retry"
    print(textwrap.fill(status, 100, initial_indent=f"  {'draft':<15} ", subsequent_indent=" " * 18))
    print(f"  {'':<15} fact used: {e.fact_used!r} ({e.fact_field or 'no verified field'})")
    print(f"  {'':<15} Subject: {e.subject}")
    for line in e.body.splitlines():
        print(textwrap.fill(line, 100, initial_indent=" " * 18, subsequent_indent=" " * 18) if line.strip() else "")


def print_fetch(results: list[FetchResult]) -> None:
    for r in results:
        print(f"\n{r.domain}  [{r.status}]" + (f"  {r.error}" if r.error else ""))
        for p in r.pages:
            print(f"  {p.url:<60} {p.chars:>6} chars  {'cache' if p.from_cache else 'net'}")


async def run_full(
    domains: list[str], settings: Settings, as_json: bool, with_draft: bool = True, to_hubspot: bool = False
) -> int:
    try:
        icp = load_icp()  # fail on a bad icp.yaml before spending tokens
    except (OSError, yaml.YAMLError, ValidationError) as e:
        print(f"error: invalid config/icp.yaml: {e}", file=sys.stderr)
        return 2
    async with contextlib.AsyncExitStack() as stack:  # closes every client made, whatever fails
        hubspot = None
        if to_hubspot:
            try:
                hubspot = make_hubspot(settings)  # before spending tokens
            except MissingTokenError as e:
                print(f"error: {e}. Run without --hubspot to skip HubSpot.", file=sys.stderr)
                return 2
            stack.push_async_callback(hubspot.aclose)
        try:
            llm = make_llm(settings)
        except MissingAPIKeyError as e:
            print(f"error: {e}. Use --fetch-only to run without it.", file=sys.stderr)
            return 2
        stack.push_async_callback(llm.aclose)
        reports = await research(domains, settings, llm, icp, with_draft)
        if hubspot:
            await sync_hubspot_db(reports, hubspot, settings.db_path)
    if as_json:
        print(json.dumps([report_json(r) for r in reports], indent=2, ensure_ascii=False))
    else:
        for r in reports:
            print_report(r)
        total = sum(r.cost_usd for r in reports)
        failed_drafts = sum(r.draft_error is not None for r in reports)
        failed_hubspot = sum(r.hubspot_error is not None for r in reports)
        drafts = f", {failed_drafts} draft(s) failed" if failed_drafts else ""
        drafts += f", {failed_hubspot} HubSpot sync(s) failed" if failed_hubspot else ""
        print(f"\n{sum(r.ok for r in reports)}/{len(reports)} ok{drafts}, total ${total:.4f}")
    return 0 if all(r.ok and r.draft_error is None and r.hubspot_error is None for r in reports) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Research company domains.")
    parser.add_argument("domains", nargs="+", help="company domains, e.g. stripe.com")
    parser.add_argument("--fetch-only", action="store_true", help="only fetch pages and print what was found")
    parser.add_argument("--json", action="store_true", help="print verified profiles as JSON")
    parser.add_argument("--no-draft", action="store_true", help="stop after the score: no reason line or email")
    parser.add_argument("--hubspot", action="store_true", help="upsert each company in HubSpot and attach a note")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every dropped field to stderr")
    args = parser.parse_args()
    if args.fetch_only and args.hubspot:
        parser.error("--hubspot needs the full run; it can't be combined with --fetch-only")
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = get_settings()
    if args.fetch_only:
        results = asyncio.run(fetch_domains(args.domains, settings))
        print_fetch(results)
        return 0 if all(r.status == "ok" for r in results) else 1
    return asyncio.run(run_full(args.domains, settings, args.json, not args.no_draft, args.hubspot))


if __name__ == "__main__":
    raise SystemExit(main())
