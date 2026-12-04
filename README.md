# watch-slack

Watch Slack and wake an agent or a script only when a matching message arrives.

`watch-slack` reads Slack through the Slack connection that Claude Code already has. It uses [claude-mcp-call](https://github.com/Yarden-zamir/claude-mcp-call), so no model runs and no tokens are spent. While Slack is quiet, nothing fires.

## Install

```sh
uv tool install git+https://github.com/Yarden-zamir/watch-slack
```

Requirements:

- Python 3.15 or later.
- [Claude Code](https://code.claude.com) on `PATH`, logged in.
- The Slack plugin turned on and logged in, in Claude Code (`/plugin`, then `slack`).

## Use

### Wait for something, then exit

The default mode blocks until the first match, prints it, and exits 0. An agent can run it as a background shell command. The exit wakes the agent.

```sh
# A reply in a thread. A link to a reply also watches its whole thread.
watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069 --timeout 4h --json

# An emoji approval on one message
watch-slack --reactions https://acme.slack.com/archives/C123/p1796366540302069 --emoji white_check_mark

# A reply in any thread that you posted in during the last 3 days, a DM, or a mention
watch-slack --my-threads --dms --mentions --json

# A message from one person that contains a word
watch-slack --channel '#ops' --from "Ann Lee" --contains deployed
```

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

`--follow` prints one JSON line for each batch and posts each batch to `--webhook`. `--state` keeps positions across restarts, so a restart does not lose or repeat events.

### From Python

```python
from watch_slack import Config, watch

for events in watch(Config(threads=["https://acme.slack.com/archives/C123/p1796366540302069"])):
    for event in events:
        print(event.author, event.text, event.permalink)
    break
```

For full control, use `Watcher(config)` as a context manager and call `poll()`.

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

Filters (all must pass): `--from`, `--contains`, `--emoji`, `--no-bots`. Add `--edits` to also fire when a watched message changes.

Run `watch-slack --help` for all options.

## Output

Each batch has this shape:

```json
{
  "event_id": "3f2a…",
  "count": 1,
  "events": [{
    "event_id": "slack:C123:1796366840.000300",
    "change": "new",
    "kind": "thread",
    "channel": "#ops",
    "ts": "1796366840.000300",
    "thread_ts": "1796366540.302069",
    "author": "Ann Lee",
    "text": "deployed",
    "permalink": "https://acme.slack.com/archives/C123/p1796366840000300?thread_ts=1796366540.302069&cid=C123"
  }]
}
```

`change` is `new`, `edited` or `reaction`. The table shows only some fields.

Exit codes: `0` for matches, `3` for no matches (`--timeout` or `--once`), `1` when Slack cannot be read.

### Webhooks

- The body is the batch JSON.
- When you give `--webhook-secret`, the header `X-Watch-Signature: sha256=<hex HMAC-SHA256 of the body>` signs the body.
- Use the batch `event_id` as the replay or dedupe key on the receiver.
- `--cooldown` (default 60 s) collects events between posts, so a busy channel sends one post, not many.

## Safety

- Your own messages and reactions never fire unless you add `--include-self`. An agent that replies as you does not wake itself.
- After `--max-failures` failed reads in a row (default 3), the command exits 1. A logged-out Slack does not look like a quiet Slack.
- The warm Claude Code session restarts every 30 minutes (`--recycle-minutes`). When `--interval` is above 120 seconds, a new session starts for each poll.

## Connection

- `--config-dir` selects the Claude Code folder (`CLAUDE_CONFIG_DIR`). When you do not give it, `watch-slack` checks these folders in order: `WATCH_SLACK_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `~/.claude`, and then `~/.claude-*`. It uses the first folder that has the Slack plugin turned on.
- `--server` selects another Slack MCP server name. The server must have the same tools as the Slack plugin.

## Limits

- Polling is not real time. The default interval is 30 seconds. `--dms`, `--mentions`, `--broadcasts`, `--group`, `--search` and the discovery of `--my-threads` use Slack search, which can be up to a minute late.
- `--channel` finds thread replies only in its newest 100 top-level messages.
- `--my-threads` reads threads whose parent is older than the newest 100 channel messages on every 4th poll only. It reads at most 15 of them.
- Deleted messages do not fire.
- `--edits` covers top-level channel messages, `--thread` replies and search results. It does not cover replies found through `--channel` or `--my-threads`.
- `--group` searches for `@handle` and then checks the text. Slack search can miss some group mentions.
- Button clicks, slash commands and instant push are not possible through the Slack MCP tools.
- Each running watcher starts its own Claude Code process. Many watchers that poll often can reach Slack rate limits.

## Develop

```sh
uv run pytest
uvx ruff check src tests
uvx ty check
```

## License

MIT
