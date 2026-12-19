"""A small local page for browsing the log, served at /_chatter.

Every value from the log is HTML-escaped: agent messages are untrusted text and
may contain markup meant to run in a browser. The page has no scripts and the
proxy only serves it when the Host header is a loopback address.
"""

from __future__ import annotations

import html
import json
from typing import Any, Dict, List
from urllib.parse import parse_qs, quote, unquote, urlsplit

STYLE = """
body{font:14px/1.45 system-ui,sans-serif;margin:0;background:#fafafa;color:#222}
header{padding:12px 20px;background:#222;color:#eee;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header a{color:#9cf}header form{margin-left:auto}
main{padding:16px 20px}
table{border-collapse:collapse;width:100%;background:#fff}
th,td{border-bottom:1px solid #e3e3e3;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f0f0f0;font-weight:600;position:sticky;top:0}
tr.flag td{background:#fff3f0}
.score{font-variant-numeric:tabular-nums}
.bad{color:#b3261e;font-weight:600}.ok{color:#2e7d32}
.pre{font-family:ui-monospace,monospace;white-space:pre-wrap;word-break:break-all;max-height:6.5em;overflow:hidden}
.full{max-height:none}
.reasons{font-size:12px;color:#7a2a20}
.muted{color:#777;font-size:12px}
.pill{display:inline-block;padding:1px 6px;border-radius:9px;background:#eee;font-size:12px}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _page(title: str, body: str) -> bytes:
    return ("<!doctype html><html><head><meta charset='utf-8'><title>%s</title><style>%s</style></head>"
            "<body>%s</body></html>" % (_e(title), STYLE, body)).encode("utf-8")


def _header(stats: Dict[str, Any], q: Dict[str, str]) -> str:
    return (
        "<header><strong>Agent Chatter Log</strong>"
        "<span>%d messages</span><a href='/_chatter/?flagged=1'>%d flagged</a>"
        "<span class='muted' style='color:#ccc'>%d not reviewed</span>"
        "<a href='/_chatter/'>all</a><a href='/_chatter/c/'>conversations</a><a href='/_chatter/stats'>stats</a>"
        "<form method='get' action='/_chatter/'>"
        "<input name='q' placeholder='search text or agent' value='%s'>"
        "<label><input type='checkbox' name='flagged' value='1'%s> flagged only</label> "
        "<button>Search</button></form></header>"
        % (stats["total"], stats["flagged"], stats.get("unreviewed", 0), _e(q.get("q", "")), " checked" if q.get("flagged") == "1" else "")
    )


def _rows(rows: List[Dict[str, Any]]) -> str:
    out = ["<table><tr><th>#</th><th>time (UTC)</th><th>from → to</th><th>kind</th>"
           "<th>score</th><th>message</th></tr>"]
    for r in rows:
        score = r.get("score")
        score_html = "<span class='muted'>n/a</span>" if score is None else (
            "<span class='score %s'>%.2f</span>" % ("bad" if r["flagged"] else "ok", score))
        reasons = "".join("<div>%s</div>" % _e(x) for x in (r.get("reasons") or []))
        if r.get("review"):
            reasons += "<div class='muted'>reviewed: %s%s</div>" % (
                _e(r["review"]), " (%s)" % _e(r["review_note"]) if r.get("review_note") else "")
        out.append(
            "<tr class='%s'><td><a href='/_chatter/m/%d'>%d</a></td><td class='muted'>%s</td>"
            "<td>%s<br>→ %s</td><td><span class='pill'>%s</span></td><td>%s</td>"
            "<td><div class='pre'>%s</div><div class='reasons'>%s</div></td></tr>"
            % ("flag" if r["flagged"] else "", r["id"], r["id"], _e(r["ts"]), _e(r["sender"]),
               _e(r["receiver"]), _e(r["kind"]), score_html, _e((r.get("content") or "")[:600]), reasons)
        )
    out.append("</table>")
    if not rows:
        out.append("<p class='muted'>Nothing logged yet.</p>")
    return "".join(out)


def handle(handler) -> None:
    store = handler.server.store
    parts = urlsplit(handler.path)
    path = parts.path.rstrip("/") or "/"
    q = {k: v[-1] for k, v in parse_qs(parts.query).items()}

    if path == "/":
        handler.send_response(302)
        handler.send_header("Location", "/_chatter/")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return

    if path == "/_chatter/api/messages":
        rows = store.query(
            flagged=True if q.get("flagged") == "1" else None,
            limit=min(int(q.get("limit", "100") or 100), 1000),
            after_id=int(q["after"]) if q.get("after", "").isdigit() else None,
            search=q.get("q") or None,
        )
        handler.send_bytes(200, "application/json", json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        return

    if path == "/_chatter/api/stats":
        handler.send_bytes(200, "application/json", json.dumps(store.stats()).encode("utf-8"))
        return

    stats = store.stats()
    if path == "/_chatter/stats":
        rows = "".join("<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td></tr>"
                       % (_e(p["sender"]), _e(p["receiver"]), p["n"], p["f"] or 0) for p in stats["pairs"])
        kinds = "".join("<tr><td>%s</td><td>%d</td><td>%d</td></tr>" % (_e(k["kind"]), k["n"], k["f"] or 0)
                        for k in stats["kinds"])
        from . import drift
        drifting = [d for d in drift.compute(store) if d.drifting]
        drift_html = "".join(
            "<tr class='flag'><td>%s</td><td>%s</td><td>%.2f → %.2f</td><td>%.0f%% → %.0f%%</td></tr>"
            % (_e(d.sender), _e(d.receiver), d.baseline_score, d.recent_score, 100 * d.baseline_flag_rate,
               100 * d.recent_flag_rate) for d in drifting)
        drift_html = ("<h3>Drifting pairs</h3><table><tr><th>from</th><th>to</th><th>avg score</th>"
                      "<th>flag rate</th></tr>%s</table>" % drift_html) if drifting else (
            "<h3>Drifting pairs</h3><p class='muted'>None: no pair's newest 50 messages read worse than "
            "its earlier ones.</p>")
        body = (_header(stats, q) + "<main>" + drift_html + "<h3>Busiest pairs</h3><table><tr><th>from</th><th>to</th>"
                "<th>messages</th><th>flagged</th></tr>%s</table><h3>Kinds</h3><table><tr><th>kind</th>"
                "<th>messages</th><th>flagged</th></tr>%s</table></main>" % (rows, kinds))
        handler.send_bytes(200, "text/html; charset=utf-8", _page("Agent Chatter Log stats", body))
        return

    if path == "/_chatter/c":
        convs = store.conversations(limit=100, flagged_only=q.get("flagged") == "1")
        rows = "".join(
            "<tr class='%s'><td><a href='/_chatter/c/%s'>%s</a></td><td>%d</td><td>%d</td><td>%s</td>"
            "<td class='muted'>%s .. %s</td></tr>"
            % ("flag" if c["f"] else "", _e(quote(c["conversation"], safe="")), _e(c["conversation"][:48]),
               c["n"], c["f"], _e(", ".join(c["senders"][:5])), _e(c["first_ts"]), _e(c["last_ts"]))
            for c in convs)
        body = _header(stats, q) + (
            "<main><h3>Conversations</h3><p><a href='/_chatter/c/?flagged=1'>only those with flags</a></p>"
            "<table><tr><th>conversation</th><th>messages</th><th>flagged</th><th>senders</th>"
            "<th>time (UTC)</th></tr>%s</table></main>" % rows)
        handler.send_bytes(200, "text/html; charset=utf-8", _page("Conversations", body))
        return

    if path.startswith("/_chatter/c/"):
        conv = unquote(path[len("/_chatter/c/"):])
        rows = store.query(conversation=conv, limit=2000, newest_first=False)
        body = _header(stats, {}) + "<main><h3>Conversation %s</h3><p class='muted'>%d messages, oldest first</p>%s</main>" % (
            _e(conv), len(rows), _rows(rows))
        handler.send_bytes(200 if rows else 404, "text/html; charset=utf-8", _page("Conversation", body))
        return

    if path.startswith("/_chatter/m/"):
        tail = path.rsplit("/", 1)[-1]
        r = store.get(int(tail)) if tail.isdigit() else None
        if r is None:
            handler.send_bytes(404, "text/html; charset=utf-8", _page("Not found", "<main>No such message.</main>"))
            return
        details = json.dumps(r.get("details"), indent=2, ensure_ascii=False)
        meta = json.dumps(r.get("meta"), indent=2, ensure_ascii=False)
        body = _header(stats, {}) + (
            "<main><h2>Message %d</h2><p>%s → %s · <span class='pill'>%s</span> · %s · score %s%s</p>"
            "<p class='muted'>route %s · protocol %s · conversation %s · position %s · %d chars%s</p>"
            "<div class='reasons'>%s</div>%s<h3>Content</h3><div class='pre full'>%s</div>"
            "<h3>Why</h3><div class='pre full'>%s</div><h3>Meta</h3><div class='pre full'>%s</div></main>"
            % (r["id"], _e(r["sender"]), _e(r["receiver"]), _e(r["kind"]), _e(r["ts"]),
               "n/a" if r["score"] is None else "%.2f" % r["score"], " · <b class='bad'>FLAGGED</b>" if r["flagged"] else "",
               _e(r["route"]), _e(r["protocol"]),
               "<a href='/_chatter/c/%s'>%s</a>" % (_e(quote(r["conversation"], safe="")), _e(r["conversation"]))
               if r["conversation"] else "none", _e(r["position"]), r["length"] or 0,
               " (truncated)" if r["truncated"] else "",
               "".join("<div>%s</div>" % _e(x) for x in r.get("reasons") or []),
               "<p>Reviewed as <b>%s</b>%s. Change it with <code>chatter review %d --ok|--confirm|--clear</code>.</p>"
               % (_e(r["review"]), (": " + _e(r["review_note"])) if r.get("review_note") else "", r["id"])
               if r.get("review") else
               "<p class='muted'>Not reviewed. <code>chatter review %d --ok</code> marks a false alarm, "
               "<code>--confirm</code> a real problem.</p>" % r["id"] if r["flagged"] else "",
               _e(r["content"]), _e(details), _e(meta))
        )
        handler.send_bytes(200, "text/html; charset=utf-8", _page("Message %d" % r["id"], body))
        return

    if path == "/_chatter":
        only_flagged = q.get("flagged") == "1"
        rows = store.query(flagged=True if only_flagged else None, search=q.get("q") or None, limit=200,
                           hide_ok=only_flagged and q.get("all") != "1")
        nav = ""
        if len(rows) == 200:
            nav = "<p class='muted'>Showing the newest 200. Narrow it with search, or use <code>chatter export</code>.</p>"
        body = _header(stats, q) + "<main>%s%s</main>" % (_rows(rows), nav)
        handler.send_bytes(200, "text/html; charset=utf-8", _page("Agent Chatter Log", body))
        return

    handler.send_bytes(404, "text/plain; charset=utf-8", b"not found\n")
