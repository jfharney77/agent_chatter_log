import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_chatter_log.proxy import make_server, parse_routes
from agent_chatter_log.recorder import Recorder
from agent_chatter_log.store import Store


class FakeUpstream:
    """An HTTP server that answers with canned bodies and remembers requests."""

    def __init__(self):
        self.requests = []
        self.responses = {}  # path -> (status, content_type, body bytes, chunked)
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                upstream.requests.append({"method": self.command, "path": self.path,
                                          "headers": dict(self.headers), "body": body})
                key = self.path.split("?", 1)[0]
                status, ctype, data, chunked = upstream.responses.get(
                    key, (200, "application/json", b'{"ok": true}', False))
                if callable(data):
                    data = data(body)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for i in range(0, len(data), 37):  # small, odd-sized chunks
                        piece = data[i:i + 37]
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def set(self, path, body, ctype="application/json", status=200, chunked=False):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.responses[path] = (status, ctype, body, chunked)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def no_user_config(tmp_path, monkeypatch):
    """Keep a real ~/.agent_chatter_log/config.json out of the tests."""
    from agent_chatter_log import config
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "no-such-config.json")
    monkeypatch.delenv("CHATTER_CONFIG", raising=False)


@pytest.fixture
def upstream():
    u = FakeUpstream()
    yield u
    u.close()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "log.db")
    yield s
    s.close()


class ProxyHandle:
    def __init__(self, server, recorder, store):
        self.server = server
        self.recorder = recorder
        self.store = store
        self.port = server.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port

    def flush(self):
        assert self.server.drain(10)


@pytest.fixture
def proxy(upstream, store):
    routes = parse_routes({
        "anthropic": upstream.url,
        "openai": upstream.url,
        "ollama": upstream.url,
        "mcp-docs": upstream.url + "/mcp-base",
        "a2a-peer": upstream.url + ",a2a",
    })
    recorder = Recorder(store)
    server = make_server("127.0.0.1", 0, routes, recorder, quiet=True)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield ProxyHandle(server, recorder, store)
    server.shutdown()
    server.server_close()
    recorder.close()
