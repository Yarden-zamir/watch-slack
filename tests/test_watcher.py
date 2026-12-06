"""Behavior of the watcher engine against a fake Slack session: what fires, what does not, when it stops."""

import json
from collections.abc import Callable
from typing import Self

import pytest
from claude_mcp_call import Answer, Call, ToolFailed

from watch_slack.watcher import Config, Watcher, WatchError

SINCE = 1796366000.0
PROFILE = json.dumps({"result": "User ID: U0\nReal Name: Me Myself\nTimezone: UTC\n"})

type Responder = Callable[[Call], str | ToolFailed]


class FakeServer:
    def __init__(self, name: str):
        self.name = name

    def call(self, tool: str, /, **kwargs: object) -> Call:
        return Call(self.name, tool, kwargs)

    def tools(self) -> list[str]:
        return ["slack_read_channel"]


class FakeSession:
    def __init__(self, responder: Responder):
        self.responder = responder
        self.calls: list[Call] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def server(self, name: str) -> FakeServer:
        return FakeServer(name)

    def call_each(self, calls: list[Call]) -> list[Answer | ToolFailed]:
        self.calls += calls
        out: list[Answer | ToolFailed] = []
        for c in calls:
            answer = PROFILE if c.tool == "slack_read_user_profile" else self.responder(c)
            out.append(answer if isinstance(answer, ToolFailed) else Answer(answer))
        return out


def thread(*replies: tuple[str, str, str]) -> str:
    body = "=== THREAD PARENT MESSAGE ===\nFrom: Ann (U1)\nMessage TS: 1796360000.000001\n> question\n\n"
    for ts, user, text in replies:
        body += f"--- Reply ---\nFrom: Person ({user})\nTime: t\nMessage TS: {ts}\n> {text}\n\n"
    return json.dumps({"messages": body})


def make(config: Config, responder: Responder) -> Watcher:
    config.since = SINCE if config.since is None else config.since
    config.slack_host = "acme.slack.com"
    session = FakeSession(responder)
    watcher = Watcher(config, session_factory=lambda: session)
    watcher.resolve()
    return watcher


def test_thread_fires_once_per_new_reply_and_skips_own_and_old() -> None:
    replies = [("1796365000.000001", "U2", "before the start")]
    w = make(Config(threads=["C1:1796360000.000001"]), lambda c: thread(*replies))
    assert w.poll() == []
    replies += [("1796367000.000001", "U0", "my own reply"), ("1796367001.000001", "U2", "answer")]
    events = w.poll()
    assert [(e.change, e.text, e.thread_ts) for e in events] == [("new", "answer", "1796360000.000001")]
    assert events[0].permalink.startswith("https://acme.slack.com/archives/C1/p1796367001000001?thread_ts=")
    assert w.poll() == []


def test_edits_fire_only_with_edits_on() -> None:
    replies = [("1796367001.000001", "U2", "v1")]
    w = make(Config(threads=["C1:1796360000.000001"], edits=True), lambda c: thread(*replies))
    assert [e.change for e in w.poll()] == ["new"]
    replies[0] = ("1796367001.000001", "U2", "v2")
    assert [(e.change, e.text) for e in w.poll()] == [("edited", "v2")]


def test_stops_after_repeated_failures() -> None:
    def fail(c: Call) -> ToolFailed:
        return ToolFailed(c, "invalid_auth")

    w = make(Config(threads=["C1:1796360000.000001"], max_failures=3), fail)
    assert w.poll() == [] and w.poll() == []
    with pytest.raises(WatchError, match="invalid_auth"):
        w.poll()


def test_channel_reads_threads_whose_reply_marker_changed() -> None:
    marker = ["1 replies (latest: 2026-12-04 05:00:00 UTC)"]
    replies = [("1796365000.000001", "U2", "old")]

    def respond(c: Call) -> str:
        if c.tool == "slack_read_thread":
            return thread(*replies)
        if c.input.get("oldest"):  # New top-level messages: none.
            return json.dumps({"messages": "Channel: #ops (C1)\n"})
        return json.dumps({"messages": "Channel: #ops (C1)\n\n=== Message from Ann (U1) at t === \n"
                                       f"Message TS: 1796360000.000001\n> question\n> Thread: {marker[0]}\n"})

    w = make(Config(channels=["C1"], since=1796366000.0), respond)
    assert w.poll() == []  # Latest reply is before the start, so the thread is not read.
    marker[0] = "2 replies (latest: 2026-12-04 11:00:00 UTC)"
    replies.append(("1796367001.000001", "U3", "new reply"))
    events = w.poll()
    assert [(e.kind, e.text, e.thread_ts) for e in events] == [("channel", "new reply", "1796360000.000001")]
    assert w.poll() == []


def test_reactions_baseline_then_filtered_new_ones() -> None:
    lines = [":eyes: × 1 — bo (U2)"]

    def respond(c: Call) -> str:
        return json.dumps({"result": "Reactions on message:\n\n" + "\n".join(lines)})

    w = make(Config(reactions=["C1:1796360000.000001"], emoji=["white_check_mark"]), respond)
    w.config.since = None  # No --since: reactions that exist at start are the baseline.
    assert w.poll() == []
    lines += [":eyes: × 2 — bo (U2), cy (U3)", ":white_check_mark: × 2 — me (U0), bo (U2)"]
    events = w.poll()
    assert [(e.change, e.emoji, e.author_id) for e in events] == [("reaction", "white_check_mark", "U2")]


def test_state_round_trip_prevents_repeats() -> None:
    replies = [("1796367001.000001", "U2", "answer")]
    w = make(Config(threads=["C1:1796360000.000001"]), lambda c: thread(*replies))
    assert len(w.poll()) == 1
    again = make(Config(threads=["C1:1796360000.000001"]), lambda c: thread(*replies))
    again.load_state(json.loads(json.dumps(w.state())))
    assert again.poll() == []


def test_rate_limits_back_off_instead_of_stopping() -> None:
    def limited(c: Call) -> ToolFailed:
        return ToolFailed(c, "execution_failed: ratelimited")

    w = make(Config(dms=True, max_failures=1), limited)
    assert w.poll() == [] and w.backoff == 60
    assert w.poll() == [] and w.backoff == 120
    with pytest.raises(WatchError, match="rate limited 5 times"):
        for _ in range(3):
            w.poll()


def test_default_interval_is_faster_without_search() -> None:
    no_search = make(Config(threads=["C1:1796360000.000001"], reactions=["C1:1796360000.000001"]), lambda c: "")
    with_search = make(Config(threads=["C1:1796360000.000001"], dms=True), lambda c: "")
    assert (no_search.default_interval, with_search.default_interval) == (5, 10)
