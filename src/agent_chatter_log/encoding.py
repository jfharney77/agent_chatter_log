"""Undo HTTP Content-Encoding on the copies we log (the traffic itself is untouched)."""

from __future__ import annotations

import zlib
from typing import Optional, Tuple

try:  # Python 3.14+
    from compression import zstd as _zstd  # type: ignore
except ImportError:  # pragma: no cover - depends on the Python version
    _zstd = None

try:  # optional: pip install brotli
    import brotli as _brotli  # type: ignore
except ImportError:  # pragma: no cover
    _brotli = None


def decode(raw: bytes, encoding: Optional[str]) -> Tuple[bytes, Optional[str]]:
    """Return (decoded bytes, problem or None). Layers like "gzip, br" are undone right to left."""
    if not raw or not encoding:
        return raw, None
    for enc in reversed([e.strip().lower() for e in encoding.split(",") if e.strip()]):
        try:
            if enc in ("gzip", "x-gzip"):
                raw = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
            elif enc == "deflate":
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)  # raw deflate, as some servers send
            elif enc == "br" and _brotli is not None:
                raw = _brotli.decompress(raw)
            elif enc == "zstd" and _zstd is not None:
                raw = _zstd.decompress(raw)
            elif enc == "identity":
                continue
            else:
                return raw, "content-encoding %r can't be decoded here" % enc
        except Exception as e:  # truncated or corrupt data
            return raw, "content-encoding %s failed: %s" % (enc, e)
    return raw, None


class StreamDecoder:
    """Incremental version of ``decode`` for gzip/deflate event streams."""

    def __init__(self, encoding: Optional[str]):
        enc = (encoding or "").strip().lower()
        self._d = None
        if enc in ("gzip", "x-gzip"):
            self._d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            self._d = zlib.decompressobj()
        self.ok = not enc or enc == "identity" or self._d is not None

    def feed(self, chunk: bytes) -> bytes:
        if self._d is None:
            return chunk if self.ok else b""
        try:
            return self._d.decompress(chunk)
        except zlib.error:
            self.ok = False
            self._d = None
            return b""
