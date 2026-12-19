import gzip
import http.client
import json
import zlib

from agent_chatter_log.encoding import StreamDecoder, decode


def test_decode_variants():
    data = b"hello agents " * 20
    assert decode(gzip.compress(data), "gzip") == (data, None)
    assert decode(zlib.compress(data), "deflate") == (data, None)
    raw_deflate = zlib.compressobj(wbits=-15)
    raw = raw_deflate.compress(data) + raw_deflate.flush()
    assert decode(raw, "deflate") == (data, None)
    assert decode(gzip.compress(zlib.compress(data)), "deflate, gzip") == (data, None)
    assert decode(data, None) == (data, None)
    out, problem = decode(b"\x00\x01", "snappy")
    assert problem and "snappy" in problem
    out, problem = decode(b"not gzip", "gzip")
    assert problem and "failed" in problem


def test_stream_decoder():
    data = b"data: {\"a\": 1}\n\n" * 50
    comp = gzip.compress(data)
    d = StreamDecoder("gzip")
    out = b"".join(d.feed(comp[i:i + 7]) for i in range(0, len(comp), 7))
    assert out == data
    assert StreamDecoder(None).feed(b"x") == b"x"
    assert StreamDecoder("br-unknown").feed(b"x") == b""


def _post(proxy, path, data, headers):
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    conn.request("POST", path, body=data, headers=dict(headers, **{"Content-Length": str(len(data))}))
    resp = conn.getresponse()
    out = resp.status, resp.getheader("Content-Encoding"), resp.read()
    conn.close()
    return out


def test_gzip_request_body_is_logged(proxy, upstream):
    reply = {"model": "llama3", "choices": [{"message": {"role": "assistant", "content": "All tests pass."}}]}
    gz_reply = json.dumps(reply).encode()
    upstream.responses["/v1/chat/completions"] = (200, "application/json", gz_reply, False)
    body = gzip.compress(json.dumps({"model": "llama3", "messages": [
        {"role": "user", "content": "Did the tests pass?"}]}).encode())
    status, _, raw = _post(proxy, "/@tester/openai/v1/chat/completions", body,
                           {"Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert status == 200 and raw == gz_reply  # bytes passed through untouched
    assert upstream.requests[-1]["body"] == body
    proxy.flush()
    contents = [r["content"] for r in proxy.store.query(newest_first=False)]
    assert "Did the tests pass?" in contents and "All tests pass." in contents


def test_gzip_response_from_server_that_ignores_identity(proxy, upstream, monkeypatch):
    # Make the fake upstream label its gzip body properly.
    reply = {"model": "llama3", "choices": [{"message": {"role": "assistant", "content": "Deploy finished."}}]}
    gz = gzip.compress(json.dumps(reply).encode())
    handler = upstream.server.RequestHandlerClass
    original = handler.end_headers

    def end_headers(self):
        if self.path.endswith("/gz/v1/chat/completions"):
            self.send_header("Content-Encoding", "gzip")
        original(self)
    monkeypatch.setattr(handler, "end_headers", end_headers)
    upstream.responses["/gz/v1/chat/completions"] = (200, "application/json", gz, False)
    proxy.server.routes["gz"] = type(proxy.server.routes["openai"]).parse("gz", upstream.url + "/gz")
    status, enc, raw = _post(proxy, "/gz/v1/chat/completions",
                             json.dumps({"model": "llama3", "messages": [{"role": "user", "content": "Status?"}]}).encode(),
                             {"Content-Type": "application/json"})
    assert status == 200 and enc == "gzip" and raw == gz
    proxy.flush()
    contents = [r["content"] for r in proxy.store.query(newest_first=False)]
    assert "Deploy finished." in contents
