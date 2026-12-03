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
import sqlite3
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import ICP, Settings, get_settings, load_icp  # noqa: E402
from prospect_scout.draft import Drafting, draft  # noqa: E402
from prospect_scout.extract import VerifiedExtraction, extract_verified  # noqa: E402
from prospect_scout.fetch import FetchResult, fetch_domains  # noqa: E402
from prospect_scout.hubspot import (  # noqa: E402
    CompanyIds, HubSpotClient, HubSpotError, MissingTokenError, NoteError, SyncResult, make_hubspot, sync_company,
)
from prospect_scout.llm import LLMClient, LLMError, MissingAPIKeyError, Usage, make_llm  # noqa: E402
from prospect_scout.schemas import FitResult  # noqa: E402
from prospect_scout.score import score  # noqa: E402
from prospect_scout.verify import EVIDENCE_FIELDS  # noqa: E402


@dataclass
class DomainReport:
    fetch: FetchResult
    result: VerifiedExtraction | None = None
    fit: FitResult | None = None
    drafting: Drafting | None = None
    error: str | None = None  # fetch/extract failed: no profile
    draft_error: str | None = None  # the draft call failed: profile and fit are still valid
    hubspot: SyncResult | None = None
    hubspot_error: str | None = None

    @property
    def cost_usd(self) -> float:
        return (self.result.cost_usd if self.result else 0.0) + (self.drafting.cost_usd if self.drafting else 0.0)

    @property
    def ok(self) -> bool:
        return self.result is not None


async def research(
    domains: list[str], settings: Settings, llm: LLMClient, icp: ICP, with_draft: bool = True
) -> list[DomainReport]:
    """Fetch all domains, then extract, verify, repair, score and draft for each one that has pages."""
    fetched = await fetch_domains(domains, settings)

    async def one(f: FetchResult) -> DomainReport:
        if f.status != "ok":
            return DomainReport(f, error=f"fetch {f.status}: {f.error}")
        try:
            result = await extract_verified(f.domain, f.pages, llm, settings)
        except LLMError as e:
            return DomainReport(f, error=f"extract failed: {e}")
        report = DomainReport(f, result, score(result.profile, icp))
        if with_draft:
            try:
                report.drafting = await draft(result.profile, report.fit, icp, llm, settings)
            except LLMError as e:
                report.draft_error = f"draft failed: {e}"
            except Exception as e:  # a bug in the draft checks must not lose the batch's reports
                logging.getLogger("run").exception("%s: draft crashed", f.domain)
                report.draft_error = f"draft failed: {type(e).__name__}: {e}"
        return report

    return list(await asyncio.gather(*(one(f) for f in fetched)))


async def sync_hubspot(reports: list[DomainReport], client: HubSpotClient, ids: CompanyIds) -> None:
    """Upsert each researched company and attach a note. One domain at a time, so the same
    domain twice in a batch updates the company made a moment before instead of creating another."""
    for r in reports:
        if not r.ok:
            continue  # nothing verified to log
        try:
            r.hubspot = await sync_company(
                client, ids, r.result.profile, r.fit, r.drafting, r.draft_error,
                r.result.dropped_fields, r.cost_usd,
            )
        except NoteError as e:  # keep the company id: the rep can find it, and check for the note
            r.hubspot = SyncResult(e.company_id, e.created, None)
            r.hubspot_error = f"hubspot failed: {e}"
        except HubSpotError as e:
            r.hubspot_error = f"hubspot failed: {e}"
        except Exception as e:  # keep the other domains' reports
            logging.getLogger("run").exception("%s: hubspot sync crashed", r.fetch.domain)
            r.hubspot_error = f"hubspot failed: {type(e).__name__}: {e}"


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
            "draft_error": r.draft_error,
        }
        if d := r.drafting:
            out["draft"] = {
                "reason_line": d.reason_line,
                "email": d.email.model_dump(mode="json") if d.email else None,
                "skipped": d.skipped,
                "first_problems": d.first_problems,
                "model": d.model,
                "llm_calls": d.llm_calls,
                "input_tokens": d.usage.input_tokens,
                "cached_input_tokens": d.usage.cached_input_tokens,
                "output_tokens": d.usage.output_tokens,
                "cost_usd": d.cost_usd,
                "latency_s": round(d.latency_s, 3),
            }
        out["total_cost_usd"] = r.cost_usd
        out["hubspot_company_id"] = r.hubspot.company_id if r.hubspot else None
        out["hubspot"] = vars(r.hubspot) if r.hubspot else None
        out["hubspot_error"] = r.hubspot_error
    return out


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
            try:
                ids = CompanyIds(settings.db_path)
            except (sqlite3.Error, OSError) as e:  # keep the reports the tokens paid for
                for r in reports:
                    if r.ok:
                        r.hubspot_error = f"hubspot failed: local id database: {e}"
            else:
                try:
                    await sync_hubspot(reports, hubspot, ids)
                finally:
                    ids.close()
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
