"""Pipeline orchestrator: one monitoring run from fetch to alert.

    fetch -> cluster -> enrich -> assess -> decide -> alert/suppress

The agent also keeps a small JSON state file (``data/state.json``) recording
which issue fingerprints it has seen and when it last alerted on them; that
powers the NEW / ONGOING distinction and the re-alert cooldown. Demo mode
never persists state, so every demo run is identical.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import severity as severity_rules
from alert import send_alert
from clustering import cluster_errors
from enrich import Enricher
from sources import build_source
from sources.base import env

PROJECT_ROOT = Path(__file__).resolve().parent
STATE_FILE = PROJECT_ROOT / "data" / "state.json"

SEVERITY_ORDER = {"S1": 0, "S2": 1, "S3": 2, "S4": 3}


class MonitoringAgent:
    def __init__(
        self,
        demo: bool = False,
        dry_run: bool = False,
        source_name: Optional[str] = None,
        window_minutes: int = 30,
        limit: int = 200,
        state_file: Path = STATE_FILE,
    ) -> None:
        self.demo = demo
        self.dry_run = dry_run or demo
        self.window_minutes = window_minutes
        self.limit = limit
        self.state_file = Path(state_file)
        self.source = build_source("demo" if demo else (source_name or env("DATA_SOURCE", "demo")))
        self.enricher = Enricher(use_mocks=demo)

    # -- state ---------------------------------------------------------------

    def _load_state(self) -> Dict[str, Any]:
        if self.demo or not self.state_file.exists():
            return {}
        try:
            with open(self.state_file, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        if self.demo:
            return  # demo runs are stateless and reproducible
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state_file, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)

    # -- one run --------------------------------------------------------------

    def run_once(self) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        mode = "demo" if self.demo else "live"
        print("=" * 76)
        print(f"error-monitoring-agent | run {now.strftime('%Y-%m-%dT%H:%M:%SZ')} | mode: {mode}")
        print("=" * 76)

        # 1. fetch
        errors = self.source.fetch(window_minutes=self.window_minutes, limit=self.limit)
        print(f"[1/5] fetch     {self.source.name} -> {len(errors)} raw errors "
              f"(window {self.window_minutes}m, limit {self.limit})")
        if not errors:
            print("      nothing to do")
            return {"errors": 0, "issues": 0, "alerted": 0, "suppressed": 0, "results": []}

        # 2. cluster
        issues = cluster_errors(errors)
        print(f"[2/5] cluster   {len(errors)} raw errors -> {len(issues)} issues")
        for issue in issues:
            print(f"      - {issue.fingerprint}  {issue.title}  "
                  f"[{issue.count} events] ({issue.cluster_reason})")

        # 3. enrich
        print(f"[3/5] enrich    provider: {self.enricher.provider}")
        enrichments = {issue.fingerprint: self.enricher.enrich(issue) for issue in issues}

        # 4. assess (severity + status + decision)
        state = self._load_state()
        assessments = {}
        for issue in issues:
            assessments[issue.fingerprint] = severity_rules.assess(
                issue,
                enrichments[issue.fingerprint],
                state_entry=state.get(issue.fingerprint),
                now=now,
                cooldown_hours=int(env("ALERT_COOLDOWN_HOURS", "24")),
            )
        ranked = sorted(
            issues, key=lambda i: (SEVERITY_ORDER[assessments[i.fingerprint].severity], -i.count)
        )
        print("[4/5] assess")
        for issue in ranked:
            a = assessments[issue.fingerprint]
            verdict = "ALERT   " if a.should_alert else "SUPPRESS"
            print(f"      {a.severity} {verdict} {issue.title}  -> {a.decision_reason}")

        # 5. alert / suppress
        alerted = suppressed = 0
        results: List[Dict[str, Any]] = []
        print(f"[5/5] alert     dry_run={self.dry_run}")
        for issue in ranked:
            assessment = assessments[issue.fingerprint]
            if assessment.should_alert:
                delivery = send_alert(
                    issue, assessment, enrichments[issue.fingerprint], dry_run=self.dry_run
                )
                alerted += 1
            else:
                delivery = "suppressed"
                suppressed += 1
            results.append({
                "fingerprint": issue.fingerprint,
                "title": issue.title,
                "severity": assessment.severity,
                "status": assessment.status,
                "alerted": assessment.should_alert,
                "decision": assessment.decision_reason,
                "delivery": delivery,
                "events": issue.count,
            })

            # update state
            entry = state.get(issue.fingerprint, {"first_seen": now.isoformat()})
            entry.update({
                "title": issue.title,
                "last_seen": now.isoformat(),
                "times_seen": int(entry.get("times_seen", 0)) + issue.count,
                "last_severity": assessment.severity,
            })
            if assessment.should_alert:
                entry["last_alerted"] = now.isoformat()
            state[issue.fingerprint] = entry

        self._save_state(state)

        mix = {}
        for assessment in assessments.values():
            mix[assessment.severity] = mix.get(assessment.severity, 0) + 1
        mix_text = " ".join(f"{sev}={mix[sev]}" for sev in ("S1", "S2", "S3", "S4") if sev in mix)
        print("-" * 76)
        print(f"run summary: {len(errors)} raw errors -> {len(issues)} issues | "
              f"alerted: {alerted} | suppressed: {suppressed} | {mix_text}")

        return {
            "errors": len(errors),
            "issues": len(issues),
            "alerted": alerted,
            "suppressed": suppressed,
            "results": results,
        }
