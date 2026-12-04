# prospect-scout

**Give it a company domain. It reads the company's public website, pulls out facts that each
come with a quote from the page, scores how well the company fits your target customer
profile, drafts a first email (never sent) and logs it all in HubSpot.**

Any fact whose quote can't be found on the fetched page is thrown away, not guessed.
An evaluation set of 47 hand-labelled companies measures how often that keeps it right.

<!-- DEMO VIDEO: link the 2-minute recording here -->

```
$ python scripts/run.py linear.app
linear.app  [ok]  4 page(s)
  pricing_model   per_seat
                    "Basic $10 per user/month ... Business $16 per user/month ... Enterprise Custom…"  https://linear.app/pricing
  public_pricing  yes
                    "Basic $10 per user/month ... Business $16 per user/month"  https://linear.app/pricing
  ...
  fit             tier A, score 95/100, high confidence
  reasons         +30 base, +25 customer_type=b2b, +20 is_software=yes, +15 pricing_model=per_seat,
                  +5 public_pricing=yes, +0 signal new_product (no date found)
  draft           passed checks
                  Subject: question about your per-seat pricing
                  Hi, I noticed Linear uses a per-seat pricing model for your product development
                  system. We help B2B software companies test and set prices based on customer
                  willingness to pay. Would you be interested in a quick chat about how data could
                  support your pricing decisions?
  usage           gpt-4.1-mini, 1 call(s): 3,887 in / 474 out tokens, $0.0023, 13.0 s
```

In production it runs from a Google Sheet: add a domain in a new row, and after Make's next
check of the sheet there's a Slack line with the tier and a HubSpot company with the draft
as a note.

![Make scenario: Google Sheets Watch New Rows → HTTP POST /runs](make/scenario.png)

<!-- SCREENSHOTS: Slack summary line, HubSpot company + note -->

Built as a work sample for Priceagent's *Agentic Growth Intern* role. The profile in
[`config/icp.yaml`](config/icp.yaml) targets B2B software companies, for a willingness-to-pay
pricing tool, but it's a config file: the tool itself is generic.

## Results

Two hand-labelled sets, each company run 3 times, `gpt-4.1-mini`. **Main**: 30 companies
(18 B2B SaaS, 4 edge cases, 8 shops, brands and consultancies). **Holdout**: 17 smaller
companies, labelled and committed before any LLM ran on them, not used for tuning. Full reports:
[`results/eval.md`](results/eval.md), [`results/eval_holdout.md`](results/eval_holdout.md).

| | Field accuracy | Wrong among values given | Says "unknown" when the site doesn't say | Tier agreement | Cost / company |
|---|---|---|---|---|---|
| **prospect-scout**, main | 83% | **7%** | **67%** | 94% | $0.0038 |
| **prospect-scout**, holdout | 76% | **9%** | **37%** | 88% | $0.0038 |
| baseline, main | **94%** | 18% | 0% | 97% | $0.0016 |
| baseline, holdout | **92%** | 18% | 0% | 100% | $0.0014 |

The baseline is one prompt over the same pages: plain answers, no quotes, no checks.

**What this says, honestly.** The baseline gets more fields right, because it answers
everything and most facts on these sites are easy. But when it answers it is wrong about
twice as often, it never once says "unknown", and none of its answers can be checked. On
Spotify's fetched page, a list of song titles, it filled every field from memory and put
Spotify in tier A in all 3 runs. prospect-scout gave B, B and C. For outbound, a wrong "B2B
software" puts a bad prospect in front of a rep; an "unknown" only lowers confidence.
The cost of the checks is lost true facts: about 2 for every error caught, mostly pricing
facts with no quotable proof. Pricing is the weakest field (38–39% on the holdout).

Caveats: the labels are a first pass written by Claude from the saved page text, not yet
reviewed by a person. The 20 email drafts in [`results/draft_ratings.csv`](results/draft_ratings.csv)
are not rated yet.

`python scripts/eval.py --offline` rebuilds both reports from saved pages and recorded
LLM answers, with no API key, in about 2 seconds.

## How it works

```mermaid
flowchart LR
    Sheet[Google Sheet<br/>new row] --> Make --> API["API<br/>POST /runs"]
    CLI[scripts/run.py] --> Fetch
    API --> Fetch
    subgraph pipeline [one domain]
        Fetch["fetch<br/>robots.txt, ≤ 4 pages"] --> Extract["extract<br/>LLM: value + quote + URL"]
        Extract --> Verify["verify<br/>quote on the page?"]
        Verify -- failed --> Repair["repair<br/>LLM, once"] --> Verify
        Verify --> Score["score<br/>icp.yaml rules"]
        Score --> Draft["draft<br/>LLM: reason + email"]
        Draft --> Check["check draft<br/>facts, numbers, length"]
    end
    Check --> HubSpot["HubSpot<br/>company + note"]
    Check --> Slack
```

Only the three boxes marked LLM call a model. Everything else is plain Python with tests.

| Step | File | What happens |
|---|---|---|
| fetch | [`fetch.py`](src/prospect_scout/fetch.py) | Homepage plus up to 3 pricing/about/news pages found by link text. Checks robots.txt, caches page text in SQLite for 7 days. |
| extract | [`extract.py`](src/prospect_scout/extract.py) | One structured-output call. Every field (name, what they sell, B2B/B2C, software?, pricing model, public prices?, markets, signals) carries a `source_url` and a `quote`. |
| verify | [`verify.py`](src/prospect_scout/verify.py) | Finds every part of each quote on that page. Fails → the field becomes unknown, the drop is logged with a reason, and the LLM gets one chance to give a real quote (but not to change its answer). A few checks of meaning too: the name must be in its quote, `public_pricing=yes` needs a price in the quote. Signals get a date found by code on the page. |
| score | [`score.py`](src/prospect_scout/score.py) | Adds up weights from [`icp.yaml`](config/icp.yaml). Each point is a reason (`+25 customer_type=b2b`). Only signals dated within 365 days count. |
| draft | [`draft.py`](src/prospect_scout/draft.py) | The LLM sees only verified facts, never the pages. Code checks that the cited fact is a verified value, that every number in the email appears in a verified fact or the sender text, and the length limits. One retry, then `needs_review`. Tier C gets no email. |
| HubSpot | [`hubspot.py`](src/prospect_scout/hubspot.py) | Upserts the company by domain (never a duplicate) with `ps_*` fit properties, and adds a note: the draft, every fact with its quote and link, what's unknown, the cost. |
| API, Slack | [`api.py`](src/prospect_scout/api.py), [`slack.py`](src/prospect_scout/slack.py) | `POST /runs` answers `202` and works in the background, one run at a time; Slack gets one line per company. Make setup: [`make/README.md`](make/README.md). |

## Design choices

- **Code decides, the LLM explains.** Fetching, checking facts, scoring, dedup and CRM writes
  are deterministic and tested (366 tests, offline, no keys). The LLM only reads pages and
  writes the reason line and the email. A score you can read line by line is easier to trust
  and to tune than one an LLM made up.
- **No fact without proof.** A value without a quote that is actually on the page is worth
  less than "unknown": a rep can't check it, and it's exactly where models fill in from
  memory. The quote can be several excerpts joined with "..." (pricing tables need that),
  but every character of each excerpt has to be on the page.
- **Measure everything.** Every run logs tokens, cost, time and every dropped field with a
  reason. The eval replays recorded LLM answers, because temperature 0 is not deterministic.
- **Never send anything.** Drafts go to HubSpot as notes for a person to read and send.

## Things that went wrong

The full log, milestone by milestone, is in [`NOTES.md`](NOTES.md). The ones that taught the most:

- **The model stitches quotes.** In the first real run it joined a blog heading to the text
  under it and skipped the date line between, or joined table cells with "...". The fact was
  usually true; the quote wasn't on the page. A prompt rule didn't stop it. The eval then
  showed the strict check was losing true pricing facts in every run, so quotes made of
  excerpts are now accepted, with limits picked from the numbers (each part ≥ 12 characters,
  in page order, within 1,500 characters).
- **A real quote isn't always proof.** Klarna's `name` was "verified" by a slogan that is on
  the page but doesn't contain "Klarna". Now the name must appear in its own quote.
- **The repair step let the model change its answer to pass.** Stripe's `public_pricing=yes`
  failed the price check; the repair answered `no` with a quote that had no price in it,
  which "passed". A repair may now fix the proof, not change a category or yes/no answer.
- **Temperature 0 isn't deterministic.** With the first prompt, Klarna came out tier C, B and A
  in three runs on the same page, swinging on whether it sells to consumers, businesses or both.
  The eval now records every LLM answer and replays it. A tighter definition of "both" made
  Klarna stable, but one ambiguous field can still flip a tier (see below).
- **The eval found a bug the tests didn't.** The fetcher treated `www.pleo.io` and `pleo.io`
  as one site; the verifier didn't, so 27 correct facts were dropped for an "unknown URL".
- **My theory about the baseline was wrong.** I expected it to win only on famous companies
  it remembers, so I built a holdout set of smaller ones. It scored 92% there too.
- **HubSpot search can't prevent duplicates on its own.** Its index can lag behind writes, so a
  quick second run may not find the company it just created. The domain → id mapping is also
  kept locally, and creates are retried only on 429, since a timeout may come after the
  company was made.
- **Checking numbers is harder than it looks.** The first number check joined digits, so "$3"
  passed for a "$0.03" price and "29%" for "2.9%". Numbers are now parsed to values,
  including "1 000", "1,05" and "$.50".
- **Websites lie about being there.** `cygni.se` redirects to `accenture.com`, and the fetcher
  followed it. `duolingo.com` returned "ok" with 8 characters of text. Both still open.

## Limitations and next steps

- **Less accurate than the plain baseline** on these sets (above). The trade is accuracy for
  answers you can check and an honest "unknown". Whether that trade holds up has to be
  measured on the long tail of small companies outbound actually targets.
- **Pricing is the weak spot.** Prices often show only through JavaScript, or sit in table
  cells too short to quote. Next: a deterministic check that a `contact_sales` quote talks about
  price, and shorter allowed excerpts, both measured on a *new* holdout set.
- **Signals rarely count.** Only 5 of 42 verified signals had a date the code could find
  (blogs often put dates where HTML-to-text drops them), so drafts mostly cite the pricing
  model and read generic.
- **Tier can flip between runs** on one ambiguous field. Next: extract twice and treat a field
  the two runs disagree on as unknown (2× extraction cost).
- **Fetching:** JavaScript-only sites and cross-site redirects should be errors; sites serve a
  local version (these were fetched from Sweden); no headless browser.
- **Labels and draft ratings need a person.** The labels are Claude's first pass and the
  drafts are unrated.
- **Next steps for outbound:** find the right contact (e.g. Apollo), test different messages
  against each other, and track replies back into the score weights.

## Run it

Python 3.11+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # fill in OPENAI_API_KEY; the rest is optional

pytest                          # offline, no keys needed

python scripts/run.py --fetch-only stripe.com   # fetch only, no key needed
python scripts/run.py stripe.com linear.app     # full pipeline (--json, -v, --no-draft)

python scripts/setup_hubspot.py                 # once, needs HUBSPOT_TOKEN
python scripts/run.py --hubspot stripe.com      # ... and upsert to HubSpot

python scripts/eval.py --offline                # rebuild results/ from recordings, no key

uvicorn prospect_scout.api:create_app --factory --port 8000   # API; Make setup in make/README.md
```

Settings, models and prices per token are in [`.env.example`](.env.example). Missing keys
never crash anything: without `HUBSPOT_TOKEN` HubSpot is skipped, without `SLACK_WEBHOOK_URL`
Slack is, and without `WEBHOOK_SECRET` the API refuses runs.
