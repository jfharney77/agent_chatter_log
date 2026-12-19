"""Command line: ``chatter serve | flagged | tail | show | stats | score | export | stdio | ui``."""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import threading
import time
from typing import Dict, List, Optional

from . import __version__
from . import config as config_mod
from .judge import OllamaJudge
from .readability import DEFAULT_THRESHOLD, assess
from .recorder import Recorder
from .store import DEFAULT_DB, Store


def _store(args) -> Store:
    return Store(args.db, getattr(args, "jsonl", None))


def _short(text: str, n: int = 100) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _print_row(r: Dict, width: int = 100) -> None:
    score = "  n/a" if r["score"] is None else "%.2f" % r["score"]
    mark = "!" if r["flagged"] else " "
    if r.get("review"):
        mark = {"ok": "~", "confirmed": "!!"}.get(r["review"], mark)
    print("%s #%-6d %s %s  %s -> %s  [%s]" % (mark, r["id"], r["ts"][11:19], score, r["sender"], r["receiver"], r["kind"]))
    print("    " + _short(r["content"], width))
    if r["flagged"]:
        for reason in r["reasons"][:3]:
            print("    - " + reason)
    if r.get("review"):
        print("    reviewed: %s%s" % (r["review"], " (%s)" % r["review_note"] if r.get("review_note") else ""))


def _make_judge(args) -> Optional[OllamaJudge]:
    if not getattr(args, "judge", None):
        return None
    return OllamaJudge(args.judge, url=args.judge_url)


def _hooks(args):
    from .alerts import CommandAlert, combine
    cmd = args.alert_cmd or args.cfg.get("alert_cmd")
    try:
        command = CommandAlert(cmd, every=args.alert_every) if cmd else None
    except ValueError as e:
        raise SystemExit("chatter: %s" % e)
    return combine(None if args.no_alerts else _alert, command)


def _secret_opts(args) -> dict:
    return {"redact_secrets": not args.no_redact, "flag_secrets": not args.no_flag_secrets,
            "ignore": _ignore_rules(args)}


def _ignore_rules(args) -> list:
    from . import rules
    try:
        return rules.parse(args.cfg.get("ignore"))
    except ValueError as e:
        raise SystemExit("chatter: %s" % e)


def _alert(msg, verdict, row_id) -> None:
    sys.stderr.write("chatter: FLAGGED #%d %s -> %s [%s]: %s\n" % (
        row_id, msg.sender, msg.receiver, msg.kind, "; ".join(verdict.reasons[:2]) or "low score"))


# ------------------------------------------------------------------ commands


def cmd_serve(args) -> int:
    from .proxy import DEFAULT_ROUTES, make_server, parse_routes

    specs = {} if args.no_default_routes else dict(DEFAULT_ROUTES)
    try:
        specs.update(config_mod.route_specs(args.cfg))
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    for r in args.route or []:
        if "=" not in r:
            print("chatter: --route wants NAME=URL[,protocol], got %r" % r, file=sys.stderr)
            return 2
        name, spec = r.split("=", 1)
        specs[name.strip()] = spec.strip()
    try:
        routes = parse_routes(specs)
    except ValueError as e:
        print("chatter: %s" % e, file=sys.stderr)
        return 2
    if not _is_loopback(args.host) and not args.allow_remote:
        print("chatter: refusing to listen on %s; the log holds private conversations. "
              "Use --allow-remote if you really mean it." % args.host, file=sys.stderr)
        return 2
    store = _store(args)
    recorder = Recorder(store, threshold=args.threshold, judge=_make_judge(args),
                        on_flag=_hooks(args), **_secret_opts(args))
    server = make_server(args.host, args.port, routes, recorder, default_agent=args.agent, quiet=not args.verbose)
    stop_pruning = _start_pruner(store, args.retain_days, args.retain_rows)
    host = "[%s]" % args.host if ":" in args.host else args.host
    print("Agent Chatter Log %s on http://%s:%d  (log: %s)" % (__version__, host, args.port, store.path))
    for name, route in routes.items():
        print("  http://%s:%d/%s/...  ->  %s%s" % (host, args.port, name, route.url,
                                                   "  (%s)" % route.protocol if route.protocol else ""))
    print("  browse: http://%s:%d/_chatter/" % (host, args.port))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_pruning.set()
        server.server_close()
        recorder.close()
        store.close()
    return 0


def _start_pruner(store: Store, days: Optional[float], rows: Optional[int]) -> threading.Event:
    """Apply the retention limits now and then every hour while serving."""
    stop = threading.Event()
    if days is None and rows is None:
        return stop

    def loop() -> None:
        while True:
            try:
                n = store.prune(older_than_days=days, keep_rows=rows)
                if n:
                    sys.stderr.write("chatter: pruned %d old messages\n" % n)
            except Exception as e:  # never take the proxy down over housekeeping
                sys.stderr.write("chatter: prune failed: %s\n" % e)
            if stop.wait(3600):
                return

    threading.Thread(target=loop, name="chatter-prune", daemon=True).start()
    return stop


def cmd_prune(args) -> int:
    if args.older_than is None and args.keep is None:
        print("chatter prune: give --older-than DAYS and/or --keep ROWS", file=sys.stderr)
        return 2
    store = _store(args)
    n = store.prune(older_than_days=args.older_than, keep_rows=args.keep, keep_flagged=args.keep_flagged)
    if args.vacuum:
        store.vacuum()
    print("Removed %d messages." % n)
    return 0


def cmd_ui(args) -> int:
    from .proxy import make_server

    store = _store(args)
    recorder = Recorder(store)
    server = make_server("127.0.0.1", args.port, {}, recorder, quiet=True)
    print("Browse the log at http://127.0.0.1:%d/_chatter/  (log: %s)" % (args.port, store.path))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_list(args, flagged: Optional[bool]) -> int:
    store = _store(args)
    rows = store.query(flagged=flagged, limit=args.limit, search=args.search, sender=args.agent, since=args.since,
                       hide_ok=bool(flagged) and not args.all)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for r in reversed(rows):
        _print_row(r)
    if not rows:
        print("No %smessages logged yet." % ("flagged " if flagged else ""))
    return 0


def cmd_tail(args) -> int:
    store = _store(args)
    rows = store.query(flagged=True if args.flagged else None, limit=args.limit)
    for r in reversed(rows):
        _print_row(r)
    last = rows[0]["id"] if rows else 0
    if not args.follow:
        return 0
    try:
        while True:
            time.sleep(args.interval)
            new = store.query(flagged=True if args.flagged else None, after_id=last, limit=500, newest_first=False)
            for r in new:
                _print_row(r)
                last = r["id"]
            sys.stdout.flush()
    except KeyboardInterrupt:
        return 0


def cmd_show(args) -> int:
    store = _store(args)
    r = store.get(args.id)
    if r is None:
        print("No message #%d." % args.id, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    print("#%d  %s  %s -> %s  [%s]  route=%s protocol=%s" % (r["id"], r["ts"], r["sender"], r["receiver"],
                                                         r["kind"], r["route"], r["protocol"]))
    print("score: %s  flagged: %s%s" % ("n/a" if r["score"] is None else "%.2f" % r["score"], r["flagged"],
                                        "  reviewed: %s" % r["review"] if r.get("review") else ""))
    if r.get("review_note"):
        print("note: " + r["review_note"])
    for reason in r["reasons"]:
        print("  - " + reason)
    print("-" * 60)
    print(r["content"])
    return 0


def cmd_review(args) -> int:
    verdict = "ok" if args.ok else ("confirmed" if args.confirm else None)
    n = _store(args).review(args.ids, verdict, args.note)
    word = {"ok": "false alarm", "confirmed": "confirmed", None: "unreviewed"}[verdict]
    print("Marked %d message%s as %s." % (n, "" if n == 1 else "s", word))
    return 0 if n == len(args.ids) else 1


def cmd_conversation(args) -> int:
    store = _store(args)
    if args.target is None:
        rows = store.conversations(limit=args.limit, flagged_only=args.flagged)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        for c in rows:
            print("%-40s %4d messages %3d flagged  %s .. %s  %s" % (
                c["conversation"][:40], c["n"], c["f"], c["first_ts"][:19], c["last_ts"][11:19],
                ", ".join(c["senders"][:4])))
        if not rows:
            print("No conversations logged yet.")
        return 0
    conv = args.target
    if conv.isdigit():
        r = store.get(int(conv))
        if r is None:
            print("No message #%s." % conv, file=sys.stderr)
            return 1
        conv = r["conversation"]
        if conv is None:
            print("Message #%s isn't part of a conversation." % args.target, file=sys.stderr)
            return 1
    rows = store.query(conversation=conv, limit=args.limit, newest_first=False)
    if not rows:
        print("No conversation %r." % conv, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print("conversation %s: %d messages" % (conv, len(rows)))
    for r in rows:
        _print_row(r, width=args.width)
    return 0


def cmd_drift(args) -> int:
    from . import drift
    pairs = drift.compute(_store(args), window=args.window, min_baseline=args.min_baseline,
                          drop=args.drop, rise=args.rise)
    if args.json:
        print(json.dumps([p.to_dict() for p in pairs], indent=2))
        return 1 if any(p.drifting for p in pairs) else 0
    if not pairs:
        print("Not enough history yet: a pair needs %d messages (%d recent plus %d earlier)."
              % (args.window + args.min_baseline, args.window, args.min_baseline))
        return 0
    for p in pairs:
        print("%s %-46s score %.2f -> %.2f   flagged %3.0f%% -> %3.0f%%   (%d earlier, %d recent)" % (
            "!" if p.drifting else " ", "%s -> %s" % (p.sender, p.receiver), p.baseline_score, p.recent_score,
            100 * p.baseline_flag_rate, 100 * p.recent_flag_rate, p.baseline_n, p.recent_n))
    return 1 if any(p.drifting for p in pairs) else 0


def cmd_stats(args) -> int:
    s = _store(args).stats()
    if args.json:
        print(json.dumps(s, indent=2))
        return 0
    print("%d messages, %d flagged, %d not reviewed yet" % (s["total"], s["flagged"], s["unreviewed"]))
    for p in s["pairs"]:
        print("  %-40s %5d  (%d flagged)" % ("%s -> %s" % (p["sender"], p["receiver"]), p["n"], p["f"] or 0))
    return 0


def cmd_score(args) -> int:
    if args.text is not None:
        text = args.text
    elif args.file and args.file != "-":
        with open(args.file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    else:
        text = sys.stdin.read()
    v = assess(text, args.threshold)
    judge = _make_judge(args)
    if judge and judge.wants(v.score, v.hard):
        answer = judge.ask(text)
        if answer is not None:
            v.flagged = not answer
            v.reasons.append("local model judged it %s" % ("readable" if answer else "unreadable"))
    print(json.dumps(v.to_dict(), ensure_ascii=False, indent=2))
    return 1 if v.flagged else 0


def cmd_export(args) -> int:
    store = _store(args)
    out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
    n = 0
    try:
        for r in store.iter_all():
            if args.flagged and not r["flagged"]:
                continue
            out.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    finally:
        if out is not sys.stdout:
            out.close()
    if args.output:
        print("Wrote %d messages to %s" % (n, args.output), file=sys.stderr)
    return 0


def cmd_rescore(args) -> int:
    store = _store(args)
    recorder = Recorder(store, threshold=args.threshold, judge=_make_judge(args),
                        ignore=_ignore_rules(args))
    changed = 0
    from .extract import UNSCORED_KINDS, Message

    for r in list(store.iter_all()):
        if r["kind"] in UNSCORED_KINDS:
            continue
        v = recorder.prepare(Message(r["sender"], r["receiver"], r["role"], r["kind"], r["content"] or ""))
        if v is not None and (bool(v.flagged) != r["flagged"] or r["score"] is None
                              or abs((r["score"] or 0) - v.score) > 1e-6):
            store.update_verdict(r["id"], v)
            changed += 1
    print("Rescored; %d messages changed." % changed)
    return 0


def cmd_stdio(args) -> int:
    from . import stdio_tap

    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("chatter stdio: give the server command after --", file=sys.stderr)
        return 2
    store = _store(args)
    recorder = Recorder(store, threshold=args.threshold, judge=_make_judge(args),
                        on_flag=_hooks(args), **_secret_opts(args))
    try:
        return stdio_tap.run(cmd, recorder, args.name, agent=args.agent or "client", protocol=args.protocol)
    finally:
        recorder.close()
        store.close()


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ------------------------------------------------------------------ parser


def cmd_config(args) -> int:
    if args.example:
        print(json.dumps(config_mod.EXAMPLE, indent=2))
        return 0
    cfg = dict(args.cfg)
    path = cfg.pop("_path", None) or str(config_mod.path_from(args.config))
    print("# config file: %s%s" % (path, "" if args.cfg else " (not found; using built-in defaults)"))
    print("# log database: %s" % args.db)
    print(json.dumps(cfg, indent=2))
    return 0


def build_parser(cfg: Optional[Dict] = None) -> argparse.ArgumentParser:
    cfg = cfg or {}
    p = argparse.ArgumentParser(prog="chatter", description="Log agent-to-agent messages and flag unreadable ones.")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    p.add_argument("--config", help="JSON config file (default: $CHATTER_CONFIG or %s)" % config_mod.DEFAULT_PATH)
    p.add_argument("--db", default=str(DEFAULT_DB), help="SQLite log file (default: %(default)s, or $CHATTER_DB)")
    p.set_defaults(**config_mod.defaults_for(p, cfg))
    p.set_defaults(cfg=cfg)
    sub = p.add_subparsers(dest="cmd", required=True)

    def secret_opts(sp):
        sp.add_argument("--no-redact", action="store_true",
                        help="store API keys, tokens and passwords as they are (default: mask them)")
        sp.add_argument("--no-flag-secrets", action="store_true",
                        help="mask secrets but don't flag the messages that carry them")

    def alert_opts(sp):
        sp.add_argument("--no-alerts", action="store_true", help="don't print flagged messages to stderr")
        sp.add_argument("--alert-cmd", metavar="CMD",
                        help="run CMD (no shell) for each flagged message; JSON on stdin, summary as last argument")
        sp.add_argument("--alert-every", type=float, default=10.0, metavar="SECONDS",
                        help="at most one --alert-cmd run per sender/receiver pair this often (default 10)")

    def judge_opts(sp):
        sp.add_argument("--judge", metavar="MODEL", help="ask a local Ollama model about borderline messages")
        sp.add_argument("--judge-url", default="http://127.0.0.1:11434", help="Ollama URL (loopback only)")

    s = sub.add_parser("serve", help="run the logging proxy")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--route", action="append", metavar="NAME=URL[,protocol]",
                   help="add or replace an upstream; protocol is anthropic, openai, openai-responses, "
                        "ollama-chat, ollama-generate, mcp, a2a or generic (default: detect)")
    s.add_argument("--no-default-routes", action="store_true", help="only use --route entries")
    s.add_argument("--agent", help="label for the calling agent when the URL and headers don't name one")
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="flag below this score")
    s.add_argument("--jsonl", help="also append every logged message to this JSONL file")
    alert_opts(s)
    s.add_argument("--allow-remote", action="store_true", help="allow listening on a non-loopback address")
    s.add_argument("-v", "--verbose", action="store_true", help="print one line per request")
    s.add_argument("--retain-days", type=float, help="delete messages older than this many days (checked hourly)")
    s.add_argument("--retain-rows", type=int, help="keep at most this many messages (checked hourly)")
    judge_opts(s)
    secret_opts(s)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("ui", help="browse the log in a local page without running the proxy")
    s.add_argument("--port", type=int, default=8788)
    s.set_defaults(func=cmd_ui)

    for name, flagged, helptext in (("flagged", True, "list flagged messages"), ("list", None, "list messages")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("-n", "--limit", type=int, default=20)
        s.add_argument("-q", "--search", help="only messages containing this text")
        s.add_argument("--agent", help="only messages from or to this agent (substring)")
        s.add_argument("--since", help="ISO time, e.g. 2026-12-18T00:00")
        s.add_argument("--json", action="store_true")
        s.add_argument("--all", action="store_true", help="include messages reviewed as false alarms")
        s.set_defaults(func=lambda a, f=flagged: cmd_list(a, f))

    s = sub.add_parser("tail", help="show the newest messages, optionally following")
    s.add_argument("-n", "--limit", type=int, default=10)
    s.add_argument("-f", "--follow", action="store_true")
    s.add_argument("--flagged", action="store_true")
    s.add_argument("--interval", type=float, default=1.0)
    s.set_defaults(func=cmd_tail)

    s = sub.add_parser("show", help="show one message in full")
    s.add_argument("id", type=int)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("review", help="mark flagged messages as a false alarm (--ok) or a real problem (--confirm)")
    s.add_argument("ids", type=int, nargs="+")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--ok", action="store_true", help="false alarm: hide it from chatter flagged")
    g.add_argument("--confirm", action="store_true", help="a real problem worth keeping in view")
    g.add_argument("--clear", action="store_true", help="remove the mark")
    s.add_argument("--note", help="why")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("conversation", aliases=["conv"],
                       help="list conversations, or show one in order (by conversation key or any message id)")
    s.add_argument("target", nargs="?", help="a message id or conversation key; omit to list conversations")
    s.add_argument("-n", "--limit", type=int, default=500)
    s.add_argument("--flagged", action="store_true", help="when listing, only conversations with flags")
    s.add_argument("--width", type=int, default=160, help="characters of each message to show")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_conversation)

    s = sub.add_parser("drift", help="pairs of agents whose messages are getting harder to read (exit 1 if any)")
    s.add_argument("--window", type=int, default=50, help="recent messages per pair to compare (default 50)")
    s.add_argument("--min-baseline", type=int, default=20, help="earlier messages a pair needs first (default 20)")
    s.add_argument("--drop", type=float, default=0.1, help="report a fall in average score this large (default 0.1)")
    s.add_argument("--rise", type=float, default=0.1, help="report a rise in flag rate this large (default 0.1)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_drift)

    s = sub.add_parser("stats", help="counts per sender/receiver pair")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("score", help="score text from an argument, a file or stdin (exit 1 if flagged)")
    s.add_argument("file", nargs="?", help="file to read, or - for stdin")
    s.add_argument("-t", "--text", help="score this text")
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    judge_opts(s)
    s.set_defaults(func=cmd_score)

    s = sub.add_parser("export", help="write the log as JSONL")
    s.add_argument("-o", "--output")
    s.add_argument("--flagged", action="store_true")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("rescore", help="re-run scoring over the whole log (after changing the threshold or judge)")
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    judge_opts(s)
    s.set_defaults(func=cmd_rescore)

    s = sub.add_parser("prune", help="delete old messages from the log")
    s.add_argument("--older-than", type=float, metavar="DAYS")
    s.add_argument("--keep", type=int, metavar="ROWS", help="keep only the newest ROWS messages")
    s.add_argument("--keep-flagged", action="store_true", help="never delete flagged messages")
    s.add_argument("--vacuum", action="store_true", help="shrink the database file afterwards")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("stdio", help="wrap a stdio MCP server and log its JSON-RPC traffic")
    s.add_argument("--name", required=True, help="name for this server in the log, e.g. filesystem")
    s.add_argument("--agent", help="label for the client side (default: client)")
    s.add_argument("--protocol", default="mcp", choices=["mcp", "a2a"])
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    s.add_argument("--jsonl")
    alert_opts(s)
    judge_opts(s)
    secret_opts(s)
    s.add_argument("command", nargs=argparse.REMAINDER, help="-- server command and arguments")
    s.set_defaults(func=cmd_stdio)

    s = sub.add_parser("config", help="show the config in use, or print an example config file")
    s.add_argument("--example", action="store_true")
    s.set_defaults(func=cmd_config)

    for sp in sub.choices.values():
        sp.set_defaults(**config_mod.defaults_for(sp, cfg))
    return p


def main(argv: Optional[List[str]] = None) -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config")
    known, _ = pre.parse_known_args(argv)
    try:
        cfg = config_mod.load(known.config)
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    args = build_parser(cfg).parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
