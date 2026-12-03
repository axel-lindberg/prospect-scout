"""scripts/run.py end to end with a fake fetch and a fake LLM (no network, no key)."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

from fakes import FakeHubSpot, FakeLLM
from prospect_scout import pipeline
from prospect_scout.fetch import FetchResult, Page
from prospect_scout.hubspot import HubSpotClient
from prospect_scout.llm import LLMError
from prospect_scout.schemas import DraftResponse, Evidence, ExtractedProfile

from conftest import fixture

HOME = "https://acme.example/"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run.py"
NULL = Evidence(value=None, source_url=None, quote=None)


@pytest.fixture
def cli(monkeypatch):
    spec = importlib.util.spec_from_file_location("run_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def fake_fetch(domains, settings):
        return [FetchResult(d, "ok", [Page(HOME, fixture("acme_home.txt"), from_cache=True)]) for d in domains]

    monkeypatch.setattr(pipeline, "fetch_domains", fake_fetch)
    return module


def b2b_software() -> ExtractedProfile:
    """Every value is a quote from acme_home.txt, so it passes verify and scores tier B or better."""
    text = fixture("acme_home.txt")
    line = next(l for l in text.splitlines() if "Acme" in l and len(l) > 20).strip()
    return ExtractedProfile(
        name=Evidence(value="Acme", source_url=HOME, quote=line),
        one_liner=Evidence(value="Analytics software", source_url=HOME, quote=line),
        customer_type=Evidence(value="b2b", source_url=HOME, quote=line),
        is_software=Evidence(value="yes", source_url=HOME, quote=line),
        pricing_model=NULL, public_pricing=NULL, markets=NULL, signals=[],
    )


def run_cli(cli, settings, monkeypatch, responses) -> int:
    llm = FakeLLM(responses)
    monkeypatch.setattr(cli, "make_llm", lambda s: llm)
    return asyncio.run(cli.run_full(["acme.example"], settings, as_json=False))


def test_exit_code_is_0_when_the_draft_passes(cli, settings, monkeypatch, capsys):
    good = DraftResponse(
        reason_line="B2B analytics software.", subject="A question about pricing",
        body="Hi,\n\nAcme sells analytics software to businesses. Open to a chat about pricing?",
        fact_used="Analytics software",
    )
    assert run_cli(cli, settings, monkeypatch, [b2b_software(), good]) == 0
    assert "passed checks" in capsys.readouterr().out


def test_exit_code_is_1_when_the_draft_call_fails(cli, settings, monkeypatch, capsys):
    assert run_cli(cli, settings, monkeypatch, [b2b_software(), LLMError("rate limited")]) == 1
    out = capsys.readouterr().out
    assert "draft failed: rate limited" in out
    assert "1/1 ok, 1 draft(s) failed" in out


def test_a_crash_in_the_draft_step_keeps_the_report(cli, settings, monkeypatch, capsys):
    async def broken_draft(*args, **kwargs):
        raise ValueError("bad number")

    monkeypatch.setattr(pipeline, "draft", broken_draft)
    assert run_cli(cli, settings, monkeypatch, [b2b_software()]) == 1
    out = capsys.readouterr().out
    assert "draft failed: ValueError: bad number" in out
    assert "tier A" in out  # profile and fit are still printed


# ------------------------------------------------------------------------- --hubspot (M5)

GOOD = DraftResponse(
    reason_line="B2B analytics software.", subject="A question about pricing",
    body="Hi,\n\nAcme sells analytics software to businesses. Open to a chat about pricing?",
    fact_used="Analytics software",
)


async def no_sleep(s):
    pass


def run_hubspot(cli, settings, monkeypatch, server, responses) -> int:
    llm = FakeLLM(responses)
    monkeypatch.setattr(cli, "make_llm", lambda s: llm)
    monkeypatch.setattr(cli, "make_hubspot", lambda s: HubSpotClient("t", server.client(), sleep=no_sleep))
    return asyncio.run(cli.run_full(["acme.example"], settings, as_json=False, to_hubspot=True))


def test_hubspot_twice_leaves_one_company_with_notes(cli, settings, monkeypatch, capsys):
    server = FakeHubSpot(search_lag=True)  # the second run can't rely on search
    assert run_hubspot(cli, settings, monkeypatch, server, [b2b_software(), GOOD]) == 0
    assert "created company" in capsys.readouterr().out
    assert run_hubspot(cli, settings, monkeypatch, server, [b2b_software(), GOOD]) == 0
    assert "updated company" in capsys.readouterr().out
    (cid,) = server.companies
    assert server.companies[cid]["ps_tier"] == "A"
    assert server.companies[cid]["ps_reason"] == "B2B analytics software."
    notes = server.notes_for(cid)
    assert len(notes) == 2
    assert "Subject: A question about pricing" in notes[0]["properties"]["hs_note_body"]


def test_hubspot_failure_exits_1_and_keeps_the_report(cli, settings, monkeypatch, capsys):
    server = FakeHubSpot()
    server.fail["POST /crm/v3/objects/companies/search"] = [401]
    assert run_hubspot(cli, settings, monkeypatch, server, [b2b_software(), GOOD]) == 1
    out = capsys.readouterr().out
    assert "hubspot failed: POST /crm/v3/objects/companies/search: HTTP 401" in out
    assert "1 HubSpot sync(s) failed" in out
    assert "passed checks" in out


def test_hubspot_without_draft_uses_a_code_reason_line(cli, settings, monkeypatch, capsys):
    server = FakeHubSpot()
    llm = FakeLLM([b2b_software()])
    monkeypatch.setattr(cli, "make_llm", lambda s: llm)
    monkeypatch.setattr(cli, "make_hubspot", lambda s: HubSpotClient("t", server.client(), sleep=no_sleep))
    assert asyncio.run(cli.run_full(["acme.example"], settings, False, with_draft=False, to_hubspot=True)) == 0
    (props,) = server.companies.values()
    assert props["ps_reason"].startswith("Tier A (")
    (note,) = server.notes.values()
    assert "No email draft</b> (not run)" in note["properties"]["hs_note_body"]


def test_hubspot_without_token_exits_2_before_any_llm_call(cli, settings, monkeypatch, capsys):
    llm = FakeLLM([])
    monkeypatch.setattr(cli, "make_llm", lambda s: llm)
    assert asyncio.run(cli.run_full(["acme.example"], settings, as_json=False, to_hubspot=True)) == 2
    assert "HUBSPOT_TOKEN is not set" in capsys.readouterr().err
    assert llm.calls == []


def test_hubspot_local_db_error_keeps_the_report(cli, settings, monkeypatch, capsys):
    import sqlite3

    def broken(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pipeline, "CompanyIds", broken)
    assert run_hubspot(cli, settings, monkeypatch, FakeHubSpot(), [b2b_software(), GOOD]) == 1
    out = capsys.readouterr().out
    assert "hubspot failed: local id database: database is locked" in out
    assert "passed checks" in out


def test_hubspot_local_db_os_error_keeps_the_report(cli, settings, monkeypatch, capsys):
    def broken(path):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(pipeline, "CompanyIds", broken)
    assert run_hubspot(cli, settings, monkeypatch, FakeHubSpot(), [b2b_software(), GOOD]) == 1
    assert "hubspot failed: local id database: read-only directory" in capsys.readouterr().out


def test_note_failure_prints_the_company_id(cli, settings, monkeypatch, capsys):
    server = FakeHubSpot()
    server.fail["POST /crm/v3/objects/notes"] = [500]
    assert run_hubspot(cli, settings, monkeypatch, server, [b2b_software(), GOOD]) == 1
    out = capsys.readouterr().out
    (cid,) = server.companies
    assert f"created company {cid}, note -" in out
    assert "the note failed (it may exist anyway)" in out


def test_fetch_only_with_hubspot_is_rejected(cli, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["run.py", "--fetch-only", "--hubspot", "acme.example"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    assert "can't be combined with --fetch-only" in capsys.readouterr().err


def test_clients_are_closed_when_make_llm_fails(cli, settings, monkeypatch):
    closed = []

    class Hub:
        async def aclose(self):
            closed.append("hubspot")

    def bad_llm(s):
        raise ValueError("bad setting")

    monkeypatch.setattr(cli, "make_hubspot", lambda s: Hub())
    monkeypatch.setattr(cli, "make_llm", bad_llm)
    with pytest.raises(ValueError):
        asyncio.run(cli.run_full(["acme.example"], settings, as_json=False, to_hubspot=True))
    assert closed == ["hubspot"]
