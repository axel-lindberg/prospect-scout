# prospect-scout: build plan

An outbound research agent. Give it company domains. It researches each company's website,
pulls out structured facts that each have a source, scores how well the company fits a
target customer profile, drafts a first email and logs everything in HubSpot. An
evaluation set measures how often it gets facts right and how often it makes things up.

Built as a work sample for Priceagent's *Agentic Growth Intern* role. The target-customer
profile is set up for a willingness-to-pay pricing SaaS, but it lives in a config file,
so the tool itself is generic.

---

## 1. Principles (read before writing code)

1. **Code decides, the LLM explains.** Fetching pages, checking facts, scoring fit,
   removing duplicates and writing to HubSpot are deterministic Python that has tests.
   The LLM does only what needs language: pulling facts out of text and writing the
   reason line and the email draft.
2. **No fact without proof.** Every extracted field includes the `source_url` and a `quote`
   from that page. A checker confirms every part of the quote against the fetched page text:
   excerpts may be joined with "...", spacing is ignored, and nothing else may differ. If the
   check fails, the field becomes `unknown` and the drop is logged. This is the main
   anti-hallucination feature, and the evaluation measures it. (Changed in M6 from "word for
   word" with the eval numbers: pricing facts sit in tables, and the LLM quotes their cells
   joined with "...". See NOTES.md.)
3. **Measure everything.** Every run logs tokens, cost, time and dropped fields. The
   evaluation runs on cached pages, so results can be reproduced.
4. **Never send anything.** Email drafts are saved as HubSpot notes, not sent.
5. **Tests without network or keys.** Use fake LLM and HubSpot clients and saved HTML
   fixtures (the same approach as scout-iq).

## 2. Stack

| Part | Choice |
|---|---|
| Language | Python 3.11+ |
| LLM | OpenAI API, structured outputs with Pydantic models (`client.responses.parse(..., text_format=Model)` or `client.chat.completions.parse(..., response_format=Model)`). The model names are set in config: a cheap "mini" model for extraction, optionally a stronger one for writing emails |
| Fetching | `httpx` (async), checks `robots.txt`, user agent `prospect-scout (+github link)` |
| HTML → text | `trafilatura`, with `BeautifulSoup` as a fallback |
| Schemas | Pydantic v2 |
| API | FastAPI |
| Storage | SQLite: page cache, runs and results |
| CRM | HubSpot free CRM, CRM v3 REST API, private app token |
| Orchestration | Make: Google Sheets → HTTP request → (your API) → Slack |
| Notifications | Slack incoming webhook (posted by your backend when a run finishes) |
| Tests | pytest |

## 3. Repo layout

```
prospect-scout/
  src/prospect_scout/
    config.py          settings from .env + icp.yaml
    schemas.py         Pydantic models (section 4)
    fetch.py           fetch homepage, find pricing/about pages, cache, robots.txt
    extract.py         LLM extraction -> CompanyProfile with an Evidence per field
    verify.py          quote-in-page check, drops unsupported fields
    score.py           deterministic fit score from icp.yaml
    draft.py           LLM: fit reason line + email draft from verified facts only
    hubspot.py         upsert company, custom properties, note with draft
    slack.py           post run summary
    pipeline.py        run one domain end to end, record cost/latency
    api.py             FastAPI app
    llm.py             thin provider-agnostic wrapper: parse(prompt, schema) -> model + usage.
                       Uses OpenAI now; Claude/Gemini can be added behind the same interface.
                       Easy to fake in tests.
  scripts/
    run.py             CLI: python scripts/run.py stripe.com klarna.com
    setup_hubspot.py   create custom company properties (run once)
    eval.py            run the evaluation set, write results/eval.md
  config/icp.yaml      target-customer rules and weights
  data/eval/labels.yaml  hand-labelled companies
  data/cache/          cached page text (gitignored except eval fixtures)
  tests/
  results/
  README.md  .env.example  requirements.txt
```

## 4. Data model (`schemas.py`)

```python
class Evidence(BaseModel):
    value: str | None          # None = unknown
    source_url: str | None
    quote: str | None          # from the page: one span, or excerpts joined with "...", <= 300 chars

class PricingModel(StrEnum):
    tiered_subscription, per_seat, usage_based, contact_sales,
    freemium, one_time, unknown

class CustomerType(StrEnum):
    b2b, b2c, both, unknown

class Signal(BaseModel):       # pricing-related signals worth mentioning in outreach
    kind: Literal["pricing_change", "new_product", "expansion", "funding", "hiring_pricing_role", "other"]
    evidence: Evidence

class CompanyProfile(BaseModel):
    domain: str
    name: Evidence
    one_liner: Evidence        # what they sell, in one sentence
    customer_type: Evidence    # value is a CustomerType
    is_software: Evidence      # "yes"/"no"
    pricing_model: Evidence    # value is a PricingModel
    public_pricing: Evidence   # "yes"/"no": prices visible on the site
    markets: Evidence          # e.g. "Nordics", "global"
    signals: list[Signal]
    pages_used: list[str]

class FitResult(BaseModel):
    score: int                 # 0-100
    tier: Literal["A", "B", "C"]
    reasons: list[str]         # from rules, e.g. "+20 B2B", "-30 B2C"
    confidence: Literal["high", "medium", "low"]   # based on how many fields are known

class RunResult(BaseModel):
    profile: CompanyProfile
    fit: FitResult
    reason_line: str
    email_draft: EmailDraft    # subject, body, fact_used (must match a verified field)
    dropped_fields: list[str]
    cost_usd: float
    latency_s: float
    hubspot_company_id: str | None
```

## 5. Pipeline

### 5.1 Fetch (`fetch.py`)
- Normalise the domain (lowercase, remove scheme and `www.`).
- Check `robots.txt`. If fetching is not allowed, stop with status `blocked`.
- Fetch the homepage. Find candidate pages from links, matching the link text or path
  against: `pricing, prices, plans, priser, pris, about, om-oss, company, news, press, blog`.
- Fetch at most **4 pages** in total. Timeout 10 s each. Cut each page's text to about 15k chars.
- Cache `(url, fetched_at, text)` in SQLite. Use the cache when it's younger than 7 days.

### 5.2 Extract (`extract.py`)
- One LLM call per company with all page texts, each marked with its URL.
- Use OpenAI structured outputs with `CompanyProfile` as the schema. Strict mode
  needs every field to be required: write optional values as `str | None` with no
  defaults, and keep enums as `StrEnum`.
- Record `usage` (input/output tokens) on every call. Set the cost per token in config.
- System prompt rules: use only the provided pages; every non-null value needs a
  word-for-word quote and its URL; use `null`/`unknown` instead of guessing.

### 5.3 Verify (`verify.py`), deterministic
- For each Evidence: normalise whitespace and case, then check that `quote` appears in
  the cached text of `source_url`. Since M6: excerpts joined with "..." (each >= 12 chars,
  in page order, within 1,500 chars) pass, and spacing is ignored.
- If it fails, set `value=None` and add the field to `dropped_fields`.
- Check that enum values are valid.
- Unit tests with hand-made pages: a real quote passes, a paraphrased quote fails, a wrong URL fails.

### 5.4 Score (`score.py`), deterministic
Weights live in `config/icp.yaml`, for example:
```yaml
rules:
  customer_type: {b2b: 25, both: 10, b2c: -30}
  is_software:   {yes: 20, no: -20}
  pricing_model: {tiered_subscription: 15, per_seat: 15, usage_based: 10, contact_sales: 15, freemium: 5}
  public_pricing: {yes: 5}
  signal:        {pricing_change: 20, new_product: 10, expansion: 10, funding: 10}
base: 30
tiers: {A: 70, B: 45}
```
- Each rule that fires adds a reason string. Limit the score to 0–100.
- Confidence: high if 5 or more of the 6 core fields are known, medium if 3–4, otherwise low.

### 5.5 Draft (`draft.py`)
- Input: only the **verified** profile + fit reasons + a short description of the sender (from config).
- Output: `reason_line` (one sentence, for the sales rep) and `EmailDraft` (subject of at
  most 8 words, body of at most 90 words, no made-up numbers, one concrete fact).
- `fact_used` must match the value of a verified field. Check this in code. If it fails,
  try again once, then mark the draft `needs_review`.
- Skip the draft for tier C.

### 5.6 HubSpot (`hubspot.py`)
- Auth: a private app token in `.env`. When you create the app, give it the scopes for
  reading and writing companies and company properties, plus what notes need. Check
  HubSpot's current docs for the exact scope names.
- `setup_hubspot.py`, run once: create a property group `prospect_scout` and these company
  properties: `ps_fit_score` (number), `ps_tier` (enumeration A/B/C),
  `ps_pricing_model` (enumeration), `ps_reason` (text), `ps_last_run` (datetime).
- Upsert: search companies by `domain` (CRM search endpoint, `EQ` filter). Update if found,
  otherwise create. **Never create duplicates.**
- Create a note with the email draft + sources and attach it to the company.
- Retry on 429/5xx with backoff. Log the request id.

### 5.7 API + Make + Slack
- `POST /runs` body `{"domains": [...]}`, header `X-Webhook-Secret` → returns `202 {run_id}`
  right away and processes in a background task.
- `GET /runs/{run_id}` → status + results.
- When the run is done, the backend posts to Slack: one line per company with tier,
  score, reason line and a HubSpot link.
- Make scenario: **Google Sheets: Watch new rows** → **HTTP: Make a request**
  (POST `/runs` with the secret). Expose the local API with `cloudflared`/`ngrok` for
  the demo, or deploy on Render/Fly.
- Export the Make scenario blueprint to `make/scenario.json` and add a screenshot to the README.

## 6. Evaluation (`scripts/eval.py`)

- `data/eval/labels.yaml`: **25–30 companies** that you labelled by hand: a mix of good
  fits (B2B SaaS), clear non-fits (B2C shops, consultancies) and edge cases. Fill in
  every core field, using `unknown` when the site really doesn't say.
- Save their page text as fixtures so the evaluation can run again without the network.
- Metrics, per field and overall:
  - **Field accuracy**: extracted value = label (known fields only).
  - **Unsupported-claim rate**: share of fields whose quote failed verification (and were dropped).
  - **Wrong despite verified**: verified fields that are still wrong. This is the dangerous kind.
  - **Correct-unknown rate**: the label is unknown and the agent said unknown.
  - **Tier agreement**: agent tier vs. your own A/B/C judgement.
  - **Cost and time per company.**
- Email quality: rate 15 drafts 1–3 by hand (`results/draft_ratings.csv`) for
  accuracy, relevance and tone. Report the average. Keep it simple.
- Compare against a baseline: one prompt with no verification and no fixed schema. That
  shows what the verify step is worth in numbers.
- Output: `results/eval.md` with a table. Copy the main table into the README.

## 7. Milestones (do them in order, one per Claude Code session)

| # | Deliverable | Done when |
|---|---|---|
| M1 | Skeleton, config, schemas, `fetch.py` with cache + robots | `run.py --fetch-only stripe.com` prints the pages found; tests pass |
| M2 | `extract.py` + `verify.py` | CLI prints a verified profile; tests for the verifier with fixtures |
| M3 | `score.py` + `icp.yaml` | Deterministic tests for each rule; CLI prints tier + reasons |
| M4 | `draft.py` with the fact check | Drafts only use verified facts; test with a fake LLM |
| M5 | `hubspot.py` + `setup_hubspot.py` | Running twice on the same domain leaves **one** company in HubSpot with a note |
| M6 | Evaluation set + `eval.py` + baseline | `results/eval.md` exists with real numbers |
| M7 | FastAPI + Slack + Make scenario | Adding a row in the Sheet → Slack message → HubSpot record |
| M8 | README, screenshots, 2-min screen recording | Someone new understands it in 60 seconds |

**Minimum to apply with:** M1–M5 + a small M6 (about 15 companies).

## 8. README outline (write last)
1. One sentence on what it does + the demo GIF/video
2. Results table from the evaluation
3. How it works (mermaid diagram: Sheet → Make → API → fetch → extract → verify → score → draft → HubSpot → Slack)
4. Design choices: code decides, LLM explains; no fact without proof
5. Things that went wrong (keep a running list while you build)
6. Limitations and next steps (Apollo for finding contacts, testing different messages, reply tracking)
7. Run it

## 9. Rules
- Don't scrape LinkedIn or anything behind a login. Use public company websites only.
- Never send emails. Drafts only.
- Keep secrets in `.env`, and commit only `.env.example`.
- Keep a `NOTES.md` log of failures and fixes as you go. It becomes the README's "things that went wrong".
