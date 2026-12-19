"""Background worker: parse captured traffic, score it, store it.

Parsing and scoring happen off the request path so the proxy never slows an
agent down, and a parsing bug can never break the traffic it watches.
"""

from __future__ import annotations

import queue
import sys
import threading
import traceback
from dataclasses import dataclass
from typing import Callable, List, Optional

from .encoding import decode
from .extract import UNSCORED_KINDS, Context, Extracted, Message, load_json, parse_request, parse_response
from .judge import OllamaJudge
from .readability import DEFAULT_THRESHOLD, Verdict, assess
from . import rules
from .redact import redact
from .store import Store, now_iso

# Called with (message, verdict, row id) for every newly stored flagged message.
AlertHook = Callable[[Message, Verdict, int], None]


@dataclass
class Exchange:
    ctx: Context
    request_body: bytes
    status: int
    response_type: str
    response_body: bytes
    ts: str
    request_encoding: Optional[str] = None
    response_encoding: Optional[str] = None


class Recorder:
    def __init__(self, store: Store, threshold: float = DEFAULT_THRESHOLD,
                 judge: Optional[OllamaJudge] = None, on_flag: Optional[AlertHook] = None,
                 redact_secrets: bool = True, flag_secrets: bool = True, ignore: Optional[list] = None):
        self.store = store
        self.ignore = ignore or []
        self.redact_secrets = redact_secrets
        self.flag_secrets = flag_secrets
        self.threshold = threshold
        self.judge = judge
        self.on_flag = on_flag
        self._q: "queue.Queue[Optional[object]]" = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="chatter-recorder", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ public

    def submit_exchange(self, ex: Exchange) -> None:
        self._q.put(ex)

    def submit_messages(self, messages: List[Message], *, conversation: Optional[str], channel: str,
                        route: str, protocol: str) -> None:
        self._q.put((messages, conversation, channel, route, protocol, now_iso()))

    def flush(self, timeout: float = 10.0) -> bool:
        """Block until everything queued so far is stored."""
        done = threading.Event()
        self._q.put(done)
        return done.wait(timeout)

    def close(self) -> None:
        self.flush()
        self._q.put(None)
        self._thread.join(timeout=5)

    # ------------------------------------------------------------ internals

    def score(self, msg: Message) -> Optional[Verdict]:
        if msg.kind in UNSCORED_KINDS:
            return None
        v = assess(msg.content, self.threshold)
        if self.judge is not None:
            if self.judge.wants(v.score, v.hard):
                answer = self.judge.ask(msg.content)
                if answer is False:
                    v.flagged = True
                    v.reasons.append("local model (%s) judged it unreadable" % self.judge.model)
                elif answer is True:
                    v.flagged = False
                    v.reasons.append("local model (%s) judged it readable" % self.judge.model)
        return v

    def prepare(self, m: Message) -> Optional[Verdict]:
        """Mask secrets in ``m`` (in place) and score it."""
        secrets: List[str] = []
        if self.redact_secrets and m.content:
            m.content, secrets = redact(m.content)
        v = self.score(m)
        if secrets and v is not None:
            counts = {k: secrets.count(k) for k in dict.fromkeys(secrets)}
            v.reasons.append("contains %s (masked in the log)" % ", ".join(
                "%d %s" % (n, k) if n > 1 else k for k, n in counts.items()))
            v.details["secrets"] = counts
            if self.flag_secrets:
                v.flagged = True
                v.hard = True
        rules.apply(self.ignore, m, v)
        return v

    def _store(self, messages: List[Message], conversation, channel, route, protocol, ts) -> None:
        for m in messages:
            v = self.prepare(m)
            new_id = self.store.add(m, v, conversation=conversation, channel=channel, route=route,
                                    protocol=protocol, ts=ts)
            if new_id and v is not None and v.flagged and self.on_flag:
                try:
                    self.on_flag(m, v, new_id)
                except Exception:  # an alert hook must not stop logging
                    traceback.print_exc(file=sys.stderr)

    def _handle_exchange(self, ex: Exchange) -> None:
        ctx = ex.ctx
        request_body, req_problem = decode(ex.request_body, ex.request_encoding)
        response_body, resp_problem = decode(ex.response_body, ex.response_encoding)
        body = load_json(request_body)
        req: Extracted = parse_request(ctx, body, request_body)
        resp_msgs = parse_response(ctx, req, ex.response_type, response_body)
        for problem, outbound in ((req_problem, True), (resp_problem, False)):
            if problem:
                peer = ctx.receiver_hint or ctx.route
                snd, rcv = (ctx.agent, peer) if outbound else (peer, ctx.agent)
                note = Message(snd, rcv, "user" if outbound else "assistant", "encoded_body",
                               "[%s body not logged: %s]" % ("request" if outbound else "response", problem))
                (req.messages if outbound else resp_msgs).append(note)
        if ex.status >= 400 and not resp_msgs and response_body:
            resp_msgs = [Message(ctx.route, ctx.agent, "assistant", "http_error",
                                 response_body[:4000].decode("utf-8", "replace"),
                                 meta={"status": ex.status})]
        self._store(req.messages + resp_msgs, req.conversation, "http", ctx.route, ctx.protocol, ex.ts)

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            try:
                if isinstance(item, threading.Event):
                    item.set()
                elif isinstance(item, Exchange):
                    self._handle_exchange(item)
                else:
                    messages, conversation, channel, route, protocol, ts = item
                    self._store(messages, conversation, channel, route, protocol, ts)
            except Exception:
                traceback.print_exc(file=sys.stderr)
