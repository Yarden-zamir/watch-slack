# watch-slack

[![CI](https://github.com/Yarden-zamir/watch-slack/actions/workflows/ci.yml/badge.svg)](https://github.com/Yarden-zamir/watch-slack/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.15+](https://img.shields.io/badge/python-3.15%2B-blue.svg)

Wait for Slack, and spend no tokens while you wait.

`watch-slack` watches threads, channels, reactions, DMs and mentions. It wakes an agent or a script only when a matching message arrives. While Slack is quiet, no model runs and nothing fires.

```sh
# An agent asks a question in Slack, then waits for the answer
watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069 --timeout 2h --json
```

## Contents

- [Why](#why)
- [Install](#install)
- [Quick start](#quick-start)
- [Config file](#config-file)
- [Modes](#modes)
- [What it watches](#what-it-watches)
- [Actions: stdout, webhook, exec](#actions-stdout-webhook-exec)
- [Use with agents](#use-with-agents)
- [Run as a service](#run-as-a-service)
- [Use from Python](#use-from-python)
- [How it works](#how-it-works)
- [Speed and reliability](#speed-and-reliability)
- [Troubleshooting](#troubleshooting)
- [Limits](#limits)
- [Develop](#develop)

## Why

An AI agent that must wait for a person in Slack has two bad options:

- **Poll with the model.** Each check is a model turn, so a long wait costs many tokens.
- **Build a Slack app.** You need a bot token, workspace admin approval, and a server for events.

`watch-slack` uses the Slack connection that [Claude Code](https://code.claude.com) already has. It needs no Slack app, no bot token and no model calls. A check takes about one second and costs no tokens.

## Install

With Homebrew:

```sh
brew install yarden-zamir/tap/watch-slack
```

With uv:

```sh
uv tool install git+https://github.com/Yarden-zamir/watch-slack
```

Requirements:

1. Python 3.15 or later. Homebrew installs it for you.
2. Claude Code on `PATH`, logged in.
3. The Slack plugin for Claude Code, turned on and logged in. In Claude Code, run `/plugin` and install `slack`.

## Quick start

1. Check that `watch-slack` can read Slack:

   ```sh
   watch-slack --once --dms --mentions --since 1d
   ```

2. Write a starter config file:

   ```sh
   watch-slack --init-config
   ```

3. Wait for the next DM, mention, or reply in a thread that you posted in:

   ```sh
   watch-slack inbox
   ```

## Config file

The config file holds defaults and named watches. Its location is the first of these:

1. The `--config PATH` option.
2. The `WATCH_SLACK_CONFIG` environment variable.
3. `$XDG_CONFIG_HOME/watch-slack/config.json`.
4. `~/.config/watch-slack/config.json`.

When the file does not exist, `watch-slack` runs with no defaults.

### Format

The keys are the long command-line option names, without `--`. A list option takes a string or a list of strings. A flag takes `true` or `false`.

```json
{
  "$schema": "https://raw.githubusercontent.com/Yarden-zamir/watch-slack/main/config.schema.json",
  "defaults": {
    "config-dir": "~/.claude-work",
    "no-bots": true
  },
  "watches": {
    "inbox": { "dms": true, "mentions": true, "my-threads": true },
    "approvals": {
      "channel": ["#releases"],
      "contains": ["approved", "rejected"],
      "from": ["Ann Lee", "U0123ABCD"]
    },
    "alerts": {
      "channel": "#alerts",
      "contains": ["outage", "incident"],
      "follow": true,
      "exec": "osascript -e 'display notification \"New Slack alert\" with title \"watch-slack\"'"
    }
  }
}
```

Run a named watch by its name:

```sh
watch-slack approvals --timeout 1h
```

### Order of precedence

1. Command-line options win.
2. Then the named watch.
3. Then `defaults`.

List options add up. For example, `watch-slack approvals --channel '#hotfix'` watches `#releases` and `#hotfix`.

### Helper commands

| Command | Does |
|---|---|
| `watch-slack --init-config` | Writes a starter file. It does not replace a file that exists. |
| `watch-slack --list-watches` | Prints the watch names. |
| `watch-slack inbox --show-config` | Prints the final options after the merge, as JSON. |
| `watch-slack --print-schema` | Prints the JSON schema of the file. |

The `$schema` line gives completion and checks in editors such as VS Code. The command also checks the file when it starts. An unknown key or a wrong type stops the command with exit 1 and a hint.

### State for named daemons

A named watch that runs with `--follow` keeps its position in `$XDG_STATE_HOME/watch-slack/<watch>.json`, or `~/.local/state/watch-slack/<watch>.json` when `XDG_STATE_HOME` is not set. A restart does not lose or repeat events. Give `state` in the watch to use another file.

## Modes

| Mode | Does | Exit |
|---|---|---|
| Wait (default) | Blocks until the first match, prints it, and exits. | `0` on a match. `3` after `--timeout`. |
| `--once` | Checks one time against `--since`, prints the matches, and exits. | `0` with matches. `3` with none. |
| `--follow` | Runs until stopped. Prints one JSON line for each batch and runs the actions for each batch. | `1` on an error. `3` on Ctrl-C. |

All modes exit `1` when Slack cannot be read or the options are wrong.

Useful options for wait mode:

- `--timeout 2h` stops with exit 3 when nothing arrives.
- `--settle 10` waits 10 more seconds after a match, to collect a burst of messages.
- `--since 30m` also counts messages from the last 30 minutes. The default start point is the moment the command starts.

## What it watches

| Option | Fires on |
|---|---|
| `--thread LINK` | New replies in the thread. A link to a reply watches its whole thread. |
| `--channel ID, LINK or #name` | New messages in the channel, and new replies in its recent threads |
| `--reactions LINK` | New reactions on the message |
| `--my-threads` | New replies in threads that you posted in (see `--lookback`, default 3 days) |
| `--dms` | New DMs and group DMs |
| `--mentions` | New messages that @-mention you |
| `--broadcasts` | `@here`, `@channel` and `@everyone` in channels that you are a member of |
| `--group @handle` | New messages that mention the user group |
| `--search QUERY` | New messages that match a Slack search |

Repeat options and combine them. One command can watch many things. A `LINK` can also be `CHANNEL:TS`, for example `C123:1796366540.302069`.

**Filters.** All filters must pass:

| Filter | Keeps |
|---|---|
| `--from NAME or ID` | Messages from these people |
| `--contains TEXT` | Messages that contain any of these texts (no case) |
| `--emoji NAME` | Reactions with these emoji, for example `white_check_mark` |
| `--no-bots` | Messages from people only |
| `--edits` | Also edits of watched messages |
| `--include-self` | Also your own messages and reactions |

Run `watch-slack --help` for all options.

## Actions: stdout, webhook, exec

Each batch of events goes to stdout. You can also send it to a webhook, a command, or both.

### Stdout

The output is text by default, and JSON with `--json`:

```json
{
  "event_id": "3f2a9c1d0b7e4a5f6c8d9e01",
  "count": 1,
  "events": [{
    "event_id": "slack:C123:1796366840.000300",
    "change": "new",
    "kind": "thread",
    "channel": "#deploys",
    "ts": "1796366840.000300",
    "thread_ts": "1796366540.302069",
    "author": "Ann Lee",
    "author_id": "U0123ABCD",
    "text": "finished",
    "permalink": "https://acme.slack.com/archives/C123/p1796366840000300?thread_ts=1796366540.302069&cid=C123"
  }]
}
```

The example shows only some fields. `change` is `new`, `edited` or `reaction`. Reaction events also have `emoji`. With `--follow`, each batch is one line (JSON Lines).

### Webhook

`--webhook URL` posts the batch JSON to the URL.

- With `--webhook-secret` (or `WATCH_SLACK_WEBHOOK_SECRET`), the header `X-Watch-Signature: sha256=<hex HMAC-SHA256 of the body>` signs the body.
- Use the batch `event_id` as the dedupe key on the receiver.
- When a post fails in `--follow` mode, the events stay in the queue. The next post sends them again.

### Exec

`--exec "COMMAND"` runs a shell command for each batch. The batch JSON goes to the standard input of the command.

```sh
# A macOS notification
watch-slack --follow --mentions --exec "osascript -e 'display notification \"New Slack mention\" with title \"watch-slack\"'"

# A phone notification through ntfy.sh
watch-slack --follow --dms --exec 'jq -r ".events[0].text" | curl -s -d @- https://ntfy.sh/my-topic'

# A log of every batch
watch-slack --follow --channel '#ops' --exec 'cat >> ~/slack-ops.jsonl'
```

The command has 60 seconds to finish. A failed command is logged, and it is not run again, because a second run can repeat a side effect.

In `--follow` mode, `--cooldown` (default 60 seconds) collects events between action runs. A busy channel causes one run, not many.

## Use with agents

### Background shell command

Claude Code, and other agents that run background shell commands, get a notification when a command exits. Tell the agent to run `watch-slack` in the background:

```sh
watch-slack --thread <link> --timeout 2h --json
```

The agent continues other work, and the exit wakes it with the message.

Some agent harnesses stop background commands after 2 hours. Keep `--timeout` at or below that limit. For a longer wait, start the command again after exit 3.

### Webhook

For a watch that runs all the time, use `--follow --webhook`. Point the webhook at any receiver that starts an agent run, for example a scheduled-task webhook or a CI dispatch.

### No wake loops

Your own messages and reactions never fire. An agent that replies in Slack as you does not wake itself. Use `--include-self` only when a person sends the message that the watch waits for, for example in a self-DM.

## Run as a service

Use a named watch with `"follow": true`, and let the system restart it after exit 1.

macOS `launchd`, in `~/Library/LaunchAgents/com.example.watch-slack.alerts.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.watch-slack.alerts</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/watch-slack</string>
    <string>alerts</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardErrorPath</key><string>/tmp/watch-slack-alerts.log</string>
</dict>
</plist>
```

Load it with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.watch-slack.alerts.plist`. `PATH` must include the folder of the `claude` command.

On Linux, use a `systemd --user` service with `Restart=on-failure` and `RestartSec=60`.

## Use from Python

```python
from watch_slack import Config, watch

for events in watch(Config(threads=["https://acme.slack.com/archives/C123/p1796366540302069"])):
    for event in events:
        print(event.author, event.text, event.permalink)
    break
```

For full control, use `Watcher(config)` as a context manager, and call `poll()` when you want a check. `Watcher.state()` and `Watcher.load_state()` save and restore positions.

## How it works

```
watch-slack ──▶ claude-mcp-call ──▶ Claude Code ──▶ Slack MCP server
                 (fake model API         (no model,
                  on 127.0.0.1)          no built-in tools)
```

1. [claude-mcp-call](https://github.com/Yarden-zamir/claude-mcp-call) starts one Claude Code process. The model API of that process points at a local fake server, so no request goes to a real model.
2. The fake server asks Claude Code to call Slack tools, and reads the results.
3. `watch-slack` compares each result with what it saw before, and reports only new replies, new messages, edits and reactions.

The Claude Code process stays warm between checks. It restarts every 30 minutes (`--recycle-minutes`). When `--interval` is above 120 seconds, a new process starts for each check.

## Speed and reliability

### Speed

The default interval is 10 seconds. It is 5 seconds when you watch only threads, channels and reactions, because those do not use Slack search.

Measured delays from a live test (message sent to the command exit):

| Watch | Delay | Why |
|---|---|---|
| `--reactions` | about 2 seconds | Direct read |
| `--thread` | about 6 seconds | Direct read |
| `--channel` (reply in a thread) | about 7 seconds | Direct read |
| `--dms` | 10 to 30 seconds | Slack search shows new messages late |

`--dms`, `--mentions`, `--broadcasts`, `--group`, `--search` and the discovery of `--my-threads` use Slack search. For a fast wait on one conversation, use `--thread` or `--channel` with its ID.

### Reliability

- After `--max-failures` failed reads in a row (default 3), the command exits 1. A logged-out Slack does not look like a quiet Slack.
- A Slack rate limit does not count as a failed read. The next check waits 60 seconds, and longer after each rate limit in a row (up to 5 minutes). After 5 times `--max-failures` rate limits in a row, the command exits 1.
- `--state` writes positions after each check, so a crash does not lose or repeat events.
- Search can return messages late or out of order. `watch-slack` remembers the IDs that it saw, so a late message fires one time.

## Troubleshooting

| Problem | Fix |
|---|---|
| `plugin:slack:slack did not connect` | Open Claude Code, run `/plugin`, and turn on and log in to `slack`. |
| Slack works in another Claude Code folder | Give `--config-dir ~/.claude-other`, or set `config-dir` in `defaults`. |
| Nothing fires for your own test message | Add `--include-self`. Your own messages are skipped by default. |
| DMs fire late | DMs use Slack search. Watch the DM with `--channel <DM ID>` for a faster wait. |
| `unknown config key` | Use the long option name without `--`. Run `watch-slack --print-schema` for the list. |
| Exit 1 with `rate limited` | Fewer watchers, or a higher `--interval`. |

`watch-slack` picks the Claude Code folder in this order: `--config-dir`, `WATCH_SLACK_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `~/.claude`, and then `~/.claude-*`. It uses the first folder that has the Slack plugin turned on. `--server` selects another Slack MCP server name. That server must have the same tools as the Slack plugin.

## Limits

- Polling is not real time. See [Speed](#speed).
- `--channel` finds thread replies only in its newest 100 top-level messages.
- `--my-threads` reads threads with an older parent only on every 4th check, and reads at most 15 of them.
- Deleted messages do not fire.
- `--edits` covers top-level channel messages, `--thread` replies and search results. It does not cover replies found through `--channel` or `--my-threads`.
- `--group` searches for `@handle` and then checks the text. Slack search can miss some group mentions.
- The Slack MCP tools cannot see button clicks or slash commands, and cannot push events.
- Each watcher runs its own Claude Code process. Many watchers that check often can reach Slack rate limits. Combine watches in one command when you can.

## Develop

```sh
uv run pytest            # unit tests, no Slack needed
uvx ruff check src tests
uvx ty check
```

The live end-to-end tests post real messages to your own Slack DM, then check that `watch-slack` catches each one:

```sh
WATCH_SLACK_E2E=1 uv run pytest tests/e2e -v -s
# Test an installed copy, for example the Homebrew one:
WATCH_SLACK_E2E=1 WATCH_SLACK_E2E_BIN=/opt/homebrew/bin/watch-slack uv run pytest tests/e2e -v -s
```

After a change to the command-line options, write the schema again with `uv run watch-slack --print-schema > config.schema.json`. A unit test fails when the file and the options differ.

## License

[MIT](LICENSE)
