"""Offline demo source.

Reads ``sample_errors.json`` from the project root so the whole pipeline can
run without any network access or credentials. Used by ``cli.py --demo``.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

from .base import ErrorSource, RawError

SAMPLE_FILE = Path(__file__).resolve().parent.parent / "sample_errors.json"


class DemoSource(ErrorSource):
    source_type = "demo"

    def __init__(self, sample_file: Path = SAMPLE_FILE) -> None:
        self.sample_file = Path(sample_file)

    @property
    def name(self) -> str:
        return f"Demo ({self.sample_file.name})"

    @property
    def is_configured(self) -> bool:
        return self.sample_file.exists()

    def fetch(self, window_minutes: int = 30, limit: int = 200) -> List[RawError]:
        if not self.is_configured:
            raise RuntimeError(f"Sample file not found: {self.sample_file}")
        with open(self.sample_file, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        events = payload.get("errors", payload) if isinstance(payload, dict) else payload
        return [RawError.from_dict(event, source=self.source_type) for event in events][:limit]
