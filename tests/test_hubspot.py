"""hubspot.py against an in-memory fake HubSpot (httpx.MockTransport): no network, no token."""

import asyncio
import datetime as dt

import pytest

from fakes import FakeHubSpot
from prospect_scout.draft import Drafting
from prospect_scout.hubspot import (
    PROPERTIES, CompanyIds, HubSpotClient, HubSpotError, MissingTokenError, build_note, ensure_properties,
    make_hubspot, sync_company,
)
from prospect_scout.schemas import CompanyProfile, EmailDraft, Evidence, FitResult

URL = "https://acme.example/"
NOW = dt.datetime(2026, 12, 3, 10, 0, tzinfo=dt.UTC)
NULL = Evidence(value=None, source_url=None, quote=None)


def ev(value: str, quote: str = "Acme builds analytics software for B2B teams") -> Evidence:
    return Evidence(value=value, source_url=URL, quote=quote)


def profile(domain: str = "acme.example") -> CompanyProfile:
    return CompanyProfile(
        domain=domain, name=ev("Acme"), one_liner=ev("Analytics software"), customer_type=ev("b2b"),
        is_software=ev("yes"), pricing_model=NULL, public_pricing=NULL, markets=NULL, signals=[],
        pages_used=[URL],
    )


FIT = FitResult(score=75, tier="A", reasons=["+30 base", "+25 customer_type=b2b", "+30 is_software=yes"],
                confidence="medium")
EMAIL = EmailDraft(subject="A question about pricing", body="Hi,\n\nAcme sells <analytics> software.\nOpen to it?",
                   fact_used="Analytics software", fact_field="one_liner", needs_review=False, problems=[])
DRAFTING = Drafting("B2B analytics software.", EMAIL, None)


class Env:
    def __init__(self, tmp_path, server: FakeHubSpot) -> None:
        self.server = server
        self.sleeps: list[float] = []

        async def sleep(s: float) -> None:
            self.sleeps.append(s)

        self.client = HubSpotClient("test-token", server.client(), sleep=sleep)
        self.ids = CompanyIds(tmp_path / "test.db")

    def sync(self, p: CompanyProfile | None = None, drafting: Drafting | None = DRAFTING):
        return asyncio.run(sync_company(self.client, self.ids, p or profile(), FIT, drafting, None,
                                        ["markets"], 0.0042, NOW))


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path, FakeHubSpot())


# ------------------------------------------------------------------------- the M5 "done when"


@pytest.mark.parametrize("search_lag", [False, True])
def test_running_twice_leaves_one_company(tmp_path, search_lag):
    env = Env(tmp_path, FakeHubSpot(search_lag=search_lag))
    first, second = env.sync(), env.sync()
    assert first.created and not second.created
    assert first.company_id == second.company_id
    assert list(env.server.companies) == [first.company_id]
    assert len(env.server.notes_for(first.company_id)) == 2  # one note per run


def test_search_lag_without_local_ids_would_duplicate(tmp_path):
    """Why the local id map exists: with a fresh database each run, search alone misses the
    company created a moment ago."""
    server = FakeHubSpot(search_lag=True)
    Env(tmp_path / "a", server).sync()
    Env(tmp_path / "b", server).sync()
    assert len(server.companies) == 2


def test_existing_company_is_found_by_search_and_updated(env):
    cid = env.server.add_company({"name": "Acme Inc (edited by a rep)", "domain": "acme.example"})
    result = env.sync()
    assert result.company_id == cid and not result.created
    props = env.server.companies[cid]
    assert props["name"] == "Acme Inc (edited by a rep)"  # update touches only ps_* properties
    assert props["ps_fit_score"] == "75" and props["ps_tier"] == "A"
    assert props["ps_pricing_model"] == "unknown"
    assert props["ps_last_run"] == "2026-12-03T10:00:00.000Z"


def test_www_domain_in_hubspot_is_matched(env):
    cid = env.server.add_company({"name": "Acme", "domain": "www.acme.example"})
    assert env.sync().company_id == cid
    assert len(env.server.companies) == 1


def test_several_matches_use_the_oldest_and_create_nothing(env):
    env.server.add_company({"domain": "acme.example"}, created_at="2025-06-01T00:00:00Z")
    oldest = env.server.add_company({"domain": "acme.example"}, created_at="2024-01-01T00:00:00Z")
    assert env.sync().company_id == oldest
    assert len(env.server.companies) == 2


def test_new_company_gets_name_and_domain(env):
    result = env.sync()
    props = env.server.companies[result.company_id]
    assert props["name"] == "Acme" and props["domain"] == "acme.example"


def test_remembered_company_deleted_in_hubspot_is_recreated_once(env):
    first = env.sync()
    del env.server.companies[first.company_id]
    second = env.sync()
    assert second.created and second.company_id != first.company_id
    assert env.ids.get("acme.example") == second.company_id
    assert env.sync().company_id == second.company_id


def test_other_domains_are_separate(env):
    a, b = env.sync(profile("a.example")), env.sync(profile("b.example"))
    assert a.company_id != b.company_id and len(env.server.companies) == 2


# ------------------------------------------------------------------------- note


def test_note_is_associated_and_holds_draft_and_sources(env):
    result = env.sync()
    (note,) = env.server.notes_for(result.company_id)
    assert note["associations"][0]["types"] == [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 190}]
    props = note["properties"]
    assert props["hs_timestamp"] == "2026-12-03T10:00:00.000Z"
    body = props["hs_note_body"]
    assert "Subject: A question about pricing" in body
    assert "&lt;analytics&gt;" in body and "<analytics>" not in body  # escaped
    assert "Fact used: Analytics software (one_liner)" in body
    assert "&ldquo;Acme builds analytics software for B2B teams&rdquo;" in body
    assert f'<a href="{URL}">' in body
    assert "Unknown after verification: markets" in body
    assert "nothing was sent" in body


def test_note_without_email_says_why():
    body = build_note(profile(), FIT, "Tier C.", Drafting("Tier C.", None, "tier C"), None, [], 0.0, NOW)
    assert "No email draft</b> (tier C)" in body
    body = build_note(profile(), FIT, "x", None, "draft failed: rate limited", [], 0.0, NOW)
    assert "(draft failed: rate limited)" in body


def test_note_marks_needs_review():
    email = EMAIL.model_copy(update={"needs_review": True, "problems": ["body is 95 words"]})
    body = build_note(profile(), FIT, "x", Drafting("x", email, None), None, [], 0.0, NOW)
    assert "NEEDS REVIEW: body is 95 words" in body


# ------------------------------------------------------------------------- retries


def test_retries_429_and_5xx_with_backoff(env):
    env.server.fail["POST /crm/v3/objects/companies/search"] = [429, 503]
    env.sync()
    assert env.sleeps == [1.0, 2.0]
    assert len(env.server.companies) == 1


def test_retry_after_header_is_used(env):
    import httpx

    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"results": []})

    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    client = HubSpotClient("t", httpx.AsyncClient(transport=httpx.MockTransport(handler)), sleep=sleep)
    asyncio.run(client.request("POST", "/crm/v3/objects/companies/search", {}))
    assert sleeps == [7.0]


def test_create_is_not_retried_on_5xx(env):
    """A 5xx on create may have created the company: retrying could make a duplicate."""
    env.server.fail["POST /crm/v3/objects/companies"] = [500]
    with pytest.raises(HubSpotError) as e:
        env.sync()
    assert e.value.status == 500 and e.value.request_id == "corr-1"
    assert "request id corr-1" in str(e.value)
    assert env.sleeps == []


def test_create_is_retried_on_429(env):
    env.server.fail["POST /crm/v3/objects/companies"] = [429]
    assert env.sync().created
    assert len(env.server.companies) == 1


def test_gives_up_after_max_retries(env):
    env.server.fail["POST /crm/v3/objects/companies/search"] = [503] * 10
    with pytest.raises(HubSpotError):
        env.sync()
    assert len(env.sleeps) == 3


def test_4xx_is_not_retried(env):
    env.server.fail["PATCH /crm/v3/objects/companies/"] = [403]
    env.sync()  # create
    with pytest.raises(HubSpotError) as e:
        env.sync()  # update -> 403
    assert e.value.status == 403 and env.sleeps == []


def test_missing_token_is_a_clear_error(settings):
    with pytest.raises(MissingTokenError):
        make_hubspot(settings)


# ------------------------------------------------------------------------- setup


def test_ensure_properties_creates_then_is_idempotent(env):
    first = asyncio.run(ensure_properties(env.client))
    assert "created group prospect_scout" in first
    assert set(env.server.properties) == {p["name"] for p in PROPERTIES}
    assert env.server.properties["ps_tier"]["groupName"] == "prospect_scout"
    second = asyncio.run(ensure_properties(env.client))
    assert all("created" not in a and "updated" not in a for a in second)


def test_ensure_properties_updates_changed_options(env):
    asyncio.run(ensure_properties(env.client))
    env.server.properties["ps_pricing_model"]["options"] = [{"label": "old", "value": "old"}]
    actions = asyncio.run(ensure_properties(env.client))
    assert "updated ps_pricing_model (options)" in actions
    values = {o["value"] for o in env.server.properties["ps_pricing_model"]["options"]}
    assert "usage_based" in values


def test_ensure_properties_refuses_a_wrong_type(env):
    asyncio.run(ensure_properties(env.client))
    env.server.properties["ps_fit_score"]["type"] = "string"
    with pytest.raises(HubSpotError, match="ps_fit_score exists with type"):
        asyncio.run(ensure_properties(env.client))


# ------------------------------------------------------------------------- review fixes


def test_company_deleted_but_still_in_search_is_created_not_failed(env):
    """Search can still return a just-deleted company; the PATCH then 404s."""
    stale = env.server.add_company({"domain": "acme.example"})
    env.server.stale[stale] = env.server.companies.pop(stale)  # deleted, still in the search index
    result = env.sync()
    assert result.created and result.company_id != stale
    assert env.ids.get("acme.example") == result.company_id


def test_no_draft_keeps_an_existing_reason(env):
    first = env.sync()
    assert env.server.companies[first.company_id]["ps_reason"] == "B2B analytics software."
    env.sync(drafting=None)
    assert env.server.companies[first.company_id]["ps_reason"] == "B2B analytics software."


def test_no_draft_on_a_new_company_gets_a_code_reason(env):
    result = env.sync(drafting=None)
    assert env.server.companies[result.company_id]["ps_reason"].startswith("Tier A (75/100, no draft)")


def test_long_note_drops_whole_facts_and_stays_valid():
    from prospect_scout.hubspot import MAX_NOTE_CHARS
    from prospect_scout.schemas import Signal

    long_quote = "x" * 300
    signals = [Signal(kind="other", evidence=ev(f"signal {i}", long_quote), date=None) for i in range(400)]
    p = profile().model_copy(update={"signals": signals})
    body = build_note(p, FIT, "x", DRAFTING, None, [], 0.0, NOW)
    assert len(body) <= MAX_NOTE_CHARS
    assert "more fact(s) left out" in body
    assert body.count("<li>") == body.count("</li>") and body.count("<ul>") == body.count("</ul>") == 1
    assert body.endswith("</p>")  # facts are kept over the pages/cost tail


def test_setup_create_is_not_blindly_retried(env):
    env.server.fail["POST /crm/v3/properties/companies"] = [502]
    with pytest.raises(HubSpotError) as e:
        asyncio.run(ensure_properties(env.client))
    assert e.value.status == 502 and env.sleeps == []


# ------------------------------------------------------------------------- second review fixes


def test_long_tail_is_dropped_before_any_fact():
    from prospect_scout.hubspot import MAX_NOTE_CHARS

    pages = [f"https://acme.example/{'p' * 200}/{i}" for i in range(200)]  # huge page list
    p = profile().model_copy(update={"pages_used": pages})
    body = build_note(p, FIT, "x", DRAFTING, None, [], 0.0, NOW)
    assert len(body) <= MAX_NOTE_CHARS
    assert "left out" not in body and body.count("<li>") == 4  # every fact kept
    assert "Pages:" not in body


def test_no_draft_with_a_changed_tier_replaces_the_stale_reason(env):
    first = env.sync()
    assert env.server.companies[first.company_id]["ps_reason"] == "B2B analytics software."
    env.server.companies[first.company_id]["ps_tier"] = "B"  # an earlier run scored differently
    env.sync(drafting=None)
    assert env.server.companies[first.company_id]["ps_reason"].startswith("Tier A (75/100, no draft)")


def test_no_draft_with_the_same_score_as_float_keeps_the_reason(env):
    first = env.sync()
    env.server.companies[first.company_id]["ps_fit_score"] = "75.0"  # how HubSpot may return numbers
    env.sync(drafting=None)
    assert env.server.companies[first.company_id]["ps_reason"] == "B2B analytics software."


def test_remembered_id_whose_domain_changed_is_not_used(env):
    first = env.sync()
    env.server.companies[first.company_id]["domain"] = "acme.io"  # a rep changed it
    second = env.sync()
    assert second.created and second.company_id != first.company_id
    assert env.server.companies[first.company_id]["domain"] == "acme.io"
    assert len(env.server.notes_for(first.company_id)) == 1  # no new note on the other company


def test_remembered_id_with_www_domain_is_still_used(env):
    first = env.sync()
    env.server.companies[first.company_id]["domain"] = "WWW.acme.example"
    assert env.sync().company_id == first.company_id


# ------------------------------------------------------------------------- third review fixes


def test_flagged_or_blank_reason_line_never_reaches_ps_reason(env):
    from prospect_scout.hubspot import trusted_reason

    flagged = EMAIL.model_copy(update={"needs_review": True, "problems": ["reason_line uses numbers not in the facts: 300"]})
    assert trusted_reason(Drafting("Grew 300% last year.", flagged, None)) is None
    assert trusted_reason(Drafting("  ", EMAIL, None)) is None
    body_only = EMAIL.model_copy(update={"needs_review": True, "problems": ["body has 95 words (max 90)"]})
    assert trusted_reason(Drafting("Fine line.", body_only, None)) == "Fine line."

    result = env.sync(drafting=Drafting("Grew 300% last year.", flagged, None))
    reason = env.server.companies[result.company_id]["ps_reason"]
    assert reason.startswith("Tier A (75/100, no draft)") and "300" not in reason


@pytest.mark.parametrize("stored", ["https://www.Acme.example/", "acme.example.", "ACME.EXAMPLE"])
def test_remembered_id_survives_other_domain_spellings(env, stored):
    first = env.sync()
    env.server.companies[first.company_id]["domain"] = stored
    assert env.sync().company_id == first.company_id
    assert len(env.server.companies) == 1


def test_note_failure_keeps_the_company_id(env):
    from prospect_scout.hubspot import NoteError

    env.server.fail["POST /crm/v3/objects/notes"] = [500]
    with pytest.raises(NoteError) as e:
        env.sync()
    assert e.value.company_id in env.server.companies and e.value.created
    assert "may exist anyway" in str(e.value) and e.value.request_id == "corr-1"


def test_company_ids_closes_its_connection_if_setup_fails(tmp_path, monkeypatch):
    import sqlite3

    closed = []

    class Conn:
        def execute(self, *a):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(sqlite3, "connect", lambda path: Conn())
    with pytest.raises(sqlite3.OperationalError):
        CompanyIds(tmp_path / "x.db")
    assert closed == [True]
