from agent_chatter_log.extract import Message
from agent_chatter_log.recorder import Recorder
from agent_chatter_log.redact import redact

KEYS = {
    "anthropic-key": "sk-ant-api03-" + "A1b2C3d4" * 6,
    "openai-key": "sk-proj-" + "Zz9Yy8Xx" * 5,
    "github-token": "ghp_" + "a1B2c3D4e5" * 4,
    "aws-access-key": "AKIAIOSFODNN7EXAMPLE",
    "google-api-key": "AIza" + "SyD-1234567890abcdefghijklmnopqrstu",
    "slack-token": "xoxb-1234567890-abcdefghij",
    "huggingface-token": "hf_" + "abcdEFGH1234" * 3,
}


def test_each_kind_is_masked():
    for kind, key in KEYS.items():
        out, found = redact("here you go: %s thanks" % key)
        assert key not in out, kind
        assert found == [kind], (kind, found)
        assert "[REDACTED:%s:" % kind in out


def test_private_key_block_and_assignments():
    pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----"
    out, found = redact("key:\n" + pem + "\ndone")
    assert "b3BlbnNz" not in out and found == ["private-key"]
    out, found = redact('DB_PASSWORD="hunter2hunter2" and api_key: abcd1234efgh')
    assert "hunter2" not in out and "abcd1234efgh" not in out
    assert out.startswith('DB_PASSWORD="[REDACTED:password-assignment:')
    out, found = redact("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345")
    assert "abcdefghijklmnop" not in out and found == ["bearer-token"]


def test_same_key_gets_same_mask_and_plain_text_is_untouched():
    a, _ = redact(KEYS["anthropic-key"])
    b, _ = redact("again " + KEYS["anthropic-key"])
    assert a in b
    text = "The password rule says eight characters minimum. Token budget is fine."
    assert redact(text) == (text, [])


def test_recorder_masks_and_flags(store):
    rec = Recorder(store)
    rec.submit_messages([Message("reader", "planner", "tool", "tool_result",
                                 "ANTHROPIC_API_KEY=%s\nDEBUG=1" % KEYS["anthropic-key"])],
                        conversation=None, channel="t", route="r", protocol="generic")
    rec.close()
    row = store.query()[0]
    assert KEYS["anthropic-key"] not in row["content"]
    assert row["flagged"]
    assert any("anthropic-key" in r and "masked" in r for r in row["reasons"])


def test_recorder_options(store):
    rec = Recorder(store, flag_secrets=False)
    v = rec.prepare(Message("a", "b", "user", "text", "use %s for the call please" % KEYS["github-token"]))
    assert not v.flagged and any("github-token" in r for r in v.reasons)
    rec = Recorder(store, redact_secrets=False)
    m = Message("a", "b", "user", "text", "use %s for the call please" % KEYS["github-token"])
    rec.prepare(m)
    assert KEYS["github-token"] in m.content


def test_masks_do_not_count_against_readability(store):
    rec = Recorder(store)
    v = rec.prepare(Message("a", "b", "user", "text", "Here is my key %s, pass it on." % KEYS["anthropic-key"]))
    assert v.score == 1.0
    assert v.flagged and v.reasons == ["contains anthropic-key (masked in the log)"]
