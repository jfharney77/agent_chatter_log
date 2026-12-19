import json

from agent_chatter_log import cli
from test_proxy import ANTHROPIC_STREAM, anthropic_body, get, post


def _two_turns(proxy, upstream):
    upstream.set("/v1/messages", ANTHROPIC_STREAM, ctype="text/event-stream")
    post(proxy, "/@planner/anthropic/v1/messages", anthropic_body("Is the build ok?"))
    upstream.set("/v1/messages", {"model": "claude-test", "content": [
        {"type": "text", "text": "\u202esdrawkcab\u202c Shipping."}]})
    post(proxy, "/@planner/anthropic/v1/messages",
         anthropic_body("Is the build ok?", "The build is green.", "Great, ship it."))
    upstream.set("/v1/messages", {"model": "claude-test", "content": [{"type": "text", "text": "Sure."}]})
    post(proxy, "/@other/anthropic/v1/messages", anthropic_body("Unrelated question?"))
    proxy.flush()


def test_conversation_cli(proxy, upstream, capsys):
    _two_turns(proxy, upstream)
    db = str(proxy.store.path)
    assert cli.main(["--db", db, "conversation", "--json"]) == 0
    convs = json.loads(capsys.readouterr().out)
    assert len(convs) == 2
    planner = [c for c in convs if "planner" in c["senders"]][0]
    assert planner["f"] == 1 and planner["n"] == 5

    msg_id = proxy.store.query(search="Great, ship it.")[0]["id"]
    assert cli.main(["--db", db, "conv", str(msg_id)]) == 0
    out = capsys.readouterr().out
    order = [out.index(t) for t in ("You are a planner.", "Is the build ok?", "The build is green.",
                                    "Great, ship it.", "Shipping.")]
    assert order == sorted(order) and "Unrelated" not in out
    assert cli.main(["--db", db, "conv", "--flagged"]) == 0
    assert capsys.readouterr().out.count("messages") == 1
    assert cli.main(["--db", db, "conv", "987654"]) == 1


def test_conversation_pages(proxy, upstream):
    _two_turns(proxy, upstream)
    status, _, page = get(proxy, "/_chatter/c/")
    assert status == 200 and page.count(b"/_chatter/c/") >= 3
    flagged = proxy.store.query(flagged=True)[0]
    status, _, detail = get(proxy, "/_chatter/m/%d" % flagged["id"])
    assert status == 200 and b"chatter review %d --ok" % flagged["id"] in detail
    from urllib.parse import quote
    status, _, conv = get(proxy, "/_chatter/c/" + quote(flagged["conversation"], safe=""))
    assert status == 200 and b"Unrelated" not in conv, conv[-3000:]
    assert b"Great, ship it." in conv, conv[-3000:]
    status, _, _ = get(proxy, "/_chatter/c/nope")
    assert status == 404
