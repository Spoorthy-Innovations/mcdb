#!/usr/bin/env python3
"""
main.py — Part Number Lookup CLI

Usage:
  python main.py --part LM358
  python main.py --part LM358 --manufacturer "Texas Instruments"
  python main.py --part ATmega328P --manufacturer Microchip --json
  python main.py --part IRF540N --debug
  python main.py --part "56011211"   # partial identifier

A partial/ambiguous --part may resolve to multiple distinct real parts.
run() always returns a list — one entry for a clean match, several for
an ambiguous one, capped at MAX_MATCHES in .env (no CLI override —
change MAX_MATCHES in .env to adjust the cap).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from partlookup import run, settings
from partlookup.formatter import display, export_json


def _setup_logging(level: str, debug: bool) -> None:
    effective = "DEBUG" if debug else level
    logging.basicConfig(
        level=getattr(logging, effective, logging.INFO),
        format="%(asctime)s [%(levelname)-8s] %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )
    if not debug:
        for noisy in ("httpx", "httpcore", "urllib3", "requests"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Part Number Lookup — web search + LLM extraction",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--part", "-p", required=True, metavar="PART",
                    help="Part number to look up — complete or partial (e.g. LM358, ATmega328P, 56011211)")
    p.add_argument("--manufacturer", "-m", default="", metavar="MFR",
                    help="Manufacturer name (optional — improves accuracy when provided)")
    p.add_argument("--json", nargs="?", const="auto", metavar="FILE",
                    help="Export result(s) as JSON. Omit FILE to auto-name in OUTPUT_DIR. "
                         "A single match exports as an object; multiple matches export as an array.")
    p.add_argument("--debug", action="store_true", help="Enable DEBUG logging")
    return p.parse_args()


def main() -> None:
    args = _parse_args()
    _setup_logging(settings.log_level, args.debug)

    log = logging.getLogger("main")
    log.info("Provider=%s  Model=%s  Timeout=%ss/call  MaxMatches=%d (from .env)",
              settings.llm_provider, settings.llm_model, settings.llm_timeout, settings.max_matches)

    try:
        results = run(
            part_number=args.part.strip(),
            manufacturer=args.manufacturer.strip() or None,
            cfg=settings,
        )
    except KeyboardInterrupt:
        # Belt-and-braces: extractor.py already exits fast on Ctrl+C during
        # the LLM stage. This covers an interrupt during search/scrape too.
        print("\nInterrupted by user — exiting.")
        sys.exit(130)

    display(results)

    if args.json is not None:
        if args.json == "auto":
            safe_pn = args.part.replace("/", "_").replace(" ", "_")
            out_path = settings.output_dir / f"{safe_pn}.json"
        else:
            out_path = Path(args.json)
        export_json(results, out_path)


if __name__ == "__main__":
    main()