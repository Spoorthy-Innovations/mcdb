"""
formatter.py — Terminal display + JSON export for lookup results.

A lookup always yields a list[PartResult] now (see pipeline.py) — one
entry for a clean/unique match, several for a partial identifier that
matched multiple distinct real parts. display()/export_json() both take
that list directly.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .models import PartResult

log = logging.getLogger(__name__)

_BAR = "=" * 62


def _display_one(result: PartResult, index: int | None = None, total: int | None = None) -> None:
    print()
    print(_BAR)
    title = f"{result.matched_part_number or result.part_number}"
    if result.manufacturer:
        title += f"  ({result.manufacturer})"
    if index is not None and total is not None and total > 1:
        title = f"[{index}/{total}] {title}"
    print(title)
    if result.matched_part_number and result.matched_part_number != result.part_number:
        print(f"(matched from query: {result.part_number})")
    print(_BAR)

    print(f"Description   : {result.description}")
    if result.manufacturer_candidates:
        print(f"Mfr candidates: {', '.join(result.manufacturer_candidates)}  (resolved — no manufacturer given)")
    print(f"Category      : {result.category}")
    print(f"Package       : {result.package}")
    print(f"Compliance    : {result.compliance}")
    print(f"Availability  : {result.availability}")
    print(f"Datasheet     : {result.datasheet_url}")
    print(f"Source        : {result.source_name} ({result.source_type})")   # ← add
    print(f"Source URL    : {result.source_url}")
    print(f"Confidence    : {result.confidence}")

    if result.specifications:
        print("\nSpecifications:")
        for k, v in result.specifications.items():
            print(f"  - {k}: {v}")
    else:
        print("\nSpecifications: none found")

    if result.summary:
        print("\nSummary:")
        print(f"  {result.summary}")

    print(f"\nGrounded sources (live search citations): {len(result.sources)}")
    for s in result.sources:
        print(f"  - {s.url}")

    print(f"\nElapsed       : {result.elapsed_sec:.1f}s")
    print(_BAR)


def display(results: list[PartResult]) -> None:
    if not results:
        print("\nNo results.\n")
        return

    if len(results) > 1:
        print(f"\nFound {len(results)} possible match(es) for '{results[0].part_number}':")

    for i, r in enumerate(results, start=1):
        _display_one(r, index=i, total=len(results))
    print()


 
def _to_dict(result: PartResult) -> dict:
    return {
        "part_number": result.part_number,
        "matched_part_number": result.matched_part_number or result.part_number,
        "manufacturer": result.manufacturer,
        "manufacturer_candidates": result.manufacturer_candidates,
        "description": result.description,
        "category": result.category,
        "package": result.package,
        "compliance": result.compliance,
        "availability": result.availability,
        "datasheet_url": result.datasheet_url,
        "source_name": result.source_name,        # ← add
        "source_type": result.source_type,         # ← add
        "source_url": result.source_url,           # ← add
        "specifications": result.specifications,
        "summary": result.summary,
        "confidence": result.confidence,
        "elapsed_sec": round(result.elapsed_sec, 2),
        "sources": [s.url for s in result.sources],   # grounding/citation URLs (may be empty)
    }
 


def export_json(results: list[PartResult], path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Single match → a plain object (keeps output backward-compatible for
    # anyone parsing single-result JSON). Multiple matches → a JSON array.
    if len(results) == 1:
        payload = _to_dict(results[0])
    else:
        payload = [_to_dict(r) for r in results]

    with open(path, "w") as fh:
        json.dump(payload, fh, indent=2)

    log.info("Exported JSON → %s", path)
    print(f"Saved JSON to {path}")
