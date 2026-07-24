"""
jsonutil.py — Shared JSON parsing helpers for LLM responses.

LLMs frequently wrap JSON in markdown fences, add stray prose around it,
or return a single object when an array was asked for (and vice versa).
These helpers strip/parse defensively and normalize to the shape the
caller actually needs, so "nothing usable came back" is the only failure
mode callers have to handle — never a crash.
"""

from __future__ import annotations

import json
import re


def clean_json(raw: str) -> str:
    if raw is None:
        return ""
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"```\s*$", "", raw, flags=re.MULTILINE)
    return raw.strip()


def parse_json_object(raw: str) -> dict:
    """Parse a single JSON object. Returns {} on failure."""
    cleaned = clean_json(raw)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group())
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                pass
    return {}


def parse_json_array(raw: str) -> list:
    """Parse a JSON array. Returns [] on failure."""
    cleaned = clean_json(raw)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group())
                return data if isinstance(data, list) else []
            except json.JSONDecodeError:
                pass
    return []


def parse_json_list_or_object(raw: str) -> list[dict]:
    """
    Multi-candidate extraction always WANTS a list, but a model will
    occasionally still hand back a single bare object even when the
    prompt asked for an array. Normalize both shapes to list[dict] so
    callers never have to special-case "was it an array this time".
    Returns [] only if truly nothing parseable came back.
    """
    arr = parse_json_array(raw)
    if arr:
        return [d for d in arr if isinstance(d, dict)]
    obj = parse_json_object(raw)
    if obj:
        return [obj]
    return []
