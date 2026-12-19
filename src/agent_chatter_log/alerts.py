"""Run a local command whenever a message is flagged.

``chatter serve --alert-cmd 'notify-send "Agent Chatter Log"'`` (Linux),
``--alert-cmd 'terminal-notifier -title Chatter -message'`` (macOS), or any
script of your own. The command is run without a shell. It gets:

* the flagged message as JSON on stdin
* ``CHATTER_ID``, ``CHATTER_SENDER``, ``CHATTER_RECEIVER``, ``CHATTER_KIND``,
  ``CHATTER_SCORE`` and ``CHATTER_REASON`` in its environment
* a one-line summary as its last argument

The summary and the JSON hold text that agents wrote. Never use a command that
would run its last argument as code (``sh -c``, ``powershell -Command``).

To avoid a storm of pop-ups, each sender -> receiver pair alerts at most once
per ``every`` seconds; the next alert says how many were held back.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from typing import Dict, List, Tuple

from .extract import Message
from .readability import Verdict


class CommandAlert:
    def __init__(self, command: str, every: float = 10.0, timeout: float = 30.0):
        self.argv: List[str] = shlex.split(command)
        if not self.argv:
            raise ValueError("--alert-cmd is empty")
        self.every = every
        self.timeout = timeout
        self._last: Dict[Tuple[str, str], float] = {}
        self._held: Dict[Tuple[str, str], int] = {}
        self._lock = threading.Lock()
        self.threads: List[threading.Thread] = []

    def __call__(self, msg: Message, verdict: Verdict, row_id: int) -> None:
        pair = (msg.sender, msg.receiver)
        now = time.monotonic()
        with self._lock:
            last = self._last.get(pair)
            if last is not None and now - last < self.every:
                self._held[pair] = self._held.get(pair, 0) + 1
                return
            self._last[pair] = now
            held = self._held.pop(pair, 0)
        reason = "; ".join(verdict.reasons[:2]) or "low readability score"
        summary = "#%d %s -> %s: %s" % (row_id, msg.sender, msg.receiver, reason)
        if held:
            summary += " (+%d more since the last alert)" % held
        payload = json.dumps({
            "id": row_id, "sender": msg.sender, "receiver": msg.receiver, "kind": msg.kind,
            "score": verdict.score, "reasons": verdict.reasons, "content": msg.content[:20000],
            "held_back": held,
        }, ensure_ascii=False).encode("utf-8")
        env = dict(os.environ, CHATTER_ID=str(row_id), CHATTER_SENDER=msg.sender, CHATTER_RECEIVER=msg.receiver,
                   CHATTER_KIND=msg.kind, CHATTER_SCORE="%.2f" % verdict.score, CHATTER_REASON=reason)
        t = threading.Thread(target=self._run, args=(self.argv + [summary], payload, env), daemon=True)
        t.start()
        self.threads.append(t)
        self.threads = [x for x in self.threads if x.is_alive()]

    def _run(self, argv: List[str], payload: bytes, env: Dict[str, str]) -> None:
        try:
            subprocess.run(argv, input=payload, env=env, timeout=self.timeout,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            sys.stderr.write("chatter: alert command failed: %s\n" % e)

    def wait(self, timeout: float = 10.0) -> None:
        for t in list(self.threads):
            t.join(timeout)


def combine(*hooks):
    hooks = [h for h in hooks if h]
    if not hooks:
        return None

    def run(msg, verdict, row_id):
        for h in hooks:
            h(msg, verdict, row_id)
    return run
