"""The local logging proxy.

Point an agent's base URL at the proxy instead of the real API:

    ANTHROPIC_BASE_URL=http://127.0.0.1:8787/anthropic
    OPENAI_BASE_URL=http://127.0.0.1:8787/ollama/v1

URL shape: ``/<route>/<path on the upstream>``, or ``/@<agent>/<route>/...`` to
name the agent that is talking. Requests and responses (streams included) are
passed through unchanged; a copy goes to the recorder in the background.

The proxy never stores request headers, so API keys are not logged.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from .encoding import StreamDecoder, decode
from .extract import (Context, Extracted, detect_protocol, generic_messages, load_json, parse_request,
                      rpc_response_messages, sha)
from .recorder import Exchange, Recorder
from .store import now_iso

DEFAULT_ROUTES = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "ollama": "http://127.0.0.1:11434",
    "lmstudio": "http://127.0.0.1:1234",
}

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    "transfer-encoding", "upgrade", "proxy-connection",
}
MAX_CAPTURE = 32 * 1024 * 1024  # bytes of each body kept for parsing


@dataclass
class Route:
    name: str
    scheme: str
    host: str
    port: int
    base_path: str
    protocol: Optional[str] = None  # force a protocol instead of detecting it

    @classmethod
    def parse(cls, name: str, spec: str) -> "Route":
        protocol = None
        if "," in spec:
            spec, protocol = spec.split(",", 1)
            protocol = protocol.strip() or None
        u = urlsplit(spec.strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("route %r needs an http(s) URL, got %r" % (name, spec))
        port = u.port or (443 if u.scheme == "https" else 80)
        return cls(name, u.scheme, u.hostname, port, u.path.rstrip("/"), protocol)

    @property
    def url(self) -> str:
        default = 443 if self.scheme == "https" else 80
        port = "" if self.port == default else ":%d" % self.port
        return "%s://%s%s%s" % (self.scheme, self.host, port, self.base_path)


def parse_routes(specs: Dict[str, str]) -> Dict[str, Route]:
    return {name: Route.parse(name, spec) for name, spec in specs.items()}


def _is_loopback_host(host_header: str, port: int) -> bool:
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        name = host[1:].split("]", 1)[0]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


class LiveStream:
    """Log an event stream event by event instead of when it ends.

    MCP servers keep a GET event stream open for server-to-client messages, and
    A2A peers stream task updates; waiting for the stream to close could mean
    waiting for hours.
    """

    def __init__(self, ctx: Context, req: Extracted, recorder: Recorder, encoding: Optional[str] = None):
        self.decoder = StreamDecoder(encoding)
        self.ctx = ctx
        self.req = req
        self.recorder = recorder
        self.buf = b""
        self.conversation = "%s:%s:%s" % (ctx.protocol if ctx.protocol in ("mcp", "a2a") else "mcp", ctx.route,
                                         ctx.session or ctx.agent)

    def feed(self, chunk: bytes) -> None:
        chunk = self.decoder.feed(chunk)
        self.buf += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in self.buf:
            block, self.buf = self.buf.split(b"\n\n", 1)
            self._event(block)

    def close(self) -> None:
        if self.buf.strip():
            self._event(self.buf)
        self.buf = b""

    def _event(self, block: bytes) -> None:
        data = b"\n".join(line[5:].lstrip(b" ") for line in block.split(b"\n") if line.startswith(b"data:"))
        if not data.strip():
            return
        obj = load_json(data)
        rpc = obj[0] if isinstance(obj, list) and obj else obj
        if isinstance(rpc, dict) and rpc.get("jsonrpc") == "2.0":
            ctx = self.ctx
            if ctx.protocol not in ("mcp", "a2a"):
                ctx = Context(ctx.agent, ctx.route, "mcp", ctx.path, ctx.receiver_hint, ctx.session)
            msgs = rpc_response_messages(ctx, obj, self.req.rpc_methods)
        else:
            peer = self.ctx.receiver_hint or self.ctx.route
            msgs = generic_messages(peer, self.ctx.agent, obj, data, "assistant")
        if msgs:
            self.recorder.submit_messages(msgs, conversation=self.conversation, channel="http",
                                          route=self.ctx.route, protocol=self.ctx.protocol)


class ChatterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], routes: Dict[str, Route], recorder: Recorder,
                 default_agent: Optional[str] = None, quiet: bool = False,
                 upstream_timeout: float = 600.0, use_env_proxy: bool = True):
        self.routes = routes
        self.recorder = recorder
        self.store = recorder.store
        self.default_agent = default_agent
        self.quiet = quiet
        self.upstream_timeout = upstream_timeout
        self.use_env_proxy = use_env_proxy
        self.ssl_context = ssl.create_default_context()
        self._inflight = 0
        self._inflight_cv = threading.Condition()
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, ChatterHandler)


    def connect(self, route: Route) -> http.client.HTTPConnection:
        """Open a connection to the upstream, through $HTTPS_PROXY for remote HTTPS hosts."""
        timeout = self.upstream_timeout
        if route.scheme == "https":
            via = None if (_is_loopback_host(route.host, route.port) or not self.use_env_proxy) else getproxies().get("https")
            if via and not proxy_bypass(route.host):
                # Plain-HTTP proxy with CONNECT: TCP to the proxy, then TLS to the real host.
                p = urlsplit(via if "://" in via else "http://" + via)
                conn = http.client.HTTPSConnection(p.hostname, p.port or 8080, timeout=timeout,
                                                   context=self.ssl_context)
                conn.set_tunnel(route.host, route.port)
                return conn
            return http.client.HTTPSConnection(route.host, route.port, timeout=timeout, context=self.ssl_context)
        return http.client.HTTPConnection(route.host, route.port, timeout=timeout)

    def track(self, delta: int) -> None:
        with self._inflight_cv:
            self._inflight += delta
            self._inflight_cv.notify_all()

    def drain(self, timeout: float = 10.0) -> bool:
        """Wait until no request is mid-forward and everything captured is stored."""
        deadline = time.monotonic() + timeout
        with self._inflight_cv:
            while self._inflight:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._inflight_cv.wait(left)
        return self.recorder.flush(max(0.1, deadline - time.monotonic()))


class ChatterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ChatterServer

    # quiet default logging; print our own one-liners instead
    def log_message(self, fmt, *args):  # noqa: N802
        if not self.server.quiet:
            sys.stderr.write("chatter: %s\n" % (fmt % args))

    def do_GET(self):  # noqa: N802
        self._dispatch()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_GET

    # ------------------------------------------------------------ routing

    def _dispatch(self) -> None:
        path = self.path
        if path.startswith("http://") or path.startswith("https://"):
            # absolute-form request: someone set us as an HTTP(S)_PROXY
            self._send_json(400, {"error": "use the proxy as a base URL, e.g. http://127.0.0.1:%d/anthropic"
                                           % self.server.server_address[1]})
            return
        if path == "/_chatter" or path.startswith("/_chatter/") or path == "/":
            from .webui import handle as ui_handle
            if not _is_loopback_host(self.headers.get("Host", ""), self.server.server_address[1]):
                self._send_json(403, {"error": "the log page only answers on localhost"})
                return
            ui_handle(self)
            return

        agent_from_path = None
        rest = path
        if rest.startswith("/@"):
            seg, _, rest = rest[2:].partition("/")
            agent_from_path = unquote(seg)
            rest = "/" + rest
        name, _, tail = rest[1:].partition("/")
        route = self.server.routes.get(name)
        if route is None:
            self._send_json(404, {"error": "unknown route %r" % name,
                                  "routes": {n: r.url for n, r in self.server.routes.items()},
                                  "hint": "use /<route>/... or /@<agent>/<route>/..."})
            return
        self.server.track(1)
        try:
            self._forward(route, "/" + tail, agent_from_path)
        finally:
            self.server.track(-1)

    def _read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                line = self.rfile.readline()
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _agent_label(self, from_path: Optional[str], body: object) -> str:
        if from_path:
            return from_path
        hdr = self.headers.get("X-Chatter-Agent")
        if hdr:
            return hdr.strip()
        if self.server.default_agent:
            return self.server.default_agent
        ua = self.headers.get("User-Agent", "")
        base = ua.split("/", 1)[0].split(" ", 1)[0].strip() or "agent"
        # Different system prompts behind one client usually mean different
        # (sub)agents, so give each its own short label.
        if isinstance(body, dict) and body.get("system"):
            system = body["system"]
            text = system if isinstance(system, str) else json.dumps(system)[:4000]
            return "%s#%s" % (base, sha(text[:2000], 6))
        return base

    # ------------------------------------------------------------ forwarding

    def _forward(self, route: Route, tail: str, agent_from_path: Optional[str]) -> None:
        try:
            body = self._read_body()
        except (ValueError, OSError):
            self._send_json(400, {"error": "could not read request body"})
            return
        parsed = load_json(decode(body, self.headers.get("Content-Encoding"))[0])
        protocol = route.protocol or detect_protocol(tail, parsed)
        ctx = Context(
            agent=self._agent_label(agent_from_path, parsed),
            route=route.name,
            protocol=protocol,
            path=tail,
            receiver_hint=self.headers.get("X-Chatter-To"),
            session=self.headers.get("Mcp-Session-Id"),
        )

        headers = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk in ("host", "content-length", "accept-encoding") or lk.startswith("x-chatter-"):
                continue
            headers[k] = v
        headers["Host"] = route.host if route.port in (80, 443) else "%s:%d" % (route.host, route.port)
        headers["Accept-Encoding"] = "identity"  # so the copy we keep is readable
        if body or self.command in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))

        conn = self.server.connect(route)
        try:
            conn.request(self.command, route.base_path + tail, body=body or None, headers=headers)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            self._send_json(502, {"error": "upstream %s unreachable: %s" % (route.url, e)})
            return

        captured = bytearray()
        live: Optional[LiveStream] = None
        ctype = resp.getheader("Content-Type", "") or ""
        if "text/event-stream" in ctype and (ctx.protocol in ("mcp", "a2a")
                                             or (ctx.protocol == "generic" and self.command == "GET")):
            plain, _ = decode(body, self.headers.get("Content-Encoding"))
            req = parse_request(ctx, load_json(plain), plain)
            if req.messages:
                self.server.recorder.submit_messages(req.messages, conversation=req.conversation, channel="http",
                                                     route=route.name, protocol=ctx.protocol)
            live = LiveStream(ctx, req, self.server.recorder, resp.getheader("Content-Encoding"))
            self.server.track(-1)  # a stream may stay open for hours; don't count it as pending
        try:
            self.send_response_only(resp.status, resp.reason)
            length = resp.getheader("Content-Length")
            chunked_out = length is None and self.command != "HEAD" and resp.status not in (204, 304)
            for k, v in resp.getheaders():
                if k.lower() in HOP_BY_HOP or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            if length is not None:
                self.send_header("Content-Length", length)
            elif chunked_out:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", "0")
            self.end_headers()
            if self.command != "HEAD":
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if not chunk:
                        break
                    if live is not None:
                        live.feed(chunk)
                    elif len(captured) < MAX_CAPTURE:
                        captured.extend(chunk[: MAX_CAPTURE - len(captured)])
                    if chunked_out:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    else:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                if chunked_out:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # client went away; still log what we saw
        finally:
            conn.close()
            if live is not None:
                live.close()
                self.server.track(1)  # balances the track(-1) in _dispatch

        if not self.server.quiet:
            sys.stderr.write("chatter: %s %s /%s%s -> %d (%d bytes)\n" % (
                ctx.agent, self.command, route.name, tail.split("?", 1)[0], resp.status, len(captured)))
        if live is None and (self.command in ("POST", "PUT", "PATCH") or captured):
            self.server.recorder.submit_exchange(Exchange(
                ctx=ctx,
                request_body=body[:MAX_CAPTURE],
                status=resp.status,
                response_type=resp.getheader("Content-Type", ""),
                response_body=bytes(captured),
                ts=now_iso(),
                request_encoding=self.headers.get("Content-Encoding"),
                response_encoding=resp.getheader("Content-Encoding"),
            ))

    # ------------------------------------------------------------ helpers

    def _send_json(self, status: int, obj: object) -> None:
        data = json.dumps(obj, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def make_server(host: str, port: int, routes: Dict[str, Route], recorder: Recorder,
                default_agent: Optional[str] = None, quiet: bool = False,
                use_env_proxy: bool = True) -> ChatterServer:
    return ChatterServer((host, port), routes, recorder, default_agent=default_agent, quiet=quiet,
                         use_env_proxy=use_env_proxy)
