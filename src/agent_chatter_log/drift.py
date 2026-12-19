"""Drift: is a pair of agents getting harder to read over time?

Neuralese is unlikely to appear all at once. More likely, the messages between
two agents get a little terser, then a little stranger. ``chatter drift``
compares each sender -> receiver pair's newest messages with its earlier ones
and reports pairs whose readability fell or whose flag rate rose.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Dict, List, Tuple

from .store import Store


@dataclass
class PairDrift:
    sender: str
    receiver: str
    baseline_n: int
    recent_n: int
    baseline_score: float
    recent_score: float
    baseline_flag_rate: float
    recent_flag_rate: float
    drifting: bool

    @property
    def score_drop(self) -> float:
        return self.baseline_score - self.recent_score

    @property
    def flag_rise(self) -> float:
        return self.recent_flag_rate - self.baseline_flag_rate

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(score_drop=round(self.score_drop, 3), flag_rise=round(self.flag_rise, 3))
        return d


def compute(store: Store, window: int = 50, min_baseline: int = 20, drop: float = 0.1,
            rise: float = 0.1, scan: int = 100_000) -> List[PairDrift]:
    """Compare the last ``window`` messages of each pair with up to 4x as many before them."""
    with store._lock:
        rows = store._conn.execute(
            "SELECT sender, receiver, score, flagged FROM messages WHERE score IS NOT NULL "
            "AND id > (SELECT COALESCE(MAX(id), 0) - ? FROM messages) ORDER BY id", (scan,)).fetchall()
    series: Dict[Tuple[str, str], List[Tuple[float, int]]] = defaultdict(list)
    for r in rows:
        series[(r["sender"], r["receiver"])].append((r["score"], r["flagged"]))
    out: List[PairDrift] = []
    for (snd, rcv), items in series.items():
        if len(items) < window + min_baseline:
            continue
        recent = items[-window:]
        base = items[-5 * window:-window]
        bs = sum(s for s, _ in base) / len(base)
        rs = sum(s for s, _ in recent) / len(recent)
        bf = sum(f for _, f in base) / len(base)
        rf = sum(f for _, f in recent) / len(recent)
        out.append(PairDrift(snd, rcv, len(base), len(recent), bs, rs, bf, rf,
                             drifting=(bs - rs) >= drop or (rf - bf) >= rise))
    out.sort(key=lambda d: (not d.drifting, -(d.score_drop + d.flag_rise)))
    return out
