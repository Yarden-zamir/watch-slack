"""The config file contract: precedence, validation, the starter file, and the published schema."""

import json
from pathlib import Path

import pytest

from watch_slack import cli
from watch_slack.config import STARTER, ConfigError, file_options, schema

SCHEMA_FILE = Path(__file__).parent.parent / "config.schema.json"


def write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


def test_command_line_beats_watch_beats_defaults(tmp_path: Path) -> None:
    path = write(tmp_path, {"defaults": {"interval": 7, "no-bots": True},
                            "watches": {"w": {"interval": 9, "channel": "C1", "config-dir": "~/claude"}}})
    args = cli.parse_args(["--config", str(path), "w", "--channel", "C2", "--interval", "3"])
    assert (args.interval, args.channel, args.no_bots) == (3, ["C1", "C2"], True)
    assert args.config_dir == str(Path.home() / "claude")


def test_bad_keys_and_values_fail_with_a_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Did you mean 'interval'"):
        cli.parse_args(["--config", str(write(tmp_path, {"defaults": {"intervl": 3}})), "--dms"])
    with pytest.raises(ConfigError, match="must be a number"):
        cli.parse_args(["--config", str(write(tmp_path, {"defaults": {"interval": "3"}})), "--dms"])
    with pytest.raises(ConfigError, match="no watch named 'x'"):
        cli.parse_args(["--config", str(write(tmp_path, {"watches": {}})), "x"])


def test_named_follow_watch_keeps_state_in_xdg_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    args = cli.parse_args(["--config", str(write(tmp_path, STARTER)), "alerts"])
    assert args.follow and args.state == tmp_path / "state" / "watch-slack" / "alerts.json"
    assert cli.config_from(args).channels == ["#alerts"]


def test_published_schema_matches_the_cli() -> None:
    parser, cli_only = cli.build_parser()
    assert json.loads(SCHEMA_FILE.read_text()) == schema(file_options(parser, cli_only))


def test_readme_config_example_is_valid(tmp_path: Path) -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    example = readme.split("### Format", 1)[1].split("```json", 1)[1].split("```", 1)[0]
    path = tmp_path / "config.json"
    path.write_text(example)
    for name in json.loads(example)["watches"]:
        cli.config_from(cli.parse_args(["--config", str(path), name]))
