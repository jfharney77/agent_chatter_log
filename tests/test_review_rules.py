import json

import pytest

from agent_chatter_log import cli, rules
from agent_chatter_log.extract import Message
from agent_chatter_log.readability import Verdict
from agent_chatter_log.recorder import Recorder
from agent_chatter_log.store import Store

SALAD = "qzxv blorptank fnrrgh xkcdwq zzpth mnbvc lkjhgf qwerty uiopzx vbnmas"
TAGGED = "fine" + "".join(chr(0xE0000 + ord(c)) for c in "hidden") + " by me"


def test_review_marks_and_flagged_listing(tmp_path, capsys):
    db = tmp_path / "log.db"
    store = Store(db)
    rec = Recorder(store)
    rec.submit_messages([Message("a", "b", "user", "text", SALAD), Message("a", "b", "user", "text", TAGGED)],
                        conversation=None, channel="t", route="r", protocol="generic")
    rec.close()
    ids = sorted(r["id"] for r in store.query(flagged=True))
    store.close()
    assert len(ids) == 2

    assert cli.main(["--db", str(db), "review", str(ids[0]), "--ok", "--note", "test data"]) == 0
    assert "false alarm" in capsys.readouterr().out
    assert cli.main(["--db", str(db), "review", str(ids[1]), "--confirm"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(db), "flagged", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in shown] == [ids[1]] and shown[0]["review"] == "confirmed"
    assert cli.main(["--db", str(db), "flagged", "--all", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert cli.main(["--db", str(db), "stats"]) == 0
    assert "0 not reviewed yet" in capsys.readouterr().out
    assert cli.main(["--db", str(db), "review", str(ids[0]), "--clear"]) == 0
    assert cli.main(["--db", str(db), "review", "999999", "--ok"]) == 1


def test_old_log_files_are_migrated(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, conversation TEXT, "
                       "position TEXT, content_sha TEXT, flagged INTEGER)")
    conn.close()
    store = Store(db)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(messages)")}
    assert {"review", "review_note", "reviewed_at"} <= cols


def test_ignore_rules():
    rs = rules.parse([{"sender": "tool:*", "pattern": "blorp", "reason": "test fixtures"},
                      {"receiver": "mcp:vec/*", "include_hard": True}])
    m = Message("tool:Read", "model", "tool", "tool_result", SALAD)
    v = Verdict(0.3, True, ["low"])
    rules.apply(rs, m, v)
    assert not v.flagged and "test fixtures" in v.reasons[-1]

    hard = Verdict(0.9, True, ["tags"], hard=True)
    rules.apply(rs, Message("tool:Read", "m", "tool", "tool_result", "blorp"), hard)
    assert hard.flagged  # soft rules don't clear hard flags
    rules.apply(rs, Message("x", "mcp:vec/embed", "user", "tool_call", "x"), hard)
    assert not hard.flagged

    other = Verdict(0.3, True, [])
    rules.apply(rs, Message("planner", "m", "user", "text", SALAD), other)
    assert other.flagged


@pytest.mark.parametrize("bad", [[{}], [{"sender": "x", "colour": 1}], [{"pattern": "("}], ["x"]])
def test_bad_rules(bad):
    with pytest.raises(ValueError):
        rules.parse(bad)


def test_rules_from_config_reach_the_recorder(tmp_path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"ignore": [{"kind": "text", "pattern": "blorptank"}]}))
    db = tmp_path / "log.db"
    store = Store(db)
    store.add(Message("a", "b", "user", "text", SALAD), Verdict(0.3, True, ["low"]), conversation=None,
              channel="t", route="r", protocol="generic")
    store.close()
    assert cli.main(["--config", str(cfg), "--db", str(db), "rescore"]) == 0
    store = Store(db)
    assert not store.query()[0]["flagged"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"ignore": [{}]}))
    with pytest.raises(SystemExit):
        cli.main(["--config", str(bad), "--db", str(db), "rescore"])
