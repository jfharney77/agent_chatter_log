"""Mask credentials before a message reaches the log.

Agents read config files, print environments and pass tokens to each other.
The log should show *that* a key went past, not the key itself. Each match is
replaced by ``[REDACTED:<type>:<first 6 hex of its sha256>]`` so two mentions
of the same key can still be matched up.
"""

from __future__ import annotations

import hashlib
import re
from typing import List, Tuple

PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("private-key", re.compile(
        r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z]+ )*PRIVATE KEY-----")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{32,}")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("huggingface-token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer-token", re.compile(r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9._~+/\-]{24,}=*)")),
    ("password-assignment", re.compile(
        r"(?i)(?<![a-z])(?:password|passwd|secret|api_key|apikey|access_token|auth_token)[\"']?\s{0,3}[:=]\s{0,3}[\"']?"
        r"(?P<v>[^\s\"',;\[]{8,})")),
]


def _mask(kind: str, value: str) -> str:
    return "[REDACTED:%s:%s]" % (kind, hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:6])


def redact(text: str) -> Tuple[str, List[str]]:
    """Return (masked text, kinds of secrets found, one entry per match)."""
    if not text:
        return text, []
    found: List[str] = []
    for kind, pattern in PATTERNS:
        def sub(m: "re.Match[str]", kind: str = kind) -> str:
            whole = m.group(0)
            if "v" in m.re.groupindex:
                value = m.group("v")
                if value.startswith("[REDACTED:"):
                    return whole
                found.append(kind)
                start = m.start("v") - m.start()
                return whole[:start] + _mask(kind, value) + whole[start + len(value):]
            found.append(kind)
            return _mask(kind, whole)
        text = pattern.sub(sub, text)
    return text, found
