"""Azure Log Analytics error source.

Talks to the Log Analytics REST API directly with plain HTTP (no Azure SDK),
using a client-credentials OAuth flow. Configure with:

    AZURE_LOG_ANALYTICS_WORKSPACE_ID
    AZURE_LOG_ANALYTICS_TENANT_ID
    AZURE_LOG_ANALYTICS_CLIENT_ID
    AZURE_LOG_ANALYTICS_CLIENT_SECRET
    AZURE_LOG_ANALYTICS_TABLE   - optional, default AppTraces
    AZURE_LOG_ANALYTICS_QUERY   - optional, full KQL override
                                  ({window} and {limit} placeholders supported)
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .base import ErrorSource, RawError, env, parse_timestamp

TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
QUERY_URL = "https://api.loganalytics.io/v1/workspaces/{workspace}/query"

# Default KQL: adjust the table/columns to your log schema, or set
# AZURE_LOG_ANALYTICS_QUERY to replace it entirely.
DEFAULT_KQL = """\
{table}
| where TimeGenerated > ago({window}m)
| where SeverityLevel >= 3 or Level in ('ERROR', 'CRITICAL', 'FATAL')
| order by TimeGenerated desc
| take {limit}
"""

# Column-name aliases so the row parser tolerates different table schemas.
COLUMN_ALIASES: Dict[str, List[str]] = {
    "timestamp": ["timegenerated", "timestamp"],
    "level": ["level", "severitylevel", "loglevel"],
    "message": ["message", "renderedmessage", "outermessage", "log_s", "msg"],
    "service": ["approlename", "servicename", "cloud_rolename", "containername_s"],
    "module": ["module", "loggername", "category"],
    "function": ["function", "method", "outermethod", "funcname"],
    "line": ["line", "lineno"],
    "stack_trace": ["stacktrace", "details", "exception"],
    "tenant": ["tenantname", "org_name", "customer"],
}

SEVERITY_LEVEL_NAMES = {0: "TRACE", 1: "DEBUG", 2: "INFO", 3: "ERROR", 4: "CRITICAL"}


class AzureLogAnalyticsSource(ErrorSource):
    source_type = "azure"

    def __init__(self) -> None:
        self.workspace_id = env("AZURE_LOG_ANALYTICS_WORKSPACE_ID")
        self.tenant_id = env("AZURE_LOG_ANALYTICS_TENANT_ID")
        self.client_id = env("AZURE_LOG_ANALYTICS_CLIENT_ID")
        self.client_secret = env("AZURE_LOG_ANALYTICS_CLIENT_SECRET")
        self.table = env("AZURE_LOG_ANALYTICS_TABLE", "AppTraces")
        self.query_override = env("AZURE_LOG_ANALYTICS_QUERY")

    @property
    def name(self) -> str:
        return "Azure Log Analytics"

    @property
    def is_configured(self) -> bool:
        return all([self.workspace_id, self.tenant_id, self.client_id, self.client_secret])

    def fetch(self, window_minutes: int = 30, limit: int = 200) -> List[RawError]:
        if not self.is_configured:
            missing = self.missing_config(
                {
                    "AZURE_LOG_ANALYTICS_WORKSPACE_ID": self.workspace_id,
                    "AZURE_LOG_ANALYTICS_TENANT_ID": self.tenant_id,
                    "AZURE_LOG_ANALYTICS_CLIENT_ID": self.client_id,
                    "AZURE_LOG_ANALYTICS_CLIENT_SECRET": self.client_secret,
                }
            )
            raise RuntimeError(f"Azure source not configured; missing: {', '.join(missing)}")

        import requests  # lazy import: demo mode must run without dependencies

        token = self._get_token(requests)
        kql = (self.query_override or DEFAULT_KQL).format(
            table=self.table, window=window_minutes, limit=limit
        )
        response = requests.post(
            QUERY_URL.format(workspace=self.workspace_id),
            headers={"Authorization": f"Bearer {token}"},
            json={"query": kql, "timespan": f"PT{window_minutes}M"},
            timeout=60,
        )
        response.raise_for_status()

        errors: List[RawError] = []
        for table in response.json().get("tables", []):
            columns = [str(col.get("name", "")).lower() for col in table.get("columns", [])]
            for row in table.get("rows", []):
                error = self._row_to_error(dict(zip(columns, row)))
                if error:
                    errors.append(error)
        return errors[:limit]

    def _get_token(self, requests_module: Any) -> str:
        """Client-credentials token for the Log Analytics API."""
        response = requests_module.post(
            TOKEN_URL.format(tenant=self.tenant_id),
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://api.loganalytics.io/.default",
            },
            timeout=30,
        )
        response.raise_for_status()
        return response.json()["access_token"]

    def _row_to_error(self, row: Dict[str, Any]) -> Optional[RawError]:
        """Map one result row to a RawError using column aliases."""

        def pick(field: str) -> Any:
            for alias in COLUMN_ALIASES[field]:
                if alias in row and row[alias] not in (None, ""):
                    return row[alias]
            return None

        message = str(pick("message") or "").strip()
        if not message:
            return None

        level = pick("level")
        if isinstance(level, (int, float)):
            level = SEVERITY_LEVEL_NAMES.get(int(level), "ERROR")
        timestamp = parse_timestamp(pick("timestamp"))
        line = pick("line")

        return RawError(
            id=f"azure-{timestamp.isoformat()}-{abs(hash(message)) % 100000}",
            timestamp=timestamp,
            level=str(level or "ERROR").upper(),
            message=message[:1000],
            service=str(pick("service") or "unknown"),
            tenant=str(pick("tenant") or ""),
            module=pick("module"),
            function=pick("function"),
            line=int(line) if isinstance(line, (int, float)) else None,
            stack_trace=pick("stack_trace"),
            source=self.source_type,
        )
