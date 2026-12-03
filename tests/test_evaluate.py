"""evaluate.py: grading, labels, LLM replay, the relaxed-quote check and the metrics (offline)."""

import asyncio
import datetime as dt
from collections import Counter

import pytest
from pydantic import ValidationError

from fakes import FakeLLM
from prospect_scout.config import load_icp
from prospect_scout.evaluate import (
    BaselineProfile, DraftSample, Label, LabelSet, ReplayLLM, Run, baseline_profile, date_sides, drop_stats,
    evaluate, field_stats, grade, merge_ratings, rating_means, render_markdown, run_company, save_fixture,
    stability, tier_agreement,
)
from prospect_scout.fetch import FetchResult, Page
from prospect_scout.llm import LLMError, Usage
from prospect_scout.schemas import EmailDraft, Evidence, ExtractedProfile, FieldFix, RepairResponse
from prospect_scout.draft import Drafting

from conftest import fixture

HOME = "https://acme.example/"
PRICING = "https://acme.example/pricing"
PAGES = [Page(HOME, fixture("acme_home.txt"), True), Page(PRICING, fixture("acme_pricing.txt"), True)]
NULL = Evidence(value=None, source_url=None, quote=None)
AS_OF = dt.date(2026, 12, 3)


def label(**kw) -> Label:
    fields = dict(
        domain="acme.example", name="Acme Analytics", customer_type="b2b", is_software="yes",
        pricing_model=["tiered_subscription", "per_seat"], public_pricing="yes", tier="A",
    )
    return Label(**(fields | kw))


# ------------------------------------------------------------------------------- labels + grading


def test_grade_enum_fields_against_accepted_values():
    lab = label()
    assert grade("pricing_model", lab, "per_seat") == "correct"
    assert grade("pricing_model", lab, "Tiered_Subscription") == "correct"
    assert grade("pricing_model", lab, "usage_based") == "wrong"
    assert grade("pricing_model", lab, None) == "missed"
    assert grade("pricing_model", lab, "unknown") == "missed"


def test_grade_unknown_labels():
    lab = label(public_pricing="unknown", name="unknown")
    assert grade("public_pricing", lab, None) == "correct_unknown"
    assert grade("public_pricing", lab, "no") == "claimed"
    assert grade("name", lab, "Acme") == "claimed"


def test_grade_names_by_containment():
    lab = label(name="Acme")
    assert grade("name", lab, "Acme Analytics") == "correct"
    assert grade("name", label(name="Acme Analytics AB"), "acme analytics") == "correct"
    assert grade("name", lab, "Globex") == "wrong"
    long_label = label(name="Acme Analytics AB")
    assert grade("name", long_label, "AB") == "wrong"  # too short
    assert grade("name", long_label, "Acme") == "correct"
    assert grade("name", label(name="Acme"), "Acmesoft") == "wrong"  # not a whole word
    assert grade("name", label(name="Stripe, Inc."), "Inc") == "wrong"  # legal suffix only
    assert grade("name", label(name="Stripe, Inc."), "Stripe") == "correct"
    assert grade("name", label(name="Fathom Analytics"), "Analytics") == "wrong"  # not the distinctive part
    assert grade("name", label(name="Fathom"), "Fathom Analytics") == "correct"
    assert grade("name", label(name="Doktor.se"), "Doktor.se") == "correct"


def test_label_accepts_yaml_booleans_and_single_values():
    lab = Label(
        domain="x.com", name="X", customer_type="b2b", is_software=True, pricing_model="one_time",
        public_pricing=False, tier="C",
    )
    assert lab.is_software == ["yes"] and lab.public_pricing == ["no"] and lab.customer_type == ["b2b"]


@pytest.mark.parametrize("bad", [{"pricing_model": ["unknown", "per_seat"]}, {"customer_type": "b2x"}, {"extra": 1}])
def test_label_rejects_bad_values(bad):
    with pytest.raises(ValidationError):
        label(**bad)


def test_labelset_rejects_duplicate_domains():
    with pytest.raises(ValidationError):
        LabelSet(as_of=AS_OF, labeled_by="me", companies=[label(), label()])


def test_real_labels_file_is_valid_and_has_a_fixture_per_company():
    from prospect_scout.evaluate import fixture_path, load_labels

    labels = load_labels()
    assert len(labels.companies) >= 25
    assert all(fixture_path(c.domain).exists() for c in labels.companies)


# ------------------------------------------------------------------------------- fixtures + replay


def test_fixture_round_trip(tmp_path):
    from prospect_scout.evaluate import load_fixture

    save_fixture(FetchResult("acme.example", "ok", PAGES), AS_OF, tmp_path)
    loaded = load_fixture("acme.example", tmp_path)
    assert [(p.url, p.text) for p in loaded] == [(p.url, p.text) for p in PAGES]


def profile(**overrides) -> ExtractedProfile:
    fields = dict(
        name=Evidence(value="Acme Analytics", source_url=HOME, quote="Acme Analytics"),
        one_liner=NULL, customer_type=NULL, is_software=NULL, pricing_model=NULL, public_pricing=NULL,
        markets=NULL, signals=[],
    )
    return ExtractedProfile(**(fields | overrides))


def parse(llm, sample_profile=None):
    return asyncio.run(llm.parse(system="s", user="u", schema=ExtractedProfile, model="m", temperature=0.0))


def test_replay_records_once_then_replays(tmp_path):
    inner = FakeLLM([profile()], usage=Usage(100, 10))
    first = ReplayLLM(tmp_path, inner)
    assert parse(first).parsed == profile() and first.recorded == 1
    again = ReplayLLM(tmp_path, None)  # offline
    result = parse(again)
    assert result.parsed == profile() and result.usage == Usage(100, 10)
    assert again.replayed == 1 and len(inner.calls) == 1
    assert again.usage == Usage(100, 10) and again.latency_s == first.latency_s


def test_replay_offline_miss_raises_and_samples_are_separate(tmp_path):
    asyncio.run(ReplayLLM(tmp_path, FakeLLM([profile()])).parse(system="s", user="u", schema=ExtractedProfile, model="m"))
    with pytest.raises(LLMError, match="not in the eval LLM cache"):
        parse(ReplayLLM(tmp_path, None, sample=1))
    with pytest.raises(LLMError):  # another prompt is another key
        asyncio.run(ReplayLLM(tmp_path, None).parse(system="s", user="other", schema=ExtractedProfile, model="m"))


def test_prune_deletes_only_unused_answers(tmp_path):
    from prospect_scout.evaluate import prune_cache

    asyncio.run(ReplayLLM(tmp_path, FakeLLM([profile()])).parse(system="s", user="u", schema=ExtractedProfile, model="m"))
    stale = tmp_path / "old.json"
    stale.write_text("{}")
    assert prune_cache(tmp_path) == [stale]
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_failed_calls_are_not_recorded(tmp_path):
    with pytest.raises(LLMError):
        parse(ReplayLLM(tmp_path, FakeLLM([LLMError("boom")])))
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------------------- dates


def test_date_sides():
    text = "Post one\n3 March 2026\nWe raised money today.\nPost two\n1 May 2026\nNew plans."
    sides = date_sides(text, "We raised money today.")
    assert sides["before"] == "2026-03-03" and sides["after"] == "2026-05-01" and sides["inside"] is None
    assert date_sides(text, "not there") == {}
    split = date_sides(text, "We raised money today. ... Post two 1 May 2026 New plans.")
    assert split["inside"] == "2026-05-01" and split["before"] == "2026-03-03"


# ------------------------------------------------------------------------------- run_company


def test_run_company_variants_share_the_first_answer(tmp_path, settings):
    """no_repair and verified replay one first answer; only verified makes the repair call."""
    stitched = Evidence(value="Nordics", source_url=HOME, quote="across the Nordics... and Germany")
    fixed = Evidence(value="Nordics and Germany", source_url=HOME, quote="across the Nordics and Germany")
    inner = FakeLLM([
        profile(markets=stitched, customer_type=Evidence(value="b2b", source_url=HOME, quote="Pricing intelligence for B2B software teams.")),
        RepairResponse(fixes=[FieldFix(field="markets", evidence=fixed)]),
        BaselineProfile(name="Acme", one_liner=None, customer_type="B2B", is_software="Yes", pricing_model="per seat",
                        public_pricing="no", markets=None),
    ])
    runs = asyncio.run(run_company(label(), PAGES, 0, tmp_path, inner, settings, load_icp(), AS_OF))
    assert len(inner.calls) == 3
    by = {r.variant: r for r in runs}
    assert by["no_repair"].values["markets"] is None and by["no_repair"].dropped == [("markets", "quote_not_found")]
    assert by["verified"].values["markets"] == "Nordics and Germany" and by["verified"].repaired == ["markets"]
    assert by["verified"].claims_first == by["no_repair"].claims_first == 3
    assert by["verified"].grades["customer_type"] == "correct"
    assert by["verified"].grades["pricing_model"] == "missed"
    assert by["baseline"].values["pricing_model"] == "per_seat"  # normalized for grading
    assert by["baseline"].grades == {
        "name": "correct", "customer_type": "correct", "is_software": "correct",
        "pricing_model": "correct", "public_pricing": "wrong",
    }
    # Second time: everything replays, no new LLM calls, same numbers.
    again = asyncio.run(run_company(label(), PAGES, 0, tmp_path, None, settings, load_icp(), AS_OF))
    assert [(r.variant, r.values, r.tier, r.cost_usd) for r in again] == [(r.variant, r.values, r.tier, r.cost_usd) for r in runs]


def test_baseline_profile_maps_unknowns_to_none():
    p = baseline_profile("x.com", PAGES, BaselineProfile(
        name=" X ", one_liner="Sells X", customer_type="unknown", is_software="N/A", pricing_model="Usage-Based",
        public_pricing=None, markets="Nordics",
    ))
    assert (p.name.value, p.customer_type.value, p.is_software.value, p.pricing_model.value, p.public_pricing.value) == (
        "X", None, None, "usage_based", None,
    )
    assert p.markets.value == "Nordics" and p.signals == []


def test_evaluate_skips_companies_without_fixture(tmp_path, settings):
    labels = LabelSet(as_of=AS_OF, labeled_by="me", companies=[label(domain="nofixture.example")])
    runs, drafts = asyncio.run(evaluate(labels, settings, load_icp(), None, pages_dir=tmp_path, cache_dir=tmp_path))
    assert runs == [] and drafts == []


def test_evaluate_offline_miss_is_a_failed_run_not_a_crash(tmp_path, settings):
    save_fixture(FetchResult("acme.example", "ok", PAGES), AS_OF, tmp_path / "pages")
    labels = LabelSet(as_of=AS_OF, labeled_by="me", companies=[label()])
    runs, drafts = asyncio.run(evaluate(
        labels, settings, load_icp(), None, samples=2, pages_dir=tmp_path / "pages", cache_dir=tmp_path / "cache",
    ))
    assert len(runs) == 6 and all(r.error for r in runs)
    assert len(drafts) == 1 and drafts[0].error


# ------------------------------------------------------------------------------- metrics


def run(variant="verified", sample=0, domain="a.com", tier="A", **grades) -> Run:
    r = Run(domain, sample, variant, tier=tier)
    r.grades = grades
    r.values = {"name": "A"}
    return r


def test_field_stats():
    runs = [
        run(pricing_model="correct", public_pricing="correct_unknown"),
        run(pricing_model="wrong", public_pricing="claimed"),
        run(pricing_model="missed", public_pricing="correct_unknown"),
        run(variant="baseline", pricing_model="wrong"),
    ]
    s = field_stats(runs, "verified")
    assert s["pricing_model"].accuracy == pytest.approx(1 / 3)
    assert s["pricing_model"].wrong_rate == pytest.approx(1 / 2)
    assert s["public_pricing"].correct_unknown == pytest.approx(2 / 3)
    assert s["all"].counts == Counter(correct=1, wrong=1, missed=1, correct_unknown=2, claimed=1)
    assert s["all"].coverage == pytest.approx(3 / 6)
    assert field_stats(runs, "no_repair")["all"].accuracy is None  # nothing to divide by


def test_drop_stats_counts_whether_dropped_values_were_right():
    r1 = run(pricing_model="missed")
    r1.claims_first, r1.first_dropped, r1.dropped = 5, [("pricing_model", "quote_not_found"), ("markets", "quote_not_found")], [("pricing_model", "quote_not_found")]
    r1.repaired, r1.first_grades = ["markets"], {"pricing_model": "correct"}
    r2 = run()
    r2.claims_first, r2.first_dropped, r2.dropped = 5, [("is_software", "quote_not_found")], [("is_software", "quote_not_found")]
    r2.first_grades = {"is_software": "wrong"}
    ds = drop_stats([r1, r2], "verified")
    assert ds["claims_first"] == 10 and ds["first_dropped"] == 3 and ds["unsupported_rate"] == pytest.approx(0.3)
    assert ds["repaired"] == 1 and ds["final_dropped"] == 2
    assert ds["dropped_graded"] == Counter(correct=1, wrong=1)


def test_tier_agreement_and_stability():
    labels = {"a.com": label(domain="a.com", tier="A"), "b.com": label(domain="b.com", tier="C")}
    runs = [run(domain="a.com", sample=0, tier="A"), run(domain="a.com", sample=1, tier="B"),
            run(domain="b.com", sample=0, tier="C"), run(domain="b.com", sample=1, tier="C")]
    assert tier_agreement(runs, "verified", labels) == pytest.approx(3 / 4)
    st = stability(runs, "verified")
    assert st["tier"] == pytest.approx(1 / 2) and st["name"] == 1.0


def email(subject="Hi", body="Hi, ...") -> EmailDraft:
    return EmailDraft(subject=subject, body=body, fact_used="x", fact_field="markets", needs_review=False, problems=[])


def test_merge_ratings_keeps_hand_ratings_for_the_same_draft():
    drafts = [DraftSample("a.com", "A", Drafting("r", email("S1"), None)), DraftSample("b.com", "B", Drafting("r", email("S2"), None)),
              DraftSample("c.com", "B", Drafting("r", None, "no verified fact to cite"))]
    old = [{"domain": "a.com", "subject": "S1", "body": "Hi, ...", "accuracy": "3", "relevance": "2", "tone": "3", "rater": "axel", "comment": ""},
           {"domain": "b.com", "subject": "old subject", "body": "Hi, ...", "accuracy": "1", "relevance": "1", "tone": "1", "rater": "axel", "comment": ""}]
    rows = merge_ratings(drafts, old)
    assert [r["domain"] for r in rows] == ["a.com", "b.com"]
    assert rows[0]["accuracy"] == "3" and rows[0]["rater"] == "axel"
    assert rows[1]["accuracy"] == ""  # the draft changed: its old rating no longer applies
    n, means = rating_means(rows)
    assert n == 1 and means == {"accuracy": 3.0, "relevance": 2.0, "tone": 3.0}


def test_hand_ratings_that_are_not_1_to_3_are_skipped_not_a_crash():
    from prospect_scout.evaluate import rated_rows

    rows = [
        {"accuracy": "3", "relevance": " 2 ", "tone": "3"},
        {"accuracy": "2.5", "relevance": "2", "tone": "3"},
        {"accuracy": "n/a", "relevance": "", "tone": ""},
        {"accuracy": "", "relevance": "", "tone": ""},  # not rated yet
    ]
    n, means = rating_means(rows)
    assert n == 1 and means == {"accuracy": 3.0, "relevance": 2.0, "tone": 3.0}
    assert rated_rows(rows)[1] == 2


def test_render_markdown_smoke(settings):
    labels = LabelSet(as_of=AS_OF, labeled_by="me", companies=[label(domain="a.com")])
    runs = [run(v, pricing_model="correct") for v in ("verified", "no_repair", "baseline")]
    md = render_markdown(runs, [], [], labels, settings, 1)
    assert "## Main table" in md and "| a.com | A | A (None)" in md
    assert "Not rated yet" in md


# ------------------------------------------------------------------------------- CLI guards


@pytest.fixture
def eval_cli(monkeypatch, tmp_path):
    """scripts/eval.py with evaluate() faked and results written under tmp_path."""
    import argparse
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("eval_cli", Path(__file__).resolve().parents[1] / "scripts" / "eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def fake_evaluate(labels, settings, icp, inner, samples=3, with_drafts=True):
        return [], []

    def no_prune():
        raise AssertionError("prune_cache must not run")

    monkeypatch.setattr(module, "evaluate", fake_evaluate)
    monkeypatch.setattr(module, "prune_cache", no_prune)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "RESULTS", tmp_path / "results")

    def args(**kw):
        base = dict(set="all", only=None, samples=3, no_drafts=False, offline=True, prune=False)
        return argparse.Namespace(**(base | kw))

    return module, args


def test_partial_runs_never_touch_committed_results(eval_cli, settings, tmp_path):
    module, args = eval_cli
    results = tmp_path / "results"
    results.mkdir()
    (results / "draft_ratings.csv").write_text("domain,subject\nstripe.com,kept\n")
    for kw in ({"only": ["stripe.com"]}, {"samples": 1}):
        asyncio.run(module.run_eval(args(**kw), settings))
        assert (results / "draft_ratings.csv").read_text() == "domain,subject\nstripe.com,kept\n"
        assert not (results / "eval.md").exists() and (results / "partial" / "eval.md").exists()


def test_failed_runs_and_drafts_and_no_drafts_are_partial(eval_cli, settings, tmp_path, monkeypatch):
    module, args = eval_cli

    async def failing(labels, settings, icp, inner, samples=3, with_drafts=True):
        return [Run("stripe.com", 0, "verified", error="not in the eval LLM cache")], [DraftSample("stripe.com", "?", None, error="x")]

    monkeypatch.setattr(module, "evaluate", failing)
    results = tmp_path / "results"
    results.mkdir()
    (results / "draft_ratings.csv").write_text("domain,subject\nstripe.com,rated\n")
    assert asyncio.run(module.run_eval(args(set="main"), settings)) == 1
    assert (results / "draft_ratings.csv").read_text() == "domain,subject\nstripe.com,rated\n"
    assert not (results / "eval.md").exists()
    assert module.partial_reasons("main", args(no_drafts=True), [], []) == ["--no-drafts"]
    assert module.partial_reasons("holdout", args(no_drafts=True), [], []) == []


def test_prune_is_refused_for_fewer_samples(eval_cli, settings):
    module, args = eval_cli
    asyncio.run(module.run_eval(args(samples=1, prune=True), settings))  # no_prune would raise
