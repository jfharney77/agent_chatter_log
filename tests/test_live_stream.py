import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent_chatter_log.proxy import make_server, parse_routes
from agent_chatter_log.recorder import Recorder


def test_mcp_event_stream_is_logged_while_open(store):
    release = threading.Event()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def send(obj):
                data = ("data: %s\r\n\r\n" % json.dumps(obj)).encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()

            send({"jsonrpc": "2.0", "method": "notifications/message",
                  "params": {"level": "info", "data": "Indexing finished for the docs folder."}})
            release.wait(10)
            send({"jsonrpc": "2.0", "id": 9, "method": "sampling/createMessage",
                  "params": {"messages": [{"role": "user", "content": {"type": "text", "text": "Summarise."}}]}})
            self.wfile.write(b"0\r\n\r\n")

    up = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=up.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    rec = Recorder(store)
    server = make_server("127.0.0.1", 0, parse_routes({"docs": "http://127.0.0.1:%d" % up.server_address[1]}),
                         rec, quiet=True)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request("GET", "/@claude/docs/mcp", headers={"Accept": "text/event-stream", "Mcp-Session-Id": "s1"})
        resp = conn.getresponse()
        first = resp.read1(4096)
        assert b"Indexing finished" in first
        # the stream is still open, yet the first event is already in the log
        for _ in range(50):
            rec.flush()
            if store.query():
                break
            time.sleep(0.05)
        rows = store.query()
        assert len(rows) == 1
        assert rows[0]["sender"] == "mcp:docs" and rows[0]["receiver"] == "claude"
        assert rows[0]["kind"] == "notification"
        assert server.drain(2)  # an open stream doesn't count as pending work
        release.set()
        rest = resp.read()
        assert b"sampling/createMessage" in rest
        conn.close()
        assert server.drain(5)
        kinds = [r["kind"] for r in store.query(newest_first=False)]
        assert kinds == ["notification", "rpc"]
        assert all(r["conversation"] == "mcp:docs:s1" for r in store.query())
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        up.shutdown()
        up.server_close()
        rec.close()
