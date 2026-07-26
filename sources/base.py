"""Common contract for error sources.

Every source (Sentry, Azure Log Analytics, the offline demo source) converts
its native payload into a list of ``RawError`` records so the rest of the
pipeline never has to know where an error came from.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def env(name: str, default: str = "") -> str:
    """Read an environment variable, treating blank values as unset."""
    value = os.getenv(name, "")
    value = value.strip()
    return value if value else default


def parse_timestamp(value: Any) -> datetime:
    """Parse ISO-8601 timestamps (including trailing 'Z') into aware datetimes."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


@dataclass
class RawError:
    """One error event, normalized to a source-agnostic shape."""

    id: str
    timestamp: datetime
    level: str
    message: str
    service: str = "unknown"
    tenant: str = ""
    environment: str = "production"
    module: Optional[str] = None
    function: Optional[str] = None
    line: Optional[int] = None
    stack_trace: Optional[str] = None
    url: Optional[str] = None
    source: str = "unknown"
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], source: str = "unknown") -> "RawError":
        """Build a RawError from a loosely-typed dict (JSON, API response row)."""
        return cls(
            id=str(data.get("id") or data.get("event_id") or ""),
            timestamp=parse_timestamp(data.get("timestamp")),
            level=str(data.get("level") or "ERROR").upper(),
            message=str(data.get("message") or "").strip(),
            service=str(data.get("service") or data.get("container") or "unknown"),
            tenant=str(data.get("tenant") or data.get("org_name") or ""),
            environment=str(data.get("environment") or "production"),
            module=data.get("module"),
            function=data.get("function"),
            line=data.get("line"),
            stack_trace=data.get("stack_trace"),
            url=data.get("url"),
            source=source,
            extra={
                k: v
                for k, v in data.items()
                if k
                not in {
                    "id", "event_id", "timestamp", "level", "message", "service",
                    "container", "tenant", "org_name", "environment", "module",
                    "function", "line", "stack_trace", "url",
                }
            },
        )


class ErrorSource(ABC):
    """Interface every error source implements."""

    #: machine identifier, e.g. "sentry"
    source_type: str = "unknown"

    @property
    @abstractmethod
    def name(self) -> str:
        """Human readable name, e.g. 'Sentry'."""

    @property
    @abstractmethod
    def is_configured(self) -> bool:
        """True when all required env vars for this source are present."""

    @abstractmethod
    def fetch(self, window_minutes: int = 30, limit: int = 200) -> List[RawError]:
        """Return recent errors from the source, newest last."""

    def missing_config(self, required: Dict[str, str]) -> List[str]:
        """Helper: list env var names from ``required`` that are unset."""
        return [var for var, value in required.items() if not value]
