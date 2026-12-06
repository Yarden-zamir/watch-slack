# watch-slack

[![CI](https://github.com/Yarden-zamir/watch-slack/actions/workflows/ci.yml/badge.svg)](https://github.com/Yarden-zamir/watch-slack/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.15+](https://img.shields.io/badge/python-3.15%2B-blue.svg)

Wait for Slack, and spend no tokens while you wait.

`watch-slack` watches threads, channels, reactions, DMs and mentions. It wakes an agent or a script only when a matching message arrives. While Slack is quiet, no model runs and nothing fires.

```sh
# An agent asks a question in Slack, then waits for the answer
watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069 --timeout 4h --json
```

## Why

An AI agent that must wait for a person in Slack has two bad options:

- **Poll with the model.** Each check is a model turn, so a long wait costs many tokens.
- **Build a Slack app.** You need a bot token, workspace admin approval, and a server for events.

`watch-slack` uses the Slack connection that [Claude Code](https://code.claude.com) already has. It needs no Slack app, no bot token and no model calls. A check takes about one second, and costs no tokens.

## Install

```sh
uv tool install git+https://github.com/Yarden-zamir/watch-slack
```

Requirements:

1. Python 3.15 or later.
2. Claude Code on `PATH`, logged in.
3. The Slack plugin for Claude Code, turned on and logged in. In Claude Code, run `/plugin` and install `slack`.

Test the setup:

```sh
watch-slack --once --dms --mentions --since 1d
```

## Use

### Wait, then exit (default)

The command blocks until the first match. Then it prints the match and exits 0.

```sh
# A reply in a thread. A link to a reply also watches its whole thread.
watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069

# An emoji approval on one message
watch-slack --reactions https://acme.slack.com/archives/C123/p1796366540302069 --emoji white_check_mark

# A reply in any thread that you posted in during the last 3 days, a DM, or a mention
watch-slack --my-threads --dms --mentions

# A message from one person that contains a word
watch-slack --channel '#deploys' --from "Ann Lee" --contains finished
```

Add `--timeout 2h` to stop with exit 3 when nothing arrives. Add `--settle 10` to collect a burst of messages before the exit.

### Check one time

```sh
watch-slack --once --dms --mentions --since 2h
```

### Run as a daemon

```sh
watch-slack --follow --channel '#ops' --contains outage \
  --state ~/.local/state/watch-slack/ops.json \
  --webhook "$WEBHOOK_URL" --webhook-secret "$SECRET"
```

`--follow` prints one JSON line for each batch and posts each batch to `--webhook`. `--state` keeps positions across restarts, so a restart does not lose or repeat events. Run it under `launchd`, `systemd` or another supervisor that restarts it after exit 1.

### Use from Python

```python
from watch_slack import Config, watch

for events in watch(Config(threads=["https://acme.slack.com/archives/C123/p1796366540302069"])):
    for event in events:
        print(event.author, event.text, event.permalink)
    break
```

For full control, use `Watcher(config)` as a context manager, and call `poll()` when you want a check.

## Use with agents

**Background shell command.** Claude Code, and other agents that run background shell commands, get a notification when a command exits. Tell the agent to run `watch-slack ... --json` in the background. The agent continues other work, and the exit wakes it with the message.

**Webhook.** For a watch that runs all the time, use `--follow --webhook`. Point the webhook at any receiver that starts an agent run, for example a scheduled-task webhook or a CI dispatch. Use the batch `event_id` as the dedupe key.

**No wake loops.** Your own messages and reactions never fire. An agent that replies in Slack as you does not wake itself. Use `--include-self` only when you need it.

## What it watches

| Option | Fires on |
|---|---|
| `--thread LINK` | New replies in the thread |
| `--channel ID, LINK or #name` | New messages in the channel, and new replies in its recent threads |
| `--reactions LINK` | New reactions on the message |
| `--my-threads` | New replies in threads that you posted in (see `--lookback`) |
| `--dms` | New DMs and group DMs |
| `--mentions` | New messages that @-mention you |
| `--broadcasts` | `@here`, `@channel` and `@everyone` in channels that you are a member of |
| `--group @handle` | New messages that mention the user group |
| `--search QUERY` | New messages that match a Slack search |

You can repeat options and combine them. One command can watch many things.

**Filters.** All filters must pass:

| Filter | Keeps |
|---|---|
| `--from NAME or ID` | Messages from these people |
| `--contains TEXT` | Messages that contain any of these texts (no case) |
| `--emoji NAME` | Reactions with these emoji |
| `--no-bots` | Messages from people only |
| `--edits` | Also edits of watched messages |

Run `watch-slack --help` for all options.

## Output

Text by default. JSON with `--json`:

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
    "text": "finished",
    "permalink": "https://acme.slack.com/archives/C123/p1796366840000300?thread_ts=1796366540.302069&cid=C123"
  }]
}
```

The example shows only some fields. `change` is `new`, `edited` or `reaction`. Reaction events also have `emoji`.

| Exit code | Meaning |
|---|---|
| `0` | Matches |
| `3` | No matches (`--timeout` or `--once`) |
| `1` | Slack cannot be read |

### Webhooks

- The body is the batch JSON.
- With `--webhook-secret`, the header `X-Watch-Signature: sha256=<hex HMAC-SHA256 of the body>` signs the body.
- `--cooldown` (default 60 s) collects events between posts. A busy channel sends one post, not many.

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

## Reliability

- After `--max-failures` failed reads in a row (default 3), the command exits 1. A logged-out Slack does not look like a quiet Slack.
- A Slack rate limit does not count as a failed read. The next check waits 60 seconds, and longer after each rate limit in a row (up to 5 minutes). After 5 times `--max-failures` rate limits in a row, the command exits 1.
- `--state` writes positions after each check, so a crash does not lose or repeat events.
- Search can return messages late or out of order. `watch-slack` remembers the IDs that it saw, so a late message fires one time.

## Connection

- `--config-dir` selects the Claude Code folder (`CLAUDE_CONFIG_DIR`). When you do not give it, `watch-slack` checks these folders in order: `WATCH_SLACK_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `~/.claude`, and then `~/.claude-*`. It uses the first folder that has the Slack plugin turned on.
- `--server` selects another Slack MCP server name. That server must have the same tools as the Slack plugin.

## Limits

- Polling is not real time. The default interval is 10 seconds, or 5 seconds when you watch only threads, channels and reactions. Lower intervals can reach Slack rate limits, because each check makes one Slack call for each watched item.
- `--dms`, `--mentions`, `--broadcasts`, `--group`, `--search` and the discovery of `--my-threads` use Slack search. Search can be up to a minute late.
- `--channel` finds thread replies only in its newest 100 top-level messages.
- `--my-threads` reads threads with an older parent only on every 4th check, and reads at most 15 of them.
- Deleted messages do not fire.
- `--edits` covers top-level channel messages, `--thread` replies and search results. It does not cover replies found through `--channel` or `--my-threads`.
- `--group` searches for `@handle` and then checks the text. Slack search can miss some group mentions.
- The Slack MCP tools cannot see button clicks or slash commands, and cannot push events.
- Each watcher runs its own Claude Code process. Many watchers that check often can reach Slack rate limits. Combine watches in one command when you can.

## Develop

```sh
uv run pytest
uvx ruff check src tests
uvx ty check
```

## License

[MIT](LICENSE)
