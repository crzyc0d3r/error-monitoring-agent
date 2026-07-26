# Error Monitoring Agent

An agent that watches production error streams and tells you what actually broke — before you notice it yourself. On every run it pulls raw errors from Sentry or Azure Log Analytics, clusters them by root cause (a wall of 12 raw events collapses to ~4 real issues), enriches each issue with the implicated code, existing tickets, and past team discussions, assigns a severity (S1–S4), and posts one information-dense Slack alert per issue worth waking someone for. Everything else is suppressed with a reason.

Enrichment goes through [Airweave](https://github.com/airweave-ai/airweave), an open-source context-retrieval layer that exposes GitHub, Linear, Slack, and 50+ other sources behind a single semantic-search API. This project is a clean-room recreation of the pipeline in [airweave-ai/error-monitoring-agent](https://github.com/airweave-ai/error-monitoring-agent).

Designed to run unattended — e.g. from cron every 5 minutes — and to run fully offline in demo mode so you can see every stage before wiring up a single credential.

## Pipeline

```mermaid
flowchart LR
    subgraph fetch["1 · Fetch"]
        SEN["sources/sentry.py"]
        AZ["sources/azure_logs.py"]
        DEMO["sources/demo.py<br/>sample_errors.json"]
    end
    fetch --> CL["clustering.py<br/>normalize + fingerprint<br/>12 raw → 4 issues"]
    CL --> EN["enrich.py<br/>Airweave search"]
    EN -->|code files| GH[("GitHub")]
    EN -->|tickets| LIN[("Linear")]
    EN -->|discussions| SLK[("Slack history")]
    EN -.->|offline| MOCK["mock_context.json"]
    EN --> SEV["severity.py<br/>additive score → S1–S4<br/>alert or suppress + why"]
    SEV --> AL["alert.py<br/>Slack webhook<br/>(dry-run prints)"]
```

## Code map

| File | Responsibility |
|---|---|
| `cli.py` | Entry point: `--demo`, `--source sentry\|azure`, `--dry-run`, `--loop --interval N`, `--limit`, `--window-minutes`. Loads `.env` if python-dotenv is installed. |
| `agent.py` | Orchestrates one monitoring run: fetch → cluster → enrich → assess → decide → alert/suppress, plus the run summary line. |
| `sources/base.py` | The `ErrorEvent` contract every source normalizes to, plus shared env helpers. |
| `sources/sentry.py` | Pulls unresolved issues from the Sentry REST API. |
| `sources/azure_logs.py` | Queries Azure Log Analytics over plain HTTP (no Azure SDK). |
| `sources/demo.py` | Offline source reading `sample_errors.json` — 12 realistic events forming 4 root causes, one S1 payment failure. |
| `clustering.py` | Deterministic, embedding-free clustering: strips ids/numbers/paths from messages, fingerprints, and groups by similarity (difflib). |
| `enrich.py` | Airweave client: one semantic query per issue across GitHub/Linear/Slack; falls back to `mock_context.json` offline. |
| `severity.py` | Additive severity scoring (frequency, tenant/service spread, payment/data-loss keywords, new vs. known) → S1–S4 and an alert/suppress decision with reasons. |
| `alert.py` | Renders the enriched issue two ways: Slack Block Kit payload (webhook) and the boxed dry-run text form. |

The stages communicate through plain dataclasses — every stage can be run and tested against the previous stage's output without any external service.

## Quickstart (offline, zero config)

```bash
python cli.py --demo
```

You'll see 12 raw errors collapse into 4 issues with severities, enrichment (code links, closest ticket, past Slack discussion), and dry-run alerts, ending with:

```
run summary: 12 raw errors -> 4 issues | alerted: 3 | suppressed: 1 | S1=1 S2=1 S3=1 S4=1
```

## Production setup

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in what you use; unset sections are skipped
python cli.py --source sentry --dry-run   # verify before enabling real alerts
python cli.py --source sentry             # real Slack alerts
```

Environment variables (see `.env.example`): pick one source — Sentry (`SENTRY_AUTH_TOKEN`, `SENTRY_ORG_SLUG`, `SENTRY_PROJECT_SLUG`, optional `SENTRY_BASE_URL`) or Azure (`AZURE_LOG_ANALYTICS_WORKSPACE_ID`, `_TENANT_ID`, `_CLIENT_ID`, `_CLIENT_SECRET`, optional `_TABLE`/`_QUERY`) — plus `AIRWEAVE_API_KEY`/`AIRWEAVE_BASE_URL`/`AIRWEAVE_COLLECTION_ID` for enrichment and `SLACK_WEBHOOK_URL` for alerts. `ALERT_COOLDOWN_HOURS` throttles repeat alerts for the same fingerprint.

Run it on a schedule:

```cron
*/5 * * * * cd /opt/error-monitoring-agent && /usr/bin/python3 cli.py --source sentry >> /var/log/error-agent.log 2>&1
```

Or keep a process alive: `python cli.py --source sentry --loop --interval 300`.
