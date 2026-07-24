
"""
extractor.py — LLM-based extraction + multi-source aggregation.

Multi-candidate support:
  A queried identifier is not always a single, complete, unique part
  number — it can be partial (a prefix / family code / distributor
  catalog stub) that legitimately matches several distinct real parts.
  Every extraction path here ALWAYS deals in lists of candidates:
    - exact/complete identifier    → list of exactly one candidate
    - partial/ambiguous identifier → list of up to cfg.max_matches
      candidates, each tagged with its own "matched_part_number"
    - nothing found at all         → list of one low-confidence,
      all-N/A candidate. The LLM is never allowed to return nothing.

Two LLM passes per candidate:
  1. extract()   — structured JSON extraction (parallel where applicable)
  2. summarize() — synthesis pass, run once per resolved candidate

SOURCE GROUND TRUTH:
  The scraped page's real URL is known to the pipeline before extraction
  ever runs — there's no reason to make the LLM guess it from page text,
  which it does unreliably. _extract_one injects the real URL into every
  candidate's source.source_url AFTER the LLM call, always overriding
  whatever the LLM guessed. aggregate() merges that nested "source"
  object field-by-field across a group — this used to be silently
  dropped, which is why final results showed "Source: N/A (N/A)"
  regardless of what individual sources actually found.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .config import Settings
from .llm_client import call, call_with_sources
from .models import Source
from .jsonutil import parse_json_list_or_object

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_CANDIDATE_SCHEMA = """\
{{
  "matched_part_number": "the specific full part number this object describes",
  "manufacturer":  "manufacturer name if identifiable, else N/A",
  "description":   "one-line component description",
  "category":      "component type (e.g. Microcontroller, Op-Amp, MOSFET, Capacitor, etc.)",
  "package":       "physical package (DIP-8, QFN-32, SOT-23, etc.)",
  "compliance":    "regulatory status by name, e.g. 'RoHS: Compliant; REACH: Compliant' — name each regulation mentioned and its status, not just yes/no",
  "availability":  "lifecycle/stock status (Active / Obsolete / NRND / In Stock / Out of Stock / N/A)",
  "source": {{
      "source_name": "Manufacturer | DigiKey | Mouser | Arrow | Newark | RS | Farnell | LCSC | Octopart | N/A",
      "source_type": "Manufacturer | Distributor | Aggregator | Search Result | Unknown",
      "source_url": "URL of the page where this part information was obtained, else N/A",
      "datasheet_url": "direct PDF datasheet URL if available, else N/A"
  }},
  "specifications": {{
      "Supply Voltage": "3.3V",
      "Package": "SOT-23-5"
  }},
  "confidence": "high if clearly identified, medium if partial match, low if unrelated/unknown"
}}"""

_EXTRACT_PROMPT = """\
You are an expert electronics component database.
Extract ONLY facts present in the scraped text below. Do not invent data.

Identifier being researched: {part_number}{mfr_hint}
(This identifier may be COMPLETE or PARTIAL — see rules below.)

=== SCRAPED PAGE TEXT ===
{content}
=== END ===

Respond with ONLY a JSON ARRAY of candidate objects, each using exactly
these keys:

[
""" + _CANDIDATE_SCHEMA + """
]

Rules:
- If this page is about exactly ONE part matching the identifier, return
  an array with exactly one object, and set "matched_part_number" to that
  part's full number (same as the identifier if it was already complete).
- If the identifier is a PARTIAL/PREFIX match and this page lists several
  DISTINCT part numbers that all start with or otherwise match it (e.g. a
  family/series table), return one object PER distinct part number found
  on this page, up to {max_matches} objects. Do not invent parts that
  aren't actually on the page.
- If the page is not about this identifier at all, return an array with
  one object: matched_part_number="{part_number}", confidence="low", all
  other fields="N/A". Never return an empty array, null, or prose.
- specifications must include every electrical/mechanical parameter
  present: supply voltage, output current, frequency, operating temp,
  package pins, logic levels, quiescent current, gain, breakdown voltage
  — whatever exists for that specific candidate.
- Return ONLY the JSON array. No markdown fences. No explanation.\
"""

_SUMMARIZE_PROMPT = """\
You are a senior electronics engineer writing a component brief.

Part: {part_number}{mfr_hint}

Data extracted from {n} web source(s):
{extractions}

Write a factual technical summary in 4-6 sentences covering:
1. What the component is and its primary function
2. Key electrical specifications (be specific with numbers and units)
3. Typical applications or use cases
4. Package options, regulatory compliance (name the specific regulation and
   its status, e.g. RoHS/REACH), and availability / lifecycle status

Do NOT invent any specifications not present in the data above.
Write plain prose. No bullet points. No markdown.\
"""

_DIRECT_PROMPT = """\
You are an expert electronics component database. You have access to a \
Google Search tool — use it whenever you're not already certain, especially \
to resolve distributor/catalog numbers or partial identifiers into real \
manufacturer parts.

Identifier: {part_number}{mfr_hint}
(This identifier may be COMPLETE, PARTIAL, or a distributor SKU — see rules.)

IMPORTANT — distributor catalog numbers:
Many identifiers you'll be given are NOT the manufacturer's own part number —
they're a distributor's internal SKU for that part. Recognize common
suffixes/patterns (this list is illustrative, not exhaustive):
  - Digi-Key:  ends in "-ND" (e.g. "1568-16789-ND")
  - Mouser:    contains a Mouser catalog prefix (numeric-dash-numeric)
  - Arrow, Newark, RS Components, etc. also use their own SKU formats.
If the identifier looks like a distributor SKU, SEARCH for it first to find
which real component it refers to, THEN answer about that real component.

IMPORTANT — partial identifiers:
The identifier may be a PREFIX, family code, or otherwise incomplete part
number that legitimately matches MULTIPLE distinct real components (possibly
from different manufacturers) — e.g. a resistor series code that covers many
resistance values, or a truncated part number missing a suffix. In that
case, search for and enumerate the DISTINCT real parts that identifier
could refer to, up to {max_matches} of the most likely/common ones. Do not
silently pick just one and hide the ambiguity, and do not give up and
return nothing just because the identifier alone isn't unique.

Respond with ONLY a JSON ARRAY of candidate objects, each using exactly
these keys:

[
""" + _CANDIDATE_SCHEMA + """
]

Rules:
- Exactly ONE object if the identifier resolves to one specific real part
  (this includes distributor SKUs that resolve to one real component — that
  IS a high-confidence single match, not low confidence).
- Multiple objects (up to {max_matches}) if the identifier is genuinely
  partial/ambiguous and matches several distinct real parts — one object
  per distinct part, each with its own "matched_part_number", ordered from
  most to least likely/common.
- If a genuine search attempt still turns up nothing at all, return an
  array with ONE object: matched_part_number="{part_number}", confidence="low",
  description/manufacturer/package/compliance/availability="N/A",
  specifications={{}}, and source={{"source_name":"N/A","source_type":"N/A",
  "source_url":"N/A","datasheet_url":"N/A"}}. Never return an empty array,
  null, or prose — always return valid JSON matching the schema above.
- Do NOT fabricate any URL (source_url or datasheet_url) — only include one
  you're confident is real; otherwise use "N/A".
- specifications must include every electrical/mechanical/interface
  parameter you know for that specific candidate, keyed by the actual
  parameter name (not a placeholder).
- Return ONLY the JSON array. No markdown fences. No explanation.\
"""

_EXTRACT_COMBINED_PROMPT = """\
You are an expert electronics component database.
Below are RELEVANCE-FILTERED excerpts from {n} web sources — each already
trimmed to only the text judged most relevant to this identifier, so treat
all of it as worth reading, not raw noise. Extract ONLY facts actually
present across these excerpts. Do not invent data.

Identifier being researched: {part_number}{mfr_hint}
(This identifier may be COMPLETE or PARTIAL — see rules below.)

{sources_block}

Respond with ONLY a JSON ARRAY of candidate objects, each using exactly
these keys:

[
""" + _CANDIDATE_SCHEMA + """
]

Rules:
- If the excerpts are about exactly ONE part matching the identifier,
  return an array with exactly one object.
- If the identifier is a PARTIAL/PREFIX match and the excerpts contain
  several DISTINCT part numbers that all match it (e.g. a family/series
  table), return one object PER distinct part number actually present in
  the excerpts, up to {max_matches} objects. Do not invent parts not
  actually present in the excerpts.
- If a fact for a given part appears in multiple sources, use it once —
  don't duplicate.
- If NONE of the excerpts are about this identifier, return an array with
  one object: matched_part_number="{part_number}", confidence="low", all
  other fields="N/A". Never return an empty array, null, or prose.
- specifications must include every electrical/mechanical parameter
  present anywhere in the excerpts for that specific candidate.
- Return ONLY the JSON array. No markdown fences. No explanation.\
"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_empty(val) -> bool:
    return not val or str(val).strip().lower() in ("n/a", "none", "null", "")


def _has_real_data(cand: dict) -> bool:
    scalar_keys = ("manufacturer", "description", "category", "package",
                   "compliance", "availability")
    if any(not _is_empty(cand.get(k)) for k in scalar_keys):
        return True
    src = cand.get("source") or {}
    if any(not _is_empty(v) for v in src.values()):
        return True
    specs = cand.get("specifications") or {}
    return bool(specs) and any(not _is_empty(v) for v in specs.values())


def _first_valid(*values) -> str:
    for v in values:
        if not _is_empty(v):
            return str(v).strip()
    return "N/A"


def _normalize_key(s: str, fallback: str) -> str:
    s = (s or "").strip()
    if _is_empty(s):
        s = fallback
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _domain(url: str) -> str:
    return re.sub(r"https?://(www\.)?", "", url).split("/")[0].lower()


def _guess_source_name_type(url: str, cfg: Settings) -> tuple[str, str]:
    """
    Cheap, generic fallback used ONLY when the LLM left source_name/
    source_type empty — derives a human-readable name from the domain
    itself (no per-site hardcoded mapping). source_type is "Priority
    Source" if the domain is in cfg.priority_domains, else "Web Source".
    """
    d = _domain(url)
    label = d.split(".")[0].capitalize() if d else "N/A"
    kind = "Priority Source" if any(p in d for p in cfg.priority_domains) else "Web Source"
    return label, kind


# ---------------------------------------------------------------------------
# Direct extraction — cloud providers, no search/scrape at all
# ---------------------------------------------------------------------------

def extract_direct(part_number: str, manufacturer: str | None, cfg: Settings) -> tuple[list[dict], list[dict]]:
    mfr_hint = f" by {manufacturer}" if manufacturer else ""
    prompt = _DIRECT_PROMPT.format(
        part_number=part_number, mfr_hint=mfr_hint, max_matches=cfg.max_matches,
    )

    log.info("→ direct extraction (provider=%s, no search/scrape, max_matches=%d)",
              cfg.llm_provider, cfg.max_matches)
    start = time.monotonic()
    try:
        raw, sources = call_with_sources(prompt, cfg)
        elapsed = time.monotonic() - start
        candidates = parse_json_list_or_object(raw)
        if not candidates:
            log.warning("✗ unparseable/empty %6.1fs — raw response: %r", elapsed, raw[:200] if raw else raw)
            return [{
                "matched_part_number": part_number,
                "confidence": "low",
            }], sources
        candidates = candidates[: cfg.max_matches]
        log.info("✓ done %6.1fs  [%d candidate(s), %d source(s)]", elapsed, len(candidates), len(sources))
        return candidates, sources
    except Exception as exc:
        elapsed = time.monotonic() - start
        log.warning("✗ failed %6.1fs (%s)", elapsed, exc)
        return [{
            "matched_part_number": part_number,
            "confidence": "low",
        }], []


# ---------------------------------------------------------------------------
# Combined extraction — ONE LLM call over all sources' relevant text
# ---------------------------------------------------------------------------

def extract_combined(sources: list[Source], part_number: str,
                      manufacturer: str | None, cfg: Settings) -> list[dict]:
    if not sources:
        return []

    mfr_hint = f" by {manufacturer}" if manufacturer else ""
    blocks = []
    for s in sources:
        if not s.content.strip():
            continue
        blocks.append(f"--- SOURCE: {s.url} ---\n{s.content}")
    sources_block = "\n\n".join(blocks)

    prompt = _EXTRACT_COMBINED_PROMPT.format(
        part_number=part_number,
        mfr_hint=mfr_hint,
        n=len(sources),
        sources_block=sources_block,
        max_matches=cfg.max_matches,
    )

    log.info("→ combined extraction over %d source(s), one LLM call (%d chars total, max_matches=%d)",
              len(sources), len(sources_block), cfg.max_matches)
    start = time.monotonic()
    try:
        raw = call(prompt, cfg)
        elapsed = time.monotonic() - start
        candidates = parse_json_list_or_object(raw)
        if not candidates:
            log.warning("✗ unparseable %6.1fs", elapsed)
            return []
        candidates = candidates[: cfg.max_matches]
        log.info("✓ done %6.1fs  [%d candidate(s)]", elapsed, len(candidates))
        return candidates
    except Exception as exc:
        elapsed = time.monotonic() - start
        log.warning("✗ failed %6.1fs (%s)", elapsed, exc)
        return []


# ---------------------------------------------------------------------------
# Per-source extraction
# ---------------------------------------------------------------------------

def _extract_one(source: Source, part_number: str, manufacturer: str | None, cfg: Settings) -> list[dict]:
    mfr_hint = f" by {manufacturer}" if manufacturer else ""
    prompt = _EXTRACT_PROMPT.format(
        part_number=part_number,
        mfr_hint=mfr_hint,
        content=source.content,
        max_matches=cfg.max_matches,
    )

    log.info("→ extracting  %s  (%d chars)", source.url, len(source.content))
    start = time.monotonic()

    try:
        raw = call(prompt, cfg)
        elapsed = time.monotonic() - start
        candidates = parse_json_list_or_object(raw)
        if candidates:
            for c in candidates:
                c["_source_url"] = source.url
                # Ground truth: we ALWAYS know which page this came from —
                # never trust the LLM to have correctly reported it from
                # page text. Fill name/type only if the LLM left them
                # empty; always override source_url with the real one.
                src = c.get("source") or {}
                guessed_name, guessed_type = _guess_source_name_type(source.url, cfg)
                if _is_empty(src.get("source_name")):
                    src["source_name"] = guessed_name
                if _is_empty(src.get("source_type")):
                    src["source_type"] = guessed_type
                src["source_url"] = source.url
                if "datasheet_url" not in src:
                    src["datasheet_url"] = "N/A"
                c["source"] = src
            log.info("✓ done %6.1fs  %s  [%d candidate(s)]", elapsed, source.url, len(candidates))
        else:
            log.warning("✗ unparseable %6.1fs  %s", elapsed, source.url)
        return candidates

    except Exception as exc:
        elapsed = time.monotonic() - start
        log.warning("✗ failed %6.1fs  %s  (%s)", elapsed, source.url, exc)
        return []


def extract_parallel(sources: list[Source], part_number: str,
                      manufacturer: str | None, cfg: Settings) -> list[dict]:
    """
    Run LLM extraction for every source in parallel (subject to the LLM
    server's own concurrency limits). Each source can yield MULTIPLE
    candidates — this returns the flattened list; aggregate() groups them.
    """
    if not sources:
        return []

    results: list[dict] = []
    workers = min(len(sources), cfg.scrape_workers)

    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {
        pool.submit(_extract_one, s, part_number, manufacturer, cfg): s
        for s in sources
    }

    try:
        for fut in as_completed(futures):
            results.extend(fut.result())
    except KeyboardInterrupt:
        pending = sum(1 for f in futures if not f.done())
        log.warning("Interrupted — abandoning %d in-flight call(s), exiting now.", pending)
        pool.shutdown(wait=False, cancel_futures=True)
        os._exit(130)

    log.info("Extractions completed: %d source(s) → %d raw candidate(s)", len(sources), len(results))
    return results


# ---------------------------------------------------------------------------
# Aggregation — groups candidates by matched_part_number, THEN merges
# ---------------------------------------------------------------------------

_CONF_ORDER = {"high": 0, "medium": 1, "low": 2}


def aggregate(extractions: list[dict], part_number: str, cfg: Settings) -> list[dict]:
    """
    Groups raw per-source extractions by matched_part_number, merges
    fields high-confidence-wins, returns up to cfg.max_matches groups.

    The nested "source" dict (source_name/source_type/source_url/
    datasheet_url) is merged field-by-field the same way as the scalar
    fields — this was previously dropped entirely, which is why final
    results always showed "Source: N/A (N/A)".
    """
    if not extractions:
        return []

    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for ext in extractions:
        pn_key = _normalize_key(ext.get("matched_part_number", ""), part_number)
        mfr_key = re.sub(r"[^a-z0-9]", "", str(ext.get("manufacturer") or "").lower())
        key = f"{pn_key}|{mfr_key}" if mfr_key else pn_key
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(ext)

    scalar_keys = ["manufacturer", "description", "category", "package",
                   "compliance", "availability"]
    source_keys = ["source_name", "source_type", "source_url", "datasheet_url"]
    merged_list: list[dict] = []

    for key in order:
        group = groups[key]
        sorted_group = sorted(group, key=lambda x: _CONF_ORDER.get(x.get("confidence", "low"), 2))

        merged: dict = {
            "matched_part_number": _first_valid(*(g.get("matched_part_number") for g in group)) or part_number,
            "manufacturer": "N/A",
            "description": "N/A", "category": "N/A", "package": "N/A",
            "compliance": "N/A", "availability": "N/A",
            "source": {
                "source_name": "N/A", "source_type": "N/A",
                "source_url": "N/A", "datasheet_url": "N/A",
            },
            "specifications": {}, "confidence": "low",
        }
        for ext in sorted_group:
            for k in scalar_keys:
                if _is_empty(merged[k]):
                    merged[k] = _first_valid(ext.get(k))

            ext_src = ext.get("source") or {}
            for sk in source_keys:
                if _is_empty(merged["source"][sk]):
                    merged["source"][sk] = _first_valid(ext_src.get(sk))

            for spk, spv in (ext.get("specifications") or {}).items():
                if spk and not _is_empty(spv) and spk not in merged["specifications"]:
                    merged["specifications"][spk] = str(spv)

        confs = [e.get("confidence", "low") for e in group]
        if "high" in confs:
            merged["confidence"] = "high"
        elif "medium" in confs:
            merged["confidence"] = "medium"

        merged_list.append(merged)

    merged_list.sort(key=lambda m: _CONF_ORDER.get(m.get("confidence", "low"), 2))
    return merged_list[: cfg.max_matches]


# ---------------------------------------------------------------------------
# Summarization
# ---------------------------------------------------------------------------

def summarize(extractions: list[dict], part_number: str,
              manufacturer: str | None, cfg: Settings) -> str:
    if not extractions:
        return "Insufficient data to generate summary."

    useful = [
        {k: v for k, v in e.items() if k != "_source_url" and not _is_empty(v)}
        for e in extractions if e.get("confidence") in ("high", "medium")
    ]
    if not useful:
        if not any(_has_real_data(e) for e in extractions):
            return ("No verified information could be found for this part. "
                    "It may not exist, or the identifier could not be resolved.")
        useful = extractions

    mfr_hint = f" by {manufacturer}" if manufacturer else ""
    prompt = _SUMMARIZE_PROMPT.format(
        part_number=part_number, mfr_hint=mfr_hint,
        n=len(extractions), extractions=json.dumps(useful, indent=2),
    )

    log.info("→ summarizing %d extraction(s)...", len(extractions))
    start = time.monotonic()
    try:
        result = call(prompt, cfg).strip()
        log.info("✓ summary done %.1fs", time.monotonic() - start)
        return result
    except Exception as exc:
        log.warning("✗ summarization failed %.1fs (%s)", time.monotonic() - start, exc)
        return "Summary unavailable."







