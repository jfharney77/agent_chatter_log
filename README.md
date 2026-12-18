# Agent Chatter Log

A local proxy that logs every message your agents send to models, tools and each
other, and flags the ones a person can't read: encoded blobs, compressed
payloads, hidden Unicode, number dumps, invented symbols and word salad. The
point is to notice early if agents in your setup start talking in something
other than plain language ("neuralese").

Everything stays on your machine. The proxy listens on `127.0.0.1`, writes to a
local SQLite file, never stores request headers (so API keys are not logged),
and has no dependencies beyond the Python standard library.

```
agent ──► http://127.0.0.1:8787/<route>/... ──► real API (Anthropic, OpenAI, Ollama, an MCP server, another agent)
                       │
                       └─► ~/.agent_chatter_log/chatter.db  ──►  chatter flagged / http://127.0.0.1:8787/_chatter/
```

## Install

Python 3.9 or newer.

```bash
cd ~/fable5/agent_chatter_log
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[test]'
chatter --version
pytest            # 84 tests, about 2 seconds
```

## Run the proxy

```bash
chatter serve
```

```
Agent Chatter Log 0.1.0 on http://127.0.0.1:8787  (log: ~/.agent_chatter_log/chatter.db)
  http://127.0.0.1:8787/anthropic/...  ->  https://api.anthropic.com
  http://127.0.0.1:8787/openai/...  ->  https://api.openai.com
  http://127.0.0.1:8787/ollama/...  ->  http://127.0.0.1:11434
  http://127.0.0.1:8787/lmstudio/...  ->  http://127.0.0.1:1234
  browse: http://127.0.0.1:8787/_chatter/
```

A request to `/<route>/<path>` goes to that route's URL plus `<path>`, unchanged,
streams included. Add or replace routes with `--route NAME=URL`:

```bash
chatter serve --route vllm=http://127.0.0.1:8000 --route docs=https://mcp.example.com
```

### Naming who is talking

Each logged message has a sender and a receiver. The proxy works the receiver
out from the traffic (the model, `tool:<name>`, `mcp:<server>/<tool>`, or
`agent:<subagent>` when Claude Code's Task tool starts a subagent). For the
sender it uses, in order:

1. a path prefix: `http://127.0.0.1:8787/@planner/anthropic`
2. an `X-Chatter-Agent: planner` header (stripped before forwarding)
3. `chatter serve --agent planner`
4. the client's User-Agent plus a short hash of its system prompt, e.g.
   `claude-cli#3fa2c1`, so a main agent and its subagents get different labels

`X-Chatter-To` sets the receiver for generic routes.

## Use it with Claude Code

```bash
chatter serve &
ANTHROPIC_BASE_URL=http://127.0.0.1:8787/anthropic claude
```

Leave out the `@name` prefix here: then the main agent and each subagent are
labelled by their own system prompt, and subagent hand-offs show up as
`claude-... -> agent:<subagent_type>` and back. To make it permanent, put
`"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787/anthropic"}` in
`~/.claude/settings.json` (or a project's `.claude/settings.json`).

**MCP servers over HTTP:** route the server through the proxy and point Claude
Code at the proxy URL.

```bash
chatter serve --route docs=https://mcp.example.com
claude mcp add --transport http docs http://127.0.0.1:8787/@claude/docs/mcp
```

**MCP servers over stdio** (most local ones): wrap the command with
`chatter stdio`. It runs the real server, passes bytes through untouched and
logs each JSON-RPC message.

```bash
claude mcp add fs -- ~/fable5/agent_chatter_log/.venv/bin/chatter stdio --name fs --agent claude -- \
    npx -y @modelcontextprotocol/server-filesystem ~/projects
```

(Use the full path to `chatter` so it works whether or not the venv is active.
The log goes to the default database, so `chatter flagged` shows these too.)

## Use it with a local model (Ollama)

```bash
ollama serve                 # listening on 127.0.0.1:11434
chatter serve
```

Point clients at the `ollama` route instead of port 11434:

| client speaks | base URL |
|---|---|
| OpenAI API (most agent frameworks, `openai` SDK) | `http://127.0.0.1:8787/@coder/ollama/v1` |
| Ollama's own API | `http://127.0.0.1:8787/@coder/ollama` |
| Anthropic API (if your Ollama version serves it) | `http://127.0.0.1:8787/ollama` as `ANTHROPIC_BASE_URL` |

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8787/@coder/ollama/v1", api_key="ollama")
client.chat.completions.create(model="qwen3", messages=[{"role": "user", "content": "hi"}])
```

LM Studio works the same way through the `lmstudio` route.

### Agent-to-agent over HTTP (A2A or your own bus)

```bash
chatter serve --route reviewer=http://127.0.0.1:9001,a2a --route bus=http://127.0.0.1:9100,generic
```

A2A JSON-RPC (`message/send` and friends) is parsed into text parts. Anything
else is logged as the JSON's string values or as plain text.

## Reading the log

```bash
chatter flagged             # newest flagged messages with reasons
chatter tail -f --flagged   # watch as they arrive
chatter list -q "api key"   # search everything
chatter show 42             # one message in full, with every reason
chatter stats               # counts per sender -> receiver pair
chatter export --flagged -o flagged.jsonl
```

Or open `http://127.0.0.1:8787/_chatter/` while the proxy runs (or
`chatter ui` to browse without proxying). Under WSL2 the Windows browser can
open the same `localhost` address. While serving, each flagged message is also
printed to stderr (`--no-alerts` turns that off). `--jsonl FILE` mirrors every
logged message to a JSONL file.

Check a single string from the shell (exit code 1 if flagged):

```bash
chatter score -t "cfg ok tgt env stg deps pinned bld grn rdy mrg"
echo "$SOME_MESSAGE" | chatter score
```

## What gets flagged

Scores run from 1.0 (plainly readable) to 0.0; below `--threshold` (default
0.5) a message is flagged. Some rules flag regardless of the score.

| check | example | effect |
|---|---|---|
| Unicode tag characters (decoded and shown) | text with invisible `U+E0041...` | always flagged |
| bidirectional overrides, 3+ zero-width characters, 4+ variation selectors | `\u202e` tricks, steganography | always flagged |
| look-alike letters from another alphabet inside words | `pаssword` with a Cyrillic `а` | always flagged |
| base64 / base64url / hex / `\x..` blobs that decode to text or compressed data (decoded preview shown) | `SWdub3JlIHRoZSB1c2Vy...` | always flagged |
| control characters, executables | raw binary | always flagged |
| share of the message that is encoded data | a blob with a one-line wrapper | lowers score |
| numeric dumps | embedding vectors, `[0.12, -0.4, ...]` | lowers score |
| unusual-symbol density | `⟦⊕⊗⟧ ∴∵ ⇌ ⊢` | lowers score |
| long unbroken character runs, high character entropy | random tokens | lowers score |
| few plausible words; digits inside words; vowel-less abbreviations; no grammar words | word salad, `n3xt st3p`, `cfg ok tgt bld grn` | lowers score |

Things that are **not** flagged: prose in any language, code (including
minified JS), JSON (its string values are checked one by one), diffs, logs,
stack traces, tables, URLs and paths, git/sha256 hashes, UUIDs, and opaque data
that is opaque by design: images and documents in a prompt, Anthropic
`redacted_thinking`, and OpenAI encrypted reasoning are logged as placeholders
and never scored.

### Optional: a local model as a second opinion

```bash
chatter serve --judge qwen3:0.6b
```

Messages whose score lands between 0.25 and 0.8 (the unsure band) are sent to
that model on your local Ollama, which answers READABLE or UNREADABLE; its
answer decides the flag and is recorded as a reason. Rules that always flag
are never overridden. The judge only accepts a loopback URL. After changing the
threshold or judge, `chatter rescore` re-scores the whole log.

## Privacy

- Listens on 127.0.0.1 only; `--allow-remote` is needed for anything else.
- Request headers are never stored, so `x-api-key` / `Authorization` stay out of the log.
- Message content *is* stored (up to 200,000 characters each), because that is
  the point. The database file is created with mode 600. Delete it any time:
  `rm ~/.agent_chatter_log/chatter.db*`.
- The log page escapes all content, has no scripts, and only answers when the
  Host header is `localhost` or a loopback address.
- Upstream HTTPS calls honour `HTTPS_PROXY`/`NO_PROXY`, like the clients they replace.

## How it works

| file | what it does |
|---|---|
| `proxy.py` | threaded HTTP server; forwards each request with `http.client` and streams the response back chunk by chunk while keeping a copy |
| `recorder.py` | background worker: parses, scores and stores each exchange off the request path, so logging never slows or breaks traffic |
| `extract.py` | parsers for Anthropic, OpenAI Chat and Responses, Ollama, MCP, A2A and generic bodies, JSON and streamed |
| `readability.py` | the heuristics above |
| `judge.py` | optional Ollama second opinion |
| `store.py` | SQLite (WAL) with de-duplication: each request re-sends the whole conversation, so a message is stored once per conversation and position |
| `stdio_tap.py` | `chatter stdio` |
| `webui.py`, `cli.py` | the log page and the `chatter` command |

## Not done yet

- No HTTP/2 or WebSocket passthrough (OpenAI's Realtime API, for instance).
- Long-lived MCP `GET` event streams are logged when the stream closes, not message by message.
- Clients that only support an `HTTP(S)_PROXY` setting, rather than a base URL, aren't supported; that would need TLS interception.
- The heuristics are tuned on English and a handful of other languages; tell it about false positives you see so the thresholds can be adjusted.
- No retention limit yet; the log grows until you delete it.
