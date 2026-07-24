# partlookup

Part number lookup: web search → scrape → LLM extraction → summary.

## What changed in this version (speed + visibility fixes)

**1. Relevant-content filtering (RAG, not a keyword list)**
`searcher.py` no longer sends "the first N characters of a scraped page"
to the LLM. Instead, `_relevant_text()`:
1. Reads the ENTIRE scraped page, no early cutoff.
2. Splits it into paragraph-sized chunks and embeds all of them in one
   batched Ollama call (`EMBED_MODEL`), alongside a single embedding of
   the part-number query.
3. Ranks chunks by cosine similarity to the query and keeps the
   highest-scoring ones, in original order, up to `SCRAPE_CHUNK_CHARS`.
   The top chunk's score doubles as that source's `relevance_score`, used
   later to rank sources against each other (best-of-surplus selection).

If the embedding model isn't available (not pulled, Ollama down, etc.)
this fails closed to plain truncation instead of erroring.

This means relevant specs are found and kept **no matter where they sit
on the page** — the character budget only limits *how much relevant
text* gets sent, not *how much of the page gets looked at*.

This filtering — and the whole discover/scrape/extract pipeline described
above — only runs when `LLM_PROVIDER=ollama`. Other providers behave very
differently; see "Gemini AI Integration" below.

**2. Shorter LLM responses**
`LLM_MAX_TOKENS` (`.env`, default `1600`) caps the response length per
call. The extraction JSON is small, so a lower value here generates
faster without losing specs — see "Tuning speed further" below.

**3. Per-source progress logging**
`extractor.py` now logs the moment each source starts and finishes
extraction, with timing:
```
06:39:08 [INFO] → extracting  digikey.com/product/534-430 (1840 chars)
06:40:15 [INFO] ✓ done   67.1s  digikey.com/product/534-430  [2 candidate(s)]
```
No more silent multi-minute waits with no feedback.

**4. Per-call timeout**
`LLM_TIMEOUT` (`.env`, defaults to 120s if unset) is enforced in
`llm_client.py`. If a single source's LLM call takes too long, it's
abandoned and the pipeline moves on to the next source instead of
hanging indefinitely.

**5. Fast Ctrl+C**
Previously, interrupting could take ~5 minutes because Python waited for
all in-flight background threads to finish naturally. Now, `Ctrl+C`
during extraction cancels pending work and exits within ~1 second.

## Setup

```bash
python -m venv myenv
source myenv/bin/activate
pip install -r requirements.txt
```

If using the default `LLM_PROVIDER=ollama`, make sure Ollama is running,
then pull the model set in `.env` (`OLLAMA_MODEL`) plus the embedding
model used for relevance filtering (`EMBED_MODEL`):
```bash
ollama pull qwen2.5:14b-instruct   # or whatever OLLAMA_MODEL is set to
ollama pull nomic-embed-text       # EMBED_MODEL — used for RAG relevance filtering
```

(Optional) Some pages are JS-rendered and a plain HTTP fetch can't see
their content — install Playwright to render those too. The tool works
fine without it, it just skips such pages:
```bash
pip install playwright
playwright install chromium
```

## Gemini AI Integration

Setting `LLM_PROVIDER` to anything other than `ollama` (including `gemini`)
switches the whole pipeline into **direct mode** (`pipeline.py::run()`):
instead of the local discover → scrape → RAG-filter → extract flow used for
Ollama, it makes **one LLM call** and asks the model to answer from its own
knowledge — for Gemini specifically, optionally backed by its built-in
Google Search grounding tool, which lets it reliably resolve opaque
identifiers (e.g. distributor SKUs like DigiKey "-ND" numbers) that aren't
otherwise widely documented. Search/scrape-only settings — `SEARCH_MAX_SOURCES`,
`SCRAPE_CHUNK_CHARS`, `PRIORITY_DOMAINS`, `EXTRACT_MODE`, `EMBED_ENABLED`,
etc. — have no effect in this mode.

**1. Get an API key**
Create one at [Google AI Studio](https://aistudio.google.com/apikey).

**2. Configure `.env`**
Copy `env.sample` to `.env` if you haven't already, then set:
```bash
LLM_PROVIDER=gemini
GEMINI_API_KEY=your_api_key_here
GEMINI_MODEL=gemini-2.5-flash   # default; override if you want a different model
```

**3. Optional tuning vars** (already present in `env.sample`)
- `GEMINI_MAX_TOKENS` — response length cap specific to Gemini (falls back
  to `LLM_MAX_TOKENS` if unset).
- `GEMINI_GROUNDING_ENABLED` — enables Gemini's own real-time Google Search
  tool (on by default). When it cites sources, those URLs are surfaced as
  "Grounded sources" in the result output instead of an empty list.
- `MAX_MATCHES` — still applies: caps how many distinct part candidates
  Gemini can return for a partial/ambiguous identifier.

**4. No extra install needed**
`google-genai` is already pinned in `requirements.txt`, so the regular
`pip install -r requirements.txt` from Setup above covers it.

**5. Run it**
Same CLI as always — no command-line flags needed, the provider switch is
entirely driven by `.env`:
```bash
python main.py --part LM358
```

To go back to the full local search/scrape pipeline, set `LLM_PROVIDER`
back to `ollama`. Note that `anthropic`, `openai`, and `groq` also run in
direct mode like Gemini, but without Google Search grounding — they answer
purely from training data, so their results never have grounded sources.

## Usage

```bash
python main.py --part LM358
python main.py --part LM358 --manufacturer "Texas Instruments"
python main.py --part ATmega328P --manufacturer Microchip --json
python main.py --part IRF540N --debug
```

## Tuning speed further

All in `.env`:
- `LLM_MAX_TOKENS` — lower = faster responses, but too low may truncate specs.
- `SCRAPE_CHUNK_CHARS` — lower = less for the LLM to read, faster, but
  less headroom if a page has a lot of genuinely relevant content.
- `SEARCH_MAX_SOURCES` — fewer sources = less total waiting (Ollama
  processes sources one at a time by default).
- `OLLAMA_MODEL` (or the generic `LLM_MODEL` as a fallback) — try a
  smaller model (e.g. `qwen2.5:3b`, `phi3:mini`) for a bigger speed jump
  on CPU-only machines, at some accuracy cost.
- `LLM_PROVIDER=groq` (with `GROQ_API_KEY` set) — moves inference off
  your CPU entirely; typically the single biggest speed improvement if
  you don't need to stay fully local.
