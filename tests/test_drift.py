import json

from agent_chatter_log import cli, drift
from agent_chatter_log.extract import Message
from agent_chatter_log.readability import Verdict
from agent_chatter_log.store import Store
from test_proxy import get


def seed(store, pair, scores):
    for i, s in enumerate(scores):
        store.add(Message(pair[0], pair[1], "user", "text", "%s msg %d" % (pair, i)), Verdict(s, s < 0.5),
                  conversation=None, channel="t", route="r", protocol="generic")


def test_drift_finds_the_pair_that_got_worse(tmp_path, capsys):
    store = Store(tmp_path / "log.db")
    seed(store, ("planner", "coder"), [1.0] * 60 + [0.55] * 30 + [0.3] * 20)
    seed(store, ("coder", "planner"), [0.95] * 110)
    seed(store, ("new", "agent"), [0.2] * 10)  # not enough history: ignored
    pairs = drift.compute(store)
    assert [(p.sender, p.drifting) for p in pairs] == [("planner", True), ("coder", False)]
    worse = pairs[0]
    assert worse.recent_n == 50 and worse.baseline_n == 60
    assert worse.score_drop > 0.4 and worse.flag_rise > 0.3
    store.close()

    db = str(tmp_path / "log.db")
    assert cli.main(["--db", db, "drift"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("! planner -> coder")
    assert cli.main(["--db", db, "drift", "--json", "--drop", "0.9", "--rise", "0.9"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2


def test_drift_with_no_history(tmp_path, capsys):
    assert cli.main(["--db", str(tmp_path / "x.db"), "drift"]) == 0
    assert "Not enough history" in capsys.readouterr().out


def test_stats_page_shows_drift(proxy):
    seed(proxy.store, ("planner", "coder"), [1.0] * 60 + [0.3] * 50)
    status, _, page = get(proxy, "/_chatter/stats")
    assert status == 200 and b"Drifting pairs" in page and b"1.00 \xe2\x86\x92 0.30" in page
