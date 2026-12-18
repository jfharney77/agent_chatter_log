"""Tap a stdio MCP server (or any newline-delimited JSON-RPC process).

Most local MCP servers talk over stdin/stdout rather than HTTP. ``chatter
stdio --name fs -- npx some-mcp-server`` starts the real server as a child
process, passes bytes through untouched in both directions, and logs each
JSON-RPC line it sees.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from typing import Dict, List, Optional, Tuple

from .extract import Context, generic_messages, load_json, rpc_request_messages, rpc_response_messages
from .recorder import Recorder


def run(cmd: List[str], recorder: Recorder, name: str, agent: str = "client", protocol: str = "mcp") -> int:
    ctx = Context(agent=agent, route=name, protocol=protocol, path="stdio")
    conversation = "%s:%s:stdio:%s" % (protocol, name, agent)
    methods: Dict[str, Tuple[str, Optional[str]]] = {}
    lock = threading.Lock()

    def record(line: bytes, outbound: bool) -> None:
        obj = load_json(line)
        with lock:
            if obj is None:
                if not line.strip():
                    return
                snd, rcv = (agent, "%s:%s" % (protocol, name)) if outbound else ("%s:%s" % (protocol, name), agent)
                msgs = generic_messages(snd, rcv, None, line.rstrip(b"\r\n"), "user" if outbound else "assistant")
            elif outbound:
                msgs = rpc_request_messages(ctx, obj, methods)
            else:
                msgs = rpc_response_messages(ctx, obj, methods)
        if msgs:
            recorder.submit_messages(msgs, conversation=conversation, channel="stdio", route=name, protocol=protocol)

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    def pump_in() -> None:
        try:
            for line in iter(stdin.readline, b""):
                proc.stdin.write(line)
                proc.stdin.flush()
                record(line, True)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def pump_out() -> None:
        for line in iter(proc.stdout.readline, b""):
            try:
                stdout.write(line)
                stdout.flush()
            except (BrokenPipeError, OSError):
                break
            record(line, False)

    t_in = threading.Thread(target=pump_in, daemon=True)
    t_out = threading.Thread(target=pump_out, daemon=True)
    t_in.start()
    t_out.start()
    code = proc.wait()
    t_out.join(timeout=5)
    recorder.flush()
    return code
