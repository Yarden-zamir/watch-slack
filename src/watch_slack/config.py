"""The JSON config file: defaults plus named watches. Its keys are the long CLI option names.

The allowed keys, their types and the JSON schema all come from the argparse parser,
so a new CLI option is a valid config key with no other change.
"""

import argparse
import difflib
import json
import os
from pathlib import Path
from typing import Any

SCHEMA_URL = "https://raw.githubusercontent.com/Yarden-zamir/watch-slack/main/config.schema.json"

STARTER: dict[str, Any] = {
    "$schema": SCHEMA_URL,
    "defaults": {
        "no-bots": True,
    },
    "watches": {
        "inbox": {"dms": True, "mentions": True, "my-threads": True},
        "alerts": {
            "channel": ["#alerts"],
            "contains": ["outage", "incident"],
            "follow": True,
            "exec": "cat >> ~/slack-alerts.jsonl",
        },
    },
}


class ConfigError(ValueError):
    """The config file is missing, unreadable, or has a wrong key or value."""


def default_config_path() -> Path:
    """WATCH_SLACK_CONFIG, else $XDG_CONFIG_HOME/watch-slack/config.json, else ~/.config/watch-slack/config.json."""
    explicit = os.environ.get("WATCH_SLACK_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "watch-slack" / "config.json"


def default_state_path(watch: str) -> Path:
    """$XDG_STATE_HOME/watch-slack/<watch>.json, else ~/.local/state/watch-slack/<watch>.json."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "watch-slack" / f"{watch}.json"


def file_options(parser: argparse.ArgumentParser, cli_only: argparse._ArgumentGroup) -> dict[str, argparse.Action]:
    """Map each config key (a long option name without '--') to its argparse action."""
    excluded = set(map(id, cli_only._group_actions))
    options: dict[str, argparse.Action] = {}
    for action in parser._actions:
        if id(action) in excluded or isinstance(action, argparse._HelpAction):
            continue
        for flag in action.option_strings:
            if flag.startswith("--"):
                options[flag.removeprefix("--")] = action
    return options


def _is_list(action: argparse.Action) -> bool:
    return isinstance(action, argparse._AppendAction)


def _is_flag(action: argparse.Action) -> bool:
    return action.nargs == 0


def _expand(value: str) -> str:
    return str(Path(value).expanduser()) if value.startswith("~") else value


def coerce(key: str, action: argparse.Action, value: object) -> object:
    """Check one config value against its CLI option and convert it to what argparse produces."""
    where = f"config key {key!r}"
    if _is_flag(action):
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false")
        return value
    if _is_list(action):
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise ConfigError(f"{where} must be a string or a list of strings")
        return [_expand(i) for i in items]
    if action.type in (int, float):
        if isinstance(value, bool) or not isinstance(value, int | float) or (action.type is int and
                                                                           not isinstance(value, int)):
            raise ConfigError(f"{where} must be {'an integer' if action.type is int else 'a number'}")
        return int(value) if action.type is int else float(value)
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be a string")
    return Path(_expand(value)) if action.type is Path else _expand(value)


def load(path: Path, required: bool) -> dict[str, Any]:
    """Read the config file. A missing default file is an empty config."""
    if not path.exists():
        if required:
            raise ConfigError(f"config file not found: {path}")
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    unknown = set(data) - {"$schema", "defaults", "watches"}
    if unknown:
        raise ConfigError(f"{path}: unknown top-level keys {sorted(unknown)} (allowed: defaults, watches)")
    return data


def resolve(data: dict[str, Any], watch: str | None, options: dict[str, argparse.Action]) -> dict[str, object]:
    """Merge 'defaults' and the named watch into argparse defaults (dest -> value). The watch wins."""
    watches = data.get("watches", {})
    if not isinstance(watches, dict):
        raise ConfigError("'watches' must be an object of named watches")
    if watch is not None and watch not in watches:
        names = ", ".join(sorted(watches)) or "none"
        raise ConfigError(f"no watch named {watch!r} in the config file (watches: {names})")
    merged: dict[str, object] = {}
    for section_name, section in (("defaults", data.get("defaults", {})), (watch, watches.get(watch, {}))):
        if not isinstance(section, dict):
            raise ConfigError(f"{section_name!r} must be an object")
        for key, value in section.items():
            action = options.get(key)
            if action is None:
                close = difflib.get_close_matches(key, options, n=1)
                hint = f"Did you mean {close[0]!r}?" if close else "Keys are long option names without '--'."
                raise ConfigError(f"unknown config key {key!r} in {section_name!r}. {hint}")
            merged[action.dest] = coerce(key, action, value)
    return merged


def schema(options: dict[str, argparse.Action]) -> dict[str, Any]:
    """JSON schema for the config file, built from the CLI options."""

    def option_schema(action: argparse.Action) -> dict[str, Any]:
        if _is_flag(action):
            kind: dict[str, Any] = {"type": "boolean"}
        elif _is_list(action):
            kind = {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
        elif action.type is int:
            kind = {"type": "integer"}
        elif action.type is float:
            kind = {"type": "number"}
        else:
            kind = {"type": "string"}
        return {"description": action.help or "", **kind}

    watch = {
        "type": "object",
        "additionalProperties": False,
        "properties": {key: option_schema(action) for key, action in sorted(options.items())},
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_URL,
        "title": "watch-slack config",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "$schema": {"type": "string"},
            "defaults": {**watch, "description": "Options for every run. A named watch and the command line win."},
            "watches": {"type": "object", "description": "Named watches: run one with `watch-slack <name>`.",
                        "additionalProperties": watch},
        },
    }
