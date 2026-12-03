"""Evaluation CLI (PLAN.md §6).

    python scripts/eval.py --fetch             # fetch labelled domains without a fixture, save data/eval/pages/
    python scripts/eval.py                     # run the eval, record any LLM answer not yet recorded
    python scripts/eval.py --offline           # replay recorded answers only (no API key needed)
    python scripts/eval.py --samples 1 --only stripe.com   # a partial run: writes to results/partial/ only
    python scripts/eval.py --offline --prune   # also delete recorded answers the eval no longer uses

    python scripts/eval.py --set holdout       # only the holdout set (smaller companies, never used for tuning)

Writes results/eval.md + eval_runs.json (main set), results/eval_holdout.md + eval_holdout_runs.json
and results/draft_ratings.csv (main set only; hand ratings kept).
"""

import argparse
import asyncio
import csv
import datetime as dt
import json
import logging
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import ROOT, get_settings, load_icp  # noqa: E402
from prospect_scout.evaluate import (  # noqa: E402
    CSV_COLUMNS, EVAL_SETS, LLM_CACHE_DIR, PAGES_DIR, evaluate, fixture_path, load_labels, merge_ratings, render_markdown,
    prune_cache, runs_json, save_fixture,
)
from prospect_scout.fetch import fetch_domains  # noqa: E402
from prospect_scout.llm import MissingAPIKeyError, make_llm  # noqa: E402

RESULTS = ROOT / "results"
DEFAULT_SAMPLES = 3  # what the committed results use


async def fetch_fixtures(domains: list[str], settings) -> int:
    """Fetch (respecting robots.txt, using the page cache) and save a fixture per domain."""
    missing = [d for d in domains if not fixture_path(d).exists()]
    if not missing:
        print("every labelled domain already has a fixture")
        return 0
    bad = 0
    for r in await fetch_domains(missing, settings):
        chars = sum(p.chars for p in r.pages)
        if r.status != "ok" or chars < 200:
            print(f"{r.domain:<20} {r.status}, {chars} chars: not saved ({r.error or 'too little text'})")
            bad += 1
            continue
        path = save_fixture(r, dt.date.today())
        print(f"{r.domain:<20} {len(r.pages)} page(s), {chars:,} chars -> {path.relative_to(ROOT)}")
    return 1 if bad else 0


def read_ratings(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_ratings(path: Path, rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        w.writerows(rows)


TITLES = {"main": "Evaluation results", "holdout": "Evaluation results: holdout set (smaller companies, not used for tuning)"}


def partial_reasons(name: str, args, runs: list, drafts: list) -> list[str]:
    """Why this run must not overwrite the committed results and ratings (empty = it may)."""
    reasons = []
    if args.only:
        reasons.append("--only")
    if args.samples != DEFAULT_SAMPLES:
        reasons.append(f"--samples {args.samples}")
    if name == "main" and args.no_drafts:
        reasons.append("--no-drafts")
    if any(r.error for r in runs):
        reasons.append("failed runs")
    if any(d.error for d in drafts):
        reasons.append("failed drafts")
    return reasons


async def run_set(name: str, args, settings, icp, inner) -> tuple[list, list]:
    """Run one labelled set and write its report. Drafts (for hand ratings) only for the main set.
    Returns (runs, drafts)."""
    labels_path, stem = EVAL_SETS[name]
    labels = load_labels(labels_path)
    if args.only:
        labels.companies = [c for c in labels.companies if c.domain in args.only]
    with_drafts = name == "main" and not args.no_drafts
    runs, drafts = await evaluate(labels, settings, icp, inner, samples=args.samples, with_drafts=with_drafts)
    # A partial or failed run must not overwrite the committed results, nor the hand ratings.
    partial = partial_reasons(name, args, runs, drafts)
    out = RESULTS / "partial" if partial else RESULTS
    out.mkdir(parents=True, exist_ok=True)
    rel = out.relative_to(ROOT)
    written = [f"{rel}/{stem}.md", f"{rel}/{stem}_runs.json"]
    ratings: list[dict] = []
    if name == "main" and not partial:
        ratings_path = RESULTS / "draft_ratings.csv"
        ratings = read_ratings(ratings_path)
        if drafts:
            ratings = merge_ratings(drafts, ratings)
            write_ratings(ratings_path, ratings)
            written.append("results/draft_ratings.csv")
    md = render_markdown(runs, drafts, ratings, labels, settings, args.samples, TITLES[name])
    (out / f"{stem}.md").write_text(md, encoding="utf-8")
    (out / f"{stem}_runs.json").write_text(
        json.dumps(runs_json(runs), indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    failed = [r for r in runs if r.error]
    note = f" (partial: {', '.join(partial)}; committed results untouched)" if partial else ""
    print(f"{name}: {len(runs)} runs, {len(failed)} failed; wrote {', '.join(written)}{note}")
    for r in failed[:10]:
        print(f"  {r.domain} {r.variant} sample {r.sample}: {r.error}")
    for d in drafts:
        if d.error:
            print(f"  {d.domain} draft: {d.error}")
    return runs, drafts


async def run_eval(args, settings) -> int:
    names = list(EVAL_SETS) if args.set == "all" else [args.set]
    try:
        icp = load_icp()
        for n in names:
            load_labels(EVAL_SETS[n][0])  # fail on bad labels before spending tokens
    except (OSError, yaml.YAMLError, ValidationError) as e:
        print(f"error: bad labels or icp.yaml: {e}", file=sys.stderr)
        return 2
    inner = None
    if not args.offline:
        try:
            inner = make_llm(settings)
        except MissingAPIKeyError:
            print("no OPENAI_API_KEY: replaying recorded answers only (like --offline)", file=sys.stderr)
    try:
        runs, drafts = [], []
        for n in names:
            r, d = await run_set(n, args, settings, icp, inner)
            runs, drafts = runs + r, drafts + d
    finally:
        if inner:
            await inner.aclose()
    failed = any(r.error for r in runs) or any(d.error for d in drafts)
    if args.prune:
        if failed or args.only or args.no_drafts or args.set != "all" or args.samples != DEFAULT_SAMPLES:
            print(f"not pruning: --prune needs a full run of every set (--set all, --samples {DEFAULT_SAMPLES}, "
                  "no --only, no --no-drafts) with no failed runs", file=sys.stderr)
        else:
            print(f"pruned {len(prune_cache())} unused recorded answer(s) from {LLM_CACHE_DIR.relative_to(ROOT)}")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the evaluation set.")
    parser.add_argument("--fetch", action="store_true", help="fetch labelled domains that have no fixture yet")
    parser.add_argument("--set", choices=["all", *EVAL_SETS], default="all", help="which labelled set (default: all)")
    parser.add_argument("--offline", action="store_true", help="replay recorded LLM answers only; a missing one is an error")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES, help=f"runs per company (default {DEFAULT_SAMPLES})")
    parser.add_argument("--only", nargs="+", help="only these domains")
    parser.add_argument("--no-drafts", action="store_true", help="skip the email drafts")
    parser.add_argument("--prune", action="store_true", help="after a full run, delete recorded answers it did not use")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = get_settings()
    if args.fetch:
        try:
            domains = [c.domain for path, _ in EVAL_SETS.values() for c in load_labels(path).companies]
        except (OSError, yaml.YAMLError, ValidationError) as e:
            print(f"error: bad labels: {e}", file=sys.stderr)
            return 2
        return asyncio.run(fetch_fixtures(domains, settings))
    return asyncio.run(run_eval(args, settings))


if __name__ == "__main__":
    raise SystemExit(main())
