import json
import sys
import textwrap

from agent_chatter_log.alerts import CommandAlert, combine
from agent_chatter_log.extract import Message
from agent_chatter_log.readability import Verdict
from agent_chatter_log.recorder import Recorder


def script(tmp_path):
    out = tmp_path / "alerts.jsonl"
    path = tmp_path / "hook.py"
    path.write_text(textwrap.dedent('''
        import json, os, sys
        payload = json.load(sys.stdin)
        with open(%r, "a") as fh:
            fh.write(json.dumps({"payload": payload, "summary": sys.argv[-1],
                                 "env": os.environ["CHATTER_SENDER"] + ">" + os.environ["CHATTER_RECEIVER"]}) + "\\n")
    ''' % str(out)))
    return out, '%s %s' % (sys.executable, path)


def test_alert_command_runs_with_payload(tmp_path, store):
    out, cmd = script(tmp_path)
    hook = CommandAlert(cmd, every=0)
    rec = Recorder(store, on_flag=hook)
    blob = "eyJ" + "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB"
    rec.submit_messages([Message("planner", "coder", "user", "text", "ordinary words here, all fine"),
                         Message("planner", "coder", "user", "text", "\u202eswapped\u202c " + blob)],
                        conversation=None, channel="t", route="r", protocol="generic")
    rec.close()
    hook.wait()
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert len(lines) == 1
    assert lines[0]["env"] == "planner>coder"
    assert lines[0]["payload"]["sender"] == "planner" and lines[0]["payload"]["reasons"]
    assert lines[0]["summary"].startswith("#2 planner -> coder")


def test_alerts_are_rate_limited_per_pair(tmp_path):
    out, cmd = script(tmp_path)
    hook = CommandAlert(cmd, every=60)
    v = Verdict(0.1, True, ["bad"])
    for i in range(5):
        hook(Message("a", "b", "user", "text", "x"), v, i)
    hook(Message("a", "c", "user", "text", "x"), v, 99)
    hook.wait()
    lines = out.read_text().splitlines()
    assert len(lines) == 2  # one per pair; the other four a->b alerts were held back
    hook.every = 0
    hook(Message("a", "b", "user", "text", "x"), v, 7)
    hook.wait()
    assert "+4 more" in out.read_text().splitlines()[-1]


def test_bad_command_does_not_raise(tmp_path, capsys):
    hook = CommandAlert("/no/such/program --flag", every=0)
    hook(Message("a", "b", "user", "text", "x"), Verdict(0.1, True, []), 1)
    hook.wait()
    assert "alert command failed" in capsys.readouterr().err


def test_combine():
    calls = []
    run = combine(None, lambda *a: calls.append(1), lambda *a: calls.append(2))
    run(None, None, None)
    assert calls == [1, 2] and combine(None) is None
