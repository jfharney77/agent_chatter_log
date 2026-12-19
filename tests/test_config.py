import json

from agent_chatter_log import cli, config


def write(tmp_path, data):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(data))
    return p


def test_config_sets_defaults_and_flags_win(tmp_path):
    cfg_path = write(tmp_path, {"db": str(tmp_path / "x.db"), "port": 9999, "threshold": 0.3,
                                "redact": False, "routes": {"vllm": "http://127.0.0.1:8000"}})
    cfg = config.load(str(cfg_path))
    args = cli.build_parser(cfg).parse_args(["serve"])
    assert args.port == 9999 and args.threshold == 0.3 and args.no_redact is True
    assert args.db == str(tmp_path / "x.db")
    args = cli.build_parser(cfg).parse_args(["--db", "other.db", "serve", "--port", "1234"])
    assert args.port == 1234 and args.db == "other.db"
    # options a command doesn't have are simply not applied
    args = cli.build_parser(cfg).parse_args(["flagged"])
    assert not hasattr(args, "port")


def test_route_specs():
    specs = config.route_specs({"routes": {"a": "http://x", "b": {"url": "http://y", "protocol": "mcp"}}})
    assert specs == {"a": "http://x", "b": "http://y,mcp"}


def test_env_and_missing_files(tmp_path, monkeypatch, capsys):
    assert config.load() == {}  # no default file: fine
    monkeypatch.setenv("CHATTER_CONFIG", str(tmp_path / "missing.json"))
    assert cli.main(["config"]) == 2
    assert "not found" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    assert cli.main(["--config", str(bad), "config"]) == 2


def test_unknown_keys_warn(tmp_path, capsys):
    config.load(str(write(tmp_path, {"prot": 1})))
    assert "prot" in capsys.readouterr().err


def test_config_command(tmp_path, capsys):
    p = write(tmp_path, {"threshold": 0.4})
    assert cli.main(["--config", str(p), "config"]) == 0
    out = capsys.readouterr().out
    assert str(p) in out and '"threshold": 0.4' in out
    assert cli.main(["config", "--example"]) == 0
    assert "routes" in json.loads(capsys.readouterr().out)
