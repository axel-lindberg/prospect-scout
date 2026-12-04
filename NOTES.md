# NOTES: problems and fixes

A running log of what went wrong while building. It becomes the README's "things that went wrong".

## M1: skeleton + fetch

- **No pip/venv on the dev machine.** Python 3.14 is installed, but `ensurepip` is missing,
  so `python3 -m venv` fails. Fix: `sudo apt install python3.14-venv`.
- **Substring keyword matching gives false positives.** `pris` (Swedish for price) matches
  `enterprise`. Fix: split paths and link text into tokens and match whole tokens by
  prefix. Multi-word keywords like `om-oss` are matched as consecutive tokens, which covers
  both `/om-oss` and the link text "Om oss".
- **A cached homepage still needs its links.** §5.1 caches `(url, fetched_at, text)`, but
  once we have only the text, the candidate links are gone. Fix: store the homepage's
  candidate links in the cache row too (a `links` JSON column), so a fully cached run
  makes zero HTTP requests. It doesn't even fetch robots.txt.
- **Redirects.** `klarna.com` redirects to a localised `www.` URL. Fix: follow redirects
  and resolve links against the final URL, but treat `www.x` and `x` as the same site.
  Pages are keyed by the URL we requested, so later stages (verify) look up text with
  the same URL the LLM was shown.
- **robots.txt edge cases.** A 4xx means no robots.txt, so fetching is allowed. A 5xx
  means `blocked`, to be cautious. If the request fails at the network level, the domain
  gets status `error` instead, because the site is unreachable anyway. Subdomains (e.g.
  `docs.x.com`) are skipped, since they have their own robots.txt.
- **Real run, 2026-12-03:** `stripe.com` returned 4 pages (home, pricing, about, blog).
  `klarna.com` returned only the homepage. Klarna geo-redirects to `www.klarna.com/se/`,
  a Swedish consumer page, and none of its 78 links match the §5.1 keywords. The closest
  is `/se/vad-ar-klarna/` ("what is Klarna"). This is correct behaviour under the spec, but
  it means some companies will get thin evidence. Options for a later milestone: add
  Swedish keywords such as `vad-ar` and `foretag`, or look for a `/business` /
  `/international/` entry point. Not changed in M1, since the keyword list comes from PLAN.md.
- **Content depends on where you fetch from.** Both sites redirected to their Swedish
  (`/se/`) versions because the requests came from Sweden. Cached text, and so eval
  fixtures, will reflect that locale.
- **Harmless warning:** importing trafilatura triggers a urllib3 `DependencyWarning`
  about SOCKS support. Nothing in our code uses it.

## M2: extract + verify

- **The LLM never fills `domain` or `pages_used`.** The model gets an `ExtractedProfile`
  schema (`CompanyProfile` without those two fields), and code sets them. This leaves the
  model two fewer things to get wrong.
- **The verifier catches real hallucinations on the first real run.** On `stripe.com`
  (2026-12-03, gpt-4.1-mini) 2–6 fields per run were dropped. I checked all of them by hand:
  every one was a real `quote_not_found`, not a verifier bug. In almost every case the
  model *stitched* a quote together. It joined a blog heading to the paragraph under it
  and silently left out the date line in between, or joined pricing-table cells with
  "...". The fact was often true, but the quote wasn't word for word, so the field was
  dropped. The prompt now forbids joining and skipping lines, but the model still does it.
  Option for later (decide with eval numbers in M6): accept a quote split on "..." if every
  part is found in order on the same page, close together. This would recover true facts,
  but it relaxes the main guarantee, so I haven't done it.
- **A verified quote isn't always a supporting quote.** Klarna's `name` was "verified" with
  the quote "Vardagsappen för dina pengar", which is on the page but doesn't contain
  "Klarna". A prompt rule didn't fix it. Fix: a deterministic check that `name` must appear
  inside its own quote (`value_not_in_quote`). Other fields can't be checked like this
  (e.g. `customer_type=b2b` from a Swedish quote). That "wrong despite verified" risk is
  what the M6 eval measures.
- **Temperature 0 isn't deterministic.** The same cached input gave different drops
  across runs (2 vs. 6 on Stripe, and Klarna's name kept in one run, dropped in the
  next). `extract_temperature` is a setting (default 0; `none` for models that reject the
  parameter, since an empty env value crashed settings parsing). For the M6 eval this means
  cached pages aren't enough for reproducible numbers. Either cache the LLM output per
  fixture, or run each company several times and report the spread.
- **Semantic slips the verifier can't see.** In one run Stripe's `pricing_change` signal
  was just "has pay-as-you-go pricing", and the prompt now defines `pricing_change` more
  strictly. Old blog posts (2023–2024) come back as signals because nothing checks dates;
  recency matters for scoring (M3). One run returned `one_liner` in Swedish despite the
  "values in English" rule.
- **Locale again.** Stripe's quotes are mostly Swedish (`/se/` pages). Verification works
  on them unchanged, since NFKC + casefold handle å/ä/ö.
- **Cost.** About 8.8k input tokens for 4 Stripe pages, 1.4k for Klarna's single page:
  $0.005 and $0.001 per company, 5–19 s per call.
- **The OpenAI SDK logs through an `httpx2` logger**, not `httpx`. It's silenced in the CLI
  along with `httpx` and `openai`.

### M2 follow-ups (after the first real runs)

- **`Accept-Language: en-US,en;q=0.9` on every fetch.** Stripe now serves its English
  `/en-se/` pages; Klarna ignores the header and stays Swedish. The page cache is keyed by
  URL only, so pages cached before this change stay Swedish until the 7-day TTL runs out
  or `data/cache/` is deleted.
- **Repair step.** Fields that fail verification are sent back once with the reason
  ("the quote does not appear word for word on that page") and the earlier answer. The
  model gives an exact quote or null, and the answer is verified again with the same strict
  check. In 3 real runs it recovered 1–3 of 3–5 failed Stripe fields per run, and
  Klarna's `name`. The cost is about +50% (one extra call with the same pages), only when
  something failed. `EXTRACT_REPAIR=false` turns it off, so M6 can measure what it's worth.
  Each result keeps `first_dropped` (the unsupported-claim rate of the first answer),
  `repaired` and the final `dropped`.
- **The repair loophole: the model changed the claim to pass the check.** Stripe's
  `public_pricing=yes` failed the new price check, and the repair answered `no` with a quote
  that had no price in it. Only `yes` is price-checked, so a dropped field would have come
  back *wrong*. Fix: for enum fields, a repair that changes the value is rejected. The repair
  may fix the proof, not the claim. This happened again in the next real run and was
  rejected. The same trick is possible in the first answer, where nothing can stop it
  deterministically; that's "wrong despite verified" for M6.
- **Price check: `public_pricing=yes` needs a quote that looks like a price** (a digit +
  currency, or a percentage fee). First version missed "1.05kr", because `\b` doesn't fire
  between a digit and a letter. Stripe's real prices sit alone on lines ("1.05kr",
  "US$0.03"), and the model never quotes those short lines, so Stripe's `public_pricing`
  ends up unknown. That's the honest outcome, but a miss.
- **The name check is a substring check.** Klarna's name was repaired with a quote
  containing "Klarnakortet" ("the Klarna card"). That's acceptable here, but a short name
  could match inside an unrelated word.
- **Prompt caching gave 0 cached tokens** on almost every repair call, even though the
  repair prompt starts with exactly the same system prompt + pages (tested). OpenAI's
  caching is best-effort, so the cost estimate assumes no cache.
- **Still open:** Stripe's `pricing_change` signal is still "has pay-as-you-go pricing" in
  most runs, despite the stricter definition. That's a semantic error the verifier can't see.

### Deferred to later milestones (decided 2026-12-03)

- **M3:** give each signal a date found by code (nearest date line before the quote on the
  page, English + Swedish month names, ISO), filled by code, not the LLM. Only count
  recent signals (e.g. 12 months) in the score.
- **M6:** cache LLM responses (model + prompt hash + schema) so eval runs replay exactly;
  run each company ~3 times once and report how stable the results are. Decide with numbers
  whether to accept "..."-split quotes (each part ≥ ~20 chars, same page, in order, close
  together) and whether "wrong despite verified" is high enough to need an LLM judge.
  Compare `EXTRACT_REPAIR=true/false`.
- **M6 (decided 2026-12-03, M3 review):** signal-date rule. Check the current "closest date on
  either side" against real eval pages, including blogs that put the date above the heading
  (where it gives the next post's date). Alternatives: no date when ambiguous (4/18 on
  Stripe's blog), or detect each page's layout from its line structure.
- **Fetch keywords** (`business`, `foretag`, `vad-ar`) for B2C-looking homepages like
  Klarna's: not done, since the list comes from PLAN.md §5.1. Revisit when building the eval set.

## M3: score

- **Signal dates are found by code, not the LLM.** The LLM schema now has `ExtractedSignal`
  (no date). `verify` attaches the date closest to the verified quote on its page
  (`dates.py`: ISO, "14 March 2025", "March 14, 2025", "mars 2025", English and Swedish
  months; bare years are ignored because prices and © lines look like years).
- **"Nearest date before the quote" was not enough.** Stripe's blog lists posts as heading →
  date → text. A quote of the text has its date just before it, but a quote of the heading has
  its date just *after* it, and the nearest date before is the previous post's. Fix: take the
  closest date on either side (within 200 chars). A date inside the quote wins, and on a tie the
  date before wins.
- **Only recent signals score** (`signals.max_age_days: 365`). Undated signals don't score
  either (`count_undated: false`), and the reasons list them as `+0 ... (no date found)`. In the
  first real run (2026-12-03) both Stripe signals were undated: they came from the featured
  posts at the top of the blog, which have no date on the page. One of them was again a wrong
  `pricing_change` (a fintech product update), so the date rule also kept a semantic error
  out of the score.
- **Each signal kind counts once.** Otherwise three funding posts would add +30.
- **ICP changes from the PLAN.md example:** `is_software: no` is -30 (was -20), so a B2B
  consultancy with contact-sales pricing lands in C (30+25-30+15 = 40) instead of B (50);
  `hiring_pricing_role: 20` was added, because a company hiring for pricing is the strongest
  sign that it needs a pricing tool. `icp.yaml` is validated on load: an unknown key, signal
  kind or enum value is an error, and YAML's unquoted `yes:`/`no:` (read as booleans) is accepted.
- **Every number is a reason.** The reasons start with `+30 base`, so before clipping they add
  up to the score (tested), and a clipped score says so (`= 115, clipped to 100`).
- **Confidence uses the 6 core fields without `name`** (one_liner, customer_type, is_software,
  pricing_model, public_pricing, markets). PLAN.md says "6 core fields" without naming them, and
  `name` is nearly always known, so it says nothing about how much we learned.
- **The score is deterministic, the tier isn't.** Two runs on the same cached Klarna page gave
  `customer_type=b2c` (tier C, 35) and then `both` (tier A, 75). One ambiguous, unverifiable
  field swings the score by 40 points. For M6: measure tier stability over repeated runs. If it
  stays unstable, either cache LLM output or run extraction twice and score unknown when
  the two runs disagree on a scored field.
- **Code review fixes.** "31st of March 2025" lost its day (no "of" allowed). A month-only
  date ("March 2025" → 2025-03-01) is now aged from the end of its month, so it isn't dropped
  as too old up to a month early. The cost is that a real 1st of the month gets up to 30 days' grace.
  A bad `icp.yaml` now gives a one-line error and exit code 2, not a long error trace.
- **Date layouts still open.** The review found that "closest date on either side" gives
  the *next* post's date on blogs laid out as date → heading → text, when the quote is the
  text. Tried: "no date when the dates before and after differ". On the cached Stripe
  blog that kept only 4 of 18 heading/text quotes dated, while the current rule gets 18/18. So
  it isn't merged; decide with more real pages (M6).

## M4: draft

- **The draft LLM never sees page text.** Its prompt has only verified facts (value + quote),
  the fit reasons and `SENDER_DESCRIPTION`. A dropped field is simply not there, so the draft
  can't use it. Facts it may cite: `one_liner`, `pricing_model`, `markets` and signals that
  count in the score (recent and dated, same rule as `score.py`), so an email never calls a
  two-year-old launch "recent". `customer_type` ("b2b") and the yes/no fields are left out of
  the citable facts: they are not things you put in an email, and "yes" can't say which field
  it came from. `name` is the addressee, not a fact.
- **Checks in code** (`check_draft`): `fact_used` must equal a fact's value (case, whitespace
  and a trailing period ignored); the body must mention it (a 5-letter word-stem overlap, so
  "Nordic" counts for "Nordics"); every number in the email must appear in a fact value, quote,
  signal date or the sender text; subject ≤ 8 words, body ≤ 90, reason line ≤ 35; no
  `[Name]`/`{{...}}` placeholders. One retry with the problems listed; if the retry is worse
  the first draft is kept. Still failing → kept with `needs_review` and its `problems`, so the
  rep sees why.
- **`EmailDraft` got two fields beyond PLAN.md §4:** `fact_field` (which verified field the fact
  matched, so the M5 HubSpot note can show its quote and URL) and `problems`. The LLM fills a
  separate `DraftResponse`, never `needs_review`.
- **The number check compares values.** The first version joined all digits ("US$0.03" → "3"),
  which the code review showed lets "$3" pass for a "$0.03" fact, and "29%" for "2.9%". Now each
  number is parsed to its value ("1,000" = "1.000" = "1 000" = 1000; "1,05" = 1.05; with both
  separators the last one is the decimal point). Digits after letters count too ("Q4", "v2",
  "10x"); only B2B/B2C-style terms are skipped. Signal dates allow only their year: allowing
  month and day let any number from 1 to 31 through. Numbers in *any* verified quote are
  allowed, not just the cited fact's, since they are on the company's own pages. Number words
  ("three") are still not checked.
- **Tier C and "nothing to cite" get no LLM call.** Code writes the reason line from the fit
  reasons (`Tier C (35/100, not a fit): -30 customer_type=b2c, ...`). A company can reach B on
  `is_software=yes` alone, with nothing concrete to put in an email.
- **First real run (2026-12-03, gpt-4.1-mini).** Klarna's first draft set `fact_used` to the
  *evidence quote* (a Swedish offer footnote) instead of the value; the check caught it and the
  retry fixed it. Both drafts then passed, but the only citable fact left was `pricing_model`
  ("usage_based"/"tiered_subscription"), because Stripe's signals were undated and its
  `public_pricing` was dropped. The emails are correct but generic. The first version of the
  prompt cited `customer_type=b2b` and wrote Title-Case, "Optimize your..." subjects; fixed by
  removing `customer_type` from the citable facts and a plain-style rule. About 750–1,600 input
  tokens per draft, $0.0005–0.001, 3–6 s.
- **What the checks can't see.** The body may restate other verified facts in its own words
  (Stripe's email also said "for businesses globally", from `markets`). That's allowed, since
  they're verified, but the word check can't prove a paraphrase is faithful. Claims about the
  sender are limited by the prompt and the number check only. Hand ratings in M6
  (`results/draft_ratings.csv`) measure this.

### M4 code review fixes

- **Short facts skipped the mention check.** It only looked at 4+ letter words, so
  `markets="US"` was never checked. Short values now need a whole-word match, with matching
  case for capitalised words, so "contact us" doesn't count as mentioning "US".
- **The subject counts as a mention.** In two real Stripe runs after the fixes, the first draft
  put "usage-based pricing" only in the subject and was flagged. The reader sees the subject,
  so the check now looks at subject + body.
- **The retry could replace a better draft.** It was chosen on problem count, so a retry with
  an invented number replaced a first draft that was just 2 words too long. Now any problem
  other than length (invented number, unverified fact, placeholder, empty part) ranks above
  any number of length problems.
- **The CLI exited 0 when draft calls failed.** It now exits 1 and says "N draft(s) failed",
  so later steps (Make, M7) don't treat a run without drafts as a success.
- **Known, not fixed:** if two facts have the same value, `fact_field` names the first one,
  so the audit trail may point at the wrong field's quote. Rare; revisit if the eval shows it.

### M4 second code review

- **A number in a quote could crash the whole batch.** "2.0,1.0" or "1.5,2.5" parsed to
  "2.01.0" and `Decimal` raised. Since the CLI only caught `LLMError`, one bad quote lost every
  domain's report. Fix: a token that isn't one number is read as a comma-separated list (last
  resort: its digits), and the CLI catches any draft error per domain, logs the traceback and
  keeps the profile and fit.
- **The sender's own pitch counted as mentioning the fact.** One shared stem was enough, and
  the default sender text says "software", so `one_liner="Payment software for online
  businesses"` passed with an email about the sender only. Now the sender's words don't count,
  values with 3+ content words need 2 shared ones, and enum values (`one_time`) must appear as
  a phrase ("one-time"), since "time" alone matches "worth your time?". The cost: "subscription
  tiers" doesn't count as "tiered_subscription", so such a draft gets a retry.
- **"3 200-seat teams" was read as 3200.** A plain space now joins thousands only on the
  allowed side (quotes like "10 000 kr" give 10, 0 and 10000), never in the draft.
- **Fact values are JSON strings in the prompt**, so a value with its own `"` can't end early;
  a copied `\"` escape still matches.
- **Not a bug:** the review said `RunResult.email_draft` must allow None; it already does.

### M4 third code review

Mostly false alarms now (correct drafts flagged), which cost a retry or a needs_review:

- **Digits in the company's own name** ("1Password", "8x8") counted as invented numbers. The
  name and domain from the prompt are now allowed.
- **The prompt showed full signal dates** ("2026-03-15") while only the year is allowed, so
  "announced March 15" was flagged. The prompt now says "March 2026", which also fits
  month-only page dates (stored as the 1st).
- **"$.50" was read as 50.** A decimal with no leading zero is now read as 0.5.

One real gap and two bookkeeping fixes:

- **A bare-number fact ("30") counted as mentioned inside "300" or "2026".** It now compares
  numbers.
- **`fact_used` stored the LLM's copy** (other case, trailing period, `\"`). It now stores the
  matched fact's verified value, so the M5 note shows the exact verified text.
- **A failed retry call wasn't counted** in `llm_calls` or `latency_s`. It is now.
- Still known: two facts with the same value → `fact_field` names the first.

## M5: HubSpot

- **Search alone can't prevent duplicates.** HubSpot's CRM search is served from an index that
  can lag behind writes, so a company created a few seconds ago may not show up yet, and a quick
  second run would create a duplicate. (I couldn't find this stated on the search reference page,
  so it's built on the assumption; the real double run below tests it.) Fix: a local SQLite table
  `hubspot_companies` (domain → company id), in the same database as the page cache. Lookup order:
  remembered id (checked with a GET; a 404 means it was deleted, so forget it) → search on
  `domain` (also `www.` + domain) → create. The fake HubSpot in the tests has a `search_lag` mode,
  and one test shows that without the local table the double run *does* duplicate.
- **Retrying a create can duplicate too.** A 5xx or timeout on `POST /companies` may come after
  the company was created. So creates (company and note) are retried only on 429, which HubSpot
  rejects without processing. Searches, GETs and PATCHes are retried on 429/5xx/network errors
  (1 s, 2 s, 4 s, or `Retry-After`). Every failure carries the request id
  (`X-HubSpot-Correlation-Id` header, else `correlationId` in the error body).
- **Several companies with the same domain** (made by people before us): use the oldest, log a
  warning, and create nothing. We never merge or delete records.
- **An update changes only `ps_*` properties.** `name` and `domain` are set only when we create
  the company, since a rep may have edited them.
- **One note per run.** A second run updates the company and adds a new dated note, so the
  history of drafts stays visible. "One company with a note" holds; the notes are not duplicates
  of each other (drafts and facts change between runs because extraction isn't deterministic).
  The note has the email draft (or why there is none), the fit reasons, every verified fact with
  its quote and source link, the fields that ended up unknown, the pages used and the cost. HTML
  is escaped, since quotes come from the web.
- **Companies are synced one at a time**, after all research is done. Two concurrent syncs of the
  same new domain could both miss and both create. A failed sync gives exit code 1 and keeps the
  rest of the report.
- **Writes to HubSpot are opt-in** (`--hubspot`). Without `HUBSPOT_TOKEN` the CLI stops with
  exit code 2 *before* any LLM call, so no tokens are spent on a run that can't be saved.
- **`setup_hubspot.py` is idempotent.** GET first; 404 → create; otherwise PATCH only labels,
  options, group or description that differ. A `ps_*` property that exists with another *type* is an
  error. Converting it could break existing values, so a person has to decide.
- **Docs gaps.** HubSpot's scopes page lists `crm.objects.companies.read/write` and
  `crm.schemas.companies.read/write`, but no notes scope. Note → company association type is
  `190` (HUBSPOT_DEFINED). In the real run, the four company scopes were enough to create and
  associate notes.
- **Real run, 2026-12-03 (the M5 "done when").** `setup_hubspot.py` created the group and 5
  properties; a second run reported all "up to date". `run.py --hubspot stripe.com` twice: the first
  run created company 476519399636 and a note, the second updated the same id and added a second note. A
  search on `domain` afterwards returns exactly one company with both notes associated (checked
  through the API, not only our own output). The second run found the company through the local id,
  so this run doesn't show whether search alone would have caught it in time.
- **HubSpot rewrites what it stores.** `ps_last_run` sent as `...T21:00:28.000Z` comes back as
  `...T21:00:28Z`, and the note's `&ldquo;`/`&rdquo;` come back as literal “ ” characters.
  Harmless, but a "did anything change?" check must not compare raw strings.
- **Still non-deterministic upstream:** the two runs on the same cached pages gave confidence high
  and then medium (one core field dropped in the second), so the note history shows facts changing
  between runs. That's the M6 stability question again, now visible to a rep.

### M5 code review fixes

- **A just-deleted company could fail the sync.** The search index lags for deletes too, so search
  can return a company that is gone; the PATCH then got a 404 and the domain failed. Now a 404 on
  the update means "deleted": forget the id and create (searching again would return the same
  stale id). The fake HubSpot has a `stale` list to test this.
- **`--no-draft` (or a failed draft) overwrote the LLM-written `ps_reason`** with a line written by
  code. Fixed, then fixed again in the second review (below).
- **A note over the 65,536-char limit was cut mid-HTML.** Now whole facts are left out from the end
  ("N more fact(s) left out"), so the HTML stays valid.
- **A SQLite error opening the local id table crashed the run after the tokens were spent**, with no
  report printed. It's now a per-domain `hubspot failed` (exit 1), and the reports print.
- **Setup creates were retried on 5xx**, so a create that worked but answered 502 would come back as
  a 409 error. Creates in `setup_hubspot.py` now follow the same rule as company and note creates:
  retry only on 429. Running the script again is the recovery, since it is idempotent.

### M5 second code review

- **A kept `ps_reason` could contradict the new tier.** The first fix kept the old reason on every
  run without a draft, so a company re-scored from A to C still said "Tier A ...". Now the lookup
  reads the current `ps_tier` and `ps_fit_score`: the old reason is kept only if both are unchanged
  (scores compared as numbers, since HubSpot may return "85.0"); otherwise the code-written line
  replaces it.
- **Shortening a long note removed facts before the tail.** When the page list was the problem,
  every fact was dropped first. Now the tail (unknown fields, pages, cost) goes first, then whole
  facts from the end, and the tail comes back if there's room once the facts fit.
- **A remembered id was trusted after its domain changed.** If a rep changes the domain or merges
  the record, the next run wrote onto it. Now the remembered company must still have this domain
  (ignoring case and `www.`), otherwise search runs again.
- **Search now sorts by `createdate` ascending**, so "the oldest wins" holds even with more than
  10 duplicates, and the warning gives the full `total`. Checked live: HubSpot accepts the sort and
  returns the Stripe company from the double run.
- **An `OSError` opening the local database** (e.g. a read-only directory) still crashed the run;
  now caught like `sqlite3.Error`. The HubSpot client is closed even if closing the LLM client fails.

### M5 third code review

- **A flagged reason line reached `ps_reason`.** The note marks a draft NEEDS REVIEW, but the CRM
  property has no such warning, so a reason line with a made-up number ("Grew 300%") went
  straight into the field reps read, and a blank one cleared it. Now `ps_reason` takes the LLM's
  line only if it is non-blank and no draft check flagged `reason_line`; otherwise the
  code-written line (tier, score, reasons). A body-only problem doesn't block a good reason line.
- **Domain spellings broke the remembered id.** A rep's "https://www.Stripe.com/" or
  "stripe.com." failed the domain check, so the id was forgotten, and the EQ search can't find
  those spellings either: a duplicate. The check now uses `fetch.normalize_domain`, the same rule
  as for fetched domains. Search itself still matches only `x` and `www.x` exactly. A company
  whose HubSpot domain is spelled another way, and that we never created, would still be
  duplicated on the first run. Rare, and fixable only by paging through companies, which is too
  expensive.
- **A failed note lost the company id.** The company was saved but the report showed only an
  error, and since note creates aren't retried after a 5xx, the note may exist anyway. Now
  `NoteError` keeps the company id, the CLI prints it ("note -") and says to check before
  re-running.
- **Small ones:** `--fetch-only --hubspot` is rejected instead of silently skipping HubSpot; clients
  are closed with an `AsyncExitStack`, so a failing `make_llm` can't leak the HubSpot client; and
  `CompanyIds` closes its connection if creating the table fails.

## M6: evaluation

- **The eval set.** 30 companies, fetched 2026-12-03 with the normal fetcher (robots.txt, cache) and
  saved as `data/eval/pages/<domain>.json`: 18 B2B SaaS, 4 edge cases (Klarna, Spotify, Tibber,
  Polestar), 5 consumer brands and retailers, 3 consultancies. Four candidates were left out:
  `hm.com` and `knowit.se` returned no HTML, and **`duolingo.com` and `voi.com` returned status
  `ok` with 8 and 0 characters of text** (JavaScript-only pages). The fetcher should treat a near-empty
  homepage as an error; not changed here (fetch is M1 scope), but `eval.py --fetch` refuses fixtures
  under 200 chars.
- **Labels describe the fetched text, not the company.** `public_pricing: no` for Mentimeter and
  Planday, whose pricing pages show amounts only through JavaScript; `name: unknown` for Spotify,
  because its fetched page is only song titles and never says "Spotify". The labels are a first pass
  written by Claude from the fixture text and need a review by a person (`labeled_by` in
  `labels.yaml`, shown in `eval.md`). Some are arguable: consultancies are labelled
  `pricing_model: unknown`, and the agent's `contact_sales` (from "Contact us") counts as wrong. I didn't
  change any label after seeing results.
- **Reproducible by recording, not by temperature.** Every LLM answer is saved in
  `data/eval/llm_cache/` (one JSON file per call, keyed by a hash of model, temperature, prompts, schema
  and sample number) and replayed after that. `python scripts/eval.py --offline` rebuilds
  `results/eval.md` exactly, with no API key. Each company runs 3 samples to measure stability. The
  `no_repair` variant replays the first answer of the `verified` run, so the two differ only by the
  repair call. A change to the *verifier* costs nothing to re-evaluate except the repair calls whose
  input changed. `--prune` deletes recorded answers the current code no longer uses (41 after the
  verifier change).
- **The baseline** (one prompt, plain values, no quotes, no verification, same pages) is a fair
  comparison: it is told to use null for anything the pages don't say. It still never did: 0%
  correct-unknown.

### First run: what the numbers said (before any fix)

| | Accuracy | Wrong among given | Correct unknown | Unsupported (first answer) | Tier agreement |
|---|---|---|---|---|---|
| verify + repair | 75% | 13% | 54% | 27% | 92% |
| verify, no repair | 65% | 13% | 65% | 27% | 78% |
| baseline | 94% | 18% | 0% | – | 97% |

The verifier mostly lost true facts: of the dropped graded values, **68 were right and 24 wrong**. I read
every drop by reason:

- **`unknown_url` (27), a verifier bug.** The model cites `https://pleo.io/se/about` for a page stored as
  `https://www.pleo.io/se/about`. fetch.py has treated `www.x` and `x` as one site since M1; verify.py
  didn't. Every one of these was a true value. Fix: URL keys ignore the scheme, a leading `www.` and host
  case (two fetched URLs with one key are both checked).
- **`quote_not_found` with "..." (56), the M2 open question.** Pricing facts sit in tables, so the
  model quotes several cells joined with "..." (Linear "Basic $10 per user/month ... Business $16 per
  user/month", Pleo, Storyblok, Lemlist, Basecamp, Stripe). Each part is on the page; the joined string
  isn't. The repair then asks for one contiguous span, and the model quotes the whole table, which
  fails `quote_too_long`. So the same true pricing facts were lost in every sample. Measured on the
  recorded first answers: with each part >= 12 chars, in order, within **600** chars, 14 would pass;
  within **1,500**, 40 (32 right, 4 wrong, and the wrong ones were mostly Planday
  `public_pricing=yes` with no amount, which the price check still rejects). Within 3,000 only a few
  more pass, including a Spotify song-list "quote". **Decision: accept "..." quotes** with parts >= 12
  chars, in order, on one page, within 1,500 chars. The 300-char quote limit and the price check still
  apply, and the note shows the quote with its "..." so a person sees it was shortened. Every
  character of proof is still on the page. Only the gaps are new.
- **`missing_proof` (26): true negatives.** `is_software: no` for a jeans shop comes with no quote,
  because there's nothing to quote for an absence. Most were right. But the same pattern carries the
  wrong `contact_sales`/`no` guesses for consultancies. **Kept strict:** no proof, no fact.
- **One contradiction code can catch:** Polestar `public_pricing=no` with the quote "...privatleasing
  från 6 995 kr/mån". Now `price_in_quote`: a "no" whose own quote shows a price is dropped.

### After the fixes (same recorded answers, plus new repair calls)

| | Accuracy | Wrong among given | Correct unknown | Unsupported (first answer) | Tier agreement | Cost | LLM time |
|---|---|---|---|---|---|---|---|
| verify + repair | **83%** | 14% | 51% | **19%** | 92% | $0.0039 | 11.2 s |
| verify, no repair | 75% | 13% | 65% | 19% | 88% | $0.0024 | 8.5 s |
| baseline | 94% | 18% | 0% | – | 97% | $0.0016 | 2.1 s |

36 kept values now rely on a "..." quote (29 right, 3 wrong by my labels). Dropped graded values: 37
right, 19 wrong. The verifier still loses about 2 true facts for each error it catches, mostly negatives
without a quote and quotes over 300 chars.

### What it means, honestly

- **The baseline is more accurate on these 30 companies**, and it isn't close: 94% vs 83%. They are
  well-known companies with easy sites, and `gpt-4.1-mini` knows many of them, so a model that answers
  every field gets most of them right. The cost shows on the pages that don't say: for Spotify's page
  of song titles the baseline answered every field from memory, including `public_pricing: yes` with no
  price anywhere, and scored it **tier A (80) in all 3 samples**. The pipeline gave 30–50 (C/B). The
  baseline never once said unknown (0% vs 51%), and it is wrong more often when it answers (18% vs 14%).
  Its values also carry no quote, so a rep can't check them. The trade is accuracy on easy, famous
  companies for answers that can be checked and an honest "unknown". On the small, unknown companies
  outbound actually targets, the memory advantage should shrink. That's an untested claim; the next eval
  set should include them.
- **Repair is worth it:** +8 points of accuracy and +4 points of tier agreement for +60% cost
  ($0.0024 → $0.0039 per company), with the wrong rate about the same (13% → 14%). Kept on.
- **"Wrong despite verified" is 14%, and it is semantic, not invented text.** The quote is real but the
  reading is debatable: "Contact us" → `contact_sales` for consultancies and Upsales (11 of the cases),
  `customer_type=both` for IKEA, Oatly, Shopify and Klarna, `is_software=yes` for HiQ ("Software-First")
  and Tibber (an electricity company with an app). **Decision: no LLM judge now.** A judge would make
  the same borderline calls with another LLM. Tighter field definitions in the extraction prompt are
  the cheaper next step (e.g. `contact_sales` needs a pricing or quote page, not a contact form). That
  change means re-recording the eval (about $0.50 and 6 minutes), so it waits for a separate decision.
- **Tier stability is 90% (27/30 companies).** Klarna gives C, B and A in its 3 samples on the same
  page, swinging on `customer_type` b2c/both. That's the M3 worry, measured. HiQ goes B/A/A. Running
  extraction twice and scoring unknown when the runs disagree would fix it at 2x the extraction cost.
  Not done.
- **Signals almost never score.** 44 verified signals, only 6 dated, so 38 count for nothing
  (`count_undated: false`). The date-layout question from M3 is moot at this size: only 2 signals had
  different dates on both sides of the quote. **Decision: keep "closest date wins".** The real gap is
  that news and blog pages rarely put dates where trafilatura keeps them.
- **The drafts are correct but generic.** 19 drafts, 0 flagged by the checks. But 11 of the first 15
  cite `pricing_model` ("I noticed Pleo uses a tiered subscription pricing model..."), because
  undated signals aren't citable either. Hand ratings in `results/draft_ratings.csv` are left for a
  person to fill in. Rating my own drafts would not be an independent check.
- **Cost of the eval itself:** $0.50 for the 264 recorded calls kept (plus the 41 pruned repair calls),
  5.7 minutes for the first recording at 4 in parallel. Re-running offline takes about 1.3 seconds.

### M6 follow-up: prompt changes and a holdout set

- **A holdout set to keep the tuning honest.** 17 smaller, less famous companies (9 small SaaS, 4
  retailers, a healthcare provider, a staffing firm and 2 consultancies), labelled and committed
  *before* any LLM ran on them (commit `aa6e50c`), then run once with the untuned prompt for a "before"
  number (commit `f982ddf`). Report: `results/eval_holdout.md`. Fetching them found one new fetch bug:
  **`cygni.se` redirects to `accenture.com`, and the fetcher followed it and collected Accenture's
  pages**, so a run would have researched the wrong company. A redirect to another site should be an
  error (fetch scope, not changed here).
- **The famous-company theory was wrong.** The baseline scores 92% on the holdout too (94% on the main
  set), so its lead is not mostly memory of well-known companies. Most facts on these sites are simply
  easy to read, and a model that always answers gets most of them right.
- **The prompt changes** (one commit, `extract.py`): (1) say that " ... " excerpts are accepted (>= 12
  chars each, in page order) and ask for single price lines; (2) a "no" needs a quote too (what the
  company sells instead, or "contact sales"); (3) tighter definitions: `both` needs consumers AND
  businesses on the page, `is_software` is "no" for service firms with an app, a general "contact us"
  is not `contact_sales`, `public_pricing` is null when the pages say nothing about price. The quote
  limits in the prompts come from `verify.py`'s constants (tested), so they can't drift apart.
- **The first re-run showed the model now writes quotes the matcher rejected.** `quote_not_found` went
  from 55 to 103. Reading them: table cells glued by HTML-to-text ("99 krPer användare/månad",
  "Basic$10/user/mo") while the model writes the natural space; an ellipsis at the start or end of a
  single excerpt; and 18 of 2,384 recorded quotes with a control character where the page has ·, ’ or
  an emoji (the LLM output, not our parsing). Fix in `verify.find_quote`: ignore spaces when matching,
  ignore an ellipsis at either end, let a control character match exactly one character. Still dropped,
  correctly: translated or paraphrased quotes, a meta-sentence ("Contact sales for pricing is not
  explicitly stated, but...") passed off as a quote, and right quotes cited with the wrong URL (PLAN
  §5.3 says a wrong URL fails; a quote found on another fetched page could be re-pointed, but that's a
  spec change to decide on, not a fix).

| | Accuracy | Wrong among given | Correct unknown | Unsupported (first) | Tier agreement |
|---|---|---|---|---|---|
| Main, before → after | 83% → 83% | 14% → **7%** | 51% → **67%** | 19% → 19% | 92% → 94% |
| Holdout, before → after | 75% → 76% | 13% → **9%** | 37% → 37% | 30% → **24%** | 78% → **88%** |
| Baseline (unchanged) | 94% / 92% | 18% / 18% | 0% / 0% | – | 97% / 100% |

- **What the changes did: fewer wrong answers, not more right ones.** Accuracy is flat, but the rate of
  wrong values halved on the main set and fell by a third on the holdout, and tier agreement on the
  holdout rose 10 points. On the holdout, `customer_type` went 92% → 98% and `is_software` 84% → 92%,
  both with 0% wrong. For an outbound tool that's the better trade: a wrong "B2B software" puts a
  bad prospect in tier A, while an unknown just lowers confidence.
- **Pricing got worse on the holdout:** `pricing_model` 46% → 38%, `public_pricing` 47% → 39%. Two
  causes, read from the runs but **not acted on**, since acting on them would tune to the holdout: (a)
  Mio's price list is cells like "Pris: 599:-" (11 chars, under the 12-char excerpt minimum, while every
  part is on the page); (b) the consultancy/staffing/healthcare `contact_sales` guess survived the
  new definition: Omegapoint's "Ska vi ta nästa steg tillsammans?" ("Shall we take the next step
  together?") passes as proof of contact-sales pricing. Next round: lower `MIN_SPLIT_PART` to 8 or so
  (the main-set measurement in M6 showed no difference between 5 and 12), and a deterministic check
  that a `contact_sales` quote mentions price, pricing, quote or offer. Both must be checked on a **new**
  holdout set, since this one has now been looked at.
- **Repair is worth less with the new prompt:** +3 points on the main set (was +8), +8 on the
  holdout (was +13), at +60% cost. The first answers are better, so there's less to repair. Still on.
- **Cost:** the 406 recordings kept for both sets cost $0.76 (286 older ones were pruned). A full
  re-record of both sets takes about 6 minutes; an offline rebuild about 2 seconds.
- **Drafts were regenerated** from the new profiles (still unrated). Still mostly `pricing_model` facts.

### M6 code review

None of these changed a number in `results/`: the recorded answers never hit them. They are holes,
now closed.

- **A malformed `source_url` crashed the whole company.** The new `_url_key` uses `urlsplit`, which
  raises on "https://[x.com/p"; nothing caught it, so `run.py`, HubSpot sync and the eval would stop.
  Now such a URL matches no page: `unknown_url`.
- **A quote of control characters proved anything.** Each one was a one-character wildcard, so
  "\x01\x01\x01\x01" matched every page. Now a quote needs 10 real characters per wildcard.
- **The extra checks read the LLM's copy, not the page.** With wildcards and ignored spaces, the two
  can differ: "Starter \x0049 per month" hides the € that makes `public_pricing=no` a contradiction.
  The checks now read the matched page text, and also the LLM's copy when it has no wildcard (it then
  has the page's exact characters; glued cells like "99 krPer" hide "kr" from the price regex, and the
  LLM's spacing restores it). `yes` needs a price in either reading; `no` fails if either shows one.
- **Control characters that count as whitespace** (\x0b, \x0c, \x1c-\x1f) were collapsed into spaces
  before matching, so they weren't wildcards as documented. `normalize` now turns every control
  character into one placeholder first.
- **`--prune --samples 1` would have deleted samples 1 and 2** of every company, and they can't be
  recorded again identically (temperature 0 isn't deterministic). Prune now needs the default 3 samples.
- **A partial run (`--only`, other `--samples`) overwrote the committed results**, and the drafts CSV
  with them, losing every other company's hand ratings. Partial runs now write to `results/partial/`
  (gitignored) and never touch the ratings.
- **A hand rating like "2.5" or "n/a" crashed the report** after all the LLM work. Ratings must be 1, 2 or
  3; other rows are left out and counted in the report.
- **Name grading was too lenient:** "AB" counted as correct for "Acme Analytics AB". Names now need a
  whole-word match of at least 3 characters. No eval value was affected.
- **Accepted, not fixed:** since spaces are ignored, "no table" matches "notable". The reviewer's
  suggestion (spaces in the quote optional) matches that too: glued table cells and a split word look
  the same in the text. The risk is a meaning change made only by moving spaces; the eval saw none.
- The label-count test no longer fails when a 31st company is added.

### M6 second code review

Again no number in `results/` changed.

- **My first-review fix broke page text.** To make whitespace-like control characters (\x0b, \x0c,
  \x1c-\x1f) wildcards in LLM quotes, I mapped them in `normalize`, which also runs on page text. A page
  with "Plans\x0cfrom" then no longer matched the honest quote "Plans from". Now only the quote is
  mapped (`normalize_quote`); in page text they are whitespace again.
- **A percentage counted as an amount for `public_pricing=no`.** "Contact sales... 99.9% uptime per
  month" looked like a price (the percentage-fee pattern), so a correct "no" was dropped. The "no"
  contradiction now needs a currency amount; "yes" still accepts a percentage fee.
- **A name could appear across a " ... " join.** "Welcome to Acme ... Analytics dashboards" passed
  for "Acme Analytics". The checks now read each excerpt on its own.
- **A run with failed companies or drafts, or with `--no-drafts`, overwrote the committed results**,
  and a failed draft dropped that company's hand ratings from the CSV. Any of these now makes the run
  partial (written to `results/partial/`, ratings untouched), and failed drafts give exit code 1.
- **Name grading accepted "Inc" for "Stripe, Inc."** Names are now compared without legal suffixes,
  and the answer must contain the label's first word ("Fathom" for "Fathom Analytics", not
  "Analytics").
- **Open: the "word-for-word" wording in CLAUDE.md / PLAN.md §1.** The verifier now accepts "..."
  excerpts, ignores spaces and allows rare wildcards, and the stored quote is the LLM's text. Every
  character of an excerpt is still on the page (except a wildcard, at most 1 per 10 characters). The
  principle text should say so; that's the owner's call, so it's not changed here.

### "No fact without proof" wording (owner's decision)

- CLAUDE.md and PLAN.md §1 now say what verify.py checks: every part of the quote is on the page
  ("..." joins allowed, spacing ignored, nothing else may differ), not "word for word". We kept the
  LLM's quote as the stored quote rather than the matched page text: the page text has HTML-to-text
  glue ("99 krPer månad") that a rep searching the live page wouldn't find.
- **Stored quotes no longer carry control characters.** Each is replaced by the page character it
  matched (from the normalized page, so a letter comes back lowercase). One real case in the eval:
  Storyblok's "a CMS that was built for the world \x01." where the page has an emoji. Its draft prompt
  changed with it, so that one draft was recorded again; no eval number changed.

## M7: API + Slack + Make

- **The run logic lived in `scripts/run.py`.** The API needs the same research + HubSpot steps, so
  `DomainReport`, `research`, `sync_hubspot` and `report_json` moved to `pipeline.py` (the module
  PLAN.md §3 names). The CLI keeps only printing and exit codes. No behaviour change; the CLI tests
  now patch `pipeline` instead of the script.
- **Two runs at once could duplicate a company in HubSpot.** `sync_company` must run one domain at a
  time, and Make can fire several rows in quick succession (each its own `POST /runs`). Runs now
  execute one at a time behind an asyncio lock; a waiting run shows `queued`. This also caps spend.
- **A server restart orphaned runs.** A background task dies with the process, leaving the run
  `running` forever. At start-up, unfinished runs are marked `interrupted`.
- **Missing keys never crash the server:** no `WEBHOOK_SECRET` → runs refused (503) rather than an
  open endpoint that spends OpenAI credit; no `OPENAI_API_KEY` → 503 before a run is created; no
  `HUBSPOT_TOKEN` → HubSpot skipped and said so per result; no `SLACK_WEBHOOK_URL` → Slack skipped.
- **The HubSpot link needs the portal id and data region** (`app-eu1.hubspot.com` for this account,
  not `app.hubspot.com`). Both come from `GET /account-info/v3/details`, which worked with the
  existing token scopes. If it fails, Slack shows the company id instead of a link.
- **Page text goes into Slack** (via the reason line), so `&`, `<` and `>` are escaped: a page could
  otherwise put `<!channel>` or a disguised link into the team channel.
- **A Slack failure doesn't fail the run** (one retry on 429/5xx, then `slack: failed: ...` on the
  run record). The webhook URL is a secret and is kept out of error messages.
- **Make blueprint not hand-written.** `make/scenario.json` is the real export from Make, with the
  secret, tunnel URL and the Google connection's label (it held an email address) replaced.
- Smoke test 2026-12-03: uvicorn locally, `POST /runs {"domains":["stripe.com"]}` → 202, run `done`
  in 19 s, tier A 85/100, $0.0096 (HubSpot and Slack off for the test).
- **Done when, checked 2026-12-03:** a new row in the Google Sheet → Make (`Watch New Rows` →
  `POST /runs` through a cloudflared tunnel) → Slack summary line and the company + note in HubSpot.
  Screenshot: `make/scenario.png`.

## M8: README

- **The README example is a real run** (2026-12-04, `stripe.com linear.app`, $0.0125, no HubSpot), trimmed
  to the Linear fields that show proof, score reasons and the draft.
- **Klarna's tier swing is gone with the M6 prompt.** The README first repeated the M3 story (C/B/A);
  the current recordings give C in all 3 samples. Main-set tier stability is 97%; Spotify (B, B, C) is
  the one that still flips.
- **Seen in the example run:** Linear's signal came from `/changelog/2026-12-03-linear-documents`, but it
  is undated, because the date is only in the URL. Dates in URLs would be a cheap source for the "signals
  rarely count" gap. Stripe's "pay-as-you-go pricing" still comes back as a `pricing_change` signal (M2);
  it scores 0 because it's undated.
- **No demo video (owner's decision), and a shorter README** (~85 lines, down from ~200): the detail
  lives in `NOTES.md`, `results/` and `make/README.md`, and the README links to them.
- **Still for a person:** Slack and HubSpot screenshots (a slot is marked with an HTML comment in the
  README), the label review and the draft ratings.
