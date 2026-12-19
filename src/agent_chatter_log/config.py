"""Optional JSON config file, so a setup doesn't need a long command line.

Looked up in this order: ``--config PATH``, ``$CHATTER_CONFIG``,
``~/.agent_chatter_log/config.json``. Command-line flags win over the file.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_PATH = Path.home() / ".agent_chatter_log" / "config.json"

# config key -> (argparse dest, invert boolean?)
KEYS = {
    "db": ("db", False),
    "host": ("host", False),
    "port": ("port", False),
    "agent": ("agent", False),
    "threshold": ("threshold", False),
    "jsonl": ("jsonl", False),
    "retain_days": ("retain_days", False),
    "retain_rows": ("retain_rows", False),
    "judge": ("judge", False),
    "judge_url": ("judge_url", False),
    "redact": ("no_redact", True),
    "flag_secrets": ("no_flag_secrets", True),
    "alerts": ("no_alerts", True),
    "default_routes": ("no_default_routes", True),
    "verbose": ("verbose", False),
    "alert_every": ("alert_every", False),
}
EXTRA_KEYS = {"routes", "ignore", "alert_cmd"}  # handled by the commands themselves

EXAMPLE = {
    "db": "~/.agent_chatter_log/chatter.db",
    "port": 8787,
    "threshold": 0.5,
    "routes": {
        "vllm": "http://127.0.0.1:8000",
        "docs": {"url": "https://mcp.example.com", "protocol": "mcp"},
    },
    "judge": "qwen3:0.6b",
    "retain_days": 30,
    "redact": True,
    "flag_secrets": True,
}


def path_from(explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("CHATTER_CONFIG")
    return Path(env).expanduser() if env else DEFAULT_PATH


def load(explicit: Optional[str] = None) -> Dict[str, Any]:
    """Read the config. A missing default file is fine; a missing explicit one is an error."""
    path = path_from(explicit)
    if not path.exists():
        if explicit or os.environ.get("CHATTER_CONFIG"):
            raise SystemExit("chatter: config file %s not found" % path)
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SystemExit("chatter: %s is not valid JSON: %s" % (path, e))
    if not isinstance(data, dict):
        raise SystemExit("chatter: %s should hold a JSON object" % path)
    unknown = sorted(set(data) - set(KEYS) - EXTRA_KEYS)
    if unknown:
        sys.stderr.write("chatter: ignoring unknown config keys in %s: %s\n" % (path, ", ".join(unknown)))
    data["_path"] = str(path)
    return data


def defaults_for(parser, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The argparse defaults that ``cfg`` sets for one subcommand's parser."""
    dests = {a.dest for a in parser._actions}
    out: Dict[str, Any] = {}
    for key, (dest, invert) in KEYS.items():
        if key in cfg and dest in dests:
            value = cfg[key]
            if key in ("db", "jsonl") and isinstance(value, str):
                value = str(Path(value).expanduser())
            out[dest] = (not value) if invert else value
    return out


def route_specs(cfg: Dict[str, Any]) -> Dict[str, str]:
    """Routes from the config, as NAME -> 'URL[,protocol]' strings."""
    specs: Dict[str, str] = {}
    for name, value in (cfg.get("routes") or {}).items():
        if isinstance(value, str):
            specs[name] = value
        elif isinstance(value, dict) and value.get("url"):
            specs[name] = value["url"] + ("," + value["protocol"] if value.get("protocol") else "")
        else:
            raise SystemExit("chatter: route %r in the config needs a URL" % name)
    return specs
