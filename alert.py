"""Slack alert formatting and delivery.

Two renderings of the same enriched issue:

  * ``build_slack_payload`` - Slack Block Kit JSON for the incoming webhook
  * ``render_text``         - an ASCII box for terminals, logs, and dry runs

``send_alert`` posts to ``SLACK_WEBHOOK_URL``; with ``dry_run=True`` (always
on in demo mode) or no webhook configured it prints the text rendering
instead, so the pipeline is fully inspectable offline.
"""
from __future__ import annotations

from typing import Any, Dict, List

from clustering import Issue
from severity import Assessment
from sources.base import env

SEVERITY_DESCRIPTIONS = {
    "S1": "critical - page now",
    "S2": "high - same day",
    "S3": "medium - this week",
    "S4": "low - backlog",
}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _window(issue: Issue) -> str:
    fmt = "%H:%M"
    return f"{issue.first_seen.strftime(fmt)}-{issue.last_seen.strftime(fmt)} UTC"


def _ticket_line(assessment: Assessment, enrichment: Dict[str, Any]) -> str:
    ticket = assessment.matched_ticket
    if ticket:
        ref = ticket.get("identifier") or "ticket"
        line = f"{ref} \"{ticket.get('title', '')}\" [{ticket.get('status', 'unknown')}]"
        if assessment.status == "REGRESSION":
            line += " - closed ticket, this looks like a regression"
        elif assessment.status == "KNOWN":
            line += " - open ticket already tracking this"
        return line
    candidates = enrichment.get("linear", [])
    if candidates:
        closest = candidates[0]
        return (
            f"no match above threshold; closest: {closest.get('identifier', '?')} "
            f"\"{closest.get('title', '')}\" (score {closest.get('score', 0):.2f})"
        )
    return "none found - consider filing one"


def render_text(issue: Issue, assessment: Assessment, enrichment: Dict[str, Any]) -> str:
    """ASCII alert box used for dry runs and terminal output."""
    lines: List[str] = []
    rule = "+" + "-" * 74
    lines.append(rule)
    lines.append(f"| [{assessment.severity}] {issue.title}")
    lines.append(
        f"| status {assessment.status} | {issue.count} events | "
        f"{len(issue.tenants)} tenant(s) | services: {', '.join(issue.services) or 'n/a'}"
    )
    lines.append(f"| window {_window(issue)} | fingerprint {issue.fingerprint}")
    lines.append(f"| why {assessment.severity} (score {assessment.score}): "
                 + "; ".join(assessment.reasons))
    if assessment.notes:
        lines.append(f"| note: {'; '.join(assessment.notes)}")

    for hint in issue.code_hints:
        lines.append(f"| code   {hint}")
    for snippet in enrichment.get("github", [])[:2]:
        if snippet.get("url"):
            lines.append(f"|        {snippet['url']}")

    lines.append(f"| ticket {_ticket_line(assessment, enrichment)}")

    for thread in enrichment.get("slack", [])[:2]:
        excerpt = str(thread.get("content", ""))[:90].replace("\n", " ")
        lines.append(f"| slack  {thread.get('title', '#unknown')}: \"{excerpt}...\"")

    sample = issue.sample_messages[0] if issue.sample_messages else ""
    lines.append(f"| sample {sample[:120]}")
    lines.append(rule)
    return "\n".join(lines)


def build_slack_payload(issue: Issue, assessment: Assessment, enrichment: Dict[str, Any]) -> Dict[str, Any]:
    """Block Kit payload for the Slack incoming webhook."""
    fields = [
        {"type": "mrkdwn", "text": f"*Severity:*\n{assessment.severity} ({SEVERITY_DESCRIPTIONS[assessment.severity]})"},
        {"type": "mrkdwn", "text": f"*Status:*\n{assessment.status}"},
        {"type": "mrkdwn", "text": f"*Events:*\n{issue.count} in window {_window(issue)}"},
        {"type": "mrkdwn", "text": f"*Blast radius:*\n{len(issue.tenants)} tenant(s), {len(issue.services)} service(s)"},
    ]

    blocks: List[Dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"[{assessment.severity}] {issue.title}"[:150]}},
        {"type": "section", "fields": fields},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Why:* {'; '.join(assessment.reasons)}"[:2900]}},
    ]

    code_lines = []
    for hint, snippet in zip(issue.code_hints, enrichment.get("github", [])):
        url = snippet.get("url")
        code_lines.append(f"<{url}|{hint}>" if url else f"`{hint}`")
    if not code_lines:
        code_lines = [f"`{hint}`" for hint in issue.code_hints]
    if code_lines:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Implicated code:* " + ", ".join(code_lines)}})

    ticket = assessment.matched_ticket
    if ticket:
        ref = ticket.get("identifier") or "ticket"
        link = f"<{ticket['url']}|{ref}>" if ticket.get("url") else ref
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": f"*Ticket:* {link} [{ticket.get('status', 'unknown')}] - {assessment.status.lower()}"}})
    else:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Ticket:* none found - consider filing one"}})

    for thread in enrichment.get("slack", [])[:1]:
        excerpt = str(thread.get("content", ""))[:180]
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"Prior discussion in {thread.get('title', '#unknown')}: {excerpt}"}]})

    blocks.append({"type": "context", "elements": [
        {"type": "mrkdwn", "text": f"fingerprint `{issue.fingerprint}` | {assessment.decision_reason}"}]})

    return {
        "text": f"[{assessment.severity}] {issue.title} - {issue.count} events, status {assessment.status}",
        "blocks": blocks,
    }


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def send_alert(
    issue: Issue,
    assessment: Assessment,
    enrichment: Dict[str, Any],
    dry_run: bool = False,
) -> str:
    """Send (or print) one alert. Returns a short delivery status string."""
    webhook_url = env("SLACK_WEBHOOK_URL")
    text = render_text(issue, assessment, enrichment)

    if dry_run or not webhook_url:
        print(text)
        return "printed (dry-run)" if dry_run else "printed (SLACK_WEBHOOK_URL not set)"

    import requests  # lazy import: demo mode must run without dependencies

    payload = build_slack_payload(issue, assessment, enrichment)
    response = requests.post(webhook_url, json=payload, timeout=15)
    response.raise_for_status()
    return "sent to Slack"
