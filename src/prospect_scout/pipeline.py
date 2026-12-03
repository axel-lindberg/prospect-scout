"""Run domains end to end: fetch -> extract -> verify -> score -> draft -> HubSpot.

Shared by the CLI (scripts/run.py) and the API (api.py). Every step that can fail records its
error on the domain's report instead of raising, so one bad domain never loses the others.
"""

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from prospect_scout.config import ICP, Settings
from prospect_scout.draft import Drafting, draft
from prospect_scout.extract import VerifiedExtraction, extract_verified
from prospect_scout.fetch import FetchResult, fetch_domains
from prospect_scout.hubspot import CompanyIds, HubSpotClient, HubSpotError, NoteError, SyncResult, sync_company
from prospect_scout.llm import LLMClient, LLMError
from prospect_scout.schemas import FitResult
from prospect_scout.score import score

log = logging.getLogger(__name__)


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
                log.exception("%s: draft crashed", f.domain)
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
            log.exception("%s: hubspot sync crashed", r.fetch.domain)
            r.hubspot_error = f"hubspot failed: {type(e).__name__}: {e}"


async def sync_hubspot_db(reports: list[DomainReport], client: HubSpotClient, db_path: Path) -> None:
    """sync_hubspot with the local id database at `db_path`. If the database can't be opened,
    each researched report gets a hubspot_error; the reports the tokens paid for are kept."""
    try:
        ids = CompanyIds(db_path)
    except (sqlite3.Error, OSError) as e:
        for r in reports:
            if r.ok:
                r.hubspot_error = f"hubspot failed: local id database: {e}"
        return
    try:
        await sync_hubspot(reports, client, ids)
    finally:
        ids.close()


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
