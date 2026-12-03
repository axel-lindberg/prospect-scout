"""FastAPI app (PLAN.md §5.7).

    uvicorn prospect_scout.api:create_app --factory --port 8000

- `POST /runs` with `{"domains": [...]}` and header `X-Webhook-Secret` returns `202 {run_id}` at
  once; the run (fetch -> ... -> HubSpot) goes on in a background task.
- `GET /runs/{run_id}` (same header) returns status and results.
- When a run ends, a summary goes to Slack: one line per company with tier, score, reason line
  and a HubSpot link.

Runs execute one at a time (an asyncio lock): two runs syncing the same new domain at once
could both create it in HubSpot, and one at a time also caps the spend rate. Missing keys never
crash the server: no OPENAI_API_KEY or WEBHOOK_SECRET refuses runs with 503, no HUBSPOT_TOKEN
skips HubSpot, no SLACK_WEBHOOK_URL skips Slack.
"""

import asyncio
import contextlib
import hmac
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Annotated

import httpx
import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from prospect_scout import slack
from prospect_scout.config import ICP, Settings, get_settings, load_icp
from prospect_scout.fetch import normalize_domain
from prospect_scout.hubspot import HubSpotClient, MissingTokenError, make_hubspot, record_url_base
from prospect_scout.llm import LLMClient, MissingAPIKeyError, make_llm
from prospect_scout.pipeline import DomainReport, report_json, research, sync_hubspot_db
from prospect_scout.runs import RunStore

log = logging.getLogger(__name__)

MAX_DOMAINS = 25  # per request: one Sheet row is one domain, so this is generous
DOMAIN_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domains: list[Annotated[str, Field(max_length=253)]] = Field(min_length=1, max_length=MAX_DOMAINS)

    @field_validator("domains")
    @classmethod
    def _normalize(cls, v: list[str]) -> list[str]:
        """'https://www.Stripe.com/' -> 'stripe.com'; duplicates removed, order kept. One bad
        entry rejects the request (422), so a typo in the Sheet shows up in Make's history."""
        out, bad = [], []
        for raw in v:
            try:
                d = normalize_domain(raw)
            except ValueError:
                d = ""
            if not DOMAIN_RE.fullmatch(d):
                bad.append(raw)
            elif d not in out:
                out.append(d)
        if bad:
            raise ValueError(f"not domains: {bad}")
        return out


def create_app(
    settings: Settings | None = None,
    *,
    llm_factory: Callable[[Settings], LLMClient] = make_llm,
    hubspot_factory: Callable[[Settings], HubSpotClient] = make_hubspot,
    slack_http: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Build the app. Tests pass settings, fake clients and a mock Slack transport."""
    settings = settings or get_settings()
    store = RunStore(settings.db_path)
    lock = asyncio.Lock()
    state: dict = {"hubspot_base": None, "slack_http": slack_http}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if n := store.mark_interrupted():
            log.warning("marked %d unfinished run(s) from an earlier process as interrupted", n)
        own_http = state["slack_http"] is None
        if own_http:
            state["slack_http"] = httpx.AsyncClient(timeout=10.0)
        try:
            yield
        finally:
            if own_http:
                await state["slack_http"].aclose()
                state["slack_http"] = None

    app = FastAPI(title="prospect-scout", lifespan=lifespan)

    def check_secret(x_webhook_secret: Annotated[str | None, Header()] = None) -> None:
        if not settings.webhook_secret:
            raise HTTPException(503, "WEBHOOK_SECRET is not set on the server (see .env.example)")
        if x_webhook_secret is None or not hmac.compare_digest(
            x_webhook_secret.encode(), settings.webhook_secret.encode()
        ):
            raise HTTPException(401, "missing or wrong X-Webhook-Secret")

    async def notify(text: str) -> str:
        """Post to Slack; returns what to record: sent, skipped or failed."""
        if not settings.slack_webhook_url:
            return "skipped: SLACK_WEBHOOK_URL is not set"
        if state["slack_http"] is None:
            return "skipped: no HTTP client (server not started)"
        error = await slack.post(state["slack_http"], settings.slack_webhook_url, text)
        return "sent" if error is None else f"failed: {error}"

    def results_json(reports: list[DomainReport], with_hubspot: bool) -> list[dict]:
        out = []
        for r in reports:
            j = report_json(r)
            if r.ok:
                base = state["hubspot_base"]
                j["hubspot_url"] = f"{base}{r.hubspot.company_id}" if base and r.hubspot else None
                if not with_hubspot:
                    j["hubspot_error"] = "skipped: HUBSPOT_TOKEN is not set"
            out.append(j)
        return out

    async def execute(run_id: str, domains: list[str], icp: ICP, llm: LLMClient, hubspot: HubSpotClient | None) -> None:
        t0 = time.monotonic()
        try:
            async with lock:
                store.start(run_id)
                reports = await research(domains, settings, llm, icp)
                if hubspot:
                    await sync_hubspot_db(reports, hubspot, settings.db_path)
                    if state["hubspot_base"] is None and any(r.hubspot for r in reports):
                        state["hubspot_base"] = await record_url_base(hubspot)
        except Exception as e:  # a bug must still end the run with a status, and tell Slack
            log.exception("run %s crashed", run_id)
            error = f"{type(e).__name__}: {e}"
            store.fail(run_id, error, await notify(slack.failure_text(run_id, domains, error)))
            return
        finally:
            for client in (llm, hubspot):
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.aclose()
        text = slack.summary_text(run_id, reports, state["hubspot_base"], time.monotonic() - t0)
        store.finish(run_id, results_json(reports, hubspot is not None), await notify(text))

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    @app.post("/runs", status_code=202, dependencies=[Depends(check_secret)])
    async def create_run(body: RunRequest, background: BackgroundTasks) -> dict:
        try:
            icp = load_icp()  # a bad config is refused now, not found after the 202
        except (OSError, yaml.YAMLError, ValidationError) as e:
            raise HTTPException(503, f"invalid config/icp.yaml: {e}") from e
        try:
            llm = llm_factory(settings)
        except MissingAPIKeyError as e:
            raise HTTPException(503, str(e)) from e
        try:
            hubspot = hubspot_factory(settings)
        except MissingTokenError:
            hubspot = None  # research still runs; results say HubSpot was skipped
        run_id = uuid.uuid4().hex[:16]
        store.create(run_id, body.domains)
        background.add_task(execute, run_id, body.domains, icp, llm, hubspot)
        return {"run_id": run_id, "status": "queued", "domains": body.domains}

    @app.get("/runs/{run_id}", dependencies=[Depends(check_secret)])
    async def get_run(run_id: str) -> dict:
        run = store.get(run_id)
        if run is None:
            raise HTTPException(404, "no such run")
        return run

    return app
