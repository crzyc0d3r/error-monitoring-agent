"""Context enrichment via Airweave (with an offline mock fallback).

Airweave (https://github.com/airweave-ai/airweave) is an open-source
context-retrieval layer: you connect sources (GitHub, Linear, Slack, ...)
into a collection once, and then query them all through one semantic search
API. This module asks that one API three questions per issue:

    github  - which code files are implicated by the stack trace / message?
    linear  - is there already a ticket for this? (dedupe input)
    slack   - has anyone discussed this before?

When ``AIRWEAVE_API_KEY`` is not set (or in ``--demo`` mode) the enricher
serves canned results from ``mock_context.json`` instead, so the full
pipeline stays runnable offline.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from clustering import Issue
from sources.base import env

MOCK_CONTEXT_FILE = Path(__file__).resolve().parent / "mock_context.json"
EXCEPTION_TOKEN = re.compile(r"\b([A-Z][A-Za-z0-9]+(?:Error|Exception|Timeout))\b")


class AirweaveClient:
    """Minimal HTTP client for Airweave's collection search endpoint."""

    def __init__(self) -> None:
        self.api_key = env("AIRWEAVE_API_KEY")
        self.base_url = env("AIRWEAVE_BASE_URL", "https://api.airweave.ai").rstrip("/")
        self.collection_id = env("AIRWEAVE_COLLECTION_ID")

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.collection_id)

    def search(self, query: str, source_name: Optional[str] = None, limit: int = 5) -> List[Dict[str, Any]]:
        """POST /collections/{id}/search - optionally filtered to one source."""
        if not self.is_configured:
            return []

        import requests  # lazy import: demo mode must run without dependencies

        body: Dict[str, Any] = {"query": query[:500], "limit": limit}
        if source_name:
            body["filter"] = {
                "must": [{"key": "source_name", "match": {"any": [source_name]}}]
            }

        response = requests.post(
            f"{self.base_url}/collections/{self.collection_id}/search",
            headers={"x-api-key": self.api_key, "Content-Type": "application/json"},
            json=body,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        items = payload.get("results") or payload.get("items") or []
        return [self._simplify(item, source_name) for item in items[:limit]]

    @staticmethod
    def _simplify(item: Dict[str, Any], source_name: Optional[str]) -> Dict[str, Any]:
        """Flatten an Airweave result into {title, content, url, score, ...}."""
        payload = item.get("payload") or item.get("metadata") or {}
        return {
            "title": (
                payload.get("title") or payload.get("md_title") or payload.get("name")
                or payload.get("path_in_repo") or "Untitled"
            ),
            "content": str(item.get("content") or payload.get("md_content") or payload.get("content") or "")[:400],
            "url": payload.get("url") or payload.get("md_url"),
            "score": item.get("score", 0.0),
            "status": payload.get("state") or payload.get("status"),
            "identifier": payload.get("identifier"),
            "source": payload.get("source_name") or source_name or "unknown",
        }


class Enricher:
    """Attach GitHub / Linear / Slack context to each issue."""

    def __init__(self, use_mocks: bool = False, mock_file: Path = MOCK_CONTEXT_FILE) -> None:
        self.client = AirweaveClient()
        self.use_mocks = use_mocks or not self.client.is_configured
        self.mock_file = Path(mock_file)
        self._mock_entries: Optional[List[Dict[str, Any]]] = None

    @property
    def provider(self) -> str:
        if self.use_mocks:
            return f"mock ({self.mock_file.name})"
        return f"airweave ({self.client.base_url})"

    def enrich(self, issue: Issue) -> Dict[str, Any]:
        """Return {'github': [...], 'linear': [...], 'slack': [...], ...}."""
        queries = self.build_queries(issue)
        if self.use_mocks:
            context = self._mock_lookup(issue)
        else:
            context = {
                "github": self._safe_search(queries["github"], "github"),
                "linear": self._safe_search(queries["linear"], "linear"),
                "slack": self._safe_search(queries["slack"], "slack"),
            }
        context["queries"] = queries
        context["provider"] = self.provider
        return context

    # -- query construction -------------------------------------------------

    @staticmethod
    def build_queries(issue: Issue) -> Dict[str, str]:
        """One targeted query per source, derived from the cluster."""
        exception = ""
        for sample in issue.sample_messages:
            match = EXCEPTION_TOKEN.search(sample)
            if match:
                exception = match.group(1)
                break
        files = " ".join(hint.split(":")[0] for hint in issue.code_hints)
        return {
            "github": " ".join(filter(None, [exception, files, issue.title]))[:300],
            "linear": issue.title[:300],
            "slack": f"{issue.title} incident discussion"[:300],
        }

    def _safe_search(self, query: str, source_name: str) -> List[Dict[str, Any]]:
        try:
            return self.client.search(query, source_name=source_name, limit=3)
        except Exception as exc:  # network/HTTP errors must not kill the run
            return [{"title": f"(airweave search failed: {exc})", "content": "", "url": None,
                     "score": 0.0, "status": None, "identifier": None, "source": source_name}]

    # -- offline mocks -------------------------------------------------------

    def _load_mocks(self) -> List[Dict[str, Any]]:
        if self._mock_entries is None:
            with open(self.mock_file, "r", encoding="utf-8") as handle:
                self._mock_entries = json.load(handle)["contexts"]
        return self._mock_entries

    def _mock_lookup(self, issue: Issue) -> Dict[str, Any]:
        """Pick the first mock entry whose match keywords appear in the issue."""
        text = issue.search_text()
        chosen: Optional[Dict[str, Any]] = None
        for entry in self._load_mocks():
            keywords = entry.get("match", [])
            if keywords and any(keyword in text for keyword in keywords):
                chosen = entry
                break
        if chosen is None:
            chosen = next(
                (e for e in self._load_mocks() if not e.get("match")),
                {"github": [], "linear": [], "slack": []},
            )
        return {
            "github": list(chosen.get("github", [])),
            "linear": list(chosen.get("linear", [])),
            "slack": list(chosen.get("slack", [])),
            "mock_id": chosen.get("id"),
        }
