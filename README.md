# prospect-scout

Give it a company domain. It reads the public website, extracts facts that each carry a quote
from the page, scores fit against a target-customer profile, drafts a first email (never sent)
and logs it all in HubSpot. **A fact whose quote isn't on the page is dropped, not guessed.**

```
$ python scripts/run.py linear.app
  pricing_model   per_seat
                    "Basic $10 per user/month ... Business $16 per user/month ..."  https://linear.app/pricing
  fit             tier A, score 95/100, high confidence
  reasons         +30 base, +25 customer_type=b2b, +20 is_software=yes, +15 pricing_model=per_seat, ...
  draft           Subject: question about your per-seat pricing
                  Hi, I noticed Linear uses a per-seat pricing model for your product development
                  system. We help B2B software companies test and set prices based on customer
                  willingness to pay. Would you be interested in a quick chat ...?
  usage           gpt-4.1-mini, $0.0023, 13.0 s
```

It also runs from a Google Sheet: a new row → Make → the API → a HubSpot company with the draft
as a note, plus a line in Slack ([setup](make/README.md)).

<!-- SCREENSHOTS: Slack summary line, HubSpot company + note -->

## Results

47 hand-labelled companies, each run 3 times with `gpt-4.1-mini`. The holdout set (17 smaller
companies) was labelled before any run and not used for tuning. The baseline is one prompt over
the same pages, with no quotes and no checks. Details: [`results/eval.md`](results/eval.md),
[`results/eval_holdout.md`](results/eval_holdout.md).

| | Field accuracy | Wrong when it answers | Says "unknown" when the site doesn't say | Tier agreement | Cost / company |
|---|---|---|---|---|---|
| prospect-scout (main / holdout) | 83% / 76% | **7% / 9%** | **67% / 37%** | 94% / 88% | $0.004 |
| baseline (main / holdout) | **94% / 92%** | 18% / 18% | 0% / 0% | 97% / 100% | $0.002 |

The baseline gets more fields right because it always answers. But it is wrong more than twice as often
when it does, it never says "unknown", and its answers can't be checked: on Spotify's page (a
list of song titles) it rated Spotify tier A from memory. The price of the checks is lost true
facts, mostly about pricing. The labels are a first pass by Claude and still need a human review.

## How it works

```mermaid
flowchart LR
    Sheet[Google Sheet] --> Make --> API["API"] --> Fetch
    CLI[run.py] --> Fetch
    Fetch["fetch ≤ 4 pages"] --> Extract["extract (LLM):<br/>value + quote + URL"]
    Extract --> Verify["verify:<br/>quote on page?"]
    Verify --> Score["score:<br/>icp.yaml rules"]
    Score --> Draft["draft (LLM):<br/>verified facts only"]
    Draft --> HubSpot["HubSpot<br/>company + note"]
    Draft --> Slack
```

- **Code decides, the LLM explains.** The LLM only extracts facts and writes the reason line and
  the email. Fetching, verifying, scoring ([`config/icp.yaml`](config/icp.yaml)), dedup and CRM
  writes are plain Python, covered by 366 offline tests.
- **No fact without proof.** Every part of a quote must be on the cited page. If not, the field
  becomes unknown, the drop is logged, and the LLM gets one retry to fix the proof (not the answer).
- **Drafts are checked too.** The cited fact must be verified, every number must come from a
  verified fact, and length limits apply. Nothing is ever sent.

## Things that went wrong

Full log in [`NOTES.md`](NOTES.md). The main ones:

- The model stitches quotes together from table cells and headings. Quotes made of excerpts
  joined with "..." are now accepted, with limits picked from the eval numbers.
- A real quote isn't always proof: Klarna's name was "verified" by a slogan without "Klarna" in it.
- The retry let the model flip its answer to pass the check. Now it may only fix the quote.
- Temperature 0 isn't deterministic, so the eval records and replays every LLM answer.
- HubSpot's search index lags behind writes, so search alone could create duplicates.

## Limitations

Less accurate than the baseline on these sets; pricing is the weakest field; few signals have a
date the code can find, so drafts are generic; JavaScript-only sites and cross-site redirects
aren't handled. Next: contact finding (e.g. Apollo), message testing, reply tracking.

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env                       # add OPENAI_API_KEY; the rest is optional
pytest                                     # offline, no keys
python scripts/run.py stripe.com           # add --hubspot after: python scripts/setup_hubspot.py
python scripts/eval.py --offline           # rebuild results/ from recorded answers, no key
```
