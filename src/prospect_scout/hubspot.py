"""HubSpot CRM v3 (PLAN.md §5.6): upsert the company, set the ps_* properties, attach a note.

Deterministic code, no LLM. The rules that matter:
- **Never create duplicates.** A company is found by its HubSpot id remembered locally (SQLite),
  else by a CRM search on `domain`; only if both find nothing is a company created. The local id
  covers search-index lag: a company created seconds ago may not show up in search yet.
- **Never send anything.** The email draft is stored as a note on the company.
- **Retry on 429/5xx with backoff, log the request id.** A create (POST) is retried only on 429,
  which HubSpot rejects without processing: a 5xx or timeout may have created the record, and
  retrying it blindly could create a duplicate.
"""

import asyncio
import datetime as dt
import html
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from prospect_scout.config import Settings
from prospect_scout.draft import Drafting, code_reason_line
from prospect_scout.schemas import CompanyProfile, FitResult, PricingModel
from prospect_scout.verify import EVIDENCE_FIELDS

log = logging.getLogger(__name__)

BASE_URL = "https://api.hubapi.com"
NOTE_TO_COMPANY = 190  # HUBSPOT_DEFINED association type id, note -> company
MAX_NOTE_CHARS = 65_536  # hs_note_body limit
REQUEST_ID_HEADER = "X-HubSpot-Correlation-Id"

GROUP = {"name": "prospect_scout", "label": "Prospect Scout", "displayOrder": -1}


def _options(values: list[str]) -> list[dict]:
    return [{"label": v, "value": v, "displayOrder": i} for i, v in enumerate(values)]


# Company properties created by scripts/setup_hubspot.py (PLAN.md §5.6).
PROPERTIES: list[dict] = [
    {"name": "ps_fit_score", "label": "PS fit score", "type": "number", "fieldType": "number",
     "description": "prospect-scout ICP fit score, 0-100 (deterministic, from config/icp.yaml)"},
    {"name": "ps_tier", "label": "PS tier", "type": "enumeration", "fieldType": "select",
     "options": _options(["A", "B", "C"]), "description": "prospect-scout fit tier"},
    {"name": "ps_pricing_model", "label": "PS pricing model", "type": "enumeration", "fieldType": "select",
     "options": _options([p.value for p in PricingModel]),
     "description": "Pricing model found on the company's site (verified quote), or unknown"},
    {"name": "ps_reason", "label": "PS reason", "type": "string", "fieldType": "textarea",
     "description": "One-line reason for the sales rep"},
    {"name": "ps_last_run", "label": "PS last run", "type": "datetime", "fieldType": "date",
     "description": "When prospect-scout last researched this company"},
]
for _p in PROPERTIES:
    _p["groupName"] = GROUP["name"]


class HubSpotError(Exception):
    def __init__(self, message: str, status: int | None = None, request_id: str | None = None) -> None:
        super().__init__(message + (f" (request id {request_id})" if request_id else ""))
        self.status = status
        self.request_id = request_id


class MissingTokenError(HubSpotError):
    pass


# --------------------------------------------------------------------------- client


def _request_id(resp: httpx.Response) -> str | None:
    rid = resp.headers.get(REQUEST_ID_HEADER)
    if rid is None:
        try:
            rid = resp.json().get("correlationId")
        except (ValueError, AttributeError):
            pass
    return rid


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        return str(body.get("message") or body)
    except (ValueError, AttributeError):
        return resp.text[:300]


class HubSpotClient:
    """Thin async client for the few CRM v3 endpoints we use. Tests pass an httpx.MockTransport."""

    def __init__(
        self,
        token: str,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        backoff_s: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.http = http_client or httpx.AsyncClient(timeout=20.0)
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.sleep = sleep

    async def request(
        self, method: str, path: str, json: dict | None = None, *, safe_retry: bool = True, allow_404: bool = False
    ) -> httpx.Response:
        """Send one request. Retries 429 always; 5xx and network errors only if `safe_retry`
        (the request can be repeated without side effects). Raises HubSpotError on failure."""
        url = f"{BASE_URL}{path}"
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = await self.http.request(method, url, json=json, headers=self.headers)
            except httpx.TransportError as e:
                if not safe_retry or last:
                    raise HubSpotError(f"{method} {path}: {type(e).__name__}: {e}") from e
                delay = self.backoff_s * 2**attempt
                log.warning("%s %s: %s, retry in %.1fs", method, path, type(e).__name__, delay)
                await self.sleep(delay)
                continue
            rid = _request_id(resp)
            log.debug("%s %s -> %s (request id %s)", method, path, resp.status_code, rid)
            if resp.status_code < 300 or (allow_404 and resp.status_code == 404):
                return resp
            retryable = resp.status_code == 429 or (resp.status_code >= 500 and safe_retry)
            if not retryable or last:
                raise HubSpotError(f"{method} {path}: HTTP {resp.status_code}: {_message(resp)}", resp.status_code, rid)
            delay = self._delay(resp, attempt)
            log.warning("%s %s: HTTP %s (request id %s), retry in %.1fs", method, path, resp.status_code, rid, delay)
            await self.sleep(delay)
        raise AssertionError("unreachable")

    def _delay(self, resp: httpx.Response, attempt: int) -> float:
        try:
            return min(float(resp.headers["Retry-After"]), 60.0)
        except (KeyError, ValueError):
            return self.backoff_s * 2**attempt

    async def aclose(self) -> None:
        await self.http.aclose()


def make_hubspot(settings: Settings) -> HubSpotClient:
    if not settings.hubspot_token:
        raise MissingTokenError("HUBSPOT_TOKEN is not set (see .env.example)")
    return HubSpotClient(settings.hubspot_token)


# --------------------------------------------------------------------------- local ids


class CompanyIds:
    """Local SQLite map domain -> HubSpot company id, in the same database as the page cache."""

    def __init__(self, db_path: Path | str) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS hubspot_companies ("
            " domain TEXT PRIMARY KEY, company_id TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )

    def get(self, domain: str) -> str | None:
        row = self.conn.execute("SELECT company_id FROM hubspot_companies WHERE domain = ?", (domain,)).fetchone()
        return row[0] if row else None

    def put(self, domain: str, company_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO hubspot_companies (domain, company_id, updated_at) VALUES (?, ?, ?)",
            (domain, company_id, dt.datetime.now(dt.UTC).isoformat()),
        )
        self.conn.commit()

    def forget(self, domain: str) -> None:
        self.conn.execute("DELETE FROM hubspot_companies WHERE domain = ?", (domain,))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- companies


async def find_company(client: HubSpotClient, domain: str) -> str | None:
    """Search companies by `domain` (EQ, also the www. form). If there are several, the oldest
    wins and a warning is logged: we never add another, and never merge or delete theirs."""
    groups = [{"filters": [{"propertyName": "domain", "operator": "EQ", "value": d}]} for d in (domain, f"www.{domain}")]
    body = {"filterGroups": groups, "properties": ["domain", "name"], "limit": 10}
    resp = await client.request("POST", "/crm/v3/objects/companies/search", body)
    results = resp.json().get("results", [])
    if not results:
        return None
    results.sort(key=lambda r: (r.get("createdAt") or "", int(r["id"]) if str(r["id"]).isdigit() else 0))
    if len(results) > 1:
        log.warning("%s: %d companies in HubSpot with this domain; using the oldest (%s)",
                    domain, len(results), results[0]["id"])
    return str(results[0]["id"])


async def company_exists(client: HubSpotClient, company_id: str) -> bool:
    """False if the company was deleted (archived companies return 404)."""
    resp = await client.request("GET", f"/crm/v3/objects/companies/{company_id}?properties=domain", allow_404=True)
    return resp.status_code != 404


@dataclass
class Upsert:
    company_id: str
    created: bool


async def upsert_company(
    client: HubSpotClient,
    ids: CompanyIds,
    domain: str,
    name: str,
    properties: dict[str, str],
    create_properties: dict[str, str] | None = None,
) -> Upsert:
    """Update the company with this domain, or create it if HubSpot has none. On update only
    `properties` change: `name`, `domain` and `create_properties` are set only on create, since a
    person may have edited them since.

    A 404 on the update means the company was deleted after we found it (search can still
    return a deleted company for a while): it is then created, not searched for again."""
    company_id = ids.get(domain)
    if company_id and not await company_exists(client, company_id):
        log.info("%s: remembered company %s is gone from HubSpot, searching again", domain, company_id)
        ids.forget(domain)
        company_id = None
    if company_id is None:
        company_id = await find_company(client, domain)
    if company_id is not None:
        resp = await client.request(
            "PATCH", f"/crm/v3/objects/companies/{company_id}", {"properties": properties}, allow_404=True
        )
        if resp.status_code != 404:
            ids.put(domain, company_id)
            return Upsert(company_id, created=False)
        log.info("%s: company %s was deleted in HubSpot, creating a new one", domain, company_id)
        ids.forget(domain)
    body = {"properties": {"name": name, "domain": domain, **(create_properties or {}), **properties}}
    resp = await client.request("POST", "/crm/v3/objects/companies", body, safe_retry=False)
    company_id = str(resp.json()["id"])
    ids.put(domain, company_id)
    return Upsert(company_id, created=True)


def _iso(when: dt.datetime) -> str:
    return when.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def company_properties(
    profile: CompanyProfile, fit: FitResult, reason_line: str | None, now: dt.datetime
) -> dict[str, str]:
    """The ps_* values for this run. reason_line=None (no draft step ran) leaves ps_reason out,
    so a --no-draft run doesn't overwrite the LLM-written reason from an earlier run."""
    props = {
        "ps_fit_score": str(fit.score),
        "ps_tier": fit.tier,
        "ps_pricing_model": profile.pricing_model.value or PricingModel.unknown.value,
        "ps_last_run": _iso(now),
    }
    if reason_line is not None:
        props["ps_reason"] = reason_line
    return props


# --------------------------------------------------------------------------- note


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


def _link(url: str) -> str:
    return f'<a href="{_e(url)}">{_e(url)}</a>'


def build_note(
    profile: CompanyProfile,
    fit: FitResult,
    reason_line: str,
    drafting: Drafting | None,
    draft_status: str | None,
    dropped_fields: list[str],
    cost_usd: float,
    now: dt.datetime,
) -> str:
    """The note body (HTML): the email draft, why it fits, and every verified fact with its quote
    and source URL. `draft_status` says why there is no draft when `drafting` has no email."""
    p: list[str] = [
        f"<p><b>prospect-scout</b> research, {now.astimezone(dt.UTC):%Y-%m-%d %H:%M} UTC. "
        "Draft only: nothing was sent.</p>",
        f"<p><b>Tier {fit.tier}</b>, score {fit.score}/100, {fit.confidence} confidence<br>"
        f"{_e(reason_line)}</p>",
        f"<p>Fit reasons: {_e(', '.join(fit.reasons))}</p>",
    ]
    email = drafting.email if drafting else None
    if email:
        status = "NEEDS REVIEW: " + "; ".join(email.problems) if email.needs_review else "passed checks"
        p.append(f"<p><b>Email draft</b> ({_e(status)})<br>Subject: {_e(email.subject)}</p>")
        p.append("<p>" + "<br>".join(_e(line) for line in email.body.splitlines()) + "</p>")
        p.append(f"<p>Fact used: {_e(email.fact_used)} ({_e(email.fact_field or 'no verified field')})</p>")
    else:
        why = draft_status or (drafting.skipped if drafting else None) or "not run"
        p.append(f"<p><b>No email draft</b> ({_e(why)})</p>")

    facts: list[str] = []
    for name in EVIDENCE_FIELDS:
        ev = getattr(profile, name)
        if ev.value is not None:
            facts.append(f"<li>{name}: {_e(ev.value)}<br>&ldquo;{_e(ev.quote)}&rdquo; {_link(ev.source_url)}</li>")
    for i, s in enumerate(profile.signals):
        ev = s.evidence
        if ev.value is not None:
            facts.append(
                f"<li>signals[{i}]:{s.kind} ({s.date or 'no date'}): {_e(ev.value)}<br>"
                f"&ldquo;{_e(ev.quote)}&rdquo; {_link(ev.source_url)}</li>"
            )
    head = "".join(p)
    tail = (
        f"<p>Unknown after verification: {_e(', '.join(dropped_fields) or 'none')}</p>"
        "<p>Pages: " + ", ".join(_link(u) for u in profile.pages_used) + "</p>"
        f"<p>Cost: ${cost_usd:.4f}</p>"
    )
    left_out = 0
    while True:  # too long for hs_note_body: leave out whole facts from the end, never cut HTML
        listed = "<ul>" + "".join(facts) + "</ul>" if facts else "<p>none</p>"
        more = f"<p>{left_out} more fact(s) left out: the note was too long.</p>" if left_out else ""
        body = head + "<p><b>Verified facts</b> (each quote was found word for word on its page)</p>" + listed + more + tail
        if len(body) <= MAX_NOTE_CHARS or not facts:
            break
        facts.pop()
        left_out += 1
    if len(body) > MAX_NOTE_CHARS:  # only a huge draft or page list: drop the tail, then the draft text
        body = head + listed + more
        if len(body) > MAX_NOTE_CHARS:
            body = p[0] + p[1] + "<p>Note too long to store; see the CLI output.</p>"
    return body


async def create_note(client: HubSpotClient, company_id: str, body: str, now: dt.datetime) -> str:
    payload = {
        "properties": {"hs_timestamp": _iso(now), "hs_note_body": body},
        "associations": [{
            "to": {"id": company_id},
            "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_COMPANY}],
        }],
    }
    resp = await client.request("POST", "/crm/v3/objects/notes", payload, safe_retry=False)
    return str(resp.json()["id"])


# --------------------------------------------------------------------------- one company


@dataclass
class SyncResult:
    company_id: str
    created: bool  # False: an existing company was updated
    note_id: str


async def sync_company(
    client: HubSpotClient,
    ids: CompanyIds,
    profile: CompanyProfile,
    fit: FitResult,
    drafting: Drafting | None,
    draft_status: str | None,
    dropped_fields: list[str],
    cost_usd: float,
    now: dt.datetime | None = None,
) -> SyncResult:
    """Upsert the company and attach a note for this run. Call it for one domain at a time:
    two concurrent calls for the same new domain could both miss and both create.

    `drafting` None means no draft step ran (or it failed, see `draft_status`): ps_reason then
    gets a line written by code, but only on a new company."""
    now = now or dt.datetime.now(dt.UTC)
    llm_reason = drafting.reason_line if drafting else None
    code_reason = code_reason_line(fit, "no draft")
    up = await upsert_company(
        client, ids, profile.domain, profile.name.value or profile.domain,
        company_properties(profile, fit, llm_reason, now), {"ps_reason": code_reason},
    )
    note = build_note(profile, fit, llm_reason or code_reason, drafting, draft_status, dropped_fields, cost_usd, now)
    note_id = await create_note(client, up.company_id, note, now)
    log.info("%s: %s company %s, note %s", profile.domain, "created" if up.created else "updated",
             up.company_id, note_id)
    return SyncResult(up.company_id, up.created, note_id)


# --------------------------------------------------------------------------- setup


async def ensure_properties(client: HubSpotClient) -> list[str]:
    """Create the property group and the ps_* company properties, or bring them up to date.
    Safe to run again. Returns one line per action, for the setup script to print."""
    actions = []
    base = "/crm/v3/properties/companies"
    resp = await client.request("GET", f"{base}/groups/{GROUP['name']}", allow_404=True)
    if resp.status_code == 404:
        await client.request("POST", f"{base}/groups", GROUP, safe_retry=False)
        actions.append(f"created group {GROUP['name']}")
    else:
        actions.append(f"group {GROUP['name']} exists")
    for prop in PROPERTIES:
        resp = await client.request("GET", f"{base}/{prop['name']}", allow_404=True)
        if resp.status_code == 404:
            await client.request("POST", base, prop, safe_retry=False)
            actions.append(f"created {prop['name']}")
            continue
        current = resp.json()
        if current.get("type") != prop["type"]:
            raise HubSpotError(
                f"property {prop['name']} exists with type {current.get('type')!r}, expected {prop['type']!r}; "
                "delete or rename it in HubSpot first"
            )
        update = {k: v for k, v in prop.items() if k not in ("name", "type") and _differs(current.get(k), v)}
        if update:
            await client.request("PATCH", f"{base}/{prop['name']}", update)
            actions.append(f"updated {prop['name']} ({', '.join(sorted(update))})")
        else:
            actions.append(f"{prop['name']} up to date")
    return actions


def _differs(current: object, wanted: object) -> bool:
    if isinstance(wanted, list):  # options: compare value + label only
        key = lambda o: (o.get("value"), o.get("label"))  # noqa: E731
        return sorted(map(key, current or [])) != sorted(map(key, wanted))
    return current != wanted
