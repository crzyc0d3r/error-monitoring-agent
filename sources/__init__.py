"""Error source registry.

``build_source("sentry")`` returns a ready-to-use source instance; the agent
only ever talks to the ``ErrorSource`` interface defined in ``base.py``.
"""
from __future__ import annotations

from .azure_logs import AzureLogAnalyticsSource
from .base import ErrorSource, RawError
from .demo import DemoSource
from .sentry import SentrySource

SOURCES = {
    "demo": DemoSource,
    "sentry": SentrySource,
    "azure": AzureLogAnalyticsSource,
}


def build_source(name: str) -> ErrorSource:
    """Instantiate a source by its registry name (demo | sentry | azure)."""
    key = (name or "demo").strip().lower()
    if key not in SOURCES:
        raise ValueError(f"Unknown source '{name}'. Available: {', '.join(sorted(SOURCES))}")
    return SOURCES[key]()


__all__ = ["ErrorSource", "RawError", "build_source", "SOURCES"]
