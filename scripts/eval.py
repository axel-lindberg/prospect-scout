"""Evaluation CLI (PLAN.md §6).

    python scripts/eval.py --fetch             # fetch labelled domains without a fixture, save data/eval/pages/
    python scripts/eval.py                     # run the eval, record any LLM answer not yet recorded
    python scripts/eval.py --offline           # replay recorded answers only (no API key needed)
    python scripts/eval.py --samples 1 --only stripe.com
    python scripts/eval.py --offline --prune   # also delete recorded answers the eval no longer uses

Writes results/eval.md, results/eval_runs.json and results/draft_ratings.csv (hand ratings kept).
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
    CSV_COLUMNS, LLM_CACHE_DIR, PAGES_DIR, evaluate, fixture_path, load_labels, merge_ratings, render_markdown,
    prune_cache, runs_json, save_fixture,
)
from prospect_scout.fetch import fetch_domains  # noqa: E402
from prospect_scout.llm import MissingAPIKeyError, make_llm  # noqa: E402

RESULTS = ROOT / "results"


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


async def run_eval(args, settings) -> int:
    try:
        labels = load_labels()
        icp = load_icp()
    except (OSError, yaml.YAMLError, ValidationError) as e:
        print(f"error: bad labels or icp.yaml: {e}", file=sys.stderr)
        return 2
    if args.only:
        labels.companies = [c for c in labels.companies if c.domain in args.only]
    inner = None
    if not args.offline:
        try:
            inner = make_llm(settings)
        except MissingAPIKeyError:
            print("no OPENAI_API_KEY: replaying recorded answers only (like --offline)", file=sys.stderr)
    try:
        runs, drafts = await evaluate(labels, settings, icp, inner, samples=args.samples, with_drafts=not args.no_drafts)
    finally:
        if inner:
            await inner.aclose()
    RESULTS.mkdir(exist_ok=True)
    ratings_path = RESULTS / "draft_ratings.csv"
    ratings = read_ratings(ratings_path)
    if drafts:
        ratings = merge_ratings(drafts, ratings)
        write_ratings(ratings_path, ratings)
    (RESULTS / "eval.md").write_text(render_markdown(runs, drafts, ratings, labels, settings, args.samples), encoding="utf-8")
    (RESULTS / "eval_runs.json").write_text(json.dumps(runs_json(runs), indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    failed = [r for r in runs if r.error]
    print(f"{len(runs)} runs, {len(failed)} failed; wrote results/eval.md, results/eval_runs.json, results/draft_ratings.csv")
    if args.prune:
        if failed or args.only or args.no_drafts:
            print("not pruning: --prune needs a full run (no --only, no --no-drafts) with no failed runs", file=sys.stderr)
        else:
            print(f"pruned {len(prune_cache())} unused recorded answer(s) from {LLM_CACHE_DIR.relative_to(ROOT)}")
    for r in failed[:10]:
        print(f"  {r.domain} {r.variant} sample {r.sample}: {r.error}")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the evaluation set.")
    parser.add_argument("--fetch", action="store_true", help="fetch labelled domains that have no fixture yet")
    parser.add_argument("--offline", action="store_true", help="replay recorded LLM answers only; a missing one is an error")
    parser.add_argument("--samples", type=int, default=3, help="runs per company (default 3)")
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
            domains = [c.domain for c in load_labels().companies]
        except (OSError, yaml.YAMLError, ValidationError) as e:
            print(f"error: bad labels: {e}", file=sys.stderr)
            return 2
        return asyncio.run(fetch_fixtures(domains, settings))
    return asyncio.run(run_eval(args, settings))


if __name__ == "__main__":
    raise SystemExit(main())
