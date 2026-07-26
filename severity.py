"""Rule-based severity (S1-S4), issue status, and alert-vs-suppress decisions.

Severity is an additive score - every rule that fires adds points and a
human-readable reason, then the total maps onto S1..S4:

    frequency   how many raw events landed in the cluster
    spread      how many tenants / services are hit
    keywords    payment/security wording outranks infra wording outranks
                generic degradation wording
    level       CRITICAL / FATAL events present
    status      NEW and REGRESSION issues score up, KNOWN (open ticket) down

Status comes from the enrichment results plus local state:

    NEW         never seen, no matching ticket
    REGRESSION  matches a *closed* ticket - it was fixed and came back
    KNOWN       matches an *open* ticket - someone is already on it
    ONGOING     seen by this agent before, still no ticket

The alert decision is deliberately boring and predictable:
S1/S2 always alert; NEW and REGRESSION always alert; KNOWN issues are
suppressed (the ticket is the owner); ONGOING issues respect a cooldown.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

from clustering import Issue

# --- keyword tiers (checked against issue title + samples, lowercased) -----

CRITICAL_KEYWORDS = [
    "payment", "stripe", "charge", "checkout", "billing", "invoice", "card",
    "transaction", "refund", "data loss", "corruption", "security", "breach",
]
INFRA_KEYWORDS = [
    "database", "queuepool", "connection pool", "psycopg2", "operationalerror",
    "deadlock", "connection slots", "out of memory", "oomkilled", "disk full",
    "kafka", "replica",
]
DEGRADATION_KEYWORDS = [
    "rate limit", "ratelimited", "too many requests", "429", "timeout",
    "timed out", "502", "503", "unavailable", "connection refused",
]

# --- ticket states ---------------------------------------------------------

OPEN_TICKET_STATES = {
    "open", "todo", "backlog", "triage", "in progress", "in review",
    "started", "unstarted", "blocked",
}
CLOSED_TICKET_STATES = {
    "done", "closed", "completed", "canceled", "cancelled", "resolved",
    "fixed", "duplicate", "wontfix", "won't fix", "archived",
}

TICKET_MATCH_THRESHOLD = 0.75   # minimum relevance score to count as "same issue"
DEFAULT_COOLDOWN_HOURS = 24     # re-alert window for ONGOING S3/S4 issues


@dataclass
class Assessment:
    severity: str
    score: int
    reasons: List[str]
    status: str                       # NEW | REGRESSION | KNOWN | ONGOING
    matched_ticket: Optional[Dict[str, Any]]
    should_alert: bool = True
    decision_reason: str = ""
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Ticket matching (dedupe against Linear results from enrichment)
# ---------------------------------------------------------------------------


def match_ticket(issue: Issue, tickets: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Find the best-matching ticket and whether it is currently open.

    A ticket matches when its relevance score (from Airweave / mocks) or a
    difflib title comparison clears ``TICKET_MATCH_THRESHOLD``.
    """
    best: Optional[Dict[str, Any]] = None
    best_score = 0.0
    for ticket in tickets or []:
        score = ticket.get("score")
        if score is None:
            score = SequenceMatcher(
                None, issue.title.lower(), str(ticket.get("title", "")).lower()
            ).ratio()
        if score >= TICKET_MATCH_THRESHOLD and score > best_score:
            best, best_score = ticket, score

    if not best:
        return None, False
    state = str(best.get("status", "")).strip().lower()
    return best, state in OPEN_TICKET_STATES


def determine_status(
    issue: Issue,
    matched_ticket: Optional[Dict[str, Any]],
    ticket_is_open: bool,
    previously_seen: bool,
) -> str:
    if matched_ticket and ticket_is_open:
        return "KNOWN"
    if matched_ticket and str(matched_ticket.get("status", "")).strip().lower() in CLOSED_TICKET_STATES:
        return "REGRESSION"
    if previously_seen:
        return "ONGOING"
    return "NEW"


# ---------------------------------------------------------------------------
# Severity scoring
# ---------------------------------------------------------------------------


def _frequency_points(count: int) -> Tuple[int, Optional[str]]:
    if count >= 25:
        return 3, f"very high frequency ({count} events)"
    if count >= 10:
        return 2, f"high frequency ({count} events)"
    if count >= 3:
        return 1, f"repeated ({count} events)"
    return 0, None


def _spread_points(issue: Issue) -> Tuple[int, Optional[str]]:
    if issue.spread >= 3:
        return 2, f"wide blast radius ({len(issue.tenants)} tenants / {len(issue.services)} services)"
    if issue.spread == 2:
        return 1, f"multiple tenants or services ({len(issue.tenants)} tenants / {len(issue.services)} services)"
    return 0, None


def _keyword_points(text: str) -> Tuple[int, Optional[str]]:
    for keyword in CRITICAL_KEYWORDS:
        if keyword in text:
            return 4, f"business-critical keyword '{keyword}'"
    for keyword in INFRA_KEYWORDS:
        if keyword in text:
            return 2, f"core-infrastructure keyword '{keyword}'"
    for keyword in DEGRADATION_KEYWORDS:
        if keyword in text:
            return 1, f"degradation keyword '{keyword}'"
    return 0, None


def _score_to_severity(score: int) -> str:
    if score >= 7:
        return "S1"
    if score >= 5:
        return "S2"
    if score >= 3:
        return "S3"
    return "S4"


def assess(
    issue: Issue,
    enrichment: Dict[str, Any],
    state_entry: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    cooldown_hours: int = DEFAULT_COOLDOWN_HOURS,
) -> Assessment:
    """Full assessment for one issue: severity + status + alert decision."""
    now = now or datetime.now(timezone.utc)
    previously_seen = bool(state_entry)

    matched_ticket, ticket_is_open = match_ticket(issue, enrichment.get("linear", []))
    status = determine_status(issue, matched_ticket, ticket_is_open, previously_seen)

    score = 0
    reasons: List[str] = []

    for points, reason in (
        _frequency_points(issue.count),
        _spread_points(issue),
        _keyword_points(issue.search_text()),
    ):
        if points:
            score += points
            reasons.append(reason)

    if issue.has_critical_event:
        score += 1
        reasons.append("CRITICAL-level events present")

    if status in ("NEW", "REGRESSION"):
        score += 1
        reasons.append(f"{status.lower()} issue (not currently tracked)")
    elif status == "KNOWN":
        score -= 1
        reasons.append("already tracked in an open ticket")

    score = max(score, 0)
    severity = _score_to_severity(score)

    assessment = Assessment(
        severity=severity,
        score=score,
        reasons=reasons,
        status=status,
        matched_ticket=matched_ticket,
    )
    _decide(assessment, issue, state_entry, now, cooldown_hours)
    return assessment


# ---------------------------------------------------------------------------
# Alert vs suppress
# ---------------------------------------------------------------------------


def _decide(
    assessment: Assessment,
    issue: Issue,
    state_entry: Optional[Dict[str, Any]],
    now: datetime,
    cooldown_hours: int,
) -> None:
    ticket = assessment.matched_ticket or {}
    ticket_ref = ticket.get("identifier") or ticket.get("title") or "existing ticket"

    if assessment.severity in ("S1", "S2"):
        assessment.should_alert = True
        assessment.decision_reason = f"{assessment.severity} always alerts"
        if assessment.status == "KNOWN":
            assessment.notes.append(f"also tracked in {ticket_ref} ({ticket.get('status')})")
        elif assessment.status == "REGRESSION":
            assessment.notes.append(f"regression of {ticket_ref} (was {ticket.get('status')})")
        return

    if assessment.status == "REGRESSION":
        assessment.should_alert = True
        assessment.decision_reason = f"regression of closed ticket {ticket_ref}"
        return

    if assessment.status == "NEW":
        assessment.should_alert = True
        assessment.decision_reason = "first occurrence of this issue"
        return

    if assessment.status == "KNOWN":
        assessment.should_alert = False
        assessment.decision_reason = (
            f"suppressed: already tracked in {ticket_ref} ({ticket.get('status')})"
        )
        return

    # ONGOING: seen before, no ticket - respect the cooldown for S3/S4
    last_alerted = _parse_state_time(state_entry, "last_alerted")
    if last_alerted and now - last_alerted < timedelta(hours=cooldown_hours):
        hours_ago = (now - last_alerted).total_seconds() / 3600
        assessment.should_alert = False
        assessment.decision_reason = (
            f"suppressed: alerted {hours_ago:.1f}h ago (cooldown {cooldown_hours}h)"
        )
    else:
        assessment.should_alert = True
        assessment.decision_reason = "recurring issue outside the alert cooldown"


def _parse_state_time(state_entry: Optional[Dict[str, Any]], key: str) -> Optional[datetime]:
    if not state_entry or not state_entry.get(key):
        return None
    try:
        parsed = datetime.fromisoformat(str(state_entry[key]).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
