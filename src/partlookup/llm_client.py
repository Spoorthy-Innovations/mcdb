"""
llm_client.py — Provider-agnostic LLM adapter.

Supported backends (set LLM_PROVIDER in .env):
  ollama    — local, free, no key needed
  anthropic — Claude models (requires ANTHROPIC_API_KEY)
  openai    — GPT models   (requires OPENAI_API_KEY)
  groq      — Groq cloud   (requires GROQ_API_KEY)

Usage:
    from partlookup.llm_client import call
    text = call("Your prompt here", cfg)

All providers now enforce cfg.llm_timeout — if a single call takes
longer than that, it raises instead of hanging forever. The caller
(extractor.py) catches this and moves on to the next source.
"""

from __future__ import annotations

import logging

import requests

from .config import Settings

log = logging.getLogger(__name__)

# One cached client per (host, timeout) combo — avoids rebuilding the
# HTTP connection on every single call.
_ollama_clients: dict[str, object] = {}


def _get_ollama_client(cfg: Settings):
    import ollama as _ollama
    key = f"{cfg.ollama_host}:{cfg.llm_timeout}"
    if key not in _ollama_clients:
        _ollama_clients[key] = _ollama.Client(
            host=cfg.ollama_host,
            timeout=cfg.llm_timeout,
        )
    return _ollama_clients[key]


def _call_ollama(prompt: str, cfg: Settings) -> str:
    client = _get_ollama_client(cfg)
    resp = client.chat(
        model=cfg.llm_model,
        messages=[{"role": "user", "content": prompt}],
        options={
            "temperature": cfg.llm_temperature,
            "num_predict": cfg.llm_max_tokens,
        },
    )
    return resp.message.content.strip()


def _call_anthropic(prompt: str, cfg: Settings) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=cfg.llm_api_key, timeout=cfg.llm_timeout)
    msg = client.messages.create(
        model=cfg.llm_model,
        max_tokens=cfg.llm_max_tokens,
        temperature=cfg.llm_temperature,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text.strip()


def _call_openai(prompt: str, cfg: Settings) -> str:
    from openai import OpenAI
    client = OpenAI(api_key=cfg.llm_api_key, timeout=cfg.llm_timeout)
    resp = client.chat.completions.create(
        model=cfg.llm_model,
        temperature=cfg.llm_temperature,
        max_tokens=cfg.llm_max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.choices[0].message.content.strip()


def _call_groq(prompt: str, cfg: Settings) -> str:
    from groq import Groq
    client = Groq(api_key=cfg.llm_api_key, timeout=cfg.llm_timeout)
    resp = client.chat.completions.create(
        model=cfg.llm_model,
        temperature=cfg.llm_temperature,
        max_tokens=cfg.llm_max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.choices[0].message.content.strip()

def _call_gemini(prompt: str, cfg: Settings) -> tuple[str, list[dict]]:
    """
    Returns (text, sources). sources is the list of {"url", "title"} pages
    Google Search grounding actually cited for this answer — empty if
    grounding is off, the model didn't ground this particular answer, or
    the SDK response doesn't include grounding_metadata for some reason.
    This is what lets a direct-mode (no-scrape) gemini result still show a
    real, checkable link instead of "Sources used: 0".
    """
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=cfg.llm_api_key)

    config_kwargs = dict(
        temperature=cfg.llm_temperature,
        max_output_tokens=cfg.llm_max_tokens,
        http_options=types.HttpOptions(timeout=cfg.llm_timeout * 1000),
        thinking_config=types.ThinkingConfig(thinking_budget=0),
    )
    if cfg.gemini_grounding_enabled:
        # Real-time Google Search grounding — without this, gemini only has
        # whatever it memorized during training, which is unreliable for
        # opaque distributor SKUs (e.g. DigiKey "-ND" numbers) that map to
        # a real manufacturer part but aren't widely documented themselves.
        config_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]

    resp = client.models.generate_content(
        model=cfg.llm_model,
        contents=prompt,
        config=types.GenerateContentConfig(**config_kwargs),
    )

    text = (resp.text or "").strip()
    log.debug("Gemini raw response (%d chars): %r", len(text), text[:300])

    sources: list[dict] = []
    try:
        candidate = resp.candidates[0]
        gm = getattr(candidate, "grounding_metadata", None)
        chunks = getattr(gm, "grounding_chunks", None) if gm else None
        if chunks:
            seen: set[str] = set()
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                uri = getattr(web, "uri", None) if web else None
                if uri and uri not in seen:
                    seen.add(uri)
                    sources.append({"url": uri, "title": getattr(web, "title", "") or ""})
    except Exception as exc:
        log.debug("Could not extract Gemini grounding sources: %s", exc)

    if cfg.gemini_grounding_enabled and not sources:
        log.debug("Gemini grounding was enabled but this response cited no sources.")

    return text, sources
 
 
_DISPATCH = {
    "ollama":    _call_ollama,
    "anthropic": _call_anthropic,
    "openai":    _call_openai,
    "groq":      _call_groq,
    "gemini":    _call_gemini,
}

# Providers whose dispatch function returns (text, sources) instead of a
# plain string — currently just gemini, via Google Search grounding.
_RETURNS_SOURCES = {"gemini"}


def embed_batch(texts: list[str], cfg: Settings) -> list[list[float]] | None:
    """
    Embed a batch of texts in ONE request via Ollama's native /api/embed
    (server-side batching — much faster than one HTTP round-trip per chunk).

    Returns None on any failure (model not pulled, server down, timeout,
    malformed response) so the caller can fall back to plain truncation
    instead of crashing or hanging the run.
    """
    if not texts:
        return []
    try:
        resp = requests.post(
            f"{cfg.ollama_host.rstrip('/')}/api/embed",
            json={"model": cfg.embed_model, "input": texts},
            timeout=cfg.scrape_timeout + 5,
        )
        resp.raise_for_status()
        embeddings = resp.json().get("embeddings")
        if not embeddings or len(embeddings) != len(texts):
            log.debug("Embedding response malformed or wrong length.")
            return None
        return embeddings
    except Exception as exc:
        log.debug("Embedding call failed (model=%s): %s", cfg.embed_model, exc)
        return None


def ensure_ollama_model_available(cfg: Settings) -> str | None:
    """
    Check that cfg.llm_model is actually pulled on the target Ollama
    server, BEFORE running search/scrape. Returns None if it's available
    (or if the check itself couldn't be performed — never blocks a run
    over a check failure), otherwise a human-readable error message
    ready to print/log.

    Without this, a missing/mistyped model surfaces only after the full
    search + scrape pipeline has already run (see the '404 model not
    found' failure at the very last stage) — wasted time for something
    that was knowable in under a second.
    """
    try:
        client = _get_ollama_client(cfg)
        resp = client.list()
        available = {m.model for m in getattr(resp, "models", [])}
    except Exception as exc:
        log.debug("Could not preflight-check Ollama model availability: %s", exc)
        return None

    if not available:
        return None  # couldn't enumerate models — don't block on an empty list

    # Ollama tags are name:tag — accept either an exact match or a bare-name
    # match against any pulled tag (e.g. cfg says "qwen2.5:7b-instruct" and
    # that exact tag is pulled → match; also tolerate a missing ":latest").
    wanted = cfg.llm_model
    if wanted in available or f"{wanted}:latest" in available:
        return None
    if any(a.split(":")[0] == wanted.split(":")[0] for a in available):
        return None

    return (
        f"Model '{cfg.llm_model}' is not pulled on this Ollama server "
        f"({cfg.ollama_host}). Available: {', '.join(sorted(available)) or '(none)'}. "
        f"Run: ollama pull {cfg.llm_model}  — or fix OLLAMA_MODEL in .env."
    )


def call(prompt: str, cfg: Settings) -> str:
    """
    Send a prompt to the configured LLM and return the response text.
    Raises RuntimeError on unrecognised provider.
    Raises a timeout error if the call exceeds cfg.llm_timeout seconds.
    """
    text, _sources = call_with_sources(prompt, cfg)
    return text


def call_with_sources(prompt: str, cfg: Settings) -> tuple[str, list[dict]]:
    """
    Like call(), but also returns any source URLs the provider grounded its
    answer in. Only gemini (via Google Search grounding) can return
    anything here — every other provider answers purely from its own
    training data with no verifiable link, so their source list is always
    empty. This is what extract_direct() uses to attach real, checkable
    sources to a direct-mode (no local scrape) result.
    """
    fn = _DISPATCH.get(cfg.llm_provider)
    if fn is None:
        raise RuntimeError(f"Unknown LLM provider: '{cfg.llm_provider}'")

    log.debug("LLM call → provider=%s model=%s timeout=%ss",
               cfg.llm_provider, cfg.llm_model, cfg.llm_timeout)

    result = fn(prompt, cfg)
    if cfg.llm_provider in _RETURNS_SOURCES:
        text, sources = result
        return text, sources
    return result, []