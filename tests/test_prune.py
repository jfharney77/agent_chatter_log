from agent_chatter_log import cli
from agent_chatter_log.extract import Message
from agent_chatter_log.store import Store


def fill(store, n, flagged_every=0):
    from agent_chatter_log.readability import Verdict
    for i in range(n):
        flagged = bool(flagged_every and i % flagged_every == 0)
        store.add(Message("a", "b", "user", "text", "message number %d" % i),
                  Verdict(0.2 if flagged else 1.0, flagged), conversation=None, channel="t", route="r",
                  protocol="generic", ts="2026-01-%02dT00:00:00.000Z" % (1 + i % 28) if i < 10 else None)


def test_prune_by_age_and_rows(tmp_path):
    store = Store(tmp_path / "log.db")
    fill(store, 30)
    assert store.prune(older_than_days=7) == 10  # the 10 rows stamped in January
    assert store.stats()["total"] == 20
    assert store.prune(keep_rows=5) == 15
    left = store.query(limit=100)
    assert [r["content"] for r in left][0] == "message number 29" and len(left) == 5
    assert store.prune(keep_rows=0) == 5


def test_prune_keeps_flagged(tmp_path):
    store = Store(tmp_path / "log.db")
    fill(store, 20, flagged_every=5)
    store.prune(keep_rows=2, keep_flagged=True)
    rows = store.query(limit=100)
    assert sum(r["flagged"] for r in rows) == 4
    assert len([r for r in rows if not r["flagged"]]) == 2


def test_prune_command(tmp_path, capsys):
    db = tmp_path / "log.db"
    store = Store(db)
    fill(store, 12)
    store.close()
    assert cli.main(["--db", str(db), "prune"]) == 2
    assert cli.main(["--db", str(db), "prune", "--keep", "3", "--vacuum"]) == 0
    assert "Removed 9 messages." in capsys.readouterr().out
