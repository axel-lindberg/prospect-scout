"""score.py: deterministic fit score, one test per rule (PLAN.md §5.4)."""

import datetime as dt

import pytest
import yaml
from pydantic import ValidationError

from prospect_scout.config import ICP, load_icp
from prospect_scout.schemas import CompanyProfile, Evidence, Signal
from prospect_scout.score import CORE_FIELDS, confidence, score

TODAY = dt.date(2026, 12, 3)
URL = "https://acme.example/"
UNKNOWN = Evidence(value=None, source_url=None, quote=None)

# A small ICP for rule tests, so they don't break when config/icp.yaml is tuned.
ICP_TEST = ICP.model_validate(
    {
        "base": 30,
        "rules": {
            "customer_type": {"b2b": 25, "both": 10, "b2c": -30},
            "is_software": {"yes": 20, "no": -30},
            "pricing_model": {"tiered_subscription": 15, "contact_sales": 15, "usage_based": 10},
            "public_pricing": {"yes": 5},
            "signal": {"pricing_change": 20, "funding": 10},
        },
        "signals": {"max_age_days": 365, "count_undated": False},
        "tiers": {"A": 70, "B": 45},
    }
)


def ev(value: str | None) -> Evidence:
    return UNKNOWN if value is None else Evidence(value=value, source_url=URL, quote="(verified quote)")


def sig(kind: str, date: dt.date | None) -> Signal:
    return Signal(kind=kind, evidence=ev(f"a {kind} signal"), date=date)


def profile(signals: list[Signal] = (), **values: str | None) -> CompanyProfile:
    """A verified profile: every field unknown unless given."""
    fields = {f: ev(values.get(f)) for f in ("name", *CORE_FIELDS)}
    return CompanyProfile(domain="acme.example", **fields, signals=list(signals), pages_used=[URL])


def run(p: CompanyProfile, icp: ICP = ICP_TEST):
    return score(p, icp, today=TODAY)


def points(reasons: list[str]) -> int:
    return sum(int(r.split()[0]) for r in reasons)


# --- each rule ---------------------------------------------------------------------------


def test_nothing_known_scores_the_base():
    fit = run(profile())
    assert (fit.score, fit.reasons) == (30, ["+30 base"])


@pytest.mark.parametrize(
    ("field", "value", "delta", "reason"),
    [
        ("customer_type", "b2b", 25, "+25 customer_type=b2b"),
        ("customer_type", "both", 10, "+10 customer_type=both"),
        ("customer_type", "b2c", -30, "-30 customer_type=b2c"),
        ("is_software", "yes", 20, "+20 is_software=yes"),
        ("is_software", "no", -30, "-30 is_software=no"),
        ("pricing_model", "tiered_subscription", 15, "+15 pricing_model=tiered_subscription"),
        ("pricing_model", "usage_based", 10, "+10 pricing_model=usage_based"),
        ("public_pricing", "yes", 5, "+5 public_pricing=yes"),
    ],
)
def test_field_rule(field, value, delta, reason):
    fit = run(profile(**{field: value}))
    assert fit.score == 30 + delta
    assert fit.reasons == ["+30 base", reason]


@pytest.mark.parametrize(("field", "value"), [("pricing_model", "one_time"), ("public_pricing", "no")])
def test_unlisted_value_scores_zero_and_gives_no_reason(field, value):
    assert run(profile(**{field: value})).reasons == ["+30 base"]


def test_recent_signal_scores_with_its_date():
    fit = run(profile([sig("pricing_change", dt.date(2026, 6, 4))]))
    assert fit.score == 50
    assert fit.reasons == ["+30 base", "+20 signal pricing_change (2026-06-04)"]


def test_old_signal_does_not_score():
    fit = run(profile([sig("funding", dt.date(2024, 10, 30))]))
    assert fit.score == 30
    assert fit.reasons == ["+30 base", "+0 signal funding (2024-10-30, older than 365 days)"]


def test_max_age_boundary():
    assert run(profile([sig("funding", TODAY - dt.timedelta(days=365))])).score == 40
    assert run(profile([sig("funding", TODAY - dt.timedelta(days=366))])).score == 30


def test_month_only_date_is_aged_from_the_end_of_the_month():
    """'March 2025' is stored as 2025-03-01 but may mean 2025-03-31."""
    today = dt.date(2026, 3, 20)  # 2025-03-31 is 354 days ago, 2025-03-01 is 384
    assert score(profile([sig("funding", dt.date(2025, 3, 1))]), ICP_TEST, today=today).score == 40
    assert score(profile([sig("funding", dt.date(2025, 2, 28))]), ICP_TEST, today=today).score == 30


def test_future_date_counts_as_recent():
    assert run(profile([sig("pricing_change", dt.date(2026, 12, 31))])).score == 50


def test_undated_signal_does_not_score_by_default():
    fit = run(profile([sig("pricing_change", None)]))
    assert fit.score == 30 and fit.reasons[-1] == "+0 signal pricing_change (no date found)"


def test_undated_signal_scores_when_configured():
    icp = ICP_TEST.model_copy(update={"signals": ICP_TEST.signals.model_copy(update={"count_undated": True})})
    fit = run(profile([sig("pricing_change", None)]), icp)
    assert fit.score == 50 and fit.reasons[-1] == "+20 signal pricing_change"


def test_each_signal_kind_counts_once_with_its_newest_date():
    signals = [sig("funding", dt.date(2026, 1, 5)), sig("funding", dt.date(2026, 9, 1)), sig("funding", dt.date(2020, 1, 1))]
    fit = run(profile(signals))
    assert fit.score == 40
    assert fit.reasons == ["+30 base", "+10 signal funding (2026-09-01)"]


def test_unweighted_signal_kinds_are_ignored():
    assert run(profile([sig("other", TODAY), sig("expansion", TODAY)])).reasons == ["+30 base"]


def test_score_is_clipped_to_0_100():
    low = run(profile(customer_type="b2c", is_software="no"))
    assert low.score == 0 and low.reasons[-1] == "= -30, clipped to 0"
    big = ICP_TEST.model_copy(update={"base": 90})
    high = run(profile(customer_type="b2b"), big)
    assert high.score == 100 and high.reasons[-1] == "= 115, clipped to 100"


@pytest.mark.parametrize(("score_", "expected"), [(70, "A"), (69, "B"), (45, "B"), (44, "C"), (0, "C")])
def test_tier_thresholds(score_, expected):
    icp = ICP_TEST.model_copy(update={"base": score_})
    assert run(profile(), icp).tier == expected


@pytest.mark.parametrize(("known", "expected"), [(6, "high"), (5, "high"), (4, "medium"), (3, "medium"), (2, "low"), (0, "low")])
def test_confidence_counts_core_fields(known, expected):
    values = dict(zip(CORE_FIELDS[:known], ["x"] * known))
    assert confidence(profile(**values)) == expected


def test_name_does_not_count_towards_confidence():
    assert confidence(profile(name="Acme", one_liner="x", markets="x")) == "low"


def test_reasons_add_up_to_the_score():
    p = profile(
        [sig("pricing_change", dt.date(2026, 5, 1)), sig("funding", dt.date(2023, 1, 1))],
        customer_type="b2b", pricing_model="contact_sales", public_pricing="no",
    )
    fit = run(p)
    assert fit.score == points(fit.reasons) == 30 + 25 + 15 + 20


def test_same_input_same_result():
    p = profile([sig("funding", dt.date(2026, 3, 1))], customer_type="b2b", is_software="yes")
    assert run(p) == run(p)


def test_uses_today_by_default():
    recent = profile([sig("funding", dt.date.today())])
    assert score(recent, ICP_TEST).score == 40


# --- the real config/icp.yaml on typical companies ------------------------------------------


@pytest.mark.parametrize(
    ("values", "expected_tier"),
    [
        (dict(customer_type="b2b", is_software="yes", pricing_model="tiered_subscription", public_pricing="yes"), "A"),
        (dict(customer_type="b2b", is_software="yes", pricing_model="usage_based", public_pricing="yes"), "A"),  # Stripe-like
        (dict(customer_type="b2b", is_software="no", pricing_model="contact_sales"), "C"),  # consultancy
        (dict(customer_type="b2c", is_software="no", pricing_model="one_time", public_pricing="yes"), "C"),  # web shop
        (dict(customer_type="b2c", is_software="yes", pricing_model="freemium", public_pricing="yes"), "C"),  # consumer app
        (dict(customer_type="both", is_software="yes"), "B"),
        (dict(), "C"),  # nothing known: never a good lead
    ],
)
def test_real_icp_tiers_typical_companies(values, expected_tier):
    assert score(profile(**values), load_icp(), today=TODAY).tier == expected_tier


# --- icp.yaml validation ---------------------------------------------------------------------


def _icp(**overrides) -> dict:
    return ICP_TEST.model_dump(mode="json") | overrides


def test_unquoted_yaml_yes_no_keys_are_accepted():
    data = yaml.safe_load("base: 30\nrules: {is_software: {yes: 20, no: -30}}\ntiers: {A: 70, B: 45}")
    assert ICP.model_validate(data).rules.is_software == {"yes": 20, "no": -30}


@pytest.mark.parametrize(
    "bad",
    [
        {"rules": {"customer_type": {"b2b2c": 10}}},  # not a CustomerType
        {"rules": {"pricing_model": {"unknown": 5}}},  # unknown never scores
        {"rules": {"signal": {"ipo": 10}}},  # not a signal kind
        {"rules": {"customr_type": {"b2b": 10}}},  # typo in a rule name
        {"tiers": {"A": 40, "B": 45}},  # A must be above B
        {"tiers": {"A": 170, "B": 45}},
        {"signals": {"max_age_days": 0}},
        {"bonus": 5},
    ],
)
def test_bad_icp_is_rejected(bad):
    with pytest.raises(ValidationError):
        ICP.model_validate(_icp(**bad))
