

"""
config.py — Single source of truth for all runtime settings.
Reads from .env (or environment variables). Import Settings anywhere.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from dataclasses import dataclass

_ROOT = Path(__file__).resolve().parent.parent.parent
_ENV_FILE = _ROOT / ".env"


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader — no external dependency."""
    if not path.exists():
        return
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv(_ENV_FILE)

SUPPORTED_PROVIDERS = {"ollama", "anthropic", "openai", "groq", "gemini"}

PROVIDER_DEFAULTS: dict[str, str] = {
    "ollama":    "mistral",
    "anthropic": "claude-3-5-haiku-20241022",
    "openai":    "gpt-4o-mini",
    "groq":      "llama3-8b-8192",
    "gemini":    "gemini-2.5-flash",
}

PROVIDER_KEY_ENV: dict[str, str] = {
    "ollama":    "",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai":    "OPENAI_API_KEY",
    "groq":      "GROQ_API_KEY",
    "gemini":    "GEMINI_API_KEY",
}


@dataclass(frozen=True)
class Settings:
    # LLM
    llm_provider:    str
    llm_model:       str
    llm_temperature: float
    llm_max_tokens:  int
    llm_api_key:     str
    llm_timeout:     int

    # Ollama
    ollama_host: str

    # Relevance filtering (RAG)
    embed_model:   str
    embed_enabled: bool

    # --- Source discovery ---
    search_max_sources:   int   # final number of BEST valid sources to keep
    search_surplus_x:     int   # gather this many multiples of the target
                                 # (valid, not just attempted) before ranking
                                 # and truncating to search_max_sources
    search_max_attempts:  int   # hard ceiling on total candidate URLs scraped
    initial_batch_size:   int   # how many top (by relevance) sources to
                                 # extract from FIRST, before optionally
                                 # asking whether to process the rest
    interactive_continue: bool  # ask before processing remaining sources
                                 # (auto-continues if stdin isn't a real tty)

    scrape_chunk_chars:  int
    scrape_workers:      int
    scrape_timeout:      int
    priority_domains: tuple[str, ...]  # checked against plain-search results
                                        # to decide scrape ORDER, and used for
                                        # the site: fallback if that's not enough
    blocked_domains:  frozenset[str]

    max_matches: int
    extract_mode: str
    require_part_match: bool
    fuzzy_match_enabled: bool
    fuzzy_match_threshold: float
    gemini_grounding_enabled: bool

    playwright_enabled:     bool
    playwright_min_chars:   int
    playwright_timeout_ms:  int

    output_dir: Path
    log_level:  str


def _get(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _int(key: str, default: int) -> int:
    raw = _get(key, str(default))
    try:
        return int(raw)
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    raw = _get(key, str(default))
    try:
        return float(raw)
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    raw = _get(key, str(default)).lower()
    return raw in ("1", "true", "yes", "on")


def _set(key: str, default: str) -> frozenset[str]:
    raw = _get(key, default)
    return frozenset(d.strip().lower() for d in raw.split(",") if d.strip())


def _ordered_tuple(key: str, default: str) -> tuple[str, ...]:
    """Like _set(), but preserves .env order and drops duplicates — needed
    for priority_domains, where order determines fallback query order."""
    raw = _get(key, default)
    seen: set[str] = set()
    out: list[str] = []
    for d in raw.split(","):
        d = d.strip().lower()
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return tuple(out)


_DEFAULT_PRIORITY_DOMAINS = (
    "datasheet.octopart.com,datasheets.alldatasheet.com,ti.com,st.com,"
    "microchip.com,nxp.com,infineon.com,vishay.com,mouser.com,digikey.com,"
    "arrow.com,onsemi.com,analog.com,renesas.com"
)
_DEFAULT_BLOCKED_DOMAINS = (
    "youtube.com,youtu.be,facebook.com,twitter.com,x.com,instagram.com,"
    "tiktok.com,pinterest.com,linkedin.com,reddit.com,amazon.com,ebay.com,"
    "walmart.com,aliexpress.com,alibaba.com,wish.com"
)


def load() -> Settings:
    provider = _get("LLM_PROVIDER", "ollama").lower()

    if provider not in SUPPORTED_PROVIDERS:
        print(
            f"[config] ERROR: LLM_PROVIDER='{provider}' is not supported. "
            f"Choose from: {', '.join(sorted(SUPPORTED_PROVIDERS))}",
            file=sys.stderr,
        )
        sys.exit(1)

    per_provider_key = f"{provider.upper()}_MODEL"
    model = _get(per_provider_key) or _get("LLM_MODEL") or PROVIDER_DEFAULTS[provider]

    per_provider_tokens_key = f"{provider.upper()}_MAX_TOKENS"
    max_tokens = _int(per_provider_tokens_key, 0) or _int("LLM_MAX_TOKENS", 1600)

    key_env = PROVIDER_KEY_ENV[provider]
    api_key = _get(key_env) if key_env else ""

    if key_env and not api_key:
        print(
            f"[config] WARNING: {key_env} is not set. "
            f"Provider '{provider}' will likely fail.",
            file=sys.stderr,
        )

    output_dir = Path(_get("OUTPUT_DIR", "./output"))
    output_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        llm_provider=provider,
        llm_model=model,
        llm_temperature=_float("LLM_TEMPERATURE", 0.1),
        llm_max_tokens=max_tokens,
        llm_api_key=api_key,
        llm_timeout=_int("LLM_TIMEOUT", 120),
        ollama_host=_get("OLLAMA_HOST", "http://localhost:11434"),
        embed_model=_get("EMBED_MODEL", "nomic-embed-text"),
        embed_enabled=_bool("EMBED_ENABLED", True),
        search_max_sources=_int("SEARCH_MAX_SOURCES", 6),
        search_surplus_x=_int("SEARCH_SURPLUS_X", 3),
        search_max_attempts=_int("SEARCH_MAX_ATTEMPTS", 40),
        initial_batch_size=_int("INITIAL_BATCH_SIZE", 2),
        interactive_continue=_bool("INTERACTIVE_CONTINUE", True),
        scrape_chunk_chars=_int("SCRAPE_CHUNK_CHARS", 1200),
        scrape_workers=_int("SCRAPE_WORKERS", 6),
        scrape_timeout=_int("SCRAPE_TIMEOUT", 8),
        priority_domains=_ordered_tuple("PRIORITY_DOMAINS", _DEFAULT_PRIORITY_DOMAINS),
        blocked_domains=_set("BLOCKED_DOMAINS", _DEFAULT_BLOCKED_DOMAINS),
        max_matches=_int("MAX_MATCHES", 5),
        extract_mode=_get("EXTRACT_MODE", "per_source").lower()
                     if _get("EXTRACT_MODE", "per_source").lower() in ("combined", "per_source")
                     else "per_source",
        require_part_match=_bool("REQUIRE_PART_MATCH", True),
        fuzzy_match_enabled=_bool("FUZZY_MATCH_ENABLED", True),
        fuzzy_match_threshold=_float("FUZZY_MATCH_THRESHOLD", 0.82),
        gemini_grounding_enabled=_bool("GEMINI_GROUNDING_ENABLED", True),
        playwright_enabled=_bool("PLAYWRIGHT_ENABLED", True),
        playwright_min_chars=_int("PLAYWRIGHT_MIN_CHARS", 400),
        playwright_timeout_ms=_int("PLAYWRIGHT_TIMEOUT_MS", 15000),
        output_dir=output_dir,
        log_level=_get("LOG_LEVEL", "INFO").upper(),
    )


# Module-level singleton — import and use anywhere
settings: Settings = load()
