"""scripts/run.py end to end with a fake fetch and a fake LLM (no network, no key)."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

from fakes import FakeLLM
from prospect_scout.fetch import FetchResult, Page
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

    monkeypatch.setattr(module, "fetch_domains", fake_fetch)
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

    monkeypatch.setattr(cli, "draft", broken_draft)
    assert run_cli(cli, settings, monkeypatch, [b2b_software()]) == 1
    out = capsys.readouterr().out
    assert "draft failed: ValueError: bad number" in out
    assert "tier A" in out  # profile and fit are still printed
