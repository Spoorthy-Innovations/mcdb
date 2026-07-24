# """
# searcher.py — Web search + parallel scraping + relevance filtering.

# Design decisions:
# - No global state; everything driven by Settings.
# - Domain-level dedup so we don't scrape 3 pages from the same distributor.
# - Manufacturer is optional; queries degrade gracefully when absent.
# - Priority/blocked domain lists live in .env (cfg.priority_domains /
#   cfg.blocked_domains), not hardcoded here — change them without touching code.
# - BeautifulSoup + lxml for fast, reliable HTML extraction.

# RELEVANCE FILTERING (RAG, not a hardcoded keyword list):
#   Old approach: score each line against a fixed list of domain keywords
#   ("voltage", "package", "rohs", ...). Problem: that list only covers
#   electronics jargon someone happened to think of — it silently misses
#   anything phrased differently, and it doesn't generalize to a different
#   kind of "part" at all.

#   New approach:
#     1. Read the ENTIRE scraped page, no cutoff.
#     2. Split it into paragraph-sized chunks.
#     3. Embed the part-number query ONCE per run (not per source — this is
#        the speed fix), embed all of a page's chunks in a SINGLE batched
#        Ollama call, and rank chunks by cosine similarity to the query.
#     4. Keep the highest-scoring chunks, up to the character budget.
#     5. ONLY this filtered text is stored in source.content — what later
#        gets sent to Ollama for extraction.

#   If the embedding model isn't available (not pulled, Ollama down, etc.)
#   this fails closed to a plain truncation — no keyword list, still works,
#   just less precise. Nothing here is specific to electronic components,
#   so it works for any kind of "part" you point it at.
# """

# from __future__ import annotations

# import difflib
# import math
# import re
# import logging
# from concurrent.futures import ThreadPoolExecutor, as_completed

# import requests
# from bs4 import BeautifulSoup
# from ddgs import DDGS

# from .config import Settings
# from .llm_client import embed_batch
# from .models import Source

# log = logging.getLogger(__name__)

# # ---------------------------------------------------------------------------
# # Constants (behavior-neutral — not domain knowledge, safe to keep in code)
# # ---------------------------------------------------------------------------

# _SCRAPE_HEADERS = {
#     "User-Agent": (
#         "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
#         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
#     ),
#     "Accept-Language": "en-US,en;q=0.9",
#     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
# }

# _CHUNK_TARGET_WORDS = 40  # paragraph-chunk size fed to the embedder


# # ---------------------------------------------------------------------------
# # Query builder
# # ---------------------------------------------------------------------------

# def build_priority_domain_queries(part_number: str, cfg: Settings, batch_size: int = 4) -> list[str]:
#     """
#     Build one 'site:' query per batch of cfg.priority_domains, IN THE ORDER
#     given in .env — no domain names hardcoded here or anywhere else in this
#     file. If PRIORITY_DOMAINS is empty, this returns [] and search() falls
#     straight through to the open-web fallback queries.

#     batch_size groups a few domains per query (DDG query strings get
#     unreliable if you cram in too many 'OR site:' clauses at once) — this
#     is just a chunk size, not a domain list.
#     """
#     domains = list(cfg.priority_domains)
#     pn = part_number.strip()
#     queries = []
#     for i in range(0, len(domains), batch_size):
#         batch = domains[i:i + batch_size]
#         site_clause = " OR ".join(f"site:{d}" for d in batch)
#         queries.append(f"{pn} {site_clause}")
#     return queries


# def build_fallback_queries(part_number: str, manufacturer: str | None) -> list[str]:
#     """
#     Open web search — no site: restriction at all, so this covers whatever
#     domain actually has the part regardless of whether it's in
#     PRIORITY_DOMAINS. Used only when the priority-domain queries don't
#     turn up enough sources on their own.
#     """
#     pn = part_number.strip()
#     mf = (manufacturer or "").strip()

#     if mf:
#         queries = [
#             f"{mf} {pn} datasheet specifications",
#             f'"{pn}" {mf} component technical',
#         ]
#     else:
#         queries = [
#             f"{pn} datasheet specifications",
#             f'"{pn}" electronic component technical',
#         ]

#     # No quotes here on purpose — a quoted exact phrase only helps when pn
#     # is already the complete identifier. Dropping quotes lets the search
#     # match pn as a prefix/substring across a family/series listing page,
#     # which is where multiple real candidates for a partial pn live.
#     queries.append(f"{pn} series family datasheet")

#     return queries


# # ---------------------------------------------------------------------------
# # Search
# # ---------------------------------------------------------------------------

# def _domain(url: str) -> str:
#     return re.sub(r"https?://(www\.)?", "", url).split("/")[0].lower()


# # ---------------------------------------------------------------------------
# # Hard relevance gate — does this page actually mention the part at all?
# # ---------------------------------------------------------------------------
# #
# # This is the fix for the "confidently reports the wrong component" bug:
# # the RAG/embedding step only ever RANKS chunks against the query — even
# # if every single chunk on a page is about something else entirely, it
# # still returns "the least-bad" ones. That's how a page about a Panasonic
# # audio amp ended up feeding an extraction for an unrelated DigiKey SKU.
# #
# # So before any embedding/ranking happens, we require the part number to
# # (fuzzily) appear on the page (normalized to ignore dashes/spaces/case).
# # Pages that fail this are dropped outright — they never reach the LLM.
# #
# # This is deliberately NOT a strict exact-substring-only check:
# #   - the user's query may be PARTIAL (a prefix/family code) — the full
# #     part shown on the page is longer than the query. That's already an
# #     exact substring match (needle in haystack) and always passes.
# #   - the reverse can also happen: the query is the complete part number,
# #     but the page only shows a truncated/reformatted version of it (a
# #     table column cut it off, a distributor abbreviates it, OCR/rendering
# #     dropped a trailing character, etc). A long-enough PREFIX of the
# #     query appearing on the page is still a legitimate match.
# #   - as a last resort, a fuzzy (typo/near-match) comparison catches minor
# #     formatting differences neither of the above two catch. This only
# #     kicks in for longer identifiers to avoid false positives on short ones.

# def _normalize(s: str) -> str:
#     return re.sub(r"[^a-z0-9]", "", s.lower())


# def _fuzzy_contains(needle: str, haystack: str, threshold: float) -> bool:
#     """
#     Slide a needle-length window across haystack and keep the best
#     difflib similarity ratio. Needle (a part number) is short, so this
#     stays cheap even on a full page of text.
#     """
#     n = len(needle)
#     if n == 0 or len(haystack) < n:
#         return False
#     step = max(1, n // 4)
#     best = 0.0
#     for i in range(0, len(haystack) - n + 1, step):
#         window = haystack[i:i + n]
#         ratio = difflib.SequenceMatcher(None, needle, window).ratio()
#         if ratio > best:
#             best = ratio
#             if best >= threshold:
#                 return True
#     return False


# def _mentions_part(text: str, part_number: str, cfg: Settings) -> bool:
#     needle = _normalize(part_number)
#     if not needle:
#         return True
#     hay = _normalize(text)

#     # 1) Direct substring match — covers both "query is a prefix of the
#     #    full part shown on the page" AND plain exact matches.
#     if needle in hay:
#         return True

#     # 2) Prefix match — covers "page shows a truncated/reformatted
#     #    version of a query that was actually complete". Require at
#     #    least 70% of the query's characters to line up so a short
#     #    accidental prefix overlap can't slip through.
#     if len(needle) >= 4:
#         for cut in range(len(needle), 3, -1):
#             if cut / len(needle) < 0.7:
#                 break
#             if needle[:cut] in hay:
#                 return True

#     # 3) Fuzzy fallback — minor formatting/OCR/typo differences. Only for
#     #    longer identifiers, where a false-positive match is much less likely.
#     if cfg.fuzzy_match_enabled and len(needle) >= 6:
#         return _fuzzy_contains(needle, hay, cfg.fuzzy_match_threshold)

#     return False


# def search(part_number: str, manufacturer: str | None, cfg: Settings) -> list[Source]:
#     """
#     Search PRIORITY_DOMAINS first, in the exact order given in .env, one
#     batched 'site:' query per group of domains — stop as soon as we've
#     collected cfg.search_max_sources unique-domain results. Only if that
#     isn't enough do we fall back to open (no site: restriction) web
#     queries, so a part that isn't on any priority domain still gets found
#     somewhere on the open web instead of coming back empty.
#     """
#     priority_queries = build_priority_domain_queries(part_number, cfg)
#     fallback_queries = build_fallback_queries(part_number, manufacturer)

#     raw: list[Source] = []
#     seen_domains: set[str] = set()

#     def _run_query(q: str) -> None:
#         log.info("DDG query: %s", q)
#         try:
#             with DDGS() as ddg:
#                 for r in ddg.text(q, region="wt-wt", max_results=cfg.search_max_sources * 3):
#                     url = r.get("href", "")
#                     if not url or any(b in url for b in cfg.blocked_domains):
#                         continue
#                     raw.append(Source(
#                         url=url,
#                         title=r.get("title", ""),
#                         snippet=r.get("body", ""),
#                     ))
#                     seen_domains.add(_domain(url))
#         except Exception as exc:
#             log.warning("DDG error on query '%s': %s", q, exc)

#     for q in priority_queries:
#         _run_query(q)
#         if len(seen_domains) >= cfg.search_max_sources:
#             log.info("Hit target of %d unique-domain source(s) from priority domains — "
#                       "skipping open-web fallback.", cfg.search_max_sources)
#             break
#     else:
#         if len(seen_domains) < cfg.search_max_sources:
#             log.info("Priority domains gave %d unique source(s), short of target %d — "
#                       "falling back to open web search.", len(seen_domains), cfg.search_max_sources)
#             for q in fallback_queries:
#                 _run_query(q)
#                 if len(seen_domains) >= cfg.search_max_sources:
#                     break

#     seen: set[str] = set()
#     priority: list[Source] = []
#     regular: list[Source] = []

#     for s in raw:
#         d = _domain(s.url)
#         if d in seen:
#             continue
#         seen.add(d)
#         is_priority = any(p in d for p in cfg.priority_domains)
#         (priority if is_priority else regular).append(s)

#     ordered = priority + regular
#     log.info("Unique sources after dedup: %d (priority=%d)", len(ordered), len(priority))
#     return ordered[: cfg.search_max_sources]


# def search_open_web(part_number: str, manufacturer: str | None, cfg: Settings) -> list[Source]:
#     """
#     Broader, no-'site:'-restriction search. This is the fallback used when
#     the priority-domain pass in search() found URLs but they turned out to
#     be unscrapeable (JS-only search-result shells, bot-blocked, etc.) — i.e.
#     priority domains are the FIRST thing tried, not the ONLY thing tried.
#     Also useful on its own for parts that simply aren't on any of the
#     configured priority domains.
#     """
#     fallback_queries = build_fallback_queries(part_number, manufacturer)
#     raw: list[Source] = []
#     seen_domains: set[str] = set()

#     def _run_query(q: str) -> None:
#         log.info("DDG query (open web): %s", q)
#         try:
#             with DDGS() as ddg:
#                 for r in ddg.text(q, region="wt-wt", max_results=cfg.search_max_sources * 3):
#                     url = r.get("href", "")
#                     if not url or any(b in url for b in cfg.blocked_domains):
#                         continue
#                     raw.append(Source(
#                         url=url,
#                         title=r.get("title", ""),
#                         snippet=r.get("body", ""),
#                     ))
#                     seen_domains.add(_domain(url))
#         except Exception as exc:
#             log.warning("DDG error on query '%s': %s", q, exc)

#     for q in fallback_queries:
#         _run_query(q)
#         if len(seen_domains) >= cfg.search_max_sources:
#             break

#     seen: set[str] = set()
#     ordered: list[Source] = []
#     for s in raw:
#         d = _domain(s.url)
#         if d in seen:
#             continue
#         seen.add(d)
#         ordered.append(s)

#     log.info("Open-web fallback: %d unique source(s)", len(ordered))
#     return ordered[: cfg.search_max_sources]


# # ---------------------------------------------------------------------------
# # Relevance filtering — RAG, no hardcoded keyword list
# # ---------------------------------------------------------------------------

# def _chunk_text(text: str) -> list[str]:
#     """Split into paragraph-sized chunks. No domain rules — pure whitespace logic."""
#     paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
#     chunks: list[str] = []
#     for p in paras:
#         words = p.split()
#         if len(words) <= _CHUNK_TARGET_WORDS * 2:
#             chunks.append(p)
#         else:
#             for i in range(0, len(words), _CHUNK_TARGET_WORDS):
#                 chunks.append(" ".join(words[i:i + _CHUNK_TARGET_WORDS]))
#     return chunks


# def _cosine(a: list[float], b: list[float]) -> float:
#     dot = sum(x * y for x, y in zip(a, b))
#     na = math.sqrt(sum(x * x for x in a))
#     nb = math.sqrt(sum(y * y for y in b))
#     return dot / (na * nb) if na and nb else 0.0


# def _relevant_text(text: str, qvec: list[float] | None, max_chars: int, cfg: Settings) -> str:
#     """
#     Rank paragraph chunks by embedding similarity to the query and keep the
#     top ones up to max_chars. Falls back to a plain cutoff (no keyword list)
#     if embeddings are unavailable for this run.
#     """
#     if qvec is None:
#         return text[:max_chars]

#     chunks = _chunk_text(text)
#     if not chunks:
#         return text[:max_chars]

#     chunk_vecs = embed_batch(chunks, cfg)
#     if not chunk_vecs:
#         return text[:max_chars]

#     ranked = sorted(zip(chunks, chunk_vecs), key=lambda cv: _cosine(qvec, cv[1]), reverse=True)
#     top_score = _cosine(qvec, ranked[0][1]) if ranked else 0.0
#     out: list[str] = []
#     total = 0
#     for chunk, _ in ranked:
#         if total + len(chunk) + 2 > max_chars:
#             continue  # skip this chunk, a smaller one further down may still fit
#         out.append(chunk)
#         total += len(chunk) + 2
#         if total >= max_chars * 0.95:
#             break

#     return "\n\n".join(out) if out else text[:max_chars],top_score


# # ---------------------------------------------------------------------------
# # Scraper
# # ---------------------------------------------------------------------------

# _STRIP_TAGS = ["script", "style", "nav", "footer", "header",
#                "aside", "form", "noscript", "svg", "img",
#                "iframe", "template"]


# def _html_to_text(html: str) -> str:
#     """Shared HTML→clean-text extraction, used for both the static fetch
#     and the headless-browser render, so the two paths behave identically."""
#     soup = BeautifulSoup(html, "lxml")

#     for tag in soup(_STRIP_TAGS):
#         tag.decompose()

#     main = (
#         soup.find("main") or
#         soup.find("article") or
#         soup.find(id=re.compile(r"content|main|product|detail", re.I)) or
#         soup.find(class_=re.compile(r"product|spec|detail|datasheet|description", re.I)) or
#         soup.body
#     )

#     text = (main or soup).get_text(separator="\n", strip=True)
#     text = re.sub(r"\n{3,}", "\n\n", text)
#     text = re.sub(r"[ \t]{2,}", " ", text)
#     return text


# # Cached across the run: None = "not checked yet", False = "not installed,
# # stop trying", True = "importable, keep using it". Avoids re-attempting a
# # failing import (and re-logging the same warning) on every single source.
# _playwright_available: bool | None = None


# def _playwright_fetch(url: str, cfg: Settings) -> str | None:
#     """
#     Render a page with headless Chromium and return its post-JS HTML, for
#     pages like Octopart's search UI or DigiKey's SPA results where
#     requests+BeautifulSoup only ever see the pre-JS shell. Returns None on
#     any failure (not installed, navigation timeout, crashed, etc.) so the
#     caller just keeps whatever it already had from the static fetch.

#     Setup (one-time, on the machine running this): 
#         pip install playwright
#         playwright install chromium
#     """
#     global _playwright_available

#     if not cfg.playwright_enabled or _playwright_available is False:
#         return None

#     try:
#         from playwright.sync_api import sync_playwright
#     except ImportError:
#         if _playwright_available is None:
#             log.warning(
#                 "Playwright not installed — JS-rendered pages (Octopart search "
#                 "results, DigiKey SPA pages, etc.) will be skipped instead of "
#                 "rendered. Install with: pip install playwright && "
#                 "playwright install chromium"
#             )
#         _playwright_available = False
#         return None

#     _playwright_available = True
#     try:
#         with sync_playwright() as p:
#             browser = p.chromium.launch(headless=True)
#             try:
#                 page = browser.new_page(user_agent=_SCRAPE_HEADERS["User-Agent"])
#                 page.set_default_timeout(cfg.playwright_timeout_ms)
#                 try:
#                     page.goto(url, wait_until="networkidle", timeout=cfg.playwright_timeout_ms)
#                 except Exception:
#                     # networkidle can time out on pages with persistent
#                     # polling/analytics connections even though the actual
#                     # content already loaded — fall through and grab
#                     # whatever DOM state exists rather than giving up.
#                     pass
#                 return page.content()
#             finally:
#                 browser.close()
#     except Exception as exc:
#         log.debug("Playwright render failed [%s]: %s", url[:60], exc)
#         return None


# def _scrape_one(source: Source, timeout: int, chunk: int, qvec: list[float] | None,
#                  cfg: Settings, part_number: str) -> Source:
#     """Fetch one URL, extract clean body text, filter to relevant content.

#     Falls back to a headless-browser render (see _playwright_fetch) when
#     the static fetch either fails outright or returns suspiciously little
#     text — the signature of a JS-rendered page that requests/BeautifulSoup
#     can't see past.
#     """
#     raw_text = ""
#     static_failed = False

#     try:
#         resp = requests.get(
#             source.url,
#             headers=_SCRAPE_HEADERS,
#             timeout=timeout,
#             allow_redirects=True,
#         )
#         resp.raise_for_status()
#         raw_text = _html_to_text(resp.text)
#     except Exception as exc:
#         static_failed = True
#         log.debug("Static fetch failed [%s]: %s", source.url[:60], exc)

#     rendered = False
#     if cfg.playwright_enabled and (static_failed or len(raw_text.strip()) < cfg.playwright_min_chars):
#         log.debug(
#             "Static content too sparse (%d chars) or fetch failed — "
#             "retrying with headless browser [%s]", len(raw_text.strip()), source.url[:60],
#         )
#         html = _playwright_fetch(source.url, cfg)
#         if html:
#             rendered_text = _html_to_text(html)
#             if len(rendered_text.strip()) > len(raw_text.strip()):
#                 raw_text = rendered_text
#                 rendered = True

#     if not raw_text.strip():
#         source.reason = "fetch_failed"
#         return source

#     # HARD GATE: if the part number itself never appears on the page,
#     # this page is not about our part — reject it outright, before it
#     # ever gets ranked/trimmed/sent to the LLM. (See _mentions_part.)
#     if cfg.require_part_match and not _mentions_part(raw_text, part_number, cfg):
#         source.content = ""
#         source.valid = False
#         source.reason = "no_part_match"
#         log.debug("Rejected (part number not found on page) [%s]", source.url[:60])
#         return source

#     # Filter across the FULL page first, THEN cap at chunk chars — this
#     # is what fixes the "specs cut off if they're further down the
#     # page" problem while still keeping the LLM input small.
#     source.content = _relevant_text(raw_text, qvec, chunk, cfg)
#     source.valid = len(source.content.strip()) > 80
#     if rendered:
#         source.reason = "rendered_js"

#     return source


# def scrape(sources: list[Source], part_number: str, manufacturer: str | None, cfg: Settings) -> list[Source]:
#     """
#     Scrape all sources in parallel, filter each to relevant text, return valid ones.

#     The query is embedded ONCE here (not per source) — that's the speed
#     fix. If the embedding model isn't available, we log it once and every
#     source falls back to plain truncation instead of retrying per-source.
#     """
#     if not sources:
#         return []

#     qvec: list[float] | None = None
#     if cfg.embed_enabled:
#         query = f"{part_number} {manufacturer or ''} datasheet specifications".strip()
#         vecs = embed_batch([query], cfg)
#         qvec = vecs[0] if vecs else None
#         if qvec is None:
#             log.info(
#                 "Embedding model '%s' unavailable — relevance filtering will "
#                 "fall back to plain truncation this run. Run `ollama pull %s` "
#                 "to enable RAG-based filtering.",
#                 cfg.embed_model, cfg.embed_model,
#             )

#     results: list[Source] = []
#     with ThreadPoolExecutor(max_workers=cfg.scrape_workers) as pool:
#         futures = {
#             pool.submit(_scrape_one, s, cfg.scrape_timeout, cfg.scrape_chunk_chars,
#                         qvec, cfg, part_number): s
#             for s in sources
#         }
#         for fut in as_completed(futures):
#             results.append(fut.result())

#     valid = [s for s in results if s.valid]
#     rejected_wrong_part = sum(1 for s in results if s.reason == "no_part_match")
#     log.info("Scraped %d/%d pages successfully", len(valid), len(sources))
#     if rejected_wrong_part:
#         log.info(
#             "  (%d page(s) fetched fine but rejected — part number not found "
#             "on page, so not about this part)", rejected_wrong_part
#         )
#     for s in valid:
#         log.info("  %-45s → %d relevant chars kept", s.url[:45], len(s.content))
#     if not valid:
#         log.warning(
#             "No source literally mentions '%s' — either it's not indexed "
#             "anywhere yet, or DDG isn't surfacing the right pages. "
#             "Try passing --manufacturer, or verify the part number is correct.",
#             part_number,
#         )
#     return valid


# def gather_valid_sources(part_number: str, manufacturer: str | None, cfg: Settings) -> list[Source]:
#     """
#     Keep discovering candidate URLs and scraping them in small batches
#     until we have cfg.search_max_sources VALID sources, or we've tried
#     cfg.search_max_attempts candidate URLs total — whichever comes first.
#     Among valid sources beyond the target, keeps the highest-relevance ones.
#     """
#     qvec = None
#     if cfg.embed_enabled:
#         q = f"{part_number} {manufacturer or ''} datasheet specifications".strip()
#         vecs = embed_batch([q], cfg)
#         qvec = vecs[0] if vecs else None

#     # Round 1: priority domains. Round 2: open-web fallback. Round 3: same
#     # fallback queries again but pulling deeper (bigger max_results) —
#     # this is what lets you reach past DDG's first page of results if
#     # rounds 1–2 didn't turn up enough NEW domains.
#     rounds = [
#         ("priority", build_priority_domain_queries(part_number, cfg), 3),
#         ("fallback", build_fallback_queries(part_number, manufacturer), 3),
#         ("widened",  build_fallback_queries(part_number, manufacturer), 10),
#     ]

#     valid: list[Source] = []
#     tried_domains: set[str] = set()
#     attempted = 0

#     for round_name, queries, result_multiplier in rounds:
#         if len(valid) >= cfg.search_max_sources or attempted >= cfg.search_max_attempts:
#             break
#         for q in queries:
#             if len(valid) >= cfg.search_max_sources or attempted >= cfg.search_max_attempts:
#                 break

#             fresh = _run_query_new_domains(q, cfg, tried_domains, result_multiplier)
#             if not fresh:
#                 continue

#             budget = cfg.search_max_attempts - attempted
#             batch = fresh[:max(1, budget)]
#             attempted += len(batch)
#             for s in batch:
#                 tried_domains.add(_domain(s.url))

#             with ThreadPoolExecutor(max_workers=cfg.scrape_workers) as pool:
#                 futs = [pool.submit(_scrape_one, s, cfg.scrape_timeout, cfg.scrape_chunk_chars,
#                                         qvec, cfg, part_number) for s in batch]
#                 for f in as_completed(futs):
#                     r = f.result()
#                     if r.valid:
#                         valid.append(r)

#             log.info("[%s] attempted=%d/%d  valid=%d/%d",
#                         round_name, attempted, cfg.search_max_attempts,
#                         len(valid), cfg.search_max_sources)

#     # If we overshot, keep the best-scoring ones rather than first-come.
#     valid.sort(key=lambda s: s.relevance_score, reverse=True)

#     if not valid:
#         log.warning("Tried %d candidate URL(s), 0 came back valid for '%s'.", attempted, part_number)
#     else:
#         log.info("Final: %d/%d valid source(s) after %d attempt(s).",
#                     min(len(valid), cfg.search_max_sources), cfg.search_max_sources, attempted)

#     return valid[: cfg.search_max_sources]


# def _run_query_new_domains(q: str, cfg: Settings, tried_domains: set[str], multiplier: int) -> list[Source]:
#     """Run one DDG query, return only sources on domains not already tried."""
#     out: list[Source] = []
#     seen_this_call: set[str] = set()
#     try:
#         with DDGS() as ddg:
#             for r in ddg.text(q, region="wt-wt", max_results=cfg.search_max_sources * multiplier):
#                 url = r.get("href", "")
#                 if not url or any(b in url for b in cfg.blocked_domains):
#                     continue
#                 d = _domain(url)
#                 if d in tried_domains or d in seen_this_call:
#                     continue
#                 seen_this_call.add(d)
#                 out.append(Source(url=url, title=r.get("title", ""), snippet=r.get("body", "")))
#     except Exception as exc:
#         log.warning("DDG error on query '%s': %s", q, exc)
#     return out


"""
searcher.py — Web search + parallel scraping + relevance filtering.

DISCOVERY STRATEGY (gather_valid_sources):
  Step 1: ONE plain query, no site: restriction at all. Cheaper than
          firing a separate site:-restricted query per priority domain,
          and testing showed it already surfaces priority-domain pages
          (DigiKey, Octopart, manufacturer sites, etc.) directly — search
          engines already rank an exact part number highly on
          manufacturer/distributor domains without being told to.
  Step 2: That query's results are split into priority-domain hits
          (checked against cfg.priority_domains — config-driven, nothing
          hardcoded) vs. everything else. Priority-domain hits are
          scraped FIRST.
  Step 3: If still short of the surplus target, the non-priority hits
          from that same query are scraped next.
  Step 4: ONLY if still short after both buckets — fall back to
          per-domain site: queries, cfg.priority_domains IN .env ORDER,
          ONE domain per query (never OR'd together — multi-domain OR'd
          site: queries were found to return empty/near-empty results
          from these search backends even when each individual domain
          actually has the part).
  Step 5: Still short — broader open-web fallback queries (different
          phrasing, still no site: restriction).
  A hard ceiling (cfg.search_max_attempts) bounds total candidate URLs
  scraped across every step.

BEST-OF-SURPLUS RANKING:
  The loop doesn't stop the instant it reaches cfg.search_max_sources —
  it keeps gathering (up to cfg.search_surplus_x times that target, or
  the attempt ceiling) so there's an actual pool to rank from. Only then
  are all gathered valid sources ranked by relevance_score and truncated
  to the final cfg.search_max_sources. This is what makes "best N" mean
  something instead of "first N that happened to work". Scraping is
  parallel throughout (ThreadPoolExecutor) — gathering a surplus costs
  more total scrape work, not more wall-clock time per item.

RELEVANCE FILTERING (RAG, not a hardcoded keyword list):
  1. Read the ENTIRE scraped page, no cutoff.
  2. Split it into paragraph-sized chunks.
  3. Embed the part-number query ONCE per run, embed all of a page's
     chunks in a SINGLE batched Ollama call, rank by cosine similarity.
  4. Keep the highest-scoring chunks, up to the character budget.
  5. ONLY this filtered text is stored in source.content.
  6. The top chunk's similarity score is kept as source.relevance_score —
     used both for RAG filtering quality and for best-of-surplus ranking.
  Fails closed to plain truncation if embeddings are unavailable.

HARD RELEVANCE GATE (_mentions_part):
  Embedding only RANKS chunks — even an off-topic page still returns
  "the least-bad" chunks. So before any ranking, the part number must
  (fuzzily) appear on the page at all, or the page is rejected outright
  before it ever reaches the LLM.
"""

from __future__ import annotations

import difflib
import math
import re
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS

from .config import Settings
from .llm_client import embed_batch
from .models import Source

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants (behavior-neutral — not domain knowledge, safe to keep in code)
# ---------------------------------------------------------------------------

_SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_CHUNK_TARGET_WORDS = 40  # paragraph-chunk size fed to the embedder

# Pinned subset of ddgs backends that actually return results reliably.
# ddgs's default "auto" fans out across ~8 engines — several fail outright
# in practice (wikipedia: DNS error every call; startpage: CAPTCHA wall;
# mojeek: 403). "bing" is not a valid backend name for this library.
_SEARCH_BACKENDS = "google,duckduckgo,brave"


# ---------------------------------------------------------------------------
# Query builders
# ---------------------------------------------------------------------------

def build_plain_query(part_number: str, manufacturer: str | None) -> str:
    """No site: restriction at all — this is Step 1, tried first."""
    pn = part_number.strip()
    mf = (manufacturer or "").strip()
    return f"{mf} {pn} datasheet".strip() if mf else f"{pn} datasheet"


def build_fallback_queries(part_number: str, manufacturer: str | None) -> list[str]:
    """
    Broader open-web queries, different phrasing than the plain query.
    Used only as a last resort (Step 5) when priority-domain hits, other
    hits, AND per-domain site: queries all still haven't found enough.
    """
    pn = part_number.strip()
    mf = (manufacturer or "").strip()

    if mf:
        queries = [
            f"{mf} {pn} datasheet specifications",
            f'"{pn}" {mf} component technical',
        ]
    else:
        queries = [
            f"{pn} datasheet specifications",
            f'"{pn}" electronic component technical',
        ]

    # No quotes on purpose — lets pn match as a prefix/substring across a
    # family/series listing page, where multiple real candidates for a
    # partial pn live.
    queries.append(f"{pn} series family datasheet")
    return queries


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------

def _domain(url: str) -> str:
    return re.sub(r"https?://(www\.)?", "", url).split("/")[0].lower()


def _is_priority(url: str, cfg: Settings) -> bool:
    d = _domain(url)
    return any(p in d for p in cfg.priority_domains)


# ---------------------------------------------------------------------------
# Hard relevance gate — does this page actually mention the part at all?
# ---------------------------------------------------------------------------

def _normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _fuzzy_contains(needle: str, haystack: str, threshold: float) -> bool:
    n = len(needle)
    if n == 0 or len(haystack) < n:
        return False
    step = max(1, n // 4)
    best = 0.0
    for i in range(0, len(haystack) - n + 1, step):
        window = haystack[i:i + n]
        ratio = difflib.SequenceMatcher(None, needle, window).ratio()
        if ratio > best:
            best = ratio
            if best >= threshold:
                return True
    return False


def _mentions_part(text: str, part_number: str, cfg: Settings) -> bool:
    needle = _normalize(part_number)
    if not needle:
        return True
    hay = _normalize(text)

    # 1) Direct substring — covers exact matches AND "query is a prefix
    #    of the full part shown on the page".
    if needle in hay:
        return True

    # 2) Prefix match — "page shows a truncated/reformatted version of a
    #    query that was actually complete". Require >=70% char overlap.
    if len(needle) >= 4:
        for cut in range(len(needle), 3, -1):
            if cut / len(needle) < 0.7:
                break
            if needle[:cut] in hay:
                return True

    # 3) Fuzzy fallback — minor formatting/OCR/typo differences. Longer
    #    identifiers only, to avoid false positives on short ones.
    if cfg.fuzzy_match_enabled and len(needle) >= 6:
        return _fuzzy_contains(needle, hay, cfg.fuzzy_match_threshold)

    return False


# ---------------------------------------------------------------------------
# Relevance filtering — RAG, no hardcoded keyword list
# ---------------------------------------------------------------------------

def _chunk_text(text: str) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    for p in paras:
        words = p.split()
        if len(words) <= _CHUNK_TARGET_WORDS * 2:
            chunks.append(p)
        else:
            for i in range(0, len(words), _CHUNK_TARGET_WORDS):
                chunks.append(" ".join(words[i:i + _CHUNK_TARGET_WORDS]))
    return chunks


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _relevant_text(text: str, qvec: list[float] | None, max_chars: int,
                    cfg: Settings) -> tuple[str, float]:
    """
    Returns (filtered_text, top_chunk_score). The score is the best single
    chunk's cosine similarity to the query — used both to decide what text
    to keep and to rank valid sources against each other later.
    """
    if qvec is None:
        return text[:max_chars], 0.0

    chunks = _chunk_text(text)
    if not chunks:
        return text[:max_chars], 0.0

    chunk_vecs = embed_batch(chunks, cfg)
    if not chunk_vecs:
        return text[:max_chars], 0.0

    ranked = sorted(zip(chunks, chunk_vecs), key=lambda cv: _cosine(qvec, cv[1]), reverse=True)
    top_score = _cosine(qvec, ranked[0][1]) if ranked else 0.0

    out: list[str] = []
    total = 0
    for chunk, _ in ranked:
        if total + len(chunk) + 2 > max_chars:
            continue
        out.append(chunk)
        total += len(chunk) + 2
        if total >= max_chars * 0.95:
            break

    filtered = "\n\n".join(out) if out else text[:max_chars]
    return filtered, top_score


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------

_STRIP_TAGS = ["script", "style", "nav", "footer", "header",
               "aside", "form", "noscript", "svg", "img",
               "iframe", "template"]


def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")

    for tag in soup(_STRIP_TAGS):
        tag.decompose()

    main = (
        soup.find("main") or
        soup.find("article") or
        soup.find(id=re.compile(r"content|main|product|detail", re.I)) or
        soup.find(class_=re.compile(r"product|spec|detail|datasheet|description", re.I)) or
        soup.body
    )

    text = (main or soup).get_text(separator="\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


_playwright_available: bool | None = None


def _playwright_fetch(url: str, cfg: Settings) -> str | None:
    """
    Setup (one-time): pip install playwright && playwright install chromium
    """
    global _playwright_available

    if not cfg.playwright_enabled or _playwright_available is False:
        return None

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        if _playwright_available is None:
            log.warning(
                "Playwright not installed — JS-rendered pages will be "
                "skipped instead of rendered. Install with: "
                "pip install playwright && playwright install chromium"
            )
        _playwright_available = False
        return None

    _playwright_available = True
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent=_SCRAPE_HEADERS["User-Agent"])
                page.set_default_timeout(cfg.playwright_timeout_ms)
                try:
                    page.goto(url, wait_until="networkidle", timeout=cfg.playwright_timeout_ms)
                except Exception:
                    pass
                return page.content()
            finally:
                browser.close()
    except Exception as exc:
        log.debug("Playwright render failed [%s]: %s", url, exc)
        return None


def _scrape_one(source: Source, timeout: int, chunk: int, qvec: list[float] | None,
                 cfg: Settings, part_number: str) -> Source:
    raw_text = ""
    static_failed = False

    try:
        resp = requests.get(
            source.url,
            headers=_SCRAPE_HEADERS,
            timeout=timeout,
            allow_redirects=True,
        )
        resp.raise_for_status()
        raw_text = _html_to_text(resp.text)
    except Exception as exc:
        static_failed = True
        log.debug("Static fetch failed [%s]: %s", source.url, exc)

    rendered = False
    if cfg.playwright_enabled and (static_failed or len(raw_text.strip()) < cfg.playwright_min_chars):
        log.debug(
            "Static content too sparse (%d chars) or fetch failed — "
            "retrying with headless browser [%s]", len(raw_text.strip()), source.url,
        )
        html = _playwright_fetch(source.url, cfg)
        if html:
            rendered_text = _html_to_text(html)
            if len(rendered_text.strip()) > len(raw_text.strip()):
                raw_text = rendered_text
                rendered = True

    if not raw_text.strip():
        source.reason = "fetch_failed"
        return source

    if cfg.require_part_match and not _mentions_part(raw_text, part_number, cfg):
        source.content = ""
        source.valid = False
        source.reason = "no_part_match"
        log.debug("Rejected (part number not found on page) [%s]", source.url)
        return source

    source.content, source.relevance_score = _relevant_text(raw_text, qvec, chunk, cfg)
    source.valid = len(source.content.strip()) > 80
    if rendered:
        source.reason = "rendered_js"

    return source


# ---------------------------------------------------------------------------
# Search execution helper — shared by every step
# ---------------------------------------------------------------------------

def _run_query_new_domains(q: str, cfg: Settings, tried_domains: set[str],
                            multiplier: int = 3) -> list[Source]:
    out: list[Source] = []
    seen_this_call: set[str] = set()
    log.info("Search query: %s", q)
    try:
        with DDGS() as ddg:
            for r in ddg.text(
                q,
                region="wt-wt",
                max_results=cfg.search_max_sources * multiplier,
                backend=_SEARCH_BACKENDS,
            ):
                url = r.get("href", "")
                if not url or any(b in url for b in cfg.blocked_domains):
                    continue
                d = _domain(url)
                if d in tried_domains or d in seen_this_call:
                    continue
                seen_this_call.add(d)
                out.append(Source(url=url, title=r.get("title", ""), snippet=r.get("body", "")))
    except Exception as exc:
        log.warning("Search error on query '%s': %s", q, exc)
    return out


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def gather_valid_sources(part_number: str, manufacturer: str | None, cfg: Settings) -> list[Source]:
    """
    Returns the best cfg.search_max_sources valid sources, sorted by
    relevance_score descending, gathered per the strategy documented at
    the top of this file.
    """
    qvec: list[float] | None = None
    if cfg.embed_enabled:
        q = f"{part_number} {manufacturer or ''} datasheet specifications".strip()
        vecs = embed_batch([q], cfg)
        qvec = vecs[0] if vecs else None
        if qvec is None:
            log.info(
                "Embedding model '%s' unavailable — relevance filtering will "
                "fall back to plain truncation this run.", cfg.embed_model,
            )

    surplus_target = cfg.search_max_sources * cfg.search_surplus_x

    valid: list[Source] = []
    tried_domains: set[str] = set()
    attempted = 0

    def _remaining() -> bool:
        return len(valid) < surplus_target and attempted < cfg.search_max_attempts

    def _scrape_batch(candidates: list[Source]) -> None:
        nonlocal attempted
        if not candidates:
            return
        budget = cfg.search_max_attempts - attempted
        if budget <= 0:
            return
        batch = candidates[:budget]
        attempted += len(batch)
        for s in batch:
            tried_domains.add(_domain(s.url))

        with ThreadPoolExecutor(max_workers=cfg.scrape_workers) as pool:
            futures = [
                pool.submit(_scrape_one, s, cfg.scrape_timeout, cfg.scrape_chunk_chars,
                            qvec, cfg, part_number)
                for s in batch
            ]
            for fut in as_completed(futures):
                r = fut.result()
                if r.valid:
                    valid.append(r)

    # --- Step 1: ONE plain query, no site: restriction --------------------
    plain_q = build_plain_query(part_number, manufacturer)
    candidates = _run_query_new_domains(plain_q, cfg, tried_domains, multiplier=6)

    priority_hits = [c for c in candidates if _is_priority(c.url, cfg)]
    other_hits = [c for c in candidates if c not in priority_hits]

    log.info("[plain] %d candidate(s) — %d on priority domains, %d other",
              len(candidates), len(priority_hits), len(other_hits))

    # --- Step 2: scrape priority-domain hits first -------------------------
    if priority_hits:
        _scrape_batch(priority_hits)
        log.info("[plain-priority] attempted=%d/%d  valid=%d (surplus target %d)",
                  attempted, cfg.search_max_attempts, len(valid), surplus_target)

    # --- Step 3: still short? scrape the rest of that same query's hits ---
    if _remaining() and other_hits:
        _scrape_batch(other_hits)
        log.info("[plain-other] attempted=%d/%d  valid=%d (surplus target %d)",
                  attempted, cfg.search_max_attempts, len(valid), surplus_target)

    # --- Step 4: still short? per-domain site: queries, .env order --------
    if _remaining():
        for domain in cfg.priority_domains:
            if not _remaining():
                break
            q = f"{part_number} site:{domain}"
            fresh = _run_query_new_domains(q, cfg, tried_domains, multiplier=2)
            if fresh:
                _scrape_batch(fresh)
                log.info("[site:%s] attempted=%d/%d  valid=%d (surplus target %d)",
                          domain, attempted, cfg.search_max_attempts, len(valid), surplus_target)

    # --- Step 5: still short? broader open-web fallback queries -----------
    if _remaining():
        for q in build_fallback_queries(part_number, manufacturer):
            if not _remaining():
                break
            fresh = _run_query_new_domains(q, cfg, tried_domains, multiplier=3)
            if fresh:
                _scrape_batch(fresh)
                log.info("[fallback] attempted=%d/%d  valid=%d (surplus target %d)",
                          attempted, cfg.search_max_attempts, len(valid), surplus_target)

    # --- Rank everything gathered, keep only the best target-many ---------
    valid.sort(key=lambda s: s.relevance_score, reverse=True)
    kept = valid[: cfg.search_max_sources]
    dropped = len(valid) - len(kept)

    if not valid:
        log.warning(
            "Tried %d candidate URL(s), 0 came back valid for '%s'. "
            "Either it's not indexed anywhere, or try --manufacturer.",
            attempted, part_number,
        )
    else:
        log.info("Gathered %d valid source(s) after %d attempt(s) — keeping "
                  "the best %d (dropped %d lower-relevance ones):",
                  len(valid), attempted, len(kept), max(dropped, 0))
        for s in kept:
            log.info("  KEEP  score=%.3f  %d chars  %s", s.relevance_score, len(s.content), s.url)
        for s in valid[len(kept):]:
            log.info("  DROP  score=%.3f  %s", s.relevance_score, s.url)

    return kept