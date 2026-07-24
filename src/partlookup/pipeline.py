
"""
pipeline.py — Orchestrates the full lookup.

Two modes, chosen automatically by cfg.llm_provider:

  ollama  → full pipeline: discover+scrape (best-of-surplus ranked) →
            staged extract (top N first, optionally ask to continue with
            the rest) → aggregate → summarize.
  anything else (gemini, anthropic, openai, groq)
          → direct mode: ONE LLM call using the provider's own knowledge.
            No search/scrape/embeddings. See extractor.extract_direct().

STAGED EXTRACTION (per_source mode only):
  Sources come back from gather_valid_sources already sorted best-first
  by relevance. Rather than extracting from all of them up front,
  extraction runs on the top cfg.initial_batch_size sources first (in
  parallel), producing a preview. If more sources remain and
  cfg.interactive_continue is on, the user is asked whether to process
  the rest for a fuller/more confident answer, or stop with what's
  already there. If stdin isn't an interactive terminal (e.g. running
  from a script/cron), it auto-continues instead of blocking forever.

  combined extract_mode always processes all sources in one call — the
  staged flow doesn't apply there by definition.

Multi-candidate results:
  run() ALWAYS returns a list[PartResult] — length 1 for a complete/
  unique identifier, length >1 for an ambiguous one (capped at
  cfg.max_matches), and length 1 with confidence="low" when nothing was
  found. Callers never see None or [].
"""

from __future__ import annotations

import logging
import sys
import time

from .config import Settings
from .searcher import gather_valid_sources
from .extractor import extract_direct, extract_combined, extract_parallel, aggregate, summarize
from .llm_client import ensure_ollama_model_available
from .models import PartResult, Source

log = logging.getLogger(__name__)


def _empty_result(part_number: str, manufacturer: str | None, elapsed: float) -> PartResult:
    return PartResult(
        part_number=part_number,
        matched_part_number=part_number,
        manufacturer=manufacturer or "",
        elapsed_sec=elapsed,
    )


def _build_part_result(
    cand: dict,
    *,
    part_number: str,
    manufacturer: str | None,
    summary_text: str,
    result_sources: list[Source],
    elapsed: float,
) -> PartResult:
    matched_pn = cand.get("matched_part_number") or part_number

    resolved_mfr = manufacturer or ""
    mfr_candidates: list[str] = []
    if not manufacturer:
        guessed = cand.get("manufacturer", "")
        if guessed and str(guessed).strip().upper() not in ("N/A", ""):
            resolved_mfr = str(guessed).strip()
            mfr_candidates = [resolved_mfr]

    src = cand.get("source") or {}

    return PartResult(
        part_number=part_number,
        matched_part_number=matched_pn,
        manufacturer=resolved_mfr,
        manufacturer_candidates=mfr_candidates,
        description=cand.get("description", "N/A"),
        category=cand.get("category", "N/A"),
        package=cand.get("package", "N/A"),
        compliance=cand.get("compliance", "N/A"),
        availability=cand.get("availability", "N/A"),
        source_name=src.get("source_name", "N/A"),
        source_type=src.get("source_type", "N/A"),
        source_url=src.get("source_url", "N/A"),
        datasheet_url=src.get("datasheet_url", "N/A"),
        specifications=cand.get("specifications", {}) or {},
        confidence=cand.get("confidence", "low"),
        summary=summary_text,
        sources=result_sources,
        elapsed_sec=elapsed,
    )


def _prompt_continue(remaining_count: int) -> bool:
    """
    Ask whether to process the remaining sources too. Auto-continues
    (returns True) without blocking if stdin isn't a real interactive
    terminal — e.g. running from a script, cron job, or piped input.
    """
    if not sys.stdin.isatty():
        log.info("Non-interactive session — auto-continuing with remaining %d source(s).",
                  remaining_count)
        return True

    try:
        answer = input(
            f"\nProcessed the top sources so far. {remaining_count} more "
            f"gathered source(s) available — process them too for a fuller "
            f"answer? [Y/n]: "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False

    return answer in ("", "y", "yes")


def _build_candidates(scraped: list[Source], part_number: str,
                       manufacturer: str | None, cfg: Settings) -> list[dict]:
    """
    Runs extraction per cfg.extract_mode and returns aggregated candidates.
    For per_source mode, implements the staged "top N first, ask to
    continue" flow. For combined mode, always processes every source in
    one call (staging doesn't apply).
    """
    if cfg.extract_mode != "per_source":
        candidates = extract_combined(scraped, part_number, manufacturer, cfg)
        return candidates[: cfg.max_matches]

    initial = scraped[: cfg.initial_batch_size]
    remaining = scraped[cfg.initial_batch_size:]

    log.info("=== Extracting top %d source(s) first ===", len(initial))
    raw_candidates = extract_parallel(initial, part_number, manufacturer, cfg)

    if remaining and cfg.interactive_continue:
        preview = aggregate(raw_candidates, part_number, cfg)
        log.info("Preview from top %d source(s): %d candidate(s) found.",
                  len(initial), len(preview))
        if _prompt_continue(len(remaining)):
            log.info("=== Extracting remaining %d source(s) ===", len(remaining))
            raw_candidates += extract_parallel(remaining, part_number, manufacturer, cfg)
        else:
            log.info("Stopping with the top %d source(s) only, per user choice.", len(initial))
    elif remaining:
        # interactive_continue disabled — process everything immediately.
        log.info("=== Extracting remaining %d source(s) (auto, no prompt) ===", len(remaining))
        raw_candidates += extract_parallel(remaining, part_number, manufacturer, cfg)

    return aggregate(raw_candidates, part_number, cfg)


# ---------------------------------------------------------------------------
# ollama — full discover/scrape/RAG/extract pipeline
# ---------------------------------------------------------------------------

def _run_search_pipeline(part_number: str, manufacturer: str | None, cfg: Settings) -> list[PartResult]:
    t_start = time.monotonic()

    problem = ensure_ollama_model_available(cfg)
    if problem:
        log.error(problem)
        return [_empty_result(part_number, manufacturer, time.monotonic() - t_start)]

    # --- Stage 1: Discover + Scrape (best-of-surplus, priority-first) -----
    log.info(
        "=== STAGE 1: Discover + Scrape  [%s | mfr=%s | target=%d best-of-%d | max %d attempts] ===",
        part_number, manufacturer or "-", cfg.search_max_sources,
        cfg.search_max_sources * cfg.search_surplus_x, cfg.search_max_attempts,
    )
    t0 = time.monotonic()

    scraped = gather_valid_sources(part_number, manufacturer, cfg)

    log.info("Stage 1 done in %.1fs — %d valid source(s)", time.monotonic() - t0, len(scraped))

    if not scraped:
        log.warning("No valid pages found after all discovery attempts — returning empty result.")
        return [_empty_result(part_number, manufacturer, time.monotonic() - t_start)]

    # --- Stage 2: Extract (staged: top N first, then ask to continue) -----
    log.info(
        "=== STAGE 2: Extract [provider=%s model=%s mode=%s max_matches=%d timeout=%ss] ===",
        cfg.llm_provider, cfg.llm_model, cfg.extract_mode, cfg.max_matches, cfg.llm_timeout,
    )
    t0 = time.monotonic()

    candidates = _build_candidates(scraped, part_number, manufacturer, cfg)

    log.info("Stage 2 done in %.1fs — %d candidate(s)", time.monotonic() - t0, len(candidates))

    if not candidates:
        log.warning("Extraction returned nothing — returning empty result.")
        return [PartResult(
            part_number=part_number,
            matched_part_number=part_number,
            manufacturer=manufacturer or "",
            sources=scraped,
            elapsed_sec=time.monotonic() - t_start,
        )]

    # --- Stage 3: Summarize (once per candidate) ----------------------------
    log.info("=== STAGE 3: Summarize [%d candidate(s)] ===", len(candidates))

    results: list[PartResult] = []
    for cand in candidates:
        matched_pn = cand.get("matched_part_number") or part_number

        t1 = time.monotonic()
        summary_text = summarize([cand], matched_pn, manufacturer, cfg)
        log.info("  summarize(%s) done in %.1fs", matched_pn, time.monotonic() - t1)

        results.append(_build_part_result(
            cand,
            part_number=part_number,
            manufacturer=manufacturer,
            summary_text=summary_text,
            result_sources=scraped,
            elapsed=time.monotonic() - t_start,
        ))

    elapsed = time.monotonic() - t_start
    log.info("=== TOTAL: %.1fs  [%d result(s)] ===", elapsed, len(results))
    return results


# ---------------------------------------------------------------------------
# any non-ollama provider — direct LLM call(s), no search/scrape
# ---------------------------------------------------------------------------

def _run_direct(part_number: str, manufacturer: str | None, cfg: Settings) -> list[PartResult]:
    t_start = time.monotonic()

    log.info("=== DIRECT MODE  [provider=%s model=%s | %s | mfr=%s | max_matches=%d] "
              "— no search/scrape, cloud model's own knowledge ===",
              cfg.llm_provider, cfg.llm_model, part_number, manufacturer or "-", cfg.max_matches)

    candidates, grounding_sources = extract_direct(part_number, manufacturer, cfg)
    result_sources = [
        Source(url=s["url"], title=s.get("title", ""), snippet="", content="", valid=True)
        for s in grounding_sources
    ]

    if not candidates:
        log.warning("Direct extraction returned nothing — returning empty result.")
        return [_empty_result(part_number, manufacturer, time.monotonic() - t_start)]

    log.info("=== Summarize [%d candidate(s)] ===", len(candidates))

    results: list[PartResult] = []
    for cand in candidates:
        matched_pn = cand.get("matched_part_number") or part_number

        t1 = time.monotonic()
        summary_text = summarize([cand], matched_pn, manufacturer, cfg)
        log.info("  summarize(%s) done in %.1fs", matched_pn, time.monotonic() - t1)

        results.append(_build_part_result(
            cand,
            part_number=part_number,
            manufacturer=manufacturer,
            summary_text=summary_text,
            result_sources=result_sources,
            elapsed=time.monotonic() - t_start,
        ))

    elapsed = time.monotonic() - t_start
    log.info("=== TOTAL: %.1fs  [%d result(s)] ===", elapsed, len(results))
    return results


def run(part_number: str, manufacturer: str | None, cfg: Settings) -> list[PartResult]:
    if cfg.llm_provider == "ollama":
        return _run_search_pipeline(part_number, manufacturer, cfg)
    return _run_direct(part_number, manufacturer, cfg)