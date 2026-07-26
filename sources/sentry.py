"""Sentry error source.

Pulls unresolved issues from the Sentry REST API and normalizes them to
``RawError``. Configure with:

    SENTRY_AUTH_TOKEN     - API token with org:read / event:read scopes
    SENTRY_ORG_SLUG       - organization slug
    SENTRY_PROJECT_SLUG   - optional: restrict to one project
    SENTRY_BASE_URL       - optional: self-hosted Sentry (default sentry.io)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .base import ErrorSource, RawError, env, parse_timestamp


class SentrySource(ErrorSource):
    source_type = "sentry"

    def __init__(self) -> None:
        self.auth_token = env("SENTRY_AUTH_TOKEN")
        self.org_slug = env("SENTRY_ORG_SLUG")
        self.project_slug = env("SENTRY_PROJECT_SLUG")
        self.base_url = env("SENTRY_BASE_URL", "https://sentry.io").rstrip("/")

    @property
    def name(self) -> str:
        return "Sentry"

    @property
    def is_configured(self) -> bool:
        return bool(self.auth_token and self.org_slug)

    def fetch(self, window_minutes: int = 30, limit: int = 200) -> List[RawError]:
        if not self.is_configured:
            missing = self.missing_config(
                {"SENTRY_AUTH_TOKEN": self.auth_token, "SENTRY_ORG_SLUG": self.org_slug}
            )
            raise RuntimeError(f"Sentry source not configured; missing: {', '.join(missing)}")

        import requests  # lazy import: demo mode must run without dependencies

        since = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
        params: Dict[str, Any] = {
            "query": f"is:unresolved lastSeen:>{since.isoformat()}",
            "limit": min(limit, 100),
            "sort": "date",
        }
        if self.project_slug:
            params["project"] = self.project_slug

        response = requests.get(
            f"{self.base_url}/api/0/organizations/{self.org_slug}/issues/",
            headers={"Authorization": f"Bearer {self.auth_token}"},
            params=params,
            timeout=30,
        )
        response.raise_for_status()

        errors: List[RawError] = []
        for issue in response.json():
            error = self._issue_to_error(issue)
            if error:
                errors.append(error)
        return errors[:limit]

    def _issue_to_error(self, issue: Dict[str, Any]) -> Optional[RawError]:
        """Map one Sentry issue to a RawError."""
        try:
            module, function = self._split_culprit(issue.get("culprit") or "")
            level = str(issue.get("level") or "error").upper()
            if level == "FATAL":
                level = "CRITICAL"

            project = issue.get("project") or {}
            metadata = issue.get("metadata") or {}
            return RawError(
                id=f"sentry-{issue.get('id')}",
                timestamp=parse_timestamp(issue.get("lastSeen")),
                level=level,
                message=str(issue.get("title") or metadata.get("value") or "Unknown error"),
                service=str(project.get("slug") or "unknown"),
                environment="production",
                module=module,
                function=function,
                url=self._issue_url(issue),
                source=self.source_type,
                extra={
                    "count": issue.get("count"),
                    "user_count": issue.get("userCount"),
                    "short_id": issue.get("shortId"),
                    "first_seen": issue.get("firstSeen"),
                },
            )
        except Exception:
            return None

    @staticmethod
    def _split_culprit(culprit: str) -> tuple:
        """Sentry culprits look like 'app.checkout.views in process_order'."""
        if " in " in culprit:
            module, _, function = culprit.partition(" in ")
            return module.strip() or None, function.strip() or None
        if "." in culprit:
            module, _, function = culprit.rpartition(".")
            return module or None, function or None
        return None, (culprit or None)

    def _issue_url(self, issue: Dict[str, Any]) -> Optional[str]:
        issue_id = issue.get("shortId") or issue.get("id")
        if issue_id:
            return f"{self.base_url}/organizations/{self.org_slug}/issues/{issue_id}/"
        return None
