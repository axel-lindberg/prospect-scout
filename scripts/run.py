"""CLI: python scripts/run.py --fetch-only stripe.com klarna.com"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import get_settings  # noqa: E402
from prospect_scout.fetch import fetch_domains  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Research company domains.")
    parser.add_argument("domains", nargs="+", help="company domains, e.g. stripe.com")
    parser.add_argument("--fetch-only", action="store_true", help="only fetch pages and print what was found")
    args = parser.parse_args()

    if not args.fetch_only:
        print("Only --fetch-only is available so far (extraction arrives in M2).", file=sys.stderr)
        return 2

    results = asyncio.run(fetch_domains(args.domains, get_settings()))
    for r in results:
        print(f"\n{r.domain}  [{r.status}]" + (f"  {r.error}" if r.error else ""))
        for p in r.pages:
            print(f"  {p.url:<60} {p.chars:>6} chars  {'cache' if p.from_cache else 'net'}")
    return 0 if all(r.status == "ok" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
