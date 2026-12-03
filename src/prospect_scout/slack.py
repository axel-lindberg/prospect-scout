"""Post a run summary to a Slack incoming webhook (PLAN.md §5.7).

One line per company: tier, score, reason line and a HubSpot link. Deterministic code, no LLM.
A Slack failure never fails the run: `post` returns an error string for the run record.
"""

import asyncio
import logging

import httpx

from prospect_scout.draft import code_reason_line
from prospect_scout.hubspot import trusted_reason
from prospect_scout.pipeline import DomainReport

log = logging.getLogger(__name__)

MAX_REASON_CHARS = 300


def escape(text: str) -> str:
    """Slack mrkdwn needs &, < and > escaped; page text could otherwise inject links or mentions."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _one_line(text: str, n: int = MAX_REASON_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def company_line(r: DomainReport, hubspot_base: str | None) -> str:
    """`• *stripe.com* · tier A · 82/100 · reason · HubSpot link`, or why the domain failed."""
    head = f"• *{escape(r.fetch.domain)}*"
    if not r.ok:
        return f"{head} · failed: {escape(_one_line(r.error or 'unknown error'))}"
    fit = r.fit
    reason = trusted_reason(r.drafting) or code_reason_line(fit, "no draft")
    parts = [head, f"tier {fit.tier}", f"{fit.score}/100", escape(_one_line(reason))]
    if r.draft_error:
        parts.append("draft failed")
    elif r.drafting and r.drafting.email and r.drafting.email.needs_review:
        parts.append("draft needs review")
    if r.hubspot and hubspot_base:
        parts.append(f"<{hubspot_base}{r.hubspot.company_id}|HubSpot>")
    elif r.hubspot:
        parts.append(f"HubSpot id {r.hubspot.company_id}")
    if r.hubspot_error:
        parts.append(f"HubSpot failed: {escape(_one_line(r.hubspot_error, 150))}")
    return " · ".join(parts)


def summary_text(run_id: str, reports: list[DomainReport], hubspot_base: str | None, seconds: float) -> str:
    ok = sum(r.ok for r in reports)
    cost = sum(r.cost_usd for r in reports)
    head = f"*prospect-scout* run `{run_id}`: {ok}/{len(reports)} researched, ${cost:.4f}, {seconds:.0f} s"
    order = {"A": 0, "B": 1, "C": 2}
    ranked = sorted(reports, key=lambda r: (order[r.fit.tier], -r.fit.score) if r.ok else (3, 0))
    return "\n".join([head, *(company_line(r, hubspot_base) for r in ranked)])


def failure_text(run_id: str, domains: list[str], error: str) -> str:
    return (f"*prospect-scout* run `{run_id}` failed ({escape(', '.join(domains))}): "
            f"{escape(_one_line(error))}")


async def post(http: httpx.AsyncClient, webhook_url: str, text: str, retries: int = 1, backoff_s: float = 2.0) -> str | None:
    """Send `text` to the webhook. Retries 429/5xx/network errors `retries` times.
    Returns None on success, else an error message (never raises, never logs the URL: it is a secret)."""
    error = "not sent"
    for attempt in range(retries + 1):
        try:
            resp = await http.post(webhook_url, json={"text": text})
        except httpx.HTTPError as e:
            error = f"{type(e).__name__}: {e}".replace(webhook_url, "<webhook>")
        else:
            if resp.status_code < 300:
                return None
            error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code != 429 and resp.status_code < 500:
                break
        if attempt < retries:
            await asyncio.sleep(backoff_s)
    log.warning("slack post failed: %s", error)
    return error
