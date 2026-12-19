"""Ignore rules: known false alarms that shouldn't be flagged again.

In the config file::

    "ignore": [
      {"sender": "tool:Read", "pattern": "^\\\\s*\\\\d+\\\\u2192", "reason": "line-numbered file views"},
      {"receiver": "mcp:vectors/*", "kind": "tool_result", "reason": "embeddings are expected here"}
    ]

``sender``, ``receiver`` and ``kind`` are shell-style globs; ``pattern`` is a
regular expression searched in the message. Every field given must match. A
rule doesn't clear rules that always flag (hidden Unicode, decoded payloads,
secrets) unless it says ``"include_hard": true``.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .extract import Message
from .readability import Verdict


@dataclass
class Rule:
    sender: Optional[str] = None
    receiver: Optional[str] = None
    kind: Optional[str] = None
    pattern: Optional["re.Pattern[str]"] = None
    reason: str = ""
    include_hard: bool = False

    def matches(self, m: Message) -> bool:
        if self.sender and not fnmatch.fnmatchcase(m.sender or "", self.sender):
            return False
        if self.receiver and not fnmatch.fnmatchcase(m.receiver or "", self.receiver):
            return False
        if self.kind and not fnmatch.fnmatchcase(m.kind or "", self.kind):
            return False
        if self.pattern is not None and not self.pattern.search(m.content or ""):
            return False
        return True

    def describe(self) -> str:
        parts = ["%s=%s" % (k, getattr(self, k)) for k in ("sender", "receiver", "kind") if getattr(self, k)]
        if self.pattern is not None:
            parts.append("pattern=%s" % self.pattern.pattern)
        return self.reason or ", ".join(parts) or "match everything"


def parse(items: Optional[List[Dict[str, Any]]]) -> List[Rule]:
    rules = []
    for i, item in enumerate(items or []):
        if not isinstance(item, dict):
            raise ValueError("ignore rule %d should be an object" % (i + 1))
        unknown = set(item) - {"sender", "receiver", "kind", "pattern", "reason", "include_hard"}
        if unknown:
            raise ValueError("ignore rule %d has unknown fields: %s" % (i + 1, ", ".join(sorted(unknown))))
        if not any(item.get(k) for k in ("sender", "receiver", "kind", "pattern")):
            raise ValueError("ignore rule %d matches everything; give at least one field" % (i + 1))
        try:
            pattern = re.compile(item["pattern"]) if item.get("pattern") else None
        except re.error as e:
            raise ValueError("ignore rule %d has a bad pattern: %s" % (i + 1, e))
        rules.append(Rule(item.get("sender"), item.get("receiver"), item.get("kind"), pattern,
                          str(item.get("reason", "")), bool(item.get("include_hard"))))
    return rules


def apply(rules: List[Rule], m: Message, v: Optional[Verdict]) -> None:
    """Clear the flag on ``v`` if a rule covers the message."""
    if v is None or not v.flagged:
        return
    for r in rules:
        if (r.include_hard or not v.hard) and r.matches(m):
            v.flagged = False
            v.reasons.append("not flagged: ignore rule (%s)" % r.describe())
            return
