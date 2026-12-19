"""Turn raw request/response bodies into a list of agent messages.

Supported wire formats:

* Anthropic Messages API (JSON and SSE streams)
* OpenAI Chat Completions and Responses APIs (JSON and SSE), which also covers
  Ollama's, LM Studio's and vLLM's OpenAI-compatible endpoints
* Ollama native ``/api/chat`` and ``/api/generate`` (JSON and NDJSON streams)
* MCP and A2A (JSON-RPC 2.0, plain JSON or SSE)
* anything else: JSON string values or plain text ("generic")

Each message gets a sender and a receiver, so a call from agent ``planner`` to
model ``claude-x`` produces ``planner -> claude-x`` for the prompt and
``claude-x -> planner`` for the answer; tool calls go to ``tool:<name>`` and
come back from it. Claude Code's ``Task``/``Agent`` tool, which starts a
subagent, is named ``agent:<subagent_type>`` so agent-to-agent hand-offs are
easy to spot.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

SUBAGENT_TOOLS = {"Task", "Agent", "task", "agent", "dispatch_agent"}

# Kinds that are opaque by design and should never be scored as "unreadable".
UNSCORED_KINDS = {"image", "document", "redacted_thinking", "encrypted_reasoning", "audio", "file", "encoded_body"}


@dataclass
class Context:
    agent: str
    route: str
    protocol: str
    path: str = ""
    receiver_hint: Optional[str] = None  # from X-Chatter-To
    session: Optional[str] = None  # e.g. Mcp-Session-Id


@dataclass
class Message:
    sender: str
    receiver: str
    role: str
    kind: str
    content: str
    position: Optional[str] = None
    model: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Extracted:
    conversation: str
    messages: List[Message]
    model: Optional[str] = None
    # state needed to label the response (tool names by id, next position)
    tool_names: Dict[str, str] = field(default_factory=dict)
    next_index: int = 0
    rpc_methods: Dict[str, Tuple[str, Optional[str]]] = field(default_factory=dict)


def sha(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:n]


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- detection


def detect_protocol(path: str, body: Any) -> str:
    p = path.split("?", 1)[0].rstrip("/")
    if p.endswith("/messages") or p.endswith("/messages/count_tokens") or "/v1/messages" in p:
        return "anthropic"
    if p.endswith("/chat/completions") or p.endswith("/completions"):
        return "openai"
    if p.endswith("/responses"):
        return "openai-responses"
    if p.endswith("/api/chat"):
        return "ollama-chat"
    if p.endswith("/api/generate"):
        return "ollama-generate"
    rpc = body[0] if isinstance(body, list) and body else body
    if isinstance(rpc, dict) and rpc.get("jsonrpc") == "2.0":
        method = str(rpc.get("method", ""))
        if method.startswith(("message/", "tasks/")):
            return "a2a"
        return "mcp"
    return "generic"


def load_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def iter_sse(raw: bytes) -> Iterable[Tuple[Optional[str], str]]:
    """Yield (event, data) pairs from a text/event-stream body."""
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
    for block in text.split("\n\n"):
        event = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if data_lines:
            yield event, "\n".join(data_lines)


def iter_ndjson(raw: bytes) -> Iterable[Any]:
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def is_sse(content_type: str, raw: bytes) -> bool:
    if "text/event-stream" in (content_type or ""):
        return True
    head = raw[:200].lstrip()
    return head.startswith(b"event:") or head.startswith(b"data:")


# ---------------------------------------------------------------- requests


def parse_request(ctx: Context, body: Any, raw: bytes) -> Extracted:
    proto = ctx.protocol
    try:
        if proto == "anthropic" and isinstance(body, dict):
            return _anthropic_request(ctx, body)
        if proto == "openai" and isinstance(body, dict):
            return _openai_request(ctx, body)
        if proto == "openai-responses" and isinstance(body, dict):
            return _responses_request(ctx, body)
        if proto == "ollama-chat" and isinstance(body, dict):
            return _openai_request(ctx, body)  # same message shape
        if proto == "ollama-generate" and isinstance(body, dict):
            return _ollama_generate_request(ctx, body)
        if proto in ("mcp", "a2a") and body is not None:
            return _rpc_request(ctx, body)
    except (TypeError, AttributeError, KeyError, ValueError):
        pass  # odd shape: fall through to generic
    return _generic(ctx, body, raw, outbound=True)


def _model_name(body: dict, ctx: Context) -> str:
    return str(body.get("model") or ctx.receiver_hint or ctx.route)


def _conversation(ctx: Context, *parts: Any) -> str:
    return sha(ctx.agent + "\x00" + ctx.route + "\x00" + "\x00".join(_dumps(p)[:4000] for p in parts))


def _anthropic_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _agent_or_tool(name: str, tool_input: Any) -> str:
    if name in SUBAGENT_TOOLS and isinstance(tool_input, dict):
        sub = tool_input.get("subagent_type") or tool_input.get("agent") or tool_input.get("description")
        return "agent:%s" % (sub or name)
    return "tool:%s" % name


def _anthropic_blocks(
    content: Any, role: str, agent: str, model: str, pos: str, tool_names: Dict[str, str]
) -> List[Message]:
    out: List[Message] = []
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
    for j, b in enumerate(blocks):
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        p = "%s.%d" % (pos, j)
        mine_to_model = role == "user"
        if t == "text":
            if mine_to_model:
                out.append(Message(agent, model, role, "text", b.get("text", ""), p, model))
            else:
                out.append(Message(model, agent, role, "text", b.get("text", ""), p, model))
        elif t == "tool_use":
            name = str(b.get("name", "?"))
            target = _agent_or_tool(name, b.get("input"))
            tool_names[str(b.get("id"))] = target
            out.append(Message(model, target, role, "tool_call", _dumps(b.get("input")), p, model,
                               {"tool": name, "id": b.get("id")}))
        elif t == "tool_result":
            src = tool_names.get(str(b.get("tool_use_id")), "tool:?")
            inner = b.get("content")
            text = inner if isinstance(inner, str) else _anthropic_text(inner)
            out.append(Message(src, model, role, "tool_result", text, p, model,
                               {"id": b.get("tool_use_id"), "is_error": b.get("is_error", False)}))
        elif t == "thinking":
            out.append(Message(model, agent, role, "thinking", b.get("thinking", ""), p, model))
        elif t == "redacted_thinking":
            out.append(Message(model, agent, role, "redacted_thinking", "[redacted thinking]", p, model))
        elif t in ("image", "document"):
            snd, rcv = (agent, model) if mine_to_model else (model, agent)
            out.append(Message(snd, rcv, role, t, "[%s]" % t, p, model))
        elif t in ("server_tool_use", "web_search_tool_result", "mcp_tool_use", "mcp_tool_result"):
            out.append(Message(model, agent, role, t, _dumps({k: v for k, v in b.items() if k != "type"}), p, model))
    return out


def _anthropic_request(ctx: Context, body: dict) -> Extracted:
    model = _model_name(body, ctx)
    msgs = body.get("messages") or []
    system = body.get("system")
    system_text = system if isinstance(system, str) else _anthropic_text(system)
    first = msgs[0].get("content") if msgs and isinstance(msgs[0], dict) else None
    conv = _conversation(ctx, system_text, first)
    ex = Extracted(conv, [], model)
    if system_text:
        ex.messages.append(Message(ctx.agent, model, "system", "system", system_text, "sys", model))
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        ex.messages.extend(_anthropic_blocks(m.get("content"), m.get("role", "user"), ctx.agent,
                                             model, str(i), ex.tool_names))
    if isinstance(body.get("tools"), list):
        # Tool descriptions are prompts too (and a classic injection vector).
        desc = {t.get("name", "?"): t.get("description", "") for t in body["tools"] if isinstance(t, dict)}
        ex.messages.append(Message("tools:" + ctx.agent, model, "system", "tool_definitions",
                                   _dumps(desc), "tools", model))
    ex.next_index = len(msgs)
    return ex


def _openai_content(content: Any) -> Tuple[str, List[str]]:
    """Return (text, other part kinds)."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    texts, others = [], []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                t = part.get("type")
                if t in ("text", "input_text", "output_text"):
                    texts.append(part.get("text", ""))
                elif t:
                    others.append(str(t))
            elif isinstance(part, str):
                texts.append(part)
    return "\n".join(texts), others


def _openai_tool_calls(calls: Any, model: str, pos: str, tool_names: Dict[str, str], role: str) -> List[Message]:
    out = []
    for k, c in enumerate(calls or []):
        if not isinstance(c, dict):
            continue
        fn = c.get("function") or {}
        name = str(fn.get("name", "?"))
        args = fn.get("arguments")
        parsed = args
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
            except ValueError:
                parsed = args
        target = _agent_or_tool(name, parsed)
        if c.get("id"):
            tool_names[str(c["id"])] = target
        text = args if isinstance(args, str) else _dumps(args)
        out.append(Message(model, target, role, "tool_call", text, "%s.t%d" % (pos, k), model,
                           {"tool": name, "id": c.get("id")}))
    return out


def _openai_request(ctx: Context, body: dict) -> Extracted:
    model = _model_name(body, ctx)
    msgs = body.get("messages") or []
    sys_first = next((m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer")), "")
    first_user = next((m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "user"), "")
    ex = Extracted(_conversation(ctx, sys_first, first_user), [], model)
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        text, others = _openai_content(m.get("content"))
        pos = str(i)
        if role in ("system", "developer"):
            ex.messages.append(Message(ctx.agent, model, "system", "system", text, pos, model))
        elif role == "user":
            if text:
                ex.messages.append(Message(ctx.agent, model, role, "text", text, pos, model))
        elif role == "assistant":
            if text:
                ex.messages.append(Message(model, ctx.agent, role, "text", text, pos, model))
            if m.get("thinking"):
                ex.messages.append(Message(model, ctx.agent, role, "thinking", str(m["thinking"]), pos + ".th", model))
            ex.messages.extend(_openai_tool_calls(m.get("tool_calls"), model, pos, ex.tool_names, role))
        elif role in ("tool", "function"):
            src = ex.tool_names.get(str(m.get("tool_call_id")), "tool:%s" % (m.get("name") or "?"))
            ex.messages.append(Message(src, model, role, "tool_result", text, pos, model,
                                       {"id": m.get("tool_call_id")}))
        for k, o in enumerate(others):
            kind = "image" if "image" in o else ("audio" if "audio" in o else "file")
            snd, rcv = (ctx.agent, model) if role != "assistant" else (model, ctx.agent)
            ex.messages.append(Message(snd, rcv, role, kind, "[%s]" % o, "%s.o%d" % (pos, k), model))
        if m.get("images"):  # Ollama native
            ex.messages.append(Message(ctx.agent, model, role, "image", "[%d images]" % len(m["images"]),
                                       pos + ".img", model))
    if isinstance(body.get("tools"), list):
        desc = {}
        for t in body["tools"]:
            if isinstance(t, dict):
                fn = t.get("function") or t
                desc[fn.get("name", "?")] = fn.get("description", "")
        ex.messages.append(Message("tools:" + ctx.agent, model, "system", "tool_definitions",
                                   _dumps(desc), "tools", model))
    ex.next_index = len(msgs)
    return ex


def _responses_items(items: Any, ctx: Context, model: str, ex: Extracted, base: int, outbound: bool) -> List[Message]:
    out: List[Message] = []
    for i, it in enumerate(items or []):
        pos = str(base + i)
        if isinstance(it, str):
            out.append(Message(ctx.agent, model, "user", "text", it, pos, model))
            continue
        if not isinstance(it, dict):
            continue
        t = it.get("type", "message")
        if t == "message":
            role = it.get("role", "user")
            text, others = _openai_content(it.get("content"))
            if role in ("system", "developer"):
                out.append(Message(ctx.agent, model, "system", "system", text, pos, model))
            elif role == "assistant":
                out.append(Message(model, ctx.agent, role, "text", text, pos, model))
            else:
                out.append(Message(ctx.agent, model, role, "text", text, pos, model))
            for k, o in enumerate(others):
                out.append(Message(ctx.agent, model, role, "image" if "image" in o else "file",
                                   "[%s]" % o, "%s.o%d" % (pos, k), model))
        elif t == "function_call":
            name = str(it.get("name", "?"))
            args = it.get("arguments", "")
            try:
                parsed = json.loads(args) if isinstance(args, str) else args
            except ValueError:
                parsed = args
            target = _agent_or_tool(name, parsed)
            ex.tool_names[str(it.get("call_id"))] = target
            out.append(Message(model, target, "assistant", "tool_call",
                               args if isinstance(args, str) else _dumps(args), pos, model,
                               {"tool": name, "id": it.get("call_id")}))
        elif t == "function_call_output":
            src = ex.tool_names.get(str(it.get("call_id")), "tool:?")
            output = it.get("output")
            out.append(Message(src, model, "tool", "tool_result",
                               output if isinstance(output, str) else _dumps(output), pos, model,
                               {"id": it.get("call_id")}))
        elif t == "reasoning":
            summary = " ".join(s.get("text", "") for s in it.get("summary") or [] if isinstance(s, dict))
            if summary:
                out.append(Message(model, ctx.agent, "assistant", "thinking", summary, pos, model))
            if it.get("encrypted_content"):
                out.append(Message(model, ctx.agent, "assistant", "encrypted_reasoning",
                                   "[encrypted reasoning]", pos + ".enc", model))
    return out


def _responses_request(ctx: Context, body: dict) -> Extracted:
    model = _model_name(body, ctx)
    inp = body.get("input")
    items = [inp] if isinstance(inp, str) else (inp or [])
    instructions = body.get("instructions") or ""
    ex = Extracted(_conversation(ctx, instructions, body.get("previous_response_id") or (items[0] if items else "")),
                   [], model)
    if instructions:
        ex.messages.append(Message(ctx.agent, model, "system", "system", instructions, "sys", model))
    ex.messages.extend(_responses_items(items, ctx, model, ex, 0, True))
    ex.next_index = len(items)
    return ex


def _ollama_generate_request(ctx: Context, body: dict) -> Extracted:
    model = _model_name(body, ctx)
    ex = Extracted(_conversation(ctx, body.get("system"), body.get("prompt")), [], model)
    if body.get("system"):
        ex.messages.append(Message(ctx.agent, model, "system", "system", body["system"], "sys", model))
    ex.messages.append(Message(ctx.agent, model, "user", "text", str(body.get("prompt", "")), "0", model))
    ex.next_index = 1
    return ex


# ---------------------------------------------------------------- JSON-RPC (MCP, A2A)


def _rpc_peer(ctx: Context) -> str:
    prefix = "a2a" if ctx.protocol == "a2a" else "mcp"
    return ctx.receiver_hint or "%s:%s" % (prefix, ctx.route)


def _a2a_parts_text(msg: Any) -> Tuple[str, List[str]]:
    if not isinstance(msg, dict):
        return "", []
    texts, others = [], []
    for p in msg.get("parts") or []:
        if not isinstance(p, dict):
            continue
        k = p.get("kind") or p.get("type")
        if k == "text":
            texts.append(p.get("text", ""))
        elif k == "data":
            texts.append(_dumps(p.get("data")))
        elif k:
            others.append(str(k))
    return "\n".join(texts), others


def rpc_request_messages(ctx: Context, obj: Any, methods: Dict[str, Tuple[str, Optional[str]]]) -> List[Message]:
    """Messages for one JSON-RPC request object (or batch) sent to a server."""
    objs = obj if isinstance(obj, list) else [obj]
    peer = _rpc_peer(ctx)
    out: List[Message] = []
    for o in objs:
        if not isinstance(o, dict):
            continue
        method = str(o.get("method", ""))
        params = o.get("params")
        if "method" not in o:
            # a response travelling client -> server (e.g. sampling result)
            out.extend(rpc_response_messages(ctx, o, methods, reverse=True))
            continue
        if o.get("id") is not None:
            tool = params.get("name") if isinstance(params, dict) else None
            methods[str(o["id"])] = (method, tool)
        if method == "tools/call" and isinstance(params, dict):
            name = str(params.get("name", "?"))
            out.append(Message(ctx.agent, "%s/%s" % (peer, name), "user", "tool_call",
                               _dumps(params.get("arguments")), None, None, {"method": method, "tool": name}))
        elif method in ("message/send", "message/stream", "tasks/send", "tasks/sendSubscribe") and isinstance(params, dict):
            text, others = _a2a_parts_text(params.get("message"))
            out.append(Message(ctx.agent, peer, "user", "text", text, None, None, {"method": method}))
            for k in others:
                out.append(Message(ctx.agent, peer, "user", "file", "[%s]" % k, None, None, {"method": method}))
        else:
            kind = "notification" if o.get("id") is None else "rpc"
            out.append(Message(ctx.agent, peer, "user", kind, _dumps(params) if params is not None else "",
                               None, None, {"method": method}))
    return out


def rpc_response_messages(ctx: Context, obj: Any, methods: Dict[str, Tuple[str, Optional[str]]],
                          reverse: bool = False) -> List[Message]:
    objs = obj if isinstance(obj, list) else [obj]
    peer = _rpc_peer(ctx)
    out: List[Message] = []
    for o in objs:
        if not isinstance(o, dict):
            continue
        if "method" in o:
            # server -> client request or notification (sampling, progress, logs)
            method = str(o.get("method"))
            params = o.get("params")
            snd, rcv = (ctx.agent, peer) if reverse else (peer, ctx.agent)
            out.append(Message(snd, rcv, "assistant", "notification" if o.get("id") is None else "rpc",
                               _dumps(params) if params is not None else "", None, None, {"method": method}))
            continue
        method, tool = methods.get(str(o.get("id")), ("?", None))
        sender = "%s/%s" % (peer, tool) if tool else peer
        snd, rcv = (ctx.agent, peer) if reverse else (sender, ctx.agent)
        if "error" in o:
            out.append(Message(snd, rcv, "assistant", "rpc_error", _dumps(o["error"]), None, None,
                               {"method": method}))
            continue
        res = o.get("result")
        if method == "tools/call" and isinstance(res, dict):
            texts, others = [], []
            for c in res.get("content") or []:
                if isinstance(c, dict):
                    if c.get("type") == "text":
                        texts.append(c.get("text", ""))
                    elif c.get("type") == "resource" and isinstance(c.get("resource"), dict) and "text" in c["resource"]:
                        texts.append(c["resource"]["text"])
                    else:
                        others.append(str(c.get("type")))
            if res.get("structuredContent") is not None and not texts:
                texts.append(_dumps(res["structuredContent"]))
            out.append(Message(snd, rcv, "tool", "tool_result", "\n".join(texts), None, None,
                               {"method": method, "tool": tool, "is_error": res.get("isError", False)}))
            for k in others:
                out.append(Message(snd, rcv, "tool", "image" if k == "image" else "file", "[%s]" % k,
                                   None, None, {"method": method}))
        elif method == "tools/list" and isinstance(res, dict):
            desc = {t.get("name", "?"): t.get("description", "") for t in res.get("tools") or [] if isinstance(t, dict)}
            out.append(Message(snd, rcv, "tool", "tool_definitions", _dumps(desc), None, None, {"method": method}))
        elif ctx.protocol == "a2a" and isinstance(res, dict):
            msgs = []
            if res.get("kind") == "message" or "parts" in res:
                msgs.append(res)
            status = res.get("status")
            if isinstance(status, dict) and isinstance(status.get("message"), dict):
                msgs.append(status["message"])
            for art in res.get("artifacts") or []:
                msgs.append(art)
            if not msgs:
                out.append(Message(snd, rcv, "assistant", "rpc", _dumps(res), None, None, {"method": method}))
            for m in msgs:
                text, others = _a2a_parts_text(m)
                out.append(Message(snd, rcv, "assistant", "text", text, None, None, {"method": method}))
        else:
            out.append(Message(snd, rcv, "assistant", "rpc", _dumps(res), None, None, {"method": method}))
    return out


def _rpc_request(ctx: Context, body: Any) -> Extracted:
    ex = Extracted("%s:%s:%s" % (ctx.protocol, ctx.route, ctx.session or ctx.agent), [], None)
    ex.messages = rpc_request_messages(ctx, body, ex.rpc_methods)
    return ex


# ---------------------------------------------------------------- generic


def _generic(ctx: Context, body: Any, raw: bytes, outbound: bool) -> Extracted:
    peer = ctx.receiver_hint or ctx.route
    snd, rcv = (ctx.agent, peer) if outbound else (peer, ctx.agent)
    ex = Extracted("generic:%s:%s" % (ctx.route, ctx.agent), [], None)
    ex.messages = generic_messages(snd, rcv, body, raw, "user" if outbound else "assistant")
    return ex


def generic_messages(snd: str, rcv: str, body: Any, raw: bytes, role: str) -> List[Message]:
    if not raw:
        return []
    if body is not None:
        return [Message(snd, rcv, role, "json", _dumps(body))]
    try:
        text = raw.decode("utf-8")
        return [Message(snd, rcv, role, "text", text)]
    except UnicodeDecodeError:
        return [Message(snd, rcv, role, "binary", "[%d bytes of binary data]" % len(raw),
                        meta={"binary_bytes": len(raw)})]


# ---------------------------------------------------------------- responses


def parse_response(ctx: Context, req: Extracted, content_type: str, raw: bytes) -> List[Message]:
    proto = ctx.protocol
    model = req.model or ctx.route
    pos = str(req.next_index)
    try:
        if proto == "anthropic":
            return _anthropic_response(ctx, req, content_type, raw, model, pos)
        if proto == "openai" or (proto == "ollama-chat" and "event-stream" in (content_type or "")):
            return _openai_response(ctx, req, content_type, raw, model, pos)
        if proto == "openai-responses":
            return _responses_response(ctx, req, content_type, raw, model)
        if proto in ("ollama-chat", "ollama-generate"):
            return _ollama_response(ctx, req, raw, model, pos)
        if proto in ("mcp", "a2a"):
            objs: List[Any] = []
            if is_sse(content_type, raw):
                for _, data in iter_sse(raw):
                    o = load_json(data.encode("utf-8"))
                    if o is not None:
                        objs.append(o)
            else:
                o = load_json(raw)
                if o is not None:
                    objs.append(o)
            out: List[Message] = []
            for o in objs:
                out.extend(rpc_response_messages(ctx, o, req.rpc_methods))
            return out
    except (TypeError, AttributeError, KeyError, ValueError):
        pass
    body = None if is_sse(content_type, raw) else load_json(raw)
    peer = ctx.receiver_hint or ctx.route
    return generic_messages(peer, ctx.agent, body, raw, "assistant")


def _anthropic_response(ctx, req, content_type, raw, model, pos) -> List[Message]:
    if is_sse(content_type, raw):
        blocks: Dict[int, dict] = {}
        partial: Dict[int, List[str]] = {}
        for event, data in iter_sse(raw):
            o = load_json(data.encode("utf-8"))
            if not isinstance(o, dict):
                continue
            t = o.get("type") or event
            if t == "message_start":
                model = (o.get("message") or {}).get("model") or model
            elif t == "content_block_start":
                idx = int(o.get("index", 0))
                blocks[idx] = dict(o.get("content_block") or {})
                partial[idx] = []
            elif t == "content_block_delta":
                idx = int(o.get("index", 0))
                d = o.get("delta") or {}
                b = blocks.setdefault(idx, {"type": "text", "text": ""})
                dt = d.get("type")
                if dt == "text_delta":
                    b["text"] = b.get("text", "") + d.get("text", "")
                elif dt == "thinking_delta":
                    b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
                elif dt == "input_json_delta":
                    partial.setdefault(idx, []).append(d.get("partial_json", ""))
        content = []
        for idx in sorted(blocks):
            b = blocks[idx]
            if b.get("type") == "tool_use" and partial.get(idx):
                joined = "".join(partial[idx])
                try:
                    b["input"] = json.loads(joined)
                except ValueError:
                    b["input"] = joined
            content.append(b)
    else:
        body = load_json(raw)
        if not isinstance(body, dict):
            return []
        if body.get("type") == "error" or "error" in body and "content" not in body:
            return [Message(ctx.route, ctx.agent, "assistant", "api_error", _dumps(body.get("error", body)),
                            None, model)]
        model = body.get("model") or model
        content = body.get("content")
        if content is None:
            return []  # e.g. count_tokens
    return _anthropic_blocks(content, "assistant", ctx.agent, model, pos, req.tool_names)


def _openai_response(ctx, req, content_type, raw, model, pos) -> List[Message]:
    text_parts: List[str] = []
    calls: Dict[int, dict] = {}
    if is_sse(content_type, raw):
        for _, data in iter_sse(raw):
            if data.strip() == "[DONE]":
                continue
            o = load_json(data.encode("utf-8"))
            if not isinstance(o, dict):
                continue
            model = o.get("model") or model
            for ch in o.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    text_parts.append(d["content"])
                for tc in d.get("tool_calls") or []:
                    k = int(tc.get("index", 0))
                    c = calls.setdefault(k, {"id": None, "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        c["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        c["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        c["function"]["arguments"] += fn["arguments"]
                if (ch.get("text")) and not d:
                    text_parts.append(ch["text"])  # legacy completions stream
    else:
        body = load_json(raw)
        if not isinstance(body, dict):
            return []
        if "error" in body and "choices" not in body:
            return [Message(ctx.route, ctx.agent, "assistant", "api_error", _dumps(body["error"]), None, model)]
        model = body.get("model") or model
        for ch in (body.get("choices") or [])[:1]:
            msg = ch.get("message") or {}
            text, _ = _openai_content(msg.get("content"))
            if not text and ch.get("text"):
                text = ch["text"]
            text_parts.append(text)
            for k, tc in enumerate(msg.get("tool_calls") or []):
                calls[k] = tc
    out: List[Message] = []
    text = "".join(text_parts)
    if text:
        out.append(Message(model, ctx.agent, "assistant", "text", text, pos, model))
    out.extend(_openai_tool_calls([calls[k] for k in sorted(calls)], model, pos, req.tool_names, "assistant"))
    return out


def _responses_response(ctx, req, content_type, raw, model) -> List[Message]:
    final = None
    deltas: List[str] = []
    if is_sse(content_type, raw):
        for _, data in iter_sse(raw):
            o = load_json(data.encode("utf-8"))
            if not isinstance(o, dict):
                continue
            if o.get("type") == "response.completed":
                final = o.get("response")
            elif o.get("type") == "response.output_text.delta":
                deltas.append(o.get("delta", ""))
    else:
        final = load_json(raw)
    if isinstance(final, dict) and isinstance(final.get("output"), list):
        model = final.get("model") or model
        return _responses_items(final["output"], ctx, model, req, req.next_index, False)
    if deltas:
        return [Message(model, ctx.agent, "assistant", "text", "".join(deltas), str(req.next_index), model)]
    return []


def _ollama_response(ctx, req, raw, model, pos) -> List[Message]:
    text_parts: List[str] = []
    calls: List[dict] = []
    thinking: List[str] = []
    for o in iter_ndjson(raw):
        if not isinstance(o, dict):
            continue
        if "error" in o:
            return [Message(ctx.route, ctx.agent, "assistant", "api_error", str(o["error"]), None, model)]
        model = o.get("model") or model
        msg = o.get("message") or {}
        if msg.get("content"):
            text_parts.append(msg["content"])
        if msg.get("thinking"):
            thinking.append(msg["thinking"])
        calls.extend(msg.get("tool_calls") or [])
        if o.get("response"):
            text_parts.append(o["response"])
    out: List[Message] = []
    if thinking:
        out.append(Message(model, ctx.agent, "assistant", "thinking", "".join(thinking), pos + ".th", model))
    if text_parts:
        out.append(Message(model, ctx.agent, "assistant", "text", "".join(text_parts), pos, model))
    out.extend(_openai_tool_calls(calls, model, pos, req.tool_names, "assistant"))
    return out
