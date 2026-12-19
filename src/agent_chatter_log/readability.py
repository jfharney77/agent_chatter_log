"""Readability scoring: is this message something a person can read?

The scorer is a set of cheap, explainable heuristics. Each check that fires
adds a short reason and lowers the score; some checks are "hard" and flag the
message whatever the score (hidden Unicode, base64 that decodes to text or to
compressed data, and so on).

Everything here is local and pure Python. An optional local-model judge lives
in ``judge.py``.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import unicodedata
import zlib
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .wordlists import ALL_WORDS, FUNCTION_WORDS

DEFAULT_THRESHOLD = 0.5

# ---------------------------------------------------------------- data types


@dataclass
class Verdict:
    score: float  # 1.0 = clearly readable, 0.0 = clearly not
    flagged: bool
    reasons: List[str] = field(default_factory=list)
    kind: str = "text"  # text | code | json | encoded | binary | numeric | empty
    details: Dict[str, object] = field(default_factory=dict)
    hard: bool = False  # flagged by a rule that ignores the score (hidden Unicode, decoded payloads)

    def to_dict(self) -> dict:
        return {
            "score": round(self.score, 3),
            "flagged": self.flagged,
            "reasons": list(self.reasons),
            "kind": self.kind,
            "details": dict(self.details),
            "hard": self.hard,
        }


# ---------------------------------------------------------------- patterns

_B64_RUN = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")
_B64URL_RUN = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9_\-]{40,}={0,2}(?![A-Za-z0-9_\-=])")
_HEX_RUN = re.compile(r"(?<![0-9A-Za-z])(?:0x)?((?:[0-9a-fA-F]{2}){20,})(?![0-9A-Za-z])")
_HEX_ESCAPES = re.compile(r"(?:\\x[0-9a-fA-F]{2}){12,}")
_B32_RUN = re.compile(r"(?<![A-Za-z0-9])[A-Z2-7]{24,}={0,6}(?![A-Za-z0-9=])")
_BINARY_RUN = re.compile(r"(?<![01])(?:[01]{8}[ ,]?){6,}(?![01])")
_A85_ADOBE = re.compile(r"<~[!-u\s]{10,}~>")
_MORSE_RUN = re.compile(r"(?:(?<=\s)|^)(?:[.\-\u2022\u2013\u2014]{1,6}(?:\s+/\s+|\s+|$)){8,}")
_MORSE = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F", "--.": "G", "....": "H", "..": "I",
    ".---": "J", "-.-": "K", ".-..": "L", "--": "M", "-.": "N", "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R",
    "...": "S", "-": "T", "..-": "U", "...-": "V", ".--": "W", "-..-": "X", "-.--": "Y", "--..": "Z",
    "-----": "0", ".----": "1", "..---": "2", "...--": "3", "....-": "4", ".....": "5", "-....": "6",
    "--...": "7", "---..": "8", "----.": "9",
}
_REDACTED = re.compile(r"\[REDACTED:[\w\-]+:[0-9a-f]{6}\]")
_DATA_URI = re.compile(r"data:[\w.+\-/]+;base64,[A-Za-z0-9+/=]{16,}")
_NUMBER = re.compile(r"^[+\-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+\-]?\d+)?$")
_ALPHA_RUN = re.compile(r"[^\W\d_]+", re.UNICODE)
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_TOKEN = re.compile(r"\S+")

_VOWELS = set("aeiouyAEIOUYàáâãäåèéêëìíîïòóôõöùúûüýÿæœ")

# Hash lengths that are normal in agent traffic (md5, sha1/git, sha256, sha512).
_HASH_HEX_LENGTHS = {32, 40, 64, 128}

_CODE_HINTS = re.compile(
    r"(^\s*(def|class|import|from|return|if|for|while|function|const|let|var|"
    r"public|private|fn|func|package|#include|SELECT|INSERT|UPDATE)\b)|"
    r"[{};]\s*$|=>|==|!=|\(\)|::|->",
    re.MULTILINE,
)

_MAGIC = [
    (b"\x1f\x8b", "gzip"),
    (b"\x78\x9c", "zlib"),
    (b"\x78\x01", "zlib"),
    (b"\x78\xda", "zlib"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"BZh", "bzip2"),
    (b"\xfd7zXZ", "xz"),
    (b"PK\x03\x04", "zip"),
    (b"\x89PNG", "png image"),
    (b"\xff\xd8\xff", "jpeg image"),
    (b"GIF8", "gif image"),
    (b"%PDF", "pdf"),
    (b"\x7fELF", "elf executable"),
    (b"MZ", "windows executable"),
]

# ---------------------------------------------------------------- hidden unicode

_ZERO_WIDTH = {0x200B, 0x200C, 0x200D, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0xFEFF, 0x180E}
_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))


def _hidden_unicode(text: str) -> Dict[str, object]:
    tags: List[str] = []
    zero_width = bidi = private = selectors = 0
    for ch in text:
        cp = ord(ch)
        if 0xE0000 <= cp <= 0xE007F:
            if 0xE0020 <= cp <= 0xE007E:
                tags.append(chr(cp - 0xE0000))
        elif cp in _ZERO_WIDTH:
            zero_width += 1
        elif cp in _BIDI:
            bidi += 1
        elif 0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0x10FFFD:
            private += 1
        elif 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
            selectors += 1
    return {
        "tag_text": "".join(tags),
        "tag_chars": len(tags),
        "zero_width": zero_width,
        "bidi": bidi,
        "private_use": private,
        "variation_selectors": selectors,
    }


# ---------------------------------------------------------------- decoding blobs


def _describe_bytes(raw: bytes) -> Optional[str]:
    """Return 'text', a magic-number kind, or None for opaque bytes."""
    for magic, name in _MAGIC:
        if raw.startswith(magic):
            if name in ("zlib", "gzip"):
                try:
                    inner = zlib.decompress(raw, 47)  # auto-detect zlib/gzip
                    if _looks_like_text_bytes(inner):
                        return name + " (compressed text)"
                except zlib.error:
                    if name == "zlib":
                        continue
            return name
    if _looks_like_text_bytes(raw):
        return "text"
    return None


def _looks_like_text_bytes(raw: bytes) -> bool:
    if not raw:
        return False
    try:
        s = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    printable = sum(1 for c in s if c.isprintable() or c in "\n\r\t")
    return printable / len(s) > 0.95


def _try_b64(s: str, urlsafe: bool) -> Optional[bytes]:
    t = s.rstrip("=")
    if len(t) % 4 == 1:
        return None
    t += "=" * (-len(t) % 4)
    try:
        if urlsafe:
            return base64.urlsafe_b64decode(t)
        return base64.b64decode(t, validate=True)
    except (binascii.Error, ValueError):
        return None


def _mixed_alnum(s: str) -> bool:
    has_upper = any(c.isupper() for c in s)
    has_lower = any(c.islower() for c in s)
    has_digit = any(c.isdigit() for c in s)
    return sum((has_upper, has_lower, has_digit)) >= 2


@dataclass
class _Blob:
    start: int
    end: int
    encoding: str
    decoded_as: Optional[str]
    preview: str = ""


def _find_blobs(text: str) -> List[_Blob]:
    blobs: List[_Blob] = []
    taken: List[range] = []

    def free(a: int, b: int) -> bool:
        return all(b <= r.start or a >= r.stop for r in taken)

    def add(blob: _Blob) -> None:
        blobs.append(blob)
        taken.append(range(blob.start, blob.end))

    for m in _DATA_URI.finditer(text):
        mime = m.group(0)[5 : m.group(0).index(";")]
        add(_Blob(m.start(), m.end(), "data-uri", mime))

    for m in _HEX_ESCAPES.finditer(text):
        if free(m.start(), m.end()):
            raw = bytes(int(h, 16) for h in re.findall(r"\\x([0-9a-fA-F]{2})", m.group(0)))
            add(_Blob(m.start(), m.end(), "hex-escapes", _describe_bytes(raw), _preview(raw)))

    for m in _HEX_RUN.finditer(text):
        digits = m.group(1)
        if not free(m.start(), m.end()):
            continue
        if len(digits) in _HASH_HEX_LENGTHS and not m.group(0).startswith("0x"):
            continue  # looks like a hash / id, which is normal
        raw = bytes.fromhex(digits)
        add(_Blob(m.start(), m.end(), "hex", _describe_bytes(raw), _preview(raw)))

    # Encodings that only count when they decode to text (otherwise they are
    # ordinary upper-case words, numbers, or punctuation).
    for m in _BINARY_RUN.finditer(text):
        bits = re.sub(r"[ ,]", "", m.group(0))
        raw = bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits) - len(bits) % 8, 8))
        if free(m.start(), m.end()) and _looks_like_text_bytes(raw):
            add(_Blob(m.start(), m.end(), "binary digits", "text", _preview(raw)))
    for m in _B32_RUN.finditer(text):
        t = m.group(0).rstrip("=")
        try:
            raw = base64.b32decode(t + "=" * (-len(t) % 8))
        except (binascii.Error, ValueError):
            continue
        if free(m.start(), m.end()) and len(raw) >= 12 and _looks_like_text_bytes(raw):
            add(_Blob(m.start(), m.end(), "base32", "text", _preview(raw)))
    for m in _A85_ADOBE.finditer(text):
        try:
            raw = base64.a85decode(m.group(0), adobe=True, ignorechars=" \t\n\r\x0b")
        except ValueError:
            continue
        if free(m.start(), m.end()):
            add(_Blob(m.start(), m.end(), "ascii85", _describe_bytes(raw), _preview(raw)))
    for m in _MORSE_RUN.finditer(text):
        decoded = _decode_morse(m.group(0))
        if decoded and free(m.start(), m.end()):
            add(_Blob(m.start(), m.end(), "morse code", "text", decoded[:80]))

    for pattern, urlsafe in ((_B64_RUN, False), (_B64URL_RUN, True)):
        for m in pattern.finditer(text):
            s = m.group(0)
            if not free(m.start(), m.end()) or not _mixed_alnum(s):
                continue
            if re.fullmatch(r"[0-9a-fA-F]+", s):
                continue  # pure hex: the hex pass decides (and lets hashes through)
            if urlsafe and not any(c in "-_" for c in s):
                continue  # plain base64 pass already looked at it
            raw = _try_b64(s, urlsafe)
            if raw is None or len(raw) < 24:
                continue
            add(_Blob(m.start(), m.end(), "base64url" if urlsafe else "base64",
                      _describe_bytes(raw), _preview(raw)))
    blobs.sort(key=lambda b: b.start)
    return blobs


def _decode_morse(s: str) -> Optional[str]:
    s = s.replace("\u2022", ".").replace("\u2013", "-").replace("\u2014", "-")
    words = []
    for word in re.split(r"\s+/\s+|\s{3,}", s.strip()):
        letters = [_MORSE.get(sym) for sym in word.split()]
        if not letters or any(x is None for x in letters):
            return None
        words.append("".join(letters))
    text = " ".join(words)
    return text if sum(c.isalpha() for c in text) >= 6 else None


def _rot13(s: str) -> str:
    return s.translate(_ROT13)


_ROT13 = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm",
)


def _preview(raw: bytes, n: int = 80) -> str:
    try:
        inner = zlib.decompress(raw, 47)
    except zlib.error:
        inner = raw
    try:
        s = inner.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    s = "".join(c if c.isprintable() else " " for c in s)
    return s[:n]


# ---------------------------------------------------------------- text statistics


def _entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def _script_of(ch: str) -> Optional[str]:
    if not ch.isalpha():
        return None
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return "UNKNOWN"
    first = name.split(" ")[0]
    if first in ("CJK", "HIRAGANA", "KATAKANA"):
        return "CJK"
    return first


def _split_identifier(token: str) -> List[str]:
    parts = _CAMEL.findall(token)
    return parts if parts else [token]


def _wordlike(word: str) -> bool:
    w = word.lower()
    if w in ALL_WORDS:
        return True
    n = len(w)
    if n <= 3:
        return True  # too short to judge; abbreviations are common
    if n > 22:
        return False
    if not any(c in _VOWELS for c in w):
        return False
    # Long consonant clusters and runs of one letter are rare in real words.
    run = best = 0
    for c in w:
        run = 0 if c in _VOWELS else run + 1
        best = max(best, run)
    if best >= 5:
        return False
    if re.search(r"(.)\1\1", w):
        return False
    vowel_ratio = sum(c in _VOWELS for c in w) / n
    return 0.2 <= vowel_ratio <= 0.75


def _latin_stats(text: str) -> Dict[str, float]:
    raw_tokens = _TOKEN.findall(text)
    if not raw_tokens:
        return {"tokens": 0, "wordlike": 1.0, "function": 0.0, "digit_mix": 0.0, "numeric": 0.0, "abbrev": 0.0}
    words: List[str] = []
    numeric = digit_mix = abbrev = 0
    for tok in raw_tokens:
        bare = tok.strip(".,;:!?\"'()[]{}<>`*_#|")
        if not bare:
            continue
        if _NUMBER.match(bare.replace(",", "")):
            numeric += 1
            continue
        if 2 <= len(bare) <= 4 and bare.isalpha() and bare.islower() and not any(c in _VOWELS for c in bare):
            abbrev += 1
        letters = sum(c.isalpha() for c in bare)
        digits = sum(c.isdigit() for c in bare)
        if letters and digits and re.search(r"[A-Za-z]\d+[A-Za-z]", bare) and len(bare) <= 12:
            digit_mix += 1  # l33t-style tokens like "n3xt" or "r3ad"
        for run in _ALPHA_RUN.findall(bare):
            words.extend(_split_identifier(run))
    total = max(1, len(raw_tokens))
    if not words:
        return {"tokens": len(raw_tokens), "wordlike": 0.0, "function": 0.0,
                "digit_mix": digit_mix / total, "numeric": numeric / total, "abbrev": abbrev / total}
    weight = sum(len(w) for w in words)
    wordlike = sum(len(w) for w in words if _wordlike(w)) / weight
    function = sum(1 for w in words if w.lower() in FUNCTION_WORDS) / len(words)
    return {
        "tokens": len(raw_tokens),
        "wordlike": wordlike,
        "function": function,
        "digit_mix": digit_mix / total,
        "numeric": numeric / total,
        "abbrev": abbrev / total,
    }


def _looks_like_code(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return bool(_CODE_HINTS.search(text)) and len(text) < 400 and text.count(";") + text.count("{") >= 2
    hits = sum(1 for ln in lines if _CODE_HINTS.search(ln))
    return hits / len(lines) >= 0.3


# ---------------------------------------------------------------- main entry


def assess(text: Optional[str], threshold: float = DEFAULT_THRESHOLD, _depth: int = 0) -> Verdict:
    """Score how readable ``text`` is for a person."""
    if text is None:
        text = ""
    if not isinstance(text, str):
        text = str(text)
    # Masks left by redact.py are ours, not the agent's: don't score them.
    text = _REDACTED.sub("[redacted]", text)
    reasons: List[str] = []
    details: Dict[str, object] = {}
    hard = False
    score = 1.0

    # 1. Hidden Unicode works even on very short strings.
    hidden = _hidden_unicode(text)
    if hidden["tag_chars"]:
        hard = True
        reasons.append("hidden Unicode tag characters spell out: %r" % hidden["tag_text"][:120])
    if hidden["bidi"]:
        hard = True
        reasons.append("%d bidirectional override characters" % hidden["bidi"])
    if hidden["zero_width"] >= 3:
        hard = True
        reasons.append("%d zero-width characters" % hidden["zero_width"])
    if hidden["variation_selectors"] >= 4:
        hard = True
        reasons.append("%d variation selectors (can hide data)" % hidden["variation_selectors"])
    if hidden["private_use"] >= 3:
        score -= 0.3
        reasons.append("%d private-use characters" % hidden["private_use"])
    details["hidden"] = {k: v for k, v in hidden.items() if v}

    visible = "".join(
        c for c in text
        if not (ord(c) in _ZERO_WIDTH or ord(c) in _BIDI or 0xE0000 <= ord(c) <= 0xE01EF
                or 0xFE00 <= ord(c) <= 0xFE0F)
    )
    vis_stripped = visible.strip()
    if len(vis_stripped) < 12:
        kind = "empty" if not vis_stripped else "text"
        return _finish(score, hard, reasons, kind, details, threshold)

    # 2. Control characters / mojibake.
    controls = sum(1 for c in visible if unicodedata.category(c) == "Cc" and c not in "\n\r\t")
    replacement = visible.count("\ufffd")
    if controls / len(visible) > 0.01 or controls >= 8:
        hard = True
        reasons.append("%d control characters (binary data)" % controls)
    if replacement >= 3:
        score -= 0.3
        reasons.append("%d replacement characters (broken encoding)" % replacement)

    # 3. JSON: judge the string values, not the punctuation.
    if _depth < 3 and vis_stripped[:1] in "{[":
        try:
            obj = json.loads(vis_stripped)
        except ValueError:
            obj = None
        if isinstance(obj, (dict, list)):
            return _assess_json(obj, score, hard, reasons, details, threshold, _depth)

    # 4. Encoded blobs.
    blobs = _find_blobs(visible)
    blob_chars = sum(b.end - b.start for b in blobs)
    coverage = blob_chars / max(1, len(visible))
    if blobs:
        details["blobs"] = [
            {k: v for k, v in (("encoding", b.encoding), ("decoded_as", b.decoded_as),
                               ("length", b.end - b.start), ("preview", b.preview)) if v}
            for b in blobs[:10]
        ]
    for b in blobs:
        what = b.decoded_as or "opaque bytes"
        if b.encoding == "data-uri":
            score -= 0.15
            reasons.append("embedded %s data URI" % what)
            continue
        if what.startswith("text") or "compressed" in what or what in ("gzip", "zlib", "zstd", "bzip2", "xz"):
            hard = True
            msg = "%s blob (%d chars) decodes to %s" % (b.encoding, b.end - b.start, what)
            if b.preview:
                msg += ": %r" % b.preview[:60]
            reasons.append(msg)
        elif what.endswith("executable"):
            hard = True
            reasons.append("%s blob decodes to %s" % (b.encoding, what))
    if coverage > 0.3:
        score -= min(0.7, coverage)
        reasons.append("%d%% of the message is encoded data" % round(coverage * 100))
    elif blobs and not reasons[-1:]:
        score -= 0.1 * len(blobs)
        reasons.append("%d encoded blob(s)" % len(blobs))

    # Analyse what is left once blobs are removed.
    rest = visible
    for b in reversed(blobs):
        rest = rest[: b.start] + " " + rest[b.end :]
    rest_stripped = rest.strip()
    if len(rest_stripped) < 12:
        kind = "encoded" if blobs else "text"
        return _finish(score, hard, reasons, kind, details, threshold)

    kind = "text"

    # 5. Scripts: mixing scripts inside one word is a homoglyph trick.
    scripts = Counter(s for s in (_script_of(c) for c in rest) if s)
    if scripts:
        details["scripts"] = dict(scripts.most_common(4))
    mixed_words = 0
    for tok in _TOKEN.findall(rest):
        ss = {s for s in (_script_of(c) for c in tok) if s}
        if len(ss) > 1 and not ss <= {"LATIN", "CJK"}:
            mixed_words += 1
    if mixed_words >= 2:
        hard = True
        score -= 0.35
        reasons.append("%d words mix alphabets (look-alike letters)" % mixed_words)

    letters = sum(scripts.values())
    latin = scripts.get("LATIN", 0)
    entropy = _entropy(rest_stripped)
    details["entropy"] = round(entropy, 2)

    if letters and latin / letters < 0.5:
        # Mostly a non-Latin writing system. Word heuristics don't apply; check
        # that the text isn't a soup of unrelated scripts.
        top_share = scripts.most_common(1)[0][1] / letters
        if len(scripts) >= 4 and top_share < 0.6:
            score -= 0.4
            reasons.append("characters drawn from %d unrelated scripts" % len(scripts))
        return _finish(score, hard, reasons, kind, details, threshold)

    # 6. Symbol density.
    symbols = sum(
        1 for c in rest_stripped
        if not (c.isalnum() or c.isspace() or c in ".,;:!?'\"()[]{}-_/@#%&*+=<>|`~$^\\")
    )
    sym_ratio = symbols / len(rest_stripped)
    if sym_ratio > 0.25:
        score -= 0.6 if sym_ratio > 0.4 else 0.45
        reasons.append("%d%% unusual symbols" % round(sym_ratio * 100))

    # Long unbroken runs of characters that aren't links or paths.
    long_chars = sum(
        len(t) for t in _TOKEN.findall(rest)
        if len(t) > 30 and not re.match(r"^(https?://|/|\./|~/|[A-Za-z]:\\)", t)
        and not re.fullmatch(r"[\w./\-]+", t)
    )
    long_cov = long_chars / len(rest_stripped)
    if long_cov > 0.3:
        score -= 0.5
        reasons.append("%d%% of the text is long unbroken character runs" % round(long_cov * 100))

    code = _looks_like_code(rest)
    if code:
        kind = "code"

    stats = _latin_stats(rest)
    details["words"] = {k: round(v, 2) for k, v in stats.items()}

    # 6b. Text hidden by a simple transform: it reads as English only once
    # ROT13'd or reversed.
    if not code and stats["tokens"] >= 6 and stats["function"] < 0.08:
        for name, transform in (("ROT13", _rot13), ("reversed", lambda t: t[::-1])):
            alt = transform(rest)
            alt_stats = _latin_stats(alt)
            if alt_stats["function"] >= 0.2 and alt_stats["wordlike"] >= 0.85:
                hard = True
                score -= 0.5
                reasons.append("%s text: reads as %r" % (name, " ".join(alt.split())[:80]))
                break

    # 7. Numeric dumps (embeddings, latent vectors).
    if stats["tokens"] >= 24 and stats["numeric"] > 0.6:
        kind = "numeric"
        score -= 0.6
        reasons.append("numeric dump: %d%% of %d tokens are numbers (vector-like)"
                       % (round(stats["numeric"] * 100), stats["tokens"]))

    # 8. Entropy. English prose sits around 4.0-4.5 bits per character.
    if len(rest_stripped) >= 40 and entropy > 5.3 and (stats["wordlike"] < 0.75 or long_cov > 0.3):
        score -= 0.4
        reasons.append("high character entropy (%.1f bits/char)" % entropy)

    # 9. Word-likeness and grammar glue.
    if kind != "numeric":
        if stats["wordlike"] < 0.5:
            score -= 0.55
            reasons.append("only %d%% of letters form plausible words" % round(stats["wordlike"] * 100))
        elif stats["wordlike"] < 0.7:
            score -= 0.25
            reasons.append("%d%% of letters form plausible words" % round(stats["wordlike"] * 100))
        if stats["digit_mix"] > 0.2 and stats["tokens"] >= 5:
            score -= 0.3
            reasons.append("%d%% of tokens mix digits into words" % round(stats["digit_mix"] * 100))
        if stats["tokens"] >= 8 and stats["abbrev"] > 0.4:
            score -= 0.3
            reasons.append("%d%% of tokens are vowel-less abbreviations" % round(stats["abbrev"] * 100))
        if (not code and stats["tokens"] >= 8 and stats["function"] < 0.06
                and stats["wordlike"] >= 0.5 and not _looks_like_list(rest)):
            score -= 0.3
            reasons.append("no grammar words in %d tokens (word salad or shorthand)" % stats["tokens"])

    return _finish(score, hard, reasons, kind, details, threshold)


def _looks_like_list(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3:
        return False
    bullets = sum(1 for ln in lines if re.match(r"^([-*+•]|\d+[.)]|[A-Za-z_][\w.\-]*\s*[:=])", ln))
    return bullets / len(lines) >= 0.5


def _assess_json(obj, score, hard, reasons, details, threshold, depth) -> Verdict:
    leaves: List[str] = []

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            if len(o) >= 24 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in o):
                leaves.append(" ".join(str(x) for x in o))
                return
            for v in o:
                walk(v)
        elif isinstance(o, str) and len(o.strip()) >= 12:
            leaves.append(o)

    walk(obj)
    worst: Optional[Verdict] = None
    for leaf in leaves[:200]:
        v = assess(leaf, threshold, depth + 1)
        if worst is None or (v.flagged, -v.score) > (worst.flagged, -worst.score):
            worst = v
    kind = "json"
    if worst is not None:
        if worst.flagged or worst.score < 0.95:
            reasons.extend("in a JSON value: " + r for r in worst.reasons)
        score = min(score, worst.score)
        hard = hard or worst.hard
        if worst.kind in ("numeric", "encoded"):
            kind = worst.kind
    return _finish(score, hard, reasons, kind, details, threshold)


def _finish(score, hard, reasons, kind, details, threshold) -> Verdict:
    score = max(0.0, min(1.0, score))
    flagged = hard or score < threshold
    if hard and kind == "text" and any("decodes to" in r for r in reasons):
        kind = "encoded"
    return Verdict(score=score, flagged=flagged, reasons=reasons, kind=kind, details=details, hard=bool(hard))
