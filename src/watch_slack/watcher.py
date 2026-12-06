"""Poll Slack through one warm Claude Code session and report only what changed.

No model runs: claude-mcp-call drives Claude Code against a local fake model API.
"""

import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from claude_mcp_call import Answer, Call, Session, ToolFailed

from watch_slack.parse import (
    Message,
    next_cursor,
    parse_message_ref,
    parse_messages,
    parse_profile,
    parse_reactions,
    payload_text,
    reaction_message_ts,
    slack_time_epoch,
    ts_of,
)

type Kind = Literal[
    "thread", "channel", "dms", "mentions", "search", "group", "broadcasts", "reactions", "my_threads"
]
type Change = Literal["new", "edited", "reaction"]

SEARCH_KINDS: frozenset[Kind] = frozenset({"dms", "mentions", "search", "group", "broadcasts"})
BROADCAST_TAGS = ("<!here", "<!channel", "<!everyone")
MAX_SEEN = 2000
MAX_SAVED_THREADS = 300
TZ_SLACK_SECONDS = 3600  # Slack prints reply times with a zone abbreviation only. Allow one hour of error.
DISCOVERY_SECONDS = 600  # How often --my-threads looks for new threads that you posted in.
# Slack search allows about 20 calls a minute, reads about 50. Targets that never search can check faster.
FAST_KINDS: frozenset[Kind] = frozenset({"thread", "channel", "reactions"})
FAST_INTERVAL, DEFAULT_INTERVAL = 5.0, 10.0
RATE_LIMIT_MARKERS = ("ratelimit", "rate_limit", "rate limit", "too many requests", "429")
RATE_LIMIT_WAIT = 60.0  # First wait after a rate limit. It grows with each rate limit in a row, up to 5 minutes.
RATE_LIMIT_MAX_WAIT = 300.0


class WatchError(RuntimeError):
    """Slack cannot be read. Stop instead of reporting a quiet Slack."""


@dataclass(slots=True)
class Config:
    """What to watch and how. Lists accept message links, channel links, IDs, or CHANNEL:TS."""

    threads: list[str] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    dms: bool = False
    mentions: bool = False
    broadcasts: bool = False
    groups: list[str] = field(default_factory=list)
    searches: list[str] = field(default_factory=list)
    reactions: list[str] = field(default_factory=list)
    my_threads: bool = False
    from_people: list[str] = field(default_factory=list)
    contains: list[str] = field(default_factory=list)
    emoji: list[str] = field(default_factory=list)
    include_self: bool = False
    include_bots: bool = True
    edits: bool = False
    channel_replies: bool = True
    since: float | None = None
    lookback_days: float = 3
    max_threads: int = 15
    server: str = "plugin:slack:slack"
    config_dir: str | None = None
    slack_host: str = ""
    max_failures: int = 3
    recycle_minutes: float = 30
    max_text: int = 2000


@dataclass(slots=True)
class Event:
    event_id: str
    change: Change
    kind: Kind
    target: str
    channel: str
    channel_id: str
    ts: str
    thread_ts: str
    author: str
    author_id: str
    is_bot: bool
    time: str
    text: str
    permalink: str
    emoji: str = ""


@dataclass(slots=True)
class ThreadState:
    channel_id: str
    channel: str = ""
    marker: str = ""  # "<reply count>|<latest reply time>" from the parent in a channel read.
    cursor: str = ""  # Newest reply ts already handled.


@dataclass(slots=True)
class Target:
    kind: Kind
    label: str
    channel_id: str = ""
    ts: str = ""  # Thread ts for "thread", message ts for "reactions".
    query: str = ""
    floor: str = ""  # Messages at or before this ts never fire.
    cursor: str = ""  # Newest top-level ts already handled (channel and thread reads).
    seen: dict[str, str] = field(default_factory=dict)  # ts -> text fingerprint, for edits and late search hits.
    threads: dict[str, ThreadState] = field(default_factory=dict)
    reacted: set[str] = field(default_factory=set)  # "emoji|user_id"
    failures: int = 0
    rate_limits: int = 0
    polls: int = 0
    discovered_at: float = 0.0


class SlackServer(Protocol):
    def call(self, tool: str, /, **kwargs: object) -> Call: ...
    def tools(self) -> list[str]: ...


class McpSession(Protocol):
    def __enter__(self) -> Self: ...
    def __exit__(self, *args: object) -> None: ...
    def server(self, name: str) -> SlackServer: ...
    def call_each(self, calls: list[Call]) -> list[Answer | ToolFailed]: ...


def log(msg: str) -> None:
    print(f"[watch-slack {datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def find_config_dir(server: str) -> str | None:
    """Pick the Claude Code folder that has the Slack plugin turned on.

    Order: WATCH_SLACK_CONFIG_DIR, CLAUDE_CONFIG_DIR, ~/.claude, then ~/.claude-* folders.
    Only plugin servers are detected. For other servers, return CLAUDE_CONFIG_DIR or the default.
    """
    explicit = os.environ.get("WATCH_SLACK_CONFIG_DIR")
    if explicit:
        return explicit
    candidates = [os.environ.get("CLAUDE_CONFIG_DIR", ""), str(Path.home() / ".claude")]
    candidates += sorted(str(p) for p in Path.home().glob(".claude-*") if p.is_dir())
    plugin = server.split(":")[1] if server.startswith("plugin:") else ""
    for folder in filter(None, candidates):
        settings = Path(folder) / "settings.json"
        if not plugin or not settings.exists():
            continue
        try:
            enabled = json.loads(settings.read_text()).get("enabledPlugins", {})
        except ValueError:
            continue
        if any(name.split("@")[0] == plugin and on for name, on in enabled.items()):
            return None if folder == str(Path.home() / ".claude") else folder
    return os.environ.get("CLAUDE_CONFIG_DIR") or None


def build_targets(config: Config) -> tuple[list[Target], str]:
    """Turn the config into targets. Return (targets, Slack host learned from any link)."""
    host = ""
    targets: list[Target] = []
    for value in config.threads:
        link_host, channel_id, ts = parse_message_ref(value)
        host = host or link_host
        targets.append(Target("thread", f"thread:{channel_id}:{ts}", channel_id=channel_id, ts=ts))
    for value in config.channels:
        channel_id = value
        if value.startswith("http"):
            link_host, channel_id, _ = _channel_link(value)
            host = host or link_host
        targets.append(Target("channel", f"channel:{value if value.startswith('#') else channel_id}",
                              channel_id=channel_id))
    for value in config.reactions:
        link_host, channel_id, ts = reaction_message_ts(value)
        host = host or link_host
        targets.append(Target("reactions", f"reactions:{channel_id}:{ts}", channel_id=channel_id, ts=ts))
    if config.dms:
        targets.append(Target("dms", "dms"))
    if config.mentions:
        targets.append(Target("mentions", "mentions"))
    if config.broadcasts:
        targets.append(Target("broadcasts", "broadcasts"))
    for handle in config.groups:
        handle = handle.removeprefix("@")
        targets.append(Target("group", f"group:@{handle}", query=f"@{handle}"))
    for query in config.searches:
        targets.append(Target("search", f"search:{query}", query=query))
    if config.my_threads:
        targets.append(Target("my_threads", "my_threads"))
    if not targets:
        raise ValueError("nothing to watch: pick a thread, channel, reactions, dms, mentions, "
                         "broadcasts, group, search, or my threads")
    return targets, host


def _channel_link(url: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    path = [p for p in parts.path.split("/") if p]
    if "archives" not in path or path.index("archives") + 1 >= len(path):
        raise ValueError(f"not a Slack channel link: {url}")
    return parts.netloc, path[path.index("archives") + 1], ""


class Watcher:
    """Hold one warm session and turn Slack polls into new, edited, and reaction events.

    Use it as a context manager. Call `poll()` as often as you like; each call returns only changes.
    """

    def __init__(self, config: Config, session_factory: Callable[[], McpSession] | None = None):
        self.config = config
        self.targets, link_host = build_targets(config)
        self.host = config.slack_host or link_host
        self.self_uid = ""
        self.self_name = ""
        self.tz: ZoneInfo | None = None
        self.my_channels: set[str] = set()
        self._factory = session_factory or self._default_session
        self._mcp: McpSession | None = None
        self._started = 0.0
        self.backoff = 0.0  # Seconds to wait before the next poll after a rate limit.
        start = config.since if config.since is not None else time.time()
        for t in self.targets:
            t.floor = t.cursor = f"{start:.6f}"

    # --- Session -----------------------------------------------------------------------------

    def _default_session(self) -> McpSession:
        deny = ["claude.ai Slack"] if self.config.server.startswith("plugin:") else []
        config_dir = self.config.config_dir or find_config_dir(self.config.server)
        return Session(deny=deny, config_dir=config_dir, timeout=90)

    def session(self) -> McpSession:
        too_old = time.monotonic() - self._started > self.config.recycle_minutes * 60
        if self._mcp is not None and not too_old:
            return self._mcp
        if self._mcp is not None:
            log("recycling the warm session")
        self.close()
        for attempt in range(3):
            mcp = self._factory()
            mcp.__enter__()
            if mcp.server(self.config.server).tools():
                self._mcp, self._started = mcp, time.monotonic()
                return mcp
            mcp.__exit__(None, None, None)
            time.sleep(1 + attempt)
        raise WatchError(f"{self.config.server} did not connect. Log in to Slack in Claude Code, "
                         "or pass the Claude Code folder that has it (--config-dir)")

    def close(self) -> None:
        if self._mcp is not None:
            self._mcp.__exit__(None, None, None)
            self._mcp = None

    def __enter__(self) -> Self:
        self.resolve()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _slack(self) -> SlackServer:
        return self.session().server(self.config.server)

    def _run(self, calls: list[Call]) -> list[Answer | ToolFailed]:
        return self.session().call_each(calls) if calls else []

    def _one(self, call: Call) -> Answer:
        answer = self._run([call])[0]
        if isinstance(answer, ToolFailed):
            raise WatchError(str(answer))
        return answer

    # --- Setup -------------------------------------------------------------------------------

    def resolve(self) -> None:
        """Read your user id, time zone and Slack host. Turn '#name' channels into ids."""
        slack = self._slack()
        calls = [slack.call("slack_read_user_profile", response_format="detailed")]
        if not self.host:
            week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
            calls.append(slack.call("slack_search_public_and_private", filters=f"after:{week_ago}", limit=1,
                                    include_context=False, response_format="detailed"))
        profile_answer, *probe = self._run(calls)
        if isinstance(profile_answer, ToolFailed):
            raise WatchError(f"cannot read your Slack profile: {profile_answer}")
        profile = parse_profile(profile_answer)
        self.self_uid = profile.get("User ID", "")
        self.self_name = profile.get("Real Name") or profile.get("Display Name", "")
        if not self.self_uid:
            raise WatchError("cannot read your Slack user id from slack_read_user_profile")
        try:
            self.tz = ZoneInfo(profile.get("Timezone", "").replace("\\/", "/"))
        except (ValueError, KeyError):
            self.tz = None
        if probe and not isinstance(probe[0], ToolFailed):
            links = [m.permalink for m in parse_messages(probe[0])[0] if m.permalink]
            self.host = urlsplit(links[0]).netloc if links else ""
        self.host = self.host or "slack.com"
        for t in self.targets:
            if t.kind == "channel" and t.channel_id.startswith("#"):
                t.channel_id = self._find_channel(t.channel_id.removeprefix("#"))
            elif t.kind == "mentions":
                t.query = f"<@{self.self_uid}>"
        if any(t.kind == "broadcasts" for t in self.targets):
            self.my_channels = self._list_my_channels()

    def _find_channel(self, name: str) -> str:
        body, _ = payload_text(self._one(self._slack().call("slack_search_channels", query=name, limit=20)))
        current = ""
        for line in body.splitlines():
            if line.startswith("Name:"):
                current = line.split(":", 1)[1].strip().removeprefix("#")
            elif line.startswith("Permalink:") and current == name and "/archives/" in line:
                return line.split("/archives/", 1)[1].split(")", 1)[0].strip("/")
        raise WatchError(f"channel #{name} not found. Pass its ID or link instead")

    def _list_my_channels(self) -> set[str]:
        ids: set[str] = set()
        cursor = ""
        for _ in range(30):
            extra: dict[str, object] = {"cursor": cursor} if cursor else {}
            answer = self._one(self._slack().call("slack_list_user_channels", limit=200, **extra))
            body, pagination = payload_text(answer)
            ids |= {line.split("**ID:**", 1)[1].strip() for line in body.splitlines() if "**ID:**" in line}
            cursor = next_cursor(pagination)
            if not cursor:
                break
        return ids

    # --- Calls -------------------------------------------------------------------------------

    def _search_call(self, t: Target, keywords: list[str] | None = None, **extra: object) -> Call:
        # Search filters work in whole days. Ask from the day before, then filter by ts.
        since = max(ts_of(t.floor), time.time() - 86400 * 2)
        day = (datetime.fromtimestamp(since) - timedelta(days=1)).strftime("%Y-%m-%d")
        kwargs: dict[str, object] = {"filters": f"after:{day}", "sort": "timestamp", "sort_dir": "desc",
                                     "limit": 20, "include_context": False, "response_format": "detailed"}
        if keywords:
            kwargs["keywords"] = keywords
        return self._slack().call("slack_search_public_and_private", **(kwargs | extra))

    def _read_thread(self, channel_id: str, ts: str, oldest: str = "", page: str = "") -> Call:
        extra: dict[str, object] = {"oldest": oldest} if oldest else {}
        if page:
            extra["cursor"] = page
        return self._slack().call("slack_read_thread", channel_id=channel_id, message_ts=ts, limit=200, **extra)

    def _read_channel(self, channel_id: str, oldest: str = "", page: str = "") -> Call:
        extra: dict[str, object] = {"oldest": oldest} if oldest else {}
        if page:
            extra["cursor"] = page
        return self._slack().call("slack_read_channel", channel_id=channel_id, limit=100, **extra)

    def _primary_calls(self, t: Target) -> list[Call]:
        scan = self.config.channel_replies or self.config.edits
        match t.kind:
            case "thread":
                return [self._read_thread(t.channel_id, t.ts, oldest="" if self.config.edits else t.cursor)]
            case "channel":
                return [self._read_channel(t.channel_id, oldest=t.cursor)] + (
                    [self._read_channel(t.channel_id)] if scan else [])
            case "reactions":
                return [self._slack().call("slack_get_reactions", channel_id=t.channel_id, message_ts=t.ts)]
            case "dms":
                return [self._search_call(t, channel_types="im,mpim")]
            case "broadcasts":
                return [self._search_call(t, ["@here"]), self._search_call(t, ["@channel"])]
            case "mentions" | "search" | "group":
                return [self._search_call(t, [t.query])]
            case "my_threads":
                channels = sorted({s.channel_id for s in t.threads.values()})
                return [self._read_channel(c) for c in channels]
            case _:
                raise AssertionError(f"unknown target kind {t.kind}")

    def _pages(self, first: Answer, more: Callable[[str], Call]) -> list[Message]:
        messages, page = parse_messages(first)
        for _ in range(9):
            if not page:
                break
            extra, page = parse_messages(self._one(more(page)))
            messages += extra
        return messages

    # --- Poll --------------------------------------------------------------------------------

    def poll(self) -> list[Event]:
        """Read every target one time. Return new events. Raise WatchError when Slack keeps failing.

        After a rate limit, `backoff` holds the seconds to wait before the next poll.
        """
        self.backoff = 0.0
        self._discover_my_threads()
        plans = [(t, self._primary_calls(t)) for t in self.targets]
        answers = self._run([c for _, calls in plans for c in calls])
        events: list[Event] = []
        thread_reads: list[tuple[Target, str]] = []
        index = 0
        for t, calls in plans:
            got = answers[index : index + len(calls)]
            index += len(calls)
            failed = [a for a in got if isinstance(a, ToolFailed)]
            if failed:
                self._failed(t, failed[0])
                continue
            t.failures = t.rate_limits = 0
            ok = [a for a in got if not isinstance(a, ToolFailed)]
            events += self._handle(t, ok, thread_reads)
            t.polls += 1
        events += self._read_threads(thread_reads)
        return events

    @property
    def default_interval(self) -> float:
        """Seconds between polls when the caller does not choose: faster when no target uses Slack search."""
        return FAST_INTERVAL if all(t.kind in FAST_KINDS for t in self.targets) else DEFAULT_INTERVAL

    def _failed(self, t: Target, error: ToolFailed) -> None:
        reason = " ".join(str(error).split())[:300]
        if any(marker in reason.lower() for marker in RATE_LIMIT_MARKERS):
            # A rate limit means Slack works but wants fewer calls. Wait longer instead of stopping,
            # but stop when it never clears, so a blocked watcher does not look like a quiet Slack.
            t.rate_limits += 1
            self.backoff = max(self.backoff, min(RATE_LIMIT_MAX_WAIT, RATE_LIMIT_WAIT * t.rate_limits))
            limit = self.config.max_failures * 5
            log(f"{t.label}: rate limited ({t.rate_limits}/{limit}), next poll in {self.backoff:g}s")
            if t.rate_limits >= limit:
                raise WatchError(f"{t.label}: rate limited {limit} times in a row: {reason}")
            return
        t.failures += 1
        log(f"{t.label}: read failed ({t.failures}/{self.config.max_failures}): {reason}")
        if t.failures >= self.config.max_failures:
            raise WatchError(f"{t.label}: {self.config.max_failures} failed reads in a row: {reason}")

    def _handle(self, t: Target, answers: list[Answer], thread_reads: list[tuple[Target, str]]) -> list[Event]:
        match t.kind:
            case "thread":
                messages = self._pages(answers[0], lambda p: self._read_thread(
                    t.channel_id, t.ts, oldest="" if self.config.edits else t.cursor, page=p))
                events = self._diff(t, [m for m in messages if not m.is_parent], thread_ts=t.ts)
                if self.config.edits:
                    events += self._diff(t, [m for m in messages if m.is_parent], thread_ts=t.ts, edits_only=True)
                return events
            case "channel":
                fresh = self._pages(answers[0], lambda p: self._read_channel(t.channel_id, oldest=t.cursor, page=p))
                events = self._diff(t, fresh)
                if len(answers) > 1:
                    recent, _ = parse_messages(answers[1])
                    if self.config.edits:
                        events += self._diff(t, recent, edits_only=True)
                    if self.config.channel_replies:
                        thread_reads += self._scan(t, t.channel_id, recent, only=None)
                return events
            case "reactions":
                return self._reaction_events(t, answers[0])
            case "my_threads":
                for answer in answers:
                    recent, _ = parse_messages(answer)
                    if recent:
                        thread_reads += self._scan(t, recent[0].channel_id, recent, only=set(t.threads))
                return []
            case _:
                messages = [m for a in answers for m in parse_messages(a)[0]]
                if t.kind == "broadcasts":
                    messages = [m for m in messages if m.channel_id in self.my_channels
                                and any(tag in m.text for tag in BROADCAST_TAGS)]
                elif t.kind == "group":
                    messages = [m for m in messages if t.query.lower() in m.text.lower()]
                return self._diff(t, messages, advance=False)

    def _diff(self, t: Target, messages: list[Message], thread_ts: str = "", edits_only: bool = False,
              advance: bool = True) -> list[Event]:
        """Compare messages with what the target already saw."""
        events: list[Event] = []
        for m in sorted(messages, key=lambda m: ts_of(m.ts)):
            fp = fingerprint(m.text)
            known = t.seen.get(m.ts)
            if known is None:
                if edits_only or ts_of(m.ts) <= ts_of(t.floor) or (advance and ts_of(m.ts) <= ts_of(t.cursor)):
                    t.seen[m.ts] = fp  # Baseline for later edits.
                    continue
                t.seen[m.ts] = fp
                if self._keep(m.author, m.author_id, m.text):
                    events.append(self._event(t, m, "new", thread_ts or m.thread_ts))
            elif known != fp:
                t.seen[m.ts] = fp
                if self.config.edits and self._keep(m.author, m.author_id, m.text):
                    events.append(self._event(t, m, "edited", thread_ts or m.thread_ts, suffix=f":edit:{fp}"))
        for ts in list(t.seen)[:-MAX_SEEN]:
            del t.seen[ts]
        if advance and messages and not edits_only:
            t.cursor = max([t.cursor, *(m.ts for m in messages)], key=ts_of)
        return events

    def _scan(self, t: Target, channel_id: str, recent: list[Message], only: set[str] | None) -> list[tuple[Target, str]]:
        """Find threads whose reply marker changed in a channel read. Return the threads to read."""
        reads: list[tuple[Target, str]] = []
        present: set[str] = set()
        for m in recent:
            # Channel targets track threads with replies. --my-threads also tracks its own parents
            # without replies, so they are not read directly on every poll.
            if (only is None and m.reply_count == 0) or (only is not None and m.ts not in only):
                continue
            present.add(m.ts)
            marker = f"{m.reply_count}|{m.latest_reply}"
            state = t.threads.get(m.ts)
            first = state is None or not state.marker
            if state is None:
                state = t.threads[m.ts] = ThreadState(channel_id, m.channel, cursor=t.floor)
            if state.marker == marker:
                continue
            state.marker = marker
            latest = slack_time_epoch(m.latest_reply, self.tz)
            if m.reply_count and (not first or t.polls > 0 or latest >= ts_of(t.floor) - TZ_SLACK_SECONDS):
                reads.append((t, m.ts))
        if only is None:  # Channel targets keep only the threads that are still in the read window.
            for ts in [ts for ts in t.threads if ts not in present]:
                del t.threads[ts]
        return reads

    def _read_threads(self, reads: list[tuple[Target, str]]) -> list[Event]:
        # --my-threads threads whose parent was not in the newest 100 channel messages: read them directly,
        # newest first, on every 4th poll only. Limit: replies there can arrive up to 4 polls late.
        # Revisit if Slack adds a "threads I follow" read.
        for t in self.targets:
            if t.kind == "my_threads" and t.polls % 4 == 1:
                scanned = {ts for tt, ts in reads if tt is t}
                missing = sorted((ts for ts, s in t.threads.items() if not s.marker and ts not in scanned),
                                 key=ts_of, reverse=True)
                reads += [(t, ts) for ts in missing[: self.config.max_threads]]
        reads = reads[: self.config.max_threads * 2]
        answers = self._run([self._read_thread(t.threads[ts].channel_id, ts, oldest=t.threads[ts].cursor)
                             for t, ts in reads])
        events: list[Event] = []
        for (t, ts), answer in zip(reads, answers, strict=True):
            if isinstance(answer, ToolFailed):
                log(f"{t.label}: thread {ts} read failed: {answer}")
                continue
            state = t.threads[ts]
            replies = [m for m in parse_messages(answer)[0] if not m.is_parent]
            for m in replies:
                m.channel_id = m.channel_id or state.channel_id
                m.channel = m.channel or state.channel
            new = [m for m in replies if ts_of(m.ts) > ts_of(state.cursor) and m.ts not in t.seen]
            for m in new:
                t.seen[m.ts] = fingerprint(m.text)
                if self._keep(m.author, m.author_id, m.text):
                    events.append(self._event(t, m, "new", ts))
            if replies:
                state.cursor = max([state.cursor, *(m.ts for m in replies)], key=ts_of)
        return events

    def _discover_my_threads(self) -> None:
        """Every few minutes, search your own recent messages and add their threads."""
        for t in self.targets:
            if t.kind != "my_threads" or time.time() - t.discovered_at < DISCOVERY_SECONDS:
                continue
            day = (datetime.now() - timedelta(days=self.config.lookback_days)).strftime("%Y-%m-%d")
            found: list[Message] = []
            page = ""
            for _ in range(3):
                extra: dict[str, object] = {"cursor": page} if page else {}
                answer = self._run([self._slack().call(
                    "slack_search_public_and_private", filters=f"after:{day} from:<@{self.self_uid}>", limit=20,
                    sort="timestamp", sort_dir="desc", include_context=False, response_format="detailed", **extra,
                )])[0]
                if isinstance(answer, ToolFailed):
                    self._failed(t, answer)
                    return
                messages, page = parse_messages(answer)
                found += messages
                if not page:
                    break
            for m in found:
                thread_ts = m.thread_ts or m.ts
                if thread_ts not in t.threads and m.channel_id:
                    t.threads[thread_ts] = ThreadState(m.channel_id, m.channel, cursor=t.floor)
            t.discovered_at = time.time()
            log(f"my_threads: watching {len(t.threads)} thread(s) from the last {self.config.lookback_days:g} day(s)")

    # --- Events ------------------------------------------------------------------------------

    def _reaction_events(self, t: Target, answer: Answer) -> list[Event]:
        events: list[Event] = []
        baseline = t.polls == 0 and self.config.since is None
        for r in parse_reactions(answer):
            key = f"{r.emoji}|{r.user_id}"
            if key in t.reacted:
                continue
            t.reacted.add(key)
            if baseline or (self.config.emoji and r.emoji not in self.config.emoji):
                continue
            if not self._keep(r.user, r.user_id, ""):
                continue
            m = Message(ts=t.ts, author=r.user, author_id=r.user_id, channel_id=t.channel_id)
            events.append(self._event(t, m, "reaction", "", suffix=f":reaction:{key}", emoji=r.emoji))
        return events

    def _keep(self, author: str, author_id: str, text: str) -> bool:
        c = self.config
        if not c.include_self and author_id == self.self_uid:
            return False
        if not c.include_bots and author_id.startswith("B"):
            return False
        people = [p.lower() for p in c.from_people]
        if people and not any(p in (author.lower(), author_id.lower()) for p in people):
            return False
        return not c.contains or any(word.lower() in text.lower() for word in c.contains)

    def _event(self, t: Target, m: Message, change: Change, thread_ts: str, suffix: str = "",
               emoji: str = "") -> Event:
        channel_id = m.channel_id or t.channel_id
        channel = m.channel or t.label
        if self.self_name:
            channel = channel.replace(f"{self.self_name}, ", "").replace(f", {self.self_name}", "")
        link = m.permalink or f"https://{self.host}/archives/{channel_id}/p{m.ts.replace('.', '')}"
        if not m.permalink and thread_ts and thread_ts != m.ts:
            link += f"?thread_ts={thread_ts}&cid={channel_id}"
        return Event(
            event_id=f"slack:{channel_id}:{m.ts}{suffix}", change=change, kind=t.kind, target=t.label,
            channel=channel, channel_id=channel_id, ts=m.ts, thread_ts=thread_ts, author=m.author,
            author_id=m.author_id, is_bot=m.author_id.startswith("B"), time=m.time,
            text=m.text[: self.config.max_text], permalink=link, emoji=emoji,
        )

    # --- State -------------------------------------------------------------------------------

    def state(self) -> dict[str, object]:
        """Everything needed to resume without lost or repeated events."""
        return {t.label: {
            "floor": t.floor, "cursor": t.cursor, "seen": dict(list(t.seen.items())[-500:]),
            "reacted": sorted(t.reacted), "polls": t.polls,
            "threads": {ts: [s.channel_id, s.channel, s.marker, s.cursor]
                        for ts, s in sorted(t.threads.items(), key=lambda kv: ts_of(kv[0]))[-MAX_SAVED_THREADS:]},
        } for t in self.targets}

    def load_state(self, saved: dict[str, dict]) -> None:
        for t in self.targets:
            s = saved.get(t.label)
            if not s:
                continue
            t.floor, t.cursor = s.get("floor", t.floor), s.get("cursor", t.cursor)
            t.seen = dict(s.get("seen", {}))
            t.reacted = set(s.get("reacted", []))
            t.polls = int(s.get("polls", 0))
            t.threads = {ts: ThreadState(*v) for ts, v in s.get("threads", {}).items()}


def watch(config: Config, interval: float | None = None) -> Iterator[list[Event]]:
    """Yield each non-empty batch of events. Raise WatchError when Slack cannot be read.

    `interval` defaults to 5 seconds when no target uses Slack search, else 10 seconds.
    """
    with Watcher(config) as watcher:
        every = interval or watcher.default_interval
        while True:
            events = watcher.poll()
            if events:
                yield events
            time.sleep(max(every, watcher.backoff))
