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
