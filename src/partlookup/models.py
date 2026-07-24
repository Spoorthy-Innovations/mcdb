"""
models.py — Shared data structures. No business logic here.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Source:
    url:     str
    title:   str
    snippet: str
    content: str  = ""     # filtered, RELEVANT text only (see searcher.py)
    valid:   bool = False
    reason:  str  = ""     # why invalid, e.g. "no_part_match" / "fetch_failed"
    relevance_score:float = 0.0  # higher = more relevant to the part number query


@dataclass
class PartResult:
    part_number:    str                  # the identifier the user actually searched for (may be partial)
    manufacturer:   str                  # empty string if not provided
    matched_part_number: str             = ""
    manufacturer_candidates: list[str]   = field(default_factory=list)

    # --- mirrors _CANDIDATE_SCHEMA in extractor.py, one field each ---
    description:    str                  = "N/A"
    category:       str                  = "N/A"
    package:        str                  = "N/A"
    compliance:     str                  = "N/A"
    availability:   str                  = "N/A"

    # nested "source" object from the schema, flattened here
    source_name:    str                  = "N/A"
    source_type:    str                  = "N/A"
    source_url:     str                  = "N/A"
    datasheet_url:  str                  = "N/A"

    specifications: dict[str, str]       = field(default_factory=dict)
    confidence:     str                  = "low"   # high | medium | low
    # --- end schema-mirrored fields ---

    summary:        str                  = ""
    sources:        list[Source]         = field(default_factory=list)
    elapsed_sec:    float                = 0.0