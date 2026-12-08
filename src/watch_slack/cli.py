"""watch-slack command line. Run `watch-slack --help`."""

import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path

from watch_slack import config as config_file
from watch_slack.parse import parse_duration, parse_since
from watch_slack.watcher import Config, Event, Watcher, WatchError, log

EXIT_MATCH, EXIT_ERROR, EXIT_NONE = 0, 1, 3
LONG_IDLE_SECONDS = 120
EXEC_TIMEOUT_SECONDS = 60

DESCRIPTION = """\
Watch Slack with no model calls. Wake an agent or a script only when a matching message arrives.

Modes:
  wait (default)  Block until the first matching batch, print it, exit 0. Exit 3 on --timeout.
  --once          Poll one time against --since, print matches, exit 0 (matches) or 3 (none).
  --follow        Run until stopped. Print one JSON line per batch, and run --webhook and --exec per batch.

Config file: ~/.config/watch-slack/config.json holds defaults and named watches (see --init-config).
Command-line options win over the named watch, and the named watch wins over "defaults".

Exit codes: 0 = matches, 3 = no matches (timeout or --once), 1 = Slack cannot be read or bad options.
"""

EPILOG = """\
examples:
  # Agent: wait for a reply in a thread (background shell command; the exit wakes the agent)
  watch-slack --thread https://acme.slack.com/archives/C123/p1796366540302069 --timeout 2h --json
  # Wait for an emoji approval on a message
  watch-slack --reactions https://acme.slack.com/archives/C123/p1796366540302069 --emoji white_check_mark
  # Run the watch named "inbox" from the config file, for at most one hour
  watch-slack inbox --timeout 1h
  # Daemon: keyword alerts from a channel to a webhook, kept across restarts
  watch-slack --follow --channel '#ops' --contains outage --state ~/.local/state/watch-slack/ops.json \\
      --webhook "$WEBHOOK_URL" --webhook-secret "$SECRET"
"""


def build_parser() -> tuple[argparse.ArgumentParser, argparse._ArgumentGroup]:
    """Return the parser and the group of options that only exist on the command line, not in the file."""
    p = argparse.ArgumentParser(prog="watch-slack", description=DESCRIPTION, epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    cli_only = p.add_argument_group("config file (command line only)")
    cli_only.add_argument("watch", nargs="?", help="name of a watch in the config file")
    cli_only.add_argument("--config", type=Path, default=None,
                          help="config file (default: $WATCH_SLACK_CONFIG or ~/.config/watch-slack/config.json)")
    cli_only.add_argument("--init-config", action="store_true", help="write a starter config file and exit")
    cli_only.add_argument("--list-watches", action="store_true", help="print the watch names and exit")
    cli_only.add_argument("--show-config", action="store_true", help="print the final options as JSON and exit")
    cli_only.add_argument("--print-schema", action="store_true", help="print the config JSON schema and exit")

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
    run.add_argument("--once", action="store_true", help="poll one time against --since and exit")
    run.add_argument("--follow", action="store_true", help="run until stopped and emit every batch")
    run.add_argument("--since", default="", help="start point: 30m, 2h, 1d, a Slack ts, or ISO time (default: now)")
    run.add_argument("--interval", type=float, default=None,
                     help="seconds between polls (default 10, or 5 when only --thread, --channel, --reactions)")
    run.add_argument("--timeout", default="", help="wait mode: stop after this (e.g. 2h) and exit 3")
    run.add_argument("--settle", type=float, default=0, help="after a match, wait this many seconds for more")
    run.add_argument("--state", type=Path, default=None,
                     help="JSON file that keeps positions across restarts "
                          "(default for a named --follow watch: ~/.local/state/watch-slack/<watch>.json)")
    run.add_argument("--lookback", type=float, default=3, help="--my-threads: days of your posts to follow")
    run.add_argument("--max-failures", type=int, default=3, help="stop after this many failed reads in a row")
    run.add_argument("--recycle-minutes", type=float, default=30, help="restart the warm session after this")
    out = p.add_argument_group("output and actions")
    out.add_argument("--json", action="store_true", help="print JSON (one line per batch with --follow)")
    out.add_argument("--webhook", default="", help="POST each batch as JSON to this URL")
    out.add_argument("--webhook-secret", default=os.environ.get("WATCH_SLACK_WEBHOOK_SECRET", ""),
                     help="sign the body: X-Watch-Signature: sha256=<hex HMAC> ($WATCH_SLACK_WEBHOOK_SECRET)")
    out.add_argument("--exec", dest="exec_command", default="",
                     help="run this shell command for each batch, with the batch JSON on stdin")
    out.add_argument("--cooldown", type=float, default=60,
                     help="--follow: minimum seconds between --webhook and --exec runs")
    out.add_argument("--max-text", type=int, default=2000, help="cut message text to this many characters")
    conn = p.add_argument_group("connection")
    conn.add_argument("--config-dir", default=None,
                      help="Claude Code folder with Slack (default: the first folder with the Slack plugin on)")
    conn.add_argument("--server", default="plugin:slack:slack", help="Slack MCP server name in Claude Code")
    conn.add_argument("--slack-host", default="", help="workspace host for links (default: learned from Slack)")
    return p, cli_only


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line on top of the config file. Raise ConfigError for a bad file or options."""
    parser, cli_only = build_parser()
    first = parser.parse_args(argv)
    options = config_file.file_options(parser, cli_only)
    if first.print_schema or first.init_config:
        return first
    path = first.config or config_file.default_config_path()
    data = config_file.load(path, required=first.config is not None)
    if first.list_watches:
        first.watch_names = sorted(data.get("watches", {}))
        return first
    parser.set_defaults(**config_file.resolve(data, first.watch, options))
    args = parser.parse_args(argv)
    if args.once and args.follow:
        raise config_file.ConfigError("--once and --follow cannot be used together")
    if args.follow and args.watch and args.state is None:
        args.state = config_file.default_state_path(args.watch)
    args.config_path = path
    return args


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


# --- Output and actions -------------------------------------------------------------------------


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


def run_actions(args: argparse.Namespace, events: list[Event]) -> bool:
    """Run --webhook and --exec for one batch. Return False when the webhook failed and needs a retry."""
    delivered = True
    if args.webhook:
        try:
            log(f"webhook {post_webhook(args.webhook, args.webhook_secret, events)} for {len(events)} event(s)")
        except (urllib.error.URLError, OSError) as exc:
            log(f"webhook failed, will retry with the next batch: {exc}")
            delivered = False
    if args.exec_command:
        # An --exec failure is logged and not retried: a retry could repeat a side effect such as a notification.
        payload = json.dumps(batch_payload(events), ensure_ascii=False)
        try:
            done = subprocess.run(args.exec_command, shell=True, input=payload, text=True,
                                  timeout=EXEC_TIMEOUT_SECONDS, check=False)
            log(f"exec exited {done.returncode} for {len(events)} event(s)")
        except subprocess.TimeoutExpired:
            log(f"exec did not finish in {EXEC_TIMEOUT_SECONDS}s")
    return delivered


# --- Main ---------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except (config_file.ConfigError, ValueError) as exc:
        print(f"watch-slack: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.print_schema:
        parser, cli_only = build_parser()
        print(json.dumps(config_file.schema(config_file.file_options(parser, cli_only)), indent=2))
        return EXIT_MATCH
    if args.init_config:
        path = args.config or config_file.default_config_path()
        if path.exists():
            print(f"watch-slack: {path} already exists", file=sys.stderr)
            return EXIT_ERROR
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config_file.STARTER, indent=2) + "\n")
        print(path)
        return EXIT_MATCH
    if args.list_watches:
        print("\n".join(args.watch_names))
        return EXIT_MATCH
    if args.show_config:
        shown = {k: str(v) if isinstance(v, Path) else v for k, v in sorted(vars(args).items())
                 if k not in {"init_config", "list_watches", "show_config", "print_schema"}}
        print(json.dumps(shown, indent=2))
        return EXIT_MATCH

    try:
        watcher = Watcher(config_from(args))
    except ValueError as exc:
        print(f"watch-slack: {exc}", file=sys.stderr)
        return EXIT_ERROR
    state: Path | None = args.state
    if state and state.exists():
        watcher.load_state(json.loads(state.read_text()))
    deadline = time.monotonic() + parse_duration(args.timeout) if args.timeout else None
    pending: list[Event] = []
    last_run = 0.0

    def save() -> None:
        if state:
            state.parent.mkdir(parents=True, exist_ok=True)
            tmp = state.with_suffix(".tmp")
            tmp.write_text(json.dumps(watcher.state(), indent=1))
            tmp.replace(state)

    try:
        watcher.resolve()
        interval = args.interval or watcher.default_interval
        name = f"{args.watch}: " if args.watch else ""
        log(f"{name}watching {', '.join(t.label for t in watcher.targets)} every {interval:g}s (no model calls)")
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
                has_actions = args.webhook or args.exec_command
                if pending and has_actions and time.time() - last_run >= args.cooldown:
                    if run_actions(args, pending):
                        pending = []
                    last_run = time.time()
                elif not has_actions:
                    pending = []
            elif events or args.once:
                if events:
                    print_batch(events, as_json=args.json)
                    run_actions(args, events)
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
