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
