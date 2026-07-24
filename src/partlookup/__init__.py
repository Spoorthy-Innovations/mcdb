"""
partlookup — Part number lookup via web search + LLM extraction.
"""

from .config import settings
from .pipeline import run

__all__ = ["run", "settings"]
