"""watch-slack command line. Run `watch-slack --help`."""

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request
from dataclasses import asdict
from pathlib import Path

from watch_slack.parse import parse_duration, parse_since
from watch_slack.watcher import Config, Event, Watcher, WatchError, log

EXIT_MATCH, EXIT_ERROR, EXIT_NONE = 0, 1, 3
LONG_IDLE_SECONDS = 120

DESCRIPTION = """\
Watch Slack with no model calls. Wake an agent or a script only when a matching message arrives.

Modes:
  wait (default)  Block until the first matching batch, print it, exit 0. Exit 3 on --timeout.
  --once          Poll one time against --since, print matches, exit 0 (matches) or 3 (none).
  --follow        Run until stopped. Print one JSON line per batch and POST --webhook per batch.

Exit codes: 0 = matches, 3 = no matches (timeout or --once), 1 = Slack cannot be read.
"""

EPILOG = """\
examples:
  # Agent: wait for a reply in a thread (background shell command; the exit wakes the agent)
  watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069 --timeout 4h --json
  # Wait for an emoji approval on a message
  watch-slack --reactions https://acme.slack.com/archives/C123/p1796366540302069 --emoji white_check_mark
  # Any reply to anything you posted in the last 3 days, plus DMs and mentions
  watch-slack --my-threads --dms --mentions --json
  # Daemon: keyword alerts from a channel to a webhook, kept across restarts
  watch-slack --follow --channel '#ops' --contains outage --state ~/.local/state/watch-slack/ops.json \\
      --webhook "$WEBHOOK_URL" --webhook-secret "$SECRET"
"""


def batch_payload(events: list[Event]) -> dict[str, object]:
    ids = sorted(e.event_id for e in events)
    return {
        "event_id": hashlib.sha256("\n".join(ids).encode()).hexdigest()[:24],
        "count": len(events),
        "events": [asdict(e) for e in events],
    }


def print_batch(events: list[Event], as_json: bool, one_line: bool = False) -> None:
    if as_json:
        print(json.dumps(batch_payload(events), ensure_ascii=False, indent=None if one_line else 2), flush=True)
        return
    for e in events:
        what = f":{e.emoji}: reaction" if e.change == "reaction" else (e.text.splitlines() or [""])[0][:200]
        tag = e.kind if e.change == "new" else f"{e.kind} {e.change}"
        print(f"[{tag}] {e.channel} · {e.author} · {e.time}\n  {what}\n  {e.permalink}", flush=True)


def post_webhook(url: str, secret: str, events: list[Event]) -> int:
    body = json.dumps(batch_payload(events), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Watch-Signature"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.status


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="watch-slack", description=DESCRIPTION, epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    what = p.add_argument_group("what to watch (repeat and combine freely)")
    what.add_argument("--thread", action="append", default=[], help="message link or CHANNEL:TS: new replies")
    what.add_argument("--channel", action="append", default=[],
                      help="channel ID, link, or #name: new messages and new replies in its threads")
    what.add_argument("--reactions", action="append", default=[], help="message link or CHANNEL:TS: new reactions")
    what.add_argument("--my-threads", action="store_true", help="new replies in threads you posted in recently")
    what.add_argument("--dms", action="store_true", help="new DMs and group DMs")
    what.add_argument("--mentions", action="store_true", help="new messages that @-mention you")
    what.add_argument("--broadcasts", action="store_true", help="@here, @channel, @everyone in your channels")
    what.add_argument("--group", action="append", default=[], help="user group handle, e.g. @oncall")
    what.add_argument("--search", action="append", default=[], help="new messages that match a Slack search")
    flt = p.add_argument_group("filters (all must pass)")
    flt.add_argument("--from", dest="from_people", action="append", default=[], help="author name or user ID")
    flt.add_argument("--contains", action="append", default=[], help="text contains this (any, no case)")
    flt.add_argument("--emoji", action="append", default=[], help="reaction name, e.g. white_check_mark")
    flt.add_argument("--edits", action="store_true", help="also fire when a watched message is edited")
    flt.add_argument("--no-channel-replies", action="store_true", help="--channel: top-level messages only")
    flt.add_argument("--include-self", action="store_true", help="also fire on your own messages (loop risk)")
    flt.add_argument("--no-bots", action="store_true", help="ignore bot and app messages")
    run = p.add_argument_group("run mode")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="poll one time against --since and exit")
    mode.add_argument("--follow", action="store_true", help="run until stopped and emit every batch")
    run.add_argument("--since", default="", help="start point: 30m, 2h, 1d, a Slack ts, or ISO time (default: now)")
    run.add_argument("--interval", type=float, default=None,
                     help="seconds between polls (default 10, or 5 when only --thread, --channel, --reactions)")
    run.add_argument("--timeout", default="", help="wait mode: stop after this (e.g. 2h) and exit 3")
    run.add_argument("--settle", type=float, default=0, help="after a match, wait this many seconds for more")
    run.add_argument("--state", type=Path, help="JSON file that keeps positions across restarts")
    run.add_argument("--lookback", type=float, default=3, help="--my-threads: days of your posts to follow")
    run.add_argument("--max-failures", type=int, default=3, help="stop after this many failed reads in a row")
    run.add_argument("--recycle-minutes", type=float, default=30, help="restart the warm session after this")
    out = p.add_argument_group("output and wake-up")
    out.add_argument("--json", action="store_true", help="print JSON (one line per batch with --follow)")
    out.add_argument("--webhook", default="", help="POST each batch to this URL")
    out.add_argument("--webhook-secret", default=os.environ.get("WATCH_SLACK_WEBHOOK_SECRET", ""),
                     help="sign the body: X-Watch-Signature: sha256=<hex HMAC>")
    out.add_argument("--cooldown", type=float, default=60, help="--follow: minimum seconds between webhook posts")
    out.add_argument("--max-text", type=int, default=2000, help="cut message text to this many characters")
    conn = p.add_argument_group("connection")
    conn.add_argument("--config-dir", default=None,
                      help="Claude Code folder with Slack (default: the first folder with the Slack plugin on)")
    conn.add_argument("--server", default="plugin:slack:slack", help="Slack MCP server name in Claude Code")
    conn.add_argument("--slack-host", default="", help="workspace host for links (default: learned from Slack)")
    return p.parse_args(argv)


def config_from(args: argparse.Namespace) -> Config:
    return Config(
        threads=args.thread, channels=args.channel, reactions=args.reactions, my_threads=args.my_threads,
        dms=args.dms, mentions=args.mentions, broadcasts=args.broadcasts, groups=args.group, searches=args.search,
        from_people=args.from_people, contains=args.contains, emoji=args.emoji, edits=args.edits,
        channel_replies=not args.no_channel_replies, include_self=args.include_self, include_bots=not args.no_bots,
        since=parse_since(args.since) if args.since else None, lookback_days=args.lookback,
        max_failures=args.max_failures, recycle_minutes=args.recycle_minutes, max_text=args.max_text,
        config_dir=args.config_dir, server=args.server, slack_host=args.slack_host,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        watcher = Watcher(config_from(args))
    except ValueError as exc:
        print(f"watch-slack: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.state and args.state.exists():
        watcher.load_state(json.loads(args.state.read_text()))
    deadline = time.monotonic() + parse_duration(args.timeout) if args.timeout else None
    pending: list[Event] = []
    last_post = 0.0

    def save() -> None:
        if args.state:
            args.state.parent.mkdir(parents=True, exist_ok=True)
            tmp = args.state.with_suffix(".tmp")
            tmp.write_text(json.dumps(watcher.state(), indent=1))
            tmp.replace(args.state)

    try:
        watcher.resolve()
        interval = args.interval or watcher.default_interval
        log(f"watching {', '.join(t.label for t in watcher.targets)} every {interval:g}s (no model calls)")
        while True:
            events = watcher.poll()
            if events and args.settle and not args.follow:
                time.sleep(args.settle)
                events += watcher.poll()
            save()
            if interval > LONG_IDLE_SECONDS:
                # The warm session holds one open HTTP request between polls. Long holds can hit Claude Code
                # request timeouts, so close it and pay one ~3 s start per poll instead.
                watcher.close()

            if args.follow:
                if events:
                    print_batch(events, as_json=args.json, one_line=True)
                    pending += events
                if pending and args.webhook and time.time() - last_post >= args.cooldown:
                    log(f"webhook {post_webhook(args.webhook, args.webhook_secret, pending)} "
                        f"for {len(pending)} event(s)")
                    pending, last_post = [], time.time()
            elif events or args.once:
                if events:
                    print_batch(events, as_json=args.json)
                    if args.webhook:
                        log(f"webhook {post_webhook(args.webhook, args.webhook_secret, events)}")
                return EXIT_MATCH if events else EXIT_NONE
            if deadline is not None and time.monotonic() >= deadline:
                log("timeout with no match")
                return EXIT_NONE
            wait = max(interval, watcher.backoff)
            remaining = wait if deadline is None else min(wait, deadline - time.monotonic())
            time.sleep(max(0.0, remaining))
    except KeyboardInterrupt:
        return EXIT_NONE
    except WatchError as exc:
        log(f"error: {exc}")
        return EXIT_ERROR
    finally:
        save()
        watcher.close()
