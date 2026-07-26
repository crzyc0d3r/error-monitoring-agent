"""Deterministic, embedding-free error clustering.

Many raw errors -> few issues, in three stages:

1. Normalize each message into a template: lowercase it and strip the
   variable parts (URLs, file paths, UUIDs, hashes, opaque ids, long
   numbers). Errors with identical templates collapse immediately.
2. Classify templates into semantic categories with ordered regex rules
   (payment, database, rate limiting, ...). All templates in a category
   merge into one issue - this is what groups "HTTP 429 from Google" with
   "Slack ratelimited" the way an engineer would.
3. Any leftover uncategorized templates are merged when their
   ``difflib.SequenceMatcher`` ratio clears a threshold, so near-identical
   messages ("EOF marker not found in a.pdf" / "... in b.pdf") still fold
   together without any category rule.

No LLMs, no embeddings, no network: the same input always yields the same
clusters, which makes alerting reproducible and testable.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

from sources.base import RawError

# Merge leftover templates when their similarity ratio clears this bar.
SIMILARITY_THRESHOLD = 0.72

# ---------------------------------------------------------------------------
# Stage 1: message normalization
# ---------------------------------------------------------------------------

# Ordered replacement rules, applied to the *lowercased* message. Specific
# shapes (URLs, UUIDs) run before broad ones (long numbers). Short bare
# numbers (e.g. HTTP 429 vs 500) are preserved on purpose - they carry
# meaning that keeps unrelated errors from collapsing together.
NORMALIZATION_RULES: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"https?://[^\s\"'>]+"), "<url>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b[a-z]:\\[^\s\"']+"), "<path>"),             # windows paths
    (re.compile(r"(?:/[\w.\-]+){2,}"), "<path>"),               # unix paths
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"\b0x[0-9a-f]+\b"), "<hex>"),
    (re.compile(r"\b[0-9a-f]{12,40}\b"), "<hash>"),
    (re.compile(r"\b(?:ord|pi|ch|req|txn|inv|cus|sub|acct|org|evt)[_-][a-z0-9\-]+\b"), "<id>"),
    # opaque tokens with 2+ digits mixed in (channel ids, request ids, ...)
    (re.compile(r"\b(?=(?:[a-z\-_]*\d){2})[a-z0-9][a-z0-9\-_]{5,}\b"), "<id>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"\b\d[\d,]{3,}(?:\.\d+)?\b"), "<n>"),          # long numbers (ids, ports, sizes)
    (re.compile(r"\b\d+\.\d+\b"), "<n>"),                       # decimals (durations, amounts)
    (re.compile(r"\s+"), " "),
]


def normalize_message(message: str) -> str:
    """Strip volatile tokens from a message so repeats share one template."""
    template = (message or "").strip().lower()
    for pattern, replacement in NORMALIZATION_RULES:
        template = pattern.sub(replacement, template)
    return template.strip()


# ---------------------------------------------------------------------------
# Stage 2: semantic categories (ordered - first match wins)
# ---------------------------------------------------------------------------

CATEGORY_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("payment", re.compile(r"\b(payment|stripe|charge|checkout|billing|invoice|card|refund|transaction)\b")),
    ("database", re.compile(r"(queuepool|connection pool|pool .*exhaust|psycopg2|operationalerror|deadlock|connection slots|could not connect to server|too many connections)")),
    ("rate_limit", re.compile(r"(rate.?limit|ratelimited|too many requests|\b429\b|quota exceeded)")),
    ("auth", re.compile(r"(\b401\b|unauthorized|invalid_grant|token (expired|revoked)|authentication failed|permission denied)")),
    ("memory", re.compile(r"(memoryerror|out of memory|oomkilled|cannot allocate memory)")),
    ("unavailable", re.compile(r"(\b50[234]\b|bad gateway|service unavailable|gateway timeout|upstream (error|timed out))")),
    ("timeout", re.compile(r"(timed?.?out|timeout)")),
]

CATEGORY_TITLES: Dict[str, str] = {
    "payment": "Payment processing failures",
    "database": "Database connection failures",
    "rate_limit": "External API rate limiting",
    "auth": "Authentication failures",
    "memory": "Out-of-memory errors",
    "unavailable": "Upstream service unavailable",
    "timeout": "Operation timeouts",
}


def classify(template: str) -> Optional[str]:
    """Return the semantic category for a normalized template, if any."""
    for category, pattern in CATEGORY_PATTERNS:
        if pattern.search(template):
            return category
    return None


# ---------------------------------------------------------------------------
# Stack-trace mining: which code files does this issue implicate?
# ---------------------------------------------------------------------------

PY_FRAME = re.compile(r'File "([^"]+)", line (\d+), in ([\w.<>]+)')
JS_FRAME = re.compile(r"\bat [\w.<>$\[\]]+ \(([^):]+):(\d+)(?::\d+)?\)")
PATH_PREFIXES = ("/app/", "/usr/src/app/", "/srv/", "/home/site/wwwroot/")


def extract_code_hints(errors: List[RawError], max_hints: int = 3) -> List[str]:
    """Pull 'path:line function' hints from stack traces (Python + JS styles)."""
    hints: List[str] = []
    seen = set()
    for error in errors:
        trace = error.stack_trace or ""
        for path, line, function in PY_FRAME.findall(trace):
            hints.append((_clean_path(path), line, function))
        for path, line in JS_FRAME.findall(trace):
            hints.append((_clean_path(path), line, ""))
        if error.module and error.line:
            hints.append((error.module, str(error.line), error.function or ""))

    ordered: List[str] = []
    for path, line, function in hints:
        if "site-packages" in path or path in seen:
            continue
        seen.add(path)
        label = f"{path}:{line}"
        if function:
            label += f" in {function}"
        ordered.append(label)
        if len(ordered) >= max_hints:
            break
    return ordered


def _clean_path(path: str) -> str:
    for prefix in PATH_PREFIXES:
        if path.startswith(prefix):
            return path[len(prefix):]
    return path.lstrip("/")


# ---------------------------------------------------------------------------
# Issue: the clustered unit the rest of the pipeline works with
# ---------------------------------------------------------------------------


@dataclass
class Issue:
    fingerprint: str
    title: str
    category: Optional[str]
    count: int
    errors: List[RawError]
    tenants: List[str]
    services: List[str]
    levels: List[str]
    first_seen: datetime
    last_seen: datetime
    sample_messages: List[str]
    code_hints: List[str]
    cluster_reason: str
    templates: List[str] = field(default_factory=list)

    @property
    def has_critical_event(self) -> bool:
        return any(level in ("CRITICAL", "FATAL") for level in self.levels)

    @property
    def spread(self) -> int:
        """How widely the issue hits: max of distinct tenants / services."""
        return max(len(self.tenants), len(self.services))

    def search_text(self) -> str:
        """Lowercased text used for keyword rules and mock-context matching."""
        parts = [self.title, self.category or ""] + self.sample_messages
        return " ".join(parts).lower()


# ---------------------------------------------------------------------------
# The clustering pipeline
# ---------------------------------------------------------------------------


def cluster_errors(errors: List[RawError]) -> List[Issue]:
    """Group raw errors into issues. Deterministic for a given input set."""
    if not errors:
        return []

    ordered = sorted(errors, key=lambda e: (e.timestamp, e.id))

    # Stage 1: exact template groups (insertion order preserved by dict)
    template_groups: Dict[str, List[RawError]] = {}
    for error in ordered:
        template_groups.setdefault(normalize_message(error.message), []).append(error)

    # Stage 2: fold templates into semantic categories
    category_groups: Dict[str, Dict[str, List[RawError]]] = {}
    leftover: List[str] = []
    for template, members in template_groups.items():
        category = classify(template)
        if category:
            category_groups.setdefault(category, {})[template] = members
        else:
            leftover.append(template)

    # Stage 3: similarity merge for uncategorized templates (union-find)
    parent = {t: t for t in leftover}

    def find(t: str) -> str:
        while parent[t] != t:
            parent[t] = parent[parent[t]]
            t = parent[t]
        return t

    for i, a in enumerate(leftover):
        for b in leftover[i + 1:]:
            if find(a) == find(b):
                continue
            if SequenceMatcher(None, a, b).ratio() >= SIMILARITY_THRESHOLD:
                parent[find(b)] = find(a)

    similarity_groups: Dict[str, Dict[str, List[RawError]]] = {}
    for template in leftover:
        similarity_groups.setdefault(find(template), {})[template] = template_groups[template]

    # Build Issue objects
    issues: List[Issue] = []
    for category, groups in category_groups.items():
        issues.append(_build_issue(groups, category=category))
    for root, groups in similarity_groups.items():
        issues.append(_build_issue(groups, category=None))

    # Biggest and earliest issues first - stable ordering for output and tests
    issues.sort(key=lambda i: (-i.count, i.first_seen, i.fingerprint))
    return issues


def _build_issue(groups: Dict[str, List[RawError]], category: Optional[str]) -> Issue:
    templates = sorted(groups.keys())
    members: List[RawError] = []
    for template in groups:
        members.extend(groups[template])
    members.sort(key=lambda e: (e.timestamp, e.id))

    tenants = sorted({e.tenant for e in members if e.tenant})
    services = sorted({e.service for e in members if e.service and e.service != "unknown"})
    levels = sorted({e.level for e in members})

    # Deduplicated sample messages, first line only, capped for readability
    samples: List[str] = []
    seen = set()
    for error in members:
        first_line = error.message.splitlines()[0][:220]
        if first_line not in seen:
            seen.add(first_line)
            samples.append(first_line)
        if len(samples) >= 3:
            break

    if category:
        fingerprint_basis = f"category:{category}"
        title = CATEGORY_TITLES[category]
        if services:
            title += f" ({', '.join(services[:2])})"
        reason = (
            f"{len(members)} raw errors across {len(templates)} message template(s) "
            f"matched category '{category}'"
        )
    else:
        fingerprint_basis = f"template:{templates[0]}"
        title = samples[0] if samples else "Unrecognized error"
        if len(templates) == 1 and len(members) > 1:
            reason = f"{len(members)} raw errors share an identical normalized template"
        elif len(templates) > 1:
            reason = (
                f"{len(templates)} templates merged by difflib similarity "
                f">= {SIMILARITY_THRESHOLD}"
            )
        else:
            reason = "single unmatched error"

    fingerprint = hashlib.sha1(fingerprint_basis.encode("utf-8")).hexdigest()[:12]

    return Issue(
        fingerprint=fingerprint,
        title=title,
        category=category,
        count=len(members),
        errors=members,
        tenants=tenants,
        services=services,
        levels=levels,
        first_seen=members[0].timestamp,
        last_seen=members[-1].timestamp,
        sample_messages=samples,
        code_hints=extract_code_hints(members),
        cluster_reason=reason,
        templates=templates,
    )
