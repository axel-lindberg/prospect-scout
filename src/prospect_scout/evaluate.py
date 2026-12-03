"""Evaluation (PLAN.md §6): run the pipeline on hand-labelled companies and measure it.

Reproducible by construction:
- Page text comes from saved fixtures (data/eval/pages/<domain>.json), not the network.
- Every LLM answer is recorded once (ReplayLLM) and replayed after that, keyed by model,
  temperature, prompts, schema and sample number. The same answers always give the same
  numbers, and `--offline` runs need no API key.
- Scoring uses the labels' `as_of` date, so signal ages don't change with the calendar.

Each company is run `samples` times (sample 0, 1, ...). Temperature 0 is not deterministic
(NOTES.md M2), so the samples measure how stable the answers are.

Variants, all on the same pages:
- `verified`: extract -> verify -> repair -> verify (the real pipeline)
- `no_repair`: extract -> verify; the first answer of `verified`, replayed, so the two
  differ only by the repair step
- `baseline`: one prompt, plain values with no quotes, no enums, no verification
"""

import asyncio
import datetime as dt
import hashlib
import re
import json
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from prospect_scout.config import ICP, ROOT, Settings
from prospect_scout.dates import WINDOW, find_dates
from prospect_scout.draft import Drafting, draft
from prospect_scout.extract import VerifiedExtraction, build_user_prompt, extract_verified
from prospect_scout.fetch import FetchResult, Page
from prospect_scout.llm import LLMClient, LLMError, ParseResult, Usage
from prospect_scout.schemas import CompanyProfile, CustomerType, Evidence, PricingModel
from prospect_scout.score import score
from prospect_scout.verify import ELLIPSIS, EVIDENCE_FIELDS, MAX_SPLIT_SPAN, MIN_SPLIT_PART, UNKNOWN_VALUES, find_quote, normalize, normalize_quote

log = logging.getLogger(__name__)

EVAL_DIR = ROOT / "data" / "eval"
LABELS_PATH = EVAL_DIR / "labels.yaml"
# Labelled sets: name -> (labels file, results file stem). The holdout set was labelled before
# any run on it and is never used to tune prompts or checks.
EVAL_SETS = {
    "main": (LABELS_PATH, "eval"),
    "holdout": (EVAL_DIR / "labels_holdout.yaml", "eval_holdout"),
}
PAGES_DIR = EVAL_DIR / "pages"
LLM_CACHE_DIR = EVAL_DIR / "llm_cache"

# Fields with a hand label, graded for accuracy. one_liner and markets are free text and
# not graded; they still count in the unsupported-claim rate.
GRADED_FIELDS = ("name", "customer_type", "is_software", "pricing_model", "public_pricing")
VARIANTS = ("verified", "no_repair", "baseline")

Grade = Literal["correct", "wrong", "missed", "correct_unknown", "claimed"]
# correct / wrong / missed (said unknown): the label is known.
# correct_unknown / claimed (gave a value anyway): the label is unknown (the site doesn't say).


# ------------------------------------------------------------------------------- labels

YesNoUnknown = Literal["yes", "no", "unknown"]


class Label(BaseModel):
    """One hand-labelled company. Enum fields take a list of accepted values (a SaaS can be
    both tiered and per-seat), or [unknown] if the fetched pages don't say."""

    model_config = ConfigDict(extra="forbid")

    domain: str
    name: str  # "unknown" if the company name is not in the page text
    customer_type: list[CustomerType]
    is_software: list[YesNoUnknown]
    pricing_model: list[PricingModel]
    public_pricing: list[YesNoUnknown]
    tier: Literal["A", "B", "C"]  # my own judgement of fit, not computed from the fields
    note: str = ""

    @field_validator("customer_type", "is_software", "pricing_model", "public_pricing", mode="before")
    @classmethod
    def _one_or_many(cls, v):
        v = [v] if not isinstance(v, list) else v
        return [{True: "yes", False: "no"}.get(x, x) if isinstance(x, bool) else x for x in v]  # YAML yes/no

    @model_validator(mode="after")
    def _unknown_alone(self):
        for f in GRADED_FIELDS[1:]:
            values = getattr(self, f)
            if not values or ("unknown" in values and len(values) > 1):
                raise ValueError(f"{self.domain}.{f}: give known values, or [unknown] alone")
        return self

    def accepted(self, field_name: str) -> set[str] | None:
        """Accepted values for a graded field; None if the label is unknown."""
        if field_name == "name":
            return None if self.name.strip().casefold() == "unknown" else {self.name}
        values = {str(v) for v in getattr(self, field_name)}
        return None if values == {"unknown"} else values


class LabelSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of: dt.date  # the day the fixtures were fetched; signal ages are counted from it
    labeled_by: str
    companies: list[Label]

    @model_validator(mode="after")
    def _unique(self):
        dupes = [d for d, n in Counter(c.domain for c in self.companies).items() if n > 1]
        if dupes:
            raise ValueError(f"duplicate domains: {dupes}")
        return self


def load_labels(path: Path = LABELS_PATH) -> LabelSet:
    with open(path, encoding="utf-8") as f:
        return LabelSet.model_validate(yaml.safe_load(f))


_LEGAL_SUFFIX = re.compile(r"(?<!\w)(inc|ab|ltd|llc|gmbh|plc|corp|co|as|asa|oy|oyj|aps|a/s|sa|bv|nv|ag)\.?(?!\w)")


def _bare_name(name: str) -> str:
    """A company name without legal suffixes and punctuation: "Stripe, Inc." -> "stripe"."""
    text = _LEGAL_SUFFIX.sub(" ", normalize(name))
    return " ".join(re.sub(r"[^\w.]+", " ", text).split()).strip(" .")


def grade(field_name: str, label: Label, value: str | None) -> Grade:
    """Compare one extracted value with its label. Names are compared without legal suffixes
    ("Inc", "AB", ...): the shorter must be a whole-word part of the longer and contain the
    label's first word ("Fathom" for "Fathom Analytics", but not "Analytics", "AB" or "Inc").
    Enum values must be one of the accepted values."""
    accepted = label.accepted(field_name)
    known = value is not None and value.strip().casefold() not in UNKNOWN_VALUES
    if accepted is None:
        return "claimed" if known else "correct_unknown"
    if not known:
        return "missed"
    v = normalize(value)
    if field_name == "name":
        name, given = _bare_name(label.name), _bare_name(value)
        short, long = sorted((name, given), key=len)
        first = name.split()[0] if name else ""
        whole_word = short and re.search(rf"(?<!\w){re.escape(short)}(?!\w)", long)
        has_first = re.search(rf"(?<!\w){re.escape(first)}(?!\w)", given) if first else None
        return "correct" if whole_word and has_first else "wrong"
    return "correct" if v in {normalize(a) for a in accepted} else "wrong"


# ------------------------------------------------------------------------------- fixtures


def fixture_path(domain: str, pages_dir: Path = PAGES_DIR) -> Path:
    return pages_dir / f"{domain}.json"


def save_fixture(result: FetchResult, fetched_on: dt.date, pages_dir: Path = PAGES_DIR) -> Path:
    """Write one fetched domain's page texts, so the eval can run again without the network."""
    pages_dir.mkdir(parents=True, exist_ok=True)
    path = fixture_path(result.domain, pages_dir)
    data = {
        "domain": result.domain,
        "fetched_on": fetched_on.isoformat(),
        "pages": [{"url": p.url, "text": p.text} for p in result.pages],
    }
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load_fixture(domain: str, pages_dir: Path = PAGES_DIR) -> list[Page]:
    data = json.loads(fixture_path(domain, pages_dir).read_text(encoding="utf-8"))
    return [Page(p["url"], p["text"], from_cache=True) for p in data["pages"]]


# ------------------------------------------------------------------------------- LLM replay


class ReplayLLM:
    """LLMClient that answers from recorded responses and records new ones.

    One JSON file per call in `cache_dir`, named by a hash of everything that shapes the
    answer (model, temperature, prompts, schema) plus the sample number. With `inner=None`
    a call that isn't recorded raises LLMError, so an offline eval never needs a key.
    Failed calls are not recorded. Use one instance per company and variant: `latency_s`
    and `usage` add up the recorded values of the calls it answered."""

    used: set[Path] = set()  # every file answered from or written to in this process (for --prune)

    def __init__(self, cache_dir: Path, inner: LLMClient | None, sample: int = 0) -> None:
        self.cache_dir, self.inner, self.sample = cache_dir, inner, sample
        self.latency_s = 0.0
        self.usage = Usage(0, 0)
        self.recorded = 0  # calls that went to the real LLM
        self.replayed = 0

    def key(self, *, system: str, user: str, schema: type[BaseModel], model: str, temperature: float | None) -> str:
        blob = json.dumps(
            {
                "model": model, "temperature": temperature, "system": system, "user": user,
                "schema": schema.model_json_schema(), "sample": self.sample,
            },
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha256(blob.encode()).hexdigest()[:32]

    async def parse(self, *, system, user, schema, model, temperature=None) -> ParseResult:
        path = self.cache_dir / f"{self.key(system=system, user=user, schema=schema, model=model, temperature=temperature)}.json"
        ReplayLLM.used.add(path)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            parsed, usage, latency = schema.model_validate(data["parsed"]), Usage(**data["usage"]), data["latency_s"]
            self.replayed += 1
        else:
            if self.inner is None:
                raise LLMError(f"{schema.__name__} call not in the eval LLM cache (run without --offline to record it)")
            start = time.perf_counter()
            result = await self.inner.parse(system=system, user=user, schema=schema, model=model, temperature=temperature)
            latency = round(time.perf_counter() - start, 3)  # as stored, so a replay gives the same numbers
            parsed, usage = result.parsed, result.usage
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            data = {
                "schema": schema.__name__, "model": model, "sample": self.sample,
                "parsed": parsed.model_dump(mode="json"),
                "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                          "cached_input_tokens": usage.cached_input_tokens},
                "latency_s": latency,
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(path)
            self.recorded += 1
        self.latency_s += latency
        self.usage += usage
        return ParseResult(parsed, usage)

    async def aclose(self) -> None:
        pass


# ------------------------------------------------------------------------------- baseline


class BaselineProfile(BaseModel):
    """The baseline's answer: plain values, no quotes, no enums. Structured output is used only
    so the answer can be parsed; nothing restricts or checks the values."""

    name: str | None
    one_liner: str | None
    customer_type: str | None
    is_software: str | None
    pricing_model: str | None
    public_pricing: str | None
    markets: str | None


BASELINE_PROMPT = """You research a company from pages of its public website and describe it.

Fill in:
- name: the company name
- one_liner: what it sells, in one sentence
- customer_type: b2b, b2c or both
- is_software: yes or no (is the main product software?)
- pricing_model: one of tiered_subscription, per_seat, usage_based, contact_sales, freemium, one_time
- public_pricing: yes or no (are actual prices shown on the pages?)
- markets: where it sells, e.g. "global" or "Nordics"
Use null for anything the pages don't say.
"""


def baseline_profile(domain: str, pages: list[Page], answer: BaselineProfile) -> CompanyProfile:
    """The baseline answer as an (unproven) CompanyProfile, so it is graded and scored the same way."""

    def ev(v: str | None, enum: bool) -> Evidence:
        v = (v or "").strip()
        v = v.casefold().replace("-", "_").replace(" ", "_") if enum else v
        return Evidence(value=None if v.casefold() in UNKNOWN_VALUES else v, source_url=None, quote=None)

    fields = {f: ev(getattr(answer, f), f not in ("name", "one_liner", "markets")) for f in EVIDENCE_FIELDS}
    return CompanyProfile(domain=domain, **fields, signals=[], pages_used=[p.url for p in pages])


# ------------------------------------------------------------------------------- one run


@dataclass
class Run:
    """One company, one sample, one variant."""

    domain: str
    sample: int
    variant: str
    error: str | None = None
    values: dict[str, str | None] = field(default_factory=dict)  # every evidence field
    grades: dict[str, Grade] = field(default_factory=dict)  # graded fields only
    tier: str | None = None
    score: int | None = None
    reasons: list[str] = field(default_factory=list)
    claims_first: int = 0  # non-null values (fields + signals) in the first answer
    first_dropped: list[tuple[str, str]] = field(default_factory=list)  # (field, reason)
    dropped: list[tuple[str, str]] = field(default_factory=list)
    repaired: list[str] = field(default_factory=list)
    first_grades: dict[str, Grade] = field(default_factory=dict)  # first answer, before verify
    signals: list[dict] = field(default_factory=list)
    split_quotes: list[dict] = field(default_factory=list)  # kept values proven by a "..." quote
    cost_usd: float = 0.0
    latency_s: float = 0.0
    llm_calls: int = 0


def _known(ev: Evidence) -> bool:
    return ev.value is not None and ev.value.strip().casefold() not in UNKNOWN_VALUES


def _claims(profile: CompanyProfile) -> int:
    return sum(_known(getattr(profile, f)) for f in EVIDENCE_FIELDS) + sum(_known(s.evidence) for s in profile.signals)


def date_sides(page_text: str, quote: str) -> dict:
    """The dates around a signal quote: inside it, the nearest before and the nearest after
    (within dates.WINDOW chars). Used to check the "closest date on either side" rule."""
    text = normalize(page_text)
    span = find_quote(normalize_quote(quote), text)  # also finds quotes shortened with "..."
    if span is None:
        return {}
    start, end = span
    inside = before = after = None
    for s, e, day in find_dates(text):
        if e <= start and start - e <= WINDOW:
            before = (start - e, day)
        elif s >= end and s - end <= WINDOW and after is None:
            after = (s - end, day)
        elif s < end and e > start and inside is None:
            inside = day
    return {
        "inside": inside.isoformat() if inside else None,
        "before": before[1].isoformat() if before else None,
        "before_chars": before[0] if before else None,
        "after": after[1].isoformat() if after else None,
        "after_chars": after[0] if after else None,
    }


def _verified_run(
    label: Label, sample: int, variant: str, res: VerifiedExtraction, pages: list[Page],
    icp: ICP, as_of: dt.date, llm: ReplayLLM,
) -> Run:
    texts = {p.url: p.text for p in pages}
    profile = res.profile
    fit = score(profile, icp, as_of)
    run = Run(label.domain, sample, variant, tier=fit.tier, score=fit.score, reasons=fit.reasons)
    run.values = {f: getattr(profile, f).value for f in EVIDENCE_FIELDS}
    run.grades = {f: grade(f, label, run.values[f]) for f in GRADED_FIELDS}
    first = res.first_profile
    run.first_grades = {f: grade(f, label, getattr(first, f).value) for f in GRADED_FIELDS}
    run.claims_first = _claims(first)
    run.first_dropped = [(d.field, d.reason) for d in res.first_dropped]
    run.dropped = [(d.field, d.reason) for d in res.dropped]
    run.repaired = list(res.repaired)
    for f in EVIDENCE_FIELDS:  # kept only because verify accepts quotes shortened with "..."
        ev = getattr(profile, f)
        if ev.value is not None and len([p for p in ELLIPSIS.split(normalize(ev.quote)) if p.strip()]) > 1:
            run.split_quotes.append({"field": f, "quote": ev.quote, "grade": run.grades.get(f)})
    for s in profile.signals:
        sides = date_sides(texts.get(s.evidence.source_url, ""), s.evidence.quote)
        run.signals.append({
            "kind": s.kind, "value": s.evidence.value, "quote": s.evidence.quote,
            "url": s.evidence.source_url, "date": s.date.isoformat() if s.date else None, **sides,
        })
    run.cost_usd, run.latency_s, run.llm_calls = res.cost_usd, llm.latency_s, res.llm_calls
    return run


async def run_company(
    label: Label, pages: list[Page], sample: int, cache_dir: Path, inner: LLMClient | None,
    settings: Settings, icp: ICP, as_of: dt.date,
) -> list[Run]:
    """All variants for one company and sample. `no_repair` runs first, so `verified`
    replays the same first answer and only adds the repair call."""
    runs: list[Run] = []
    for variant, repair in (("no_repair", False), ("verified", True)):
        llm = ReplayLLM(cache_dir, inner, sample)
        try:
            res = await extract_verified(label.domain, pages, llm, settings.model_copy(update={"extract_repair": repair}))
        except LLMError as e:
            runs.append(Run(label.domain, sample, variant, error=str(e)))
            continue
        runs.append(_verified_run(label, sample, variant, res, pages, icp, as_of, llm))

    llm = ReplayLLM(cache_dir, inner, sample)
    try:
        reply = await llm.parse(
            system=BASELINE_PROMPT, user=build_user_prompt(label.domain, pages), schema=BaselineProfile,
            model=settings.extract_model, temperature=settings.extract_temperature,
        )
    except LLMError as e:
        runs.append(Run(label.domain, sample, "baseline", error=str(e)))
        return runs
    profile = baseline_profile(label.domain, pages, reply.parsed)
    fit = score(profile, icp, as_of)
    run = Run(label.domain, sample, "baseline", tier=fit.tier, score=fit.score, reasons=fit.reasons)
    run.values = {f: getattr(profile, f).value for f in EVIDENCE_FIELDS}
    run.grades = {f: grade(f, label, run.values[f]) for f in GRADED_FIELDS}
    run.first_grades = dict(run.grades)
    run.claims_first = _claims(profile)
    run.cost_usd = reply.usage.cost_usd(
        settings.extract_input_usd_per_mtok, settings.extract_output_usd_per_mtok, settings.extract_cached_input_usd_per_mtok
    )
    run.latency_s, run.llm_calls = llm.latency_s, 1
    runs.append(run)
    return runs


@dataclass
class DraftSample:
    domain: str
    tier: str
    drafting: Drafting | None
    error: str | None = None


async def draft_company(
    label: Label, pages: list[Page], cache_dir: Path, inner: LLMClient | None,
    settings: Settings, icp: ICP, as_of: dt.date,
) -> DraftSample | None:
    """Sample 0's verified profile through draft.py (for the hand ratings). None for tier C."""
    llm = ReplayLLM(cache_dir, inner, 0)
    try:
        res = await extract_verified(label.domain, pages, llm, settings.model_copy(update={"extract_repair": True}))
        fit = score(res.profile, icp, as_of)
        if fit.tier == "C":
            return None
        return DraftSample(label.domain, fit.tier, await draft(res.profile, fit, icp, llm, settings, today=as_of))
    except LLMError as e:
        return DraftSample(label.domain, "?", None, error=str(e))


async def evaluate(
    labels: LabelSet, settings: Settings, icp: ICP, inner: LLMClient | None, samples: int = 3,
    cache_dir: Path = LLM_CACHE_DIR, pages_dir: Path = PAGES_DIR, concurrency: int = 4, with_drafts: bool = True,
) -> tuple[list[Run], list[DraftSample]]:
    """Run every labelled company `samples` times. Companies without a fixture are skipped
    with a warning (fetch them first)."""
    sem = asyncio.Semaphore(concurrency)
    todo = []
    for label in labels.companies:
        if not fixture_path(label.domain, pages_dir).exists():
            log.warning("%s: no fixture in %s, skipped", label.domain, pages_dir)
            continue
        todo.append((label, load_fixture(label.domain, pages_dir)))

    async def one(label: Label, pages: list[Page], sample: int) -> list[Run]:
        async with sem:
            return await run_company(label, pages, sample, cache_dir, inner, settings, icp, labels.as_of)

    nested = await asyncio.gather(*(one(l, p, s) for l, p in todo for s in range(samples)))
    runs = [r for rs in nested for r in rs]
    drafts: list[DraftSample] = []
    if with_drafts:

        async def d(label: Label, pages: list[Page]):
            async with sem:
                return await draft_company(label, pages, cache_dir, inner, settings, icp, labels.as_of)

        drafts = [x for x in await asyncio.gather(*(d(l, p) for l, p in todo)) if x is not None]
    return runs, drafts


# ------------------------------------------------------------------------------- metrics


def _ratio(n: int, d: int) -> float | None:
    return n / d if d else None


@dataclass
class FieldStats:
    counts: Counter

    @property
    def accuracy(self) -> float | None:
        """Correct among fields whose label is known (unknown answers count as not correct)."""
        c = self.counts
        return _ratio(c["correct"], c["correct"] + c["wrong"] + c["missed"])

    @property
    def wrong_rate(self) -> float | None:
        """Wrong among the values given (for verified variants: wrong despite verified)."""
        c = self.counts
        return _ratio(c["wrong"] + c["claimed"], c["correct"] + c["wrong"] + c["claimed"])

    @property
    def correct_unknown(self) -> float | None:
        """Said unknown when the label is unknown."""
        c = self.counts
        return _ratio(c["correct_unknown"], c["correct_unknown"] + c["claimed"])

    @property
    def coverage(self) -> float | None:
        """Share of graded fields with a value."""
        c = self.counts
        return _ratio(c["correct"] + c["wrong"] + c["claimed"], sum(c.values()))


def field_stats(runs: list[Run], variant: str) -> dict[str, FieldStats]:
    """Per graded field, plus "all", pooled over companies and samples."""
    out = {f: FieldStats(Counter()) for f in (*GRADED_FIELDS, "all")}
    for r in runs:
        if r.variant == variant and not r.error:
            for f, g in r.grades.items():
                out[f].counts[g] += 1
                out["all"].counts[g] += 1
    return out


def ok_runs(runs: list[Run], variant: str) -> list[Run]:
    return [r for r in runs if r.variant == variant and not r.error]


def tier_agreement(runs: list[Run], variant: str, labels: dict[str, Label]) -> float | None:
    rs = ok_runs(runs, variant)
    return _ratio(sum(r.tier == labels[r.domain].tier for r in rs), len(rs))


def tier_confusion(runs: list[Run], variant: str, labels: dict[str, Label]) -> Counter:
    """(label tier, agent tier) -> count."""
    return Counter((labels[r.domain].tier, r.tier) for r in ok_runs(runs, variant))


def stability(runs: list[Run], variant: str) -> dict[str, float | None]:
    """Per field (and tier): share of companies whose value is the same in every sample.
    Only companies with 2+ successful samples count."""
    by_company: dict[str, list[Run]] = defaultdict(list)
    for r in ok_runs(runs, variant):
        by_company[r.domain].append(r)
    multi = [rs for rs in by_company.values() if len(rs) > 1]
    out: dict[str, float | None] = {}
    for f in (*EVIDENCE_FIELDS, "tier"):
        same = sum(len({(r.tier if f == "tier" else normalize(r.values.get(f) or "")) for r in rs}) == 1 for rs in multi)
        out[f] = _ratio(same, len(multi))
    return out


def drop_stats(runs: list[Run], variant: str) -> dict:
    """Unsupported claims in the first answer, what repair recovered, what ended up dropped,
    and whether the dropped graded claims were in fact right or wrong."""
    rs = ok_runs(runs, variant)
    claims = sum(r.claims_first for r in rs)
    first = sum(len(r.first_dropped) for r in rs)
    final = sum(len(r.dropped) for r in rs)
    dropped_grades: Counter = Counter()
    for r in rs:
        for f, _ in r.dropped:
            if f in GRADED_FIELDS:
                dropped_grades[r.first_grades[f]] += 1
    return {
        "claims_first": claims,
        "first_dropped": first,
        "unsupported_rate": _ratio(first, claims),
        "repaired": sum(len(r.repaired) for r in rs),
        "final_dropped": final,
        "final_dropped_rate": _ratio(final, claims),
        "reasons": Counter(reason for r in rs for _, reason in r.first_dropped),
        "dropped_graded": dropped_grades,  # grade of the first-answer value of each dropped graded field
    }


def cost_time(runs: list[Run], variant: str) -> tuple[float, float, float]:
    """Mean cost (USD), mean and max LLM time (s) per company run."""
    rs = ok_runs(runs, variant)
    if not rs:
        return 0.0, 0.0, 0.0
    return sum(r.cost_usd for r in rs) / len(rs), sum(r.latency_s for r in rs) / len(rs), max(r.latency_s for r in rs)


# ------------------------------------------------------------------------------- draft ratings

RATING_COLUMNS = ("accuracy", "relevance", "tone")
CSV_COLUMNS = ("domain", "tier", "needs_review", "fact_used", "subject", "body", *RATING_COLUMNS, "rater", "comment")


def merge_ratings(drafts: list[DraftSample], existing: list[dict], limit: int = 15) -> list[dict]:
    """Rows for results/draft_ratings.csv: the first `limit` drafts, keeping any ratings already
    given to the same draft (same domain, subject and body). Ratings are 1-3, filled by hand."""
    old = {(r["domain"], r["subject"], r["body"]): r for r in existing}
    rows = []
    for d in drafts:
        e = d.drafting.email if d.drafting else None
        if e is None:
            continue
        row = {
            "domain": d.domain, "tier": d.tier, "needs_review": "yes" if e.needs_review else "no",
            "fact_used": e.fact_used, "subject": e.subject, "body": e.body,
            **dict.fromkeys((*RATING_COLUMNS, "rater", "comment"), ""),
        }
        if prev := old.get((d.domain, e.subject, e.body)):
            row |= {k: prev.get(k, "") for k in (*RATING_COLUMNS, "rater", "comment")}
        rows.append(row)
    return rows[:limit]


def _rating(cell) -> int | None:
    """A hand-typed rating: 1, 2 or 3 (surrounding spaces allowed), else None."""
    text = str(cell or "").strip()
    return int(text) if text in ("1", "2", "3") else None


def rated_rows(rows: list[dict]) -> tuple[list[dict], int]:
    """(rows with a valid 1-3 rating in every column, number of rows with some invalid cell).
    Blank rows are simply not rated yet."""
    rated, invalid = [], 0
    for r in rows:
        cells = [str(r.get(c, "") or "").strip() for c in RATING_COLUMNS]
        if all(_rating(c) is not None for c in cells):
            rated.append(r)
        elif any(cells):
            invalid += 1
    return rated, invalid


def rating_means(rows: list[dict]) -> tuple[int, dict[str, float | None]]:
    """(number of fully rated drafts, mean per rating column over those)."""
    rated, _ = rated_rows(rows)
    means = {c: _ratio(sum(_rating(r[c]) for r in rated), len(rated)) for c in RATING_COLUMNS}
    return len(rated), means


# ------------------------------------------------------------------------------- report


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.0f}%"


def render_markdown(
    runs: list[Run], drafts: list[DraftSample], ratings: list[dict], labels: LabelSet, settings: Settings, samples: int,
    title: str = "Evaluation results",
) -> str:
    """results/eval.md: the main table first, then the detail behind each number."""
    by_domain = {l.domain: l for l in labels.companies}
    companies = sorted({r.domain for r in runs})
    L: list[str] = []
    L += [
        f"# {title}",
        "",
        f"{len(companies)} hand-labelled companies x {samples} samples, model `{settings.extract_model}` "
        f"(temperature {settings.extract_temperature}), pages fetched {labels.as_of.isoformat()}, "
        f"labels by {labels.labeled_by}. Generated by `python scripts/eval.py` from saved pages and "
        "recorded LLM answers, so it reproduces exactly (`--offline` needs no API key).",
        "",
        "Graded fields: " + ", ".join(f"`{f}`" for f in GRADED_FIELDS) + ". "
        "`one_liner`, `markets` and signals are free text: not graded, but counted in the unsupported-claim rate.",
        "",
        "## Main table",
        "",
        "| | Field accuracy | Wrong among values given | Correct unknown | Coverage | Unsupported claims (first answer) | Tier agreement | Cost / company | LLM time / company |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    names = {"verified": "**prospect-scout** (verify + repair)", "no_repair": "verify, no repair", "baseline": "baseline (one prompt, no quotes, no verify)"}
    for v in VARIANTS:
        fs = field_stats(runs, v)["all"]
        ds = drop_stats(runs, v)
        cost, t, _ = cost_time(runs, v)
        unsupported = "n/a (not checked)" if v == "baseline" else _pct(ds["unsupported_rate"])
        L.append(
            f"| {names[v]} | {_pct(fs.accuracy)} | {_pct(fs.wrong_rate)} | {_pct(fs.correct_unknown)} | "
            f"{_pct(fs.coverage)} | {unsupported} | {_pct(tier_agreement(runs, v, by_domain))} | ${cost:.4f} | {t:.1f} s |"
        )
    errors = [r for r in runs if r.error]
    L += [
        "",
        "- **Field accuracy**: value = label, among fields whose label is known (an unknown answer counts as not correct).",
        "- **Wrong among values given**: for the verified rows this is *wrong despite verified*: the quote was on the page, "
        "but the value is still wrong (or the label says the site doesn't say).",
        "- **Correct unknown**: the label is unknown and the agent said unknown.",
        "- **Coverage**: share of graded fields that got a value.",
        "- **Unsupported claims**: share of first-answer values (all fields and signals) whose quote failed verification.",
        "- **Tier agreement**: agent tier = my own A/B/C judgement. Cost and LLM time are means per company run "
        "(the verified row includes the repair call when there was one).",
    ]
    if errors:
        L.append(f"- {len(errors)} run(s) failed and are left out: " + ", ".join(f"{r.domain}/{r.variant}/{r.sample}: {r.error}" for r in errors[:5]))

    L += ["", "## Per field", "", "| Field | Variant | Accuracy | Wrong among given | Correct unknown | Coverage | n |", "|---|---|---|---|---|---|---|"]
    for f in GRADED_FIELDS:
        for v in VARIANTS:
            s = field_stats(runs, v)[f]
            L.append(f"| `{f}` | {v} | {_pct(s.accuracy)} | {_pct(s.wrong_rate)} | {_pct(s.correct_unknown)} | {_pct(s.coverage)} | {sum(s.counts.values())} |")

    L += ["", "## What verification did", ""]
    for v in ("verified", "no_repair"):
        ds = drop_stats(runs, v)
        dg = ds["dropped_graded"]
        L.append(
            f"- **{v}**: {ds['claims_first']} values in first answers, {ds['first_dropped']} failed verification "
            f"({_pct(ds['unsupported_rate'])}), {ds['repaired']} repaired, {ds['final_dropped']} dropped in the end "
            f"({_pct(ds['final_dropped_rate'])}). Of the dropped *graded* values, {dg['correct']} were in fact right "
            f"(a true fact lost), {dg['wrong'] + dg['claimed']} were wrong (an error caught)."
        )
    reasons = drop_stats(runs, "verified")["reasons"]
    L.append("- First-answer failure reasons: " + ", ".join(f"`{k}` {n}" for k, n in reasons.most_common()) + ".")
    split = [q for r in ok_runs(runs, "verified") for q in r.split_quotes]
    L.append(
        f"- {len(split)} kept values are proven by a quote shortened with \"...\" (every part on the page, in order, "
        f"each >= {MIN_SPLIT_PART} chars, within {MAX_SPLIT_SPAN} chars). Graded ones among those: "
        + (", ".join(f"{k} {n}" for k, n in Counter(q["grade"] for q in split if q["grade"]).most_common()) or "none") + "."
    )

    L += ["", "## Tier agreement", "", "Rows: my label. Columns: agent tier (pooled over samples).", ""]
    for v in ("verified", "baseline"):
        conf = tier_confusion(runs, v, by_domain)
        L += [f"**{v}**", "", "| label \\ agent | A | B | C |", "|---|---|---|---|"]
        for lt in "ABC":
            L.append(f"| {lt} | " + " | ".join(str(conf[(lt, at)]) for at in "ABC") + " |")
        L.append("")

    L += [f"## Stability over {samples} samples", "", "Share of companies whose value is identical in every sample.", "",
          "| Variant | " + " | ".join(f"`{f}`" for f in (*EVIDENCE_FIELDS, "tier")) + " |",
          "|---|" + "---|" * (len(EVIDENCE_FIELDS) + 1)]
    for v in VARIANTS:
        st = stability(runs, v)
        L.append(f"| {v} | " + " | ".join(_pct(st[f]) for f in (*EVIDENCE_FIELDS, "tier")) + " |")

    sigs = [s for r in ok_runs(runs, "verified") for s in r.signals]
    dated = [s for s in sigs if s["date"]]
    ambiguous = [s for s in sigs if not s["inside"] and s["before"] and s["after"] and s["before"] != s["after"]]
    one_side = [s for s in sigs if not s["inside"] and bool(s["before"]) != bool(s["after"])]
    L += [
        "", "## Signal dates", "",
        f"{len(sigs)} verified signals (all samples): {len(dated)} dated, {len(sigs) - len(dated)} undated. "
        f"{sum(bool(s['inside']) for s in sigs)} had a date inside the quote, {len(one_side)} a date on one side only, and "
        f"{len(ambiguous)} different dates on both sides (where \"closest wins\" can pick the wrong post).",
    ]

    n_rated, means = rating_means(ratings)
    rated, invalid = rated_rows(ratings)
    L += ["", "## Email drafts", ""]
    n_drafts = sum(1 for d in drafts if d.drafting and d.drafting.email)
    flagged = sum(1 for d in drafts if d.drafting and d.drafting.email and d.drafting.email.needs_review)
    L.append(f"{n_drafts} drafts from sample 0 (tier A/B only), {flagged} marked needs_review by the code checks.")
    if n_rated:
        raters = sorted({(r.get("rater") or "").strip() or "?" for r in rated})
        L.append(
            f"Hand ratings (1-3) of {n_rated} drafts in `results/draft_ratings.csv` by {', '.join(raters)}: "
            + ", ".join(f"{c} {means[c]:.2f}" for c in RATING_COLUMNS) + "."
        )
    else:
        L.append("Not rated yet: fill in `results/draft_ratings.csv` (1-3 per column) and run the eval again.")
    if invalid:
        L.append(f"{invalid} row(s) left out: every rating must be 1, 2 or 3.")

    L += ["", "## Per company (sample 0, verified)", "",
          "| Domain | Label tier | Agent tier (score) | Wrong or missed fields | Dropped |", "|---|---|---|---|---|"]
    for d in companies:
        r = next((x for x in runs if x.domain == d and x.variant == "verified" and x.sample == 0 and not x.error), None)
        if r is None:
            L.append(f"| {d} | {by_domain[d].tier} | error | | |")
            continue
        bad = [f"{f}={r.values[f]} ({g})" for f, g in r.grades.items() if g in ("wrong", "claimed", "missed")]
        L.append(f"| {d} | {by_domain[d].tier} | {r.tier} ({r.score}) | {', '.join(bad) or '–'} | {', '.join(f for f, _ in r.dropped) or '–'} |")
    return "\n".join(L) + "\n"


def prune_cache(cache_dir: Path = LLM_CACHE_DIR) -> list[Path]:
    """Delete recorded answers that no ReplayLLM used in this process (e.g. repair answers for
    fields a newer verifier no longer fails). Only call it after a full eval run."""
    stale = [p for p in cache_dir.glob("*.json") if p not in ReplayLLM.used]
    for p in stale:
        p.unlink()
    return stale


def runs_json(runs: list[Run]) -> list[dict]:
    """Every run, for results/eval_runs.json (what each number in eval.md is made of)."""
    return [vars(r) for r in sorted(runs, key=lambda r: (r.domain, r.variant, r.sample))]
