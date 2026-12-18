import json

from agent_chatter_log.extract import Context, detect_protocol, load_json, parse_request, parse_response


def ctx(protocol, agent="planner", route="anthropic"):
    return Context(agent=agent, route=route, protocol=protocol)


def sse(events):
    out = []
    for ev in events:
        if isinstance(ev, tuple):
            name, data = ev
            out.append("event: %s\ndata: %s\n\n" % (name, json.dumps(data)))
        else:
            out.append("data: %s\n\n" % (ev if isinstance(ev, str) else json.dumps(ev)))
    return "".join(out).encode()


def test_detect_protocol():
    assert detect_protocol("/v1/messages", {}) == "anthropic"
    assert detect_protocol("/v1/messages?beta=true", {}) == "anthropic"
    assert detect_protocol("/v1/chat/completions", {}) == "openai"
    assert detect_protocol("/v1/responses", {}) == "openai-responses"
    assert detect_protocol("/api/chat", {}) == "ollama-chat"
    assert detect_protocol("/api/generate", {}) == "ollama-generate"
    assert detect_protocol("/mcp", {"jsonrpc": "2.0", "method": "tools/call"}) == "mcp"
    assert detect_protocol("/", {"jsonrpc": "2.0", "method": "message/send"}) == "a2a"
    assert detect_protocol("/whatever", {"a": 1}) == "generic"


ANTHROPIC_REQ = {
    "model": "claude-test",
    "system": [{"type": "text", "text": "You are the planner."}],
    "messages": [
        {"role": "user", "content": "Plan the release."},
        {"role": "assistant", "content": [
            {"type": "text", "text": "I'll ask a researcher."},
            {"type": "tool_use", "id": "tu1", "name": "Task",
             "input": {"subagent_type": "researcher", "prompt": "Find the changelog."}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": [{"type": "text", "text": "Changelog found."}]},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        ]},
    ],
    "tools": [{"name": "Task", "description": "Start a subagent."}],
}


def test_anthropic_request_labels_senders():
    ex = parse_request(ctx("anthropic"), ANTHROPIC_REQ, b"")
    pairs = [(m.sender, m.receiver, m.kind) for m in ex.messages]
    assert ("planner", "claude-test", "system") in pairs
    assert ("planner", "claude-test", "text") in pairs
    assert ("claude-test", "planner", "text") in pairs
    assert ("claude-test", "agent:researcher", "tool_call") in pairs
    assert ("agent:researcher", "claude-test", "tool_result") in pairs
    assert ("planner", "claude-test", "image") in pairs
    assert ("tools:planner", "claude-test", "tool_definitions") in pairs
    assert ex.next_index == 3
    # the image's base64 data is not copied into the log
    assert all("iVBOR" not in m.content for m in ex.messages)


def test_anthropic_conversation_key_is_stable_across_turns():
    a = parse_request(ctx("anthropic"), ANTHROPIC_REQ, b"")
    longer = dict(ANTHROPIC_REQ, messages=ANTHROPIC_REQ["messages"] + [{"role": "assistant", "content": "ok"}])
    b = parse_request(ctx("anthropic"), longer, b"")
    assert a.conversation == b.conversation
    other_agent = parse_request(ctx("anthropic", agent="coder"), ANTHROPIC_REQ, b"")
    assert other_agent.conversation != a.conversation


def test_anthropic_sse_response():
    raw = sse([
        ("message_start", {"type": "message_start", "message": {"model": "claude-test"}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello "}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "there"}}),
        ("content_block_start", {"type": "content_block_start", "index": 1,
                                 "content_block": {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "input_json_delta", "partial_json": "{\"command\": "}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "input_json_delta", "partial_json": "\"ls\"}"}}),
        ("message_stop", {"type": "message_stop"}),
    ])
    req = parse_request(ctx("anthropic"), ANTHROPIC_REQ, b"")
    msgs = parse_response(ctx("anthropic"), req, "text/event-stream", raw)
    assert msgs[0].content == "Hello there" and msgs[0].sender == "claude-test" and msgs[0].receiver == "planner"
    assert msgs[1].kind == "tool_call" and msgs[1].receiver == "tool:Bash"
    assert json.loads(msgs[1].content) == {"command": "ls"}
    assert msgs[0].position == "3.0"


def test_openai_chat_stream_with_tool_calls():
    req_body = {"model": "llama3", "messages": [
        {"role": "system", "content": "You are a coder."},
        {"role": "user", "content": [{"type": "text", "text": "List files"}]},
    ]}
    raw = sse([
        {"model": "llama3", "choices": [{"delta": {"content": "Sure"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "ls", "arguments": "{\"pa"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "th\": \".\"}"}}]}}]},
        "[DONE]",
    ])
    c = ctx("openai", route="ollama")
    req = parse_request(c, req_body, b"")
    msgs = parse_response(c, req, "text/event-stream", raw)
    assert msgs[0].content == "Sure"
    assert msgs[1].receiver == "tool:ls" and json.loads(msgs[1].content) == {"path": "."}


def test_openai_tool_result_maps_back_to_tool():
    body = {"model": "m", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c9", "type": "function",
                                                                "function": {"name": "search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c9", "content": "3 results"},
    ]}
    ex = parse_request(ctx("openai"), body, b"")
    result = [m for m in ex.messages if m.kind == "tool_result"][0]
    assert result.sender == "tool:search" and result.receiver == "m"


def test_responses_api_json():
    body = {"model": "gpt-x", "instructions": "Be brief.", "input": "Summarise the log."}
    resp = {"model": "gpt-x", "output": [
        {"type": "reasoning", "encrypted_content": "gAAAAB...", "summary": []},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "All quiet."}]},
    ]}
    c = ctx("openai-responses", route="openai")
    req = parse_request(c, body, b"")
    msgs = parse_response(c, req, "application/json", json.dumps(resp).encode())
    kinds = [m.kind for m in msgs]
    assert "encrypted_reasoning" in kinds
    assert [m.content for m in msgs if m.kind == "text"] == ["All quiet."]


def test_ollama_native_ndjson():
    body = {"model": "qwen", "messages": [{"role": "user", "content": "hi"}]}
    raw = b"\n".join(json.dumps(x).encode() for x in [
        {"model": "qwen", "message": {"role": "assistant", "content": "Hel"}, "done": False},
        {"model": "qwen", "message": {"role": "assistant", "content": "lo"}, "done": False},
        {"model": "qwen", "message": {"role": "assistant", "content": ""}, "done": True},
    ])
    c = ctx("ollama-chat", route="ollama")
    req = parse_request(c, body, b"")
    msgs = parse_response(c, req, "application/x-ndjson", raw)
    assert [m.content for m in msgs] == ["Hello"]


def test_mcp_tools_call_and_sse_result():
    c = ctx("mcp", route="docs")
    body = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search", "arguments": {"q": "x"}}}
    req = parse_request(c, body, b"")
    assert req.messages[0].receiver == "mcp:docs/search"
    raw = sse([{"jsonrpc": "2.0", "id": 4, "result": {"content": [{"type": "text", "text": "Found 2 pages."}]}}])
    msgs = parse_response(c, req, "text/event-stream", raw)
    assert msgs[0].sender == "mcp:docs/search" and msgs[0].content == "Found 2 pages."


def test_mcp_tools_list_descriptions_are_logged():
    c = ctx("mcp", route="docs")
    req = parse_request(c, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, b"")
    resp = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "search", "description": "Search docs."}]}}
    msgs = parse_response(c, req, "application/json", json.dumps(resp).encode())
    assert msgs[0].kind == "tool_definitions" and "Search docs." in msgs[0].content


def test_a2a_message_send():
    c = ctx("a2a", route="peer")
    body = {"jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "Book the room"}]}}}
    req = parse_request(c, body, b"")
    assert req.messages[0].content == "Book the room" and req.messages[0].receiver == "a2a:peer"
    resp = {"jsonrpc": "2.0", "id": "1", "result": {"kind": "task", "status": {
        "state": "completed", "message": {"parts": [{"kind": "text", "text": "Booked."}]}}}}
    msgs = parse_response(c, req, "application/json", json.dumps(resp).encode())
    assert msgs[0].content == "Booked." and msgs[0].sender == "a2a:peer"


def test_generic_and_binary():
    c = ctx("generic", route="bus")
    ex = parse_request(c, None, b"plain words from one agent to another")
    assert ex.messages[0].kind == "text"
    ex = parse_request(c, None, b"\xff\xfe\x00\x01binary")
    assert ex.messages[0].kind == "binary"


def test_garbage_does_not_raise():
    c = ctx("anthropic")
    req = parse_request(c, {"messages": "not a list"}, b"")
    parse_response(c, req, "application/json", b"{not json")
    parse_response(c, req, "text/event-stream", b"data: {broken\n\n")
    assert load_json(b"\xff") is None
