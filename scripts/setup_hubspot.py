"""Create the `prospect_scout` property group and the ps_* company properties in HubSpot.

    python scripts/setup_hubspot.py

Run once before `run.py --hubspot`. Safe to run again: existing properties are left alone or
brought up to date (labels, options). Needs HUBSPOT_TOKEN in .env, from a private app with the
scopes crm.objects.companies.read/write and crm.schemas.companies.read/write.
"""

import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # run without installing

from prospect_scout.config import Settings, get_settings  # noqa: E402
from prospect_scout.hubspot import HubSpotError, MissingTokenError, ensure_properties, make_hubspot  # noqa: E402


async def setup(settings: Settings) -> int:
    try:
        client = make_hubspot(settings)
    except MissingTokenError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        for action in await ensure_properties(client):
            print(action)
    except HubSpotError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    return 0


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(setup(get_settings()))


if __name__ == "__main__":
    raise SystemExit(main())
