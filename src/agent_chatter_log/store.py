"""Local SQLite store (plus an optional JSONL mirror) for logged messages."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .extract import Message, sha
from .readability import Verdict

DEFAULT_DB = Path(os.environ.get("CHATTER_DB", Path.home() / ".agent_chatter_log" / "chatter.db"))
MAX_CONTENT = 200_000  # characters kept per message

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    conversation  TEXT,
    position      TEXT,
    channel       TEXT,
    route         TEXT,
    protocol      TEXT,
    sender        TEXT,
    receiver      TEXT,
    role          TEXT,
    kind          TEXT,
    model         TEXT,
    content       TEXT,
    content_sha   TEXT,
    length        INTEGER,
    truncated     INTEGER DEFAULT 0,
    score         REAL,
    flagged       INTEGER DEFAULT 0,
    verdict_kind  TEXT,
    reasons       TEXT,
    details       TEXT,
    meta          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS messages_dedupe
    ON messages(conversation, position, content_sha) WHERE position IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_flagged ON messages(flagged, id);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
"""

# Columns added after 0.1.0; older log files get them on open.
MIGRATIONS = [
    ("review", "TEXT"),        # NULL, 'ok' (false alarm) or 'confirmed'
    ("review_note", "TEXT"),
    ("reviewed_at", "TEXT"),
]

COLUMNS = [
    "id", "ts", "conversation", "position", "channel", "route", "protocol", "sender", "receiver",
    "role", "kind", "model", "content", "content_sha", "length", "truncated", "score", "flagged",
    "verdict_kind", "reasons", "details", "meta", "review", "review_note", "reviewed_at",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    def __init__(self, path: Optional[os.PathLike] = None, jsonl: Optional[os.PathLike] = None):
        self.path = Path(path or DEFAULT_DB).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(messages)")}
            for col, decl in MIGRATIONS:
                if col not in have:
                    self._conn.execute("ALTER TABLE messages ADD COLUMN %s %s" % (col, decl))
            self._conn.commit()
        try:  # the log holds private conversations: keep it to this user
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self.jsonl = Path(jsonl).expanduser() if jsonl else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------ writes

    def add(self, msg: Message, verdict: Optional[Verdict], *, conversation: Optional[str], channel: str,
            route: str, protocol: str, ts: Optional[str] = None) -> Optional[int]:
        """Insert one message. Returns its id, or None if it was a duplicate."""
        content = msg.content or ""
        truncated = len(content) > MAX_CONTENT
        row = {
            "ts": ts or now_iso(),
            "conversation": conversation,
            "position": msg.position,
            "channel": channel,
            "route": route,
            "protocol": protocol,
            "sender": msg.sender,
            "receiver": msg.receiver,
            "role": msg.role,
            "kind": msg.kind,
            "model": msg.model,
            "content": content[:MAX_CONTENT],
            "content_sha": sha(msg.sender + "\x00" + msg.kind + "\x00" + content, 32),
            "length": len(content),
            "truncated": int(truncated),
            "score": verdict.score if verdict else None,
            "flagged": int(bool(verdict and verdict.flagged)),
            "verdict_kind": verdict.kind if verdict else None,
            "reasons": json.dumps(verdict.reasons if verdict else [], ensure_ascii=False),
            "details": json.dumps(verdict.details if verdict else {}, ensure_ascii=False, default=str),
            "meta": json.dumps(msg.meta or {}, ensure_ascii=False, default=str),
        }
        cols = list(row)
        sql = "INSERT OR IGNORE INTO messages (%s) VALUES (%s)" % (", ".join(cols), ", ".join("?" * len(cols)))
        with self._lock:
            cur = self._conn.execute(sql, [row[c] for c in cols])
            self._conn.commit()
            new_id = cur.lastrowid if cur.rowcount else None
        if new_id and self.jsonl:
            rec = dict(row, id=new_id, reasons=json.loads(row["reasons"]), details=json.loads(row["details"]),
                       meta=json.loads(row["meta"]))
            with self._lock, open(self.jsonl, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return new_id

    def update_verdict(self, msg_id: int, verdict: Verdict) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET score=?, flagged=?, verdict_kind=?, reasons=?, details=? WHERE id=?",
                (verdict.score, int(verdict.flagged), verdict.kind,
                 json.dumps(verdict.reasons, ensure_ascii=False),
                 json.dumps(verdict.details, ensure_ascii=False, default=str), msg_id),
            )
            self._conn.commit()

    def prune(self, older_than_days: Optional[float] = None, keep_rows: Optional[int] = None,
              keep_flagged: bool = False) -> int:
        """Delete old messages. Returns how many rows were removed."""
        removed = 0
        spare = " AND flagged = 0" if keep_flagged else ""
        with self._lock:
            if older_than_days is not None:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(
                    timespec="milliseconds").replace("+00:00", "Z")
                removed += self._conn.execute("DELETE FROM messages WHERE ts < ?" + spare, (cutoff,)).rowcount
            if keep_rows is not None:
                row = self._conn.execute(
                    "SELECT id FROM messages WHERE 1=1%s ORDER BY id DESC LIMIT 1 OFFSET ?" % spare,
                    (max(0, int(keep_rows) - 1),)).fetchone() if keep_rows > 0 else (None,)
                if keep_rows <= 0:
                    removed += self._conn.execute("DELETE FROM messages WHERE 1=1" + spare).rowcount
                elif row is not None:
                    removed += self._conn.execute("DELETE FROM messages WHERE id < ?" + spare, (row[0],)).rowcount
            self._conn.commit()
            if removed:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return removed

    def review(self, msg_ids: List[int], verdict: Optional[str], note: Optional[str] = None) -> int:
        """Mark messages 'ok' (false alarm) or 'confirmed'; None clears the mark."""
        if verdict not in (None, "ok", "confirmed"):
            raise ValueError("review must be 'ok', 'confirmed' or None")
        with self._lock:
            n = 0
            for i in msg_ids:
                n += self._conn.execute(
                    "UPDATE messages SET review=?, review_note=?, reviewed_at=? WHERE id=?",
                    (verdict, note, now_iso() if verdict else None, i)).rowcount
            self._conn.commit()
        return n

    def vacuum(self) -> None:
        with self._lock:
            self._conn.execute("VACUUM")

    # ------------------------------------------------------------ reads

    def query(self, *, flagged: Optional[bool] = None, limit: int = 50, after_id: Optional[int] = None,
              search: Optional[str] = None, sender: Optional[str] = None, since: Optional[str] = None,
              newest_first: bool = True, hide_ok: bool = False,
              conversation: Optional[str] = None) -> List[Dict[str, Any]]:
        where, args = [], []  # type: List[str], List[Any]
        if hide_ok:
            where.append("(review IS NULL OR review != 'ok')")
        if conversation is not None:
            where.append("conversation = ?")
            args.append(conversation)
        if flagged is not None:
            where.append("flagged = ?")
            args.append(int(flagged))
        if after_id is not None:
            where.append("id > ?")
            args.append(after_id)
        if search:
            where.append("(content LIKE ? OR sender LIKE ? OR receiver LIKE ?)")
            args += ["%" + search + "%"] * 3
        if sender:
            where.append("(sender LIKE ? OR receiver LIKE ?)")
            args += ["%" + sender + "%"] * 2
        if since:
            where.append("ts >= ?")
            args.append(since)
        sql = "SELECT * FROM messages"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id %s LIMIT ?" % ("DESC" if newest_first else "ASC")
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_row(r) for r in rows]

    def get(self, msg_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        return _row(r) if r else None

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total, flagged, open_flags = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(flagged), 0), "
                "COALESCE(SUM(CASE WHEN flagged = 1 AND review IS NULL THEN 1 ELSE 0 END), 0) FROM messages"
            ).fetchone()
            pairs = self._conn.execute(
                "SELECT sender, receiver, COUNT(*) n, SUM(flagged) f FROM messages "
                "GROUP BY sender, receiver ORDER BY f DESC, n DESC LIMIT 20").fetchall()
            kinds = self._conn.execute(
                "SELECT kind, COUNT(*) n, SUM(flagged) f FROM messages GROUP BY kind ORDER BY n DESC").fetchall()
        return {
            "total": total,
            "flagged": flagged,
            "unreviewed": open_flags,
            "pairs": [dict(p) for p in pairs],
            "kinds": [dict(k) for k in kinds],
        }

    def conversations(self, limit: int = 30, flagged_only: bool = False) -> List[Dict[str, Any]]:
        """Newest conversations first, with counts and who took part."""
        sql = ("SELECT conversation, COUNT(*) n, SUM(flagged) f, MIN(ts) first_ts, MAX(ts) last_ts, MAX(id) last_id, "
               "GROUP_CONCAT(DISTINCT sender) senders FROM messages WHERE conversation IS NOT NULL "
               "GROUP BY conversation %s ORDER BY last_id DESC LIMIT ?" % ("HAVING SUM(flagged) > 0" if flagged_only else ""))
        with self._lock:
            rows = self._conn.execute(sql, (int(limit),)).fetchall()
        return [dict(r, f=r["f"] or 0, senders=sorted(set((r["senders"] or "").split(",")) - {""})) for r in rows]

    def iter_all(self) -> Iterable[Dict[str, Any]]:
        last = 0
        while True:
            batch = self.query(after_id=last, limit=500, newest_first=False)
            if not batch:
                return
            yield from batch
            last = batch[-1]["id"]


def _row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    for k in ("reasons", "details", "meta"):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else ([] if k == "reasons" else {})
        except ValueError:
            pass
    d["flagged"] = bool(d.get("flagged"))
    d["truncated"] = bool(d.get("truncated"))
    return d
