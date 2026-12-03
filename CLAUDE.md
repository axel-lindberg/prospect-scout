# prospect-scout

An outbound research agent: give it company domains, and it researches each public website,
extracts facts that each carry a source quote, scores fit against a config-defined ICP,
drafts a first email (never sent), and logs everything to HubSpot. An eval set measures accuracy and hallucination.

## Principles (from PLAN.md §1, non-negotiable)

1. **Code decides, the LLM explains.** Fetching, fact checking, scoring, dedup and HubSpot
   writes are deterministic, tested Python. The LLM only extracts facts from text and writes
   the reason line and the email draft.
2. **No fact without proof.** Every extracted field has a `source_url` and a `quote` from
   that page. Code checks every part of the quote against the fetched page text: excerpts
   may be joined with "...", spacing is ignored, and nothing else may differ. If the check
   fails, the field becomes unknown and the drop is logged.
3. **Measure everything.** Every run logs tokens, cost, time and dropped fields. The eval
   runs on cached pages so results are reproducible.
4. **Never send anything.** Email drafts are saved as HubSpot notes, never sent.
5. **Tests without network or keys.** Fake LLM/HubSpot clients, saved HTML fixtures,
   `httpx.MockTransport` for HTTP. `pytest` must pass offline with no `.env`.

## Stack

- Python 3.11+, Pydantic v2, async `httpx`, `trafilatura` (+ BeautifulSoup fallback), SQLite, pytest.
- LLM: OpenAI API with Pydantic structured outputs, always called through `llm.py`, a thin
  provider-agnostic wrapper (`parse(prompt, schema) -> model + usage`). No other module
  imports `openai` directly. Schemas must be strict-mode compatible: every field required,
  optional values as `X | None` with no defaults, enums as `StrEnum`.
- Later milestones: FastAPI, HubSpot CRM v3 REST, Slack incoming webhook, Make.
- Secrets live in `.env` (only `.env.example` is committed). Missing keys for later
  milestones must never crash the app.

## Commands

```bash
# setup
# needs the venv module (Debian/Ubuntu: sudo apt install python3.X-venv)
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # then fill in OPENAI_API_KEY

# run
python scripts/run.py --fetch-only stripe.com klarna.com   # fetch only, no key needed
python scripts/run.py stripe.com                          # fetch -> extract -> verify -> score -> draft (add --json, -v, --no-draft)
python scripts/setup_hubspot.py                          # once: create ps_* company properties (needs HUBSPOT_TOKEN)
python scripts/run.py --hubspot stripe.com                # ... -> upsert company + note in HubSpot
python scripts/eval.py --offline                         # rebuild results/eval*.md from saved pages + recorded LLM answers
python scripts/eval.py --set holdout                     # only the holdout set (labelled before any run; never tune on it)
python scripts/eval.py                                   # same, recording any answer not yet recorded (needs key)
python scripts/eval.py --fetch                           # save page fixtures for new labelled domains
uvicorn prospect_scout.api:create_app --factory --port 8000  # API: POST /runs, GET /runs/{id} (needs WEBHOOK_SECRET); Make setup in make/README.md

# test (offline)
pytest
```

## Working rules

- We work **one milestone at a time**. The milestone table in PLAN.md §7 is the source of
  truth for scope; don't build anything from a later milestone early.
- Keep code simple and readable: type hints, short docstrings, no extra libraries beyond need.
- Log problems and fixes in `NOTES.md` as you go (it becomes the README's "things that went wrong").
- Public company websites only; respect `robots.txt`; no LinkedIn, nothing behind a login.

## Git and GitHub

- Remote: `origin` = `git@github.com:axel-lindberg/prospect-scout.git`; `main` is the default branch.
- **Start every milestone on a new branch** from an up-to-date `main`, named
  `m<N>-<short-topic>` (e.g. `m1-skeleton-fetch`, `m2-extract-verify`).
- **Commit and push only at important marks**: a working, tested piece that stands on its own
  (e.g. a new module with its tests, the milestone's "done when", a review's fixes), not after
  every small step: `git push -u origin <branch>`. Run `pytest` before each commit.
- **Never merge** a milestone branch into `main` (no `git merge`, no merging PRs); the user
  reviews and merges.
- Never commit `.env`, `.venv/`, `data/cache/` or the SQLite database.
- Commit messages: short imperative subject, `M<N>:` prefix, blank line, then these trailers:

  ```
  Co-authored-by: Axel Lindberg <axelahus@gmail.com>
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  ```
