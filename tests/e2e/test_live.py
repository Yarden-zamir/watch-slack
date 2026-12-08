"""Live end-to-end tests: real Slack, real messages to your own DM, the real watch-slack command.

Run them with:
    WATCH_SLACK_E2E=1 uv run pytest tests/e2e -v -s

Each test starts watch-slack, posts to your self-DM through the same Slack connection, and checks
what the command prints. Messages start with a robot emoji and a random tag, so they are easy to find.

Environment:
    WATCH_SLACK_E2E=1            turn the tests on
    WATCH_SLACK_E2E_BIN          command to test, for example a Homebrew install (default: python -m watch_slack)
    WATCH_SLACK_E2E_CONFIG_DIR   Claude Code folder with Slack (default: auto-detect)
"""

import hashlib
import hmac
import http.server
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import IO

import pytest
from claude_mcp_call import Session

from watch_slack.parse import parse_profile
from watch_slack.watcher import find_config_dir

if os.environ.get("WATCH_SLACK_E2E") != "1":
    pytest.skip("live Slack tests: set WATCH_SLACK_E2E=1", allow_module_level=True)

SERVER = "plugin:slack:slack"
CONFIG_DIR = os.environ.get("WATCH_SLACK_E2E_CONFIG_DIR") or find_config_dir(SERVER)
COMMAND = shlex.split(os.environ.get("WATCH_SLACK_E2E_BIN", "")) or [sys.executable, "-m", "watch_slack"]
WAIT_SECONDS = 120


class Slack:
    """Post to your own DM through Claude Code, like a person would."""

    def __init__(self, mcp: Session):
        self.slack = mcp.server(SERVER)
        self.user_id = parse_profile(self.slack.slack_read_user_profile(response_format="detailed"))["User ID"]
        self.channel = ""

    def send(self, text: str, thread_ts: str = "") -> str:
        extra = {"thread_ts": thread_ts} if thread_ts else {}
        sent = json.loads(self.slack.slack_send_message(
            channel_id=self.channel or self.user_id, message=f"🤖 watch-slack e2e test: {text}", **extra))
        self.channel = sent["message_context"]["channel_id"]
        return sent["message_context"]["message_ts"]

    def react(self, ts: str, emoji: str) -> None:
        self.slack.slack_add_reaction(channel_id=self.channel, message_ts=ts, emoji=emoji)


class Run:
    """One watch-slack process. Collects stderr lines so a test can wait for a log line."""

    def __init__(self, args: list[str], env: dict[str, str]):
        self.started = time.monotonic()
        self.proc = subprocess.Popen([*COMMAND, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, env=env)
        self.log: list[str] = []
        self.out: list[str] = []
        threading.Thread(target=self._pump, args=(self.proc.stderr, self.log), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.proc.stdout, self.out), daemon=True).start()

    @staticmethod
    def _pump(stream: IO[str], sink: list[str]) -> None:
        sink.extend(stream)  # Reads line by line until the process closes the pipe.

    def wait_log(self, text: str, seconds: float = 90) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(text in line for line in self.log):
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.2)
        raise AssertionError(f"no log line with {text!r}. Log:\n{''.join(self.log)}")

    def finish(self, seconds: float = WAIT_SECONDS) -> tuple[int, dict]:
        code = self.proc.wait(timeout=seconds)
        time.sleep(0.2)
        out = "".join(self.out)
        return code, json.loads(out) if out.strip() else {}

    def stop(self) -> int:
        self.proc.send_signal(signal.SIGINT)
        return self.proc.wait(timeout=30)


@pytest.fixture(scope="module")
def slack() -> Iterator[Slack]:
    with Session(deny=["claude.ai Slack"], config_dir=CONFIG_DIR, timeout=90) as mcp:
        live = Slack(mcp)
        live.send(f"run started ({' '.join(COMMAND)})")  # Also finds the self-DM channel id.
        yield live


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    # Ignore the user's own config file, so its defaults do not change the tests.
    return os.environ | {"WATCH_SLACK_CONFIG": str(tmp_path / "no-config.json"),
                         "XDG_STATE_HOME": str(tmp_path / "state")}


def tag() -> str:
    return f"wse2e-{uuid.uuid4().hex[:8]}"


def connection() -> list[str]:
    return ["--config-dir", CONFIG_DIR] if CONFIG_DIR else []


def report(name: str, sent_at: float, run: Run) -> None:
    print(f"\n{name}: woke {time.monotonic() - sent_at:.1f}s after the send "
          f"(process ran {time.monotonic() - run.started:.1f}s)")


def test_dm_wakes_the_waiter(slack: Slack, env: dict[str, str]) -> None:
    t = tag()
    run = Run(["--dms", "--include-self", "--contains", t, "--json", "--timeout", "3m", *connection()], env)
    run.wait_log("watching")
    sent_at = time.monotonic()
    slack.send(f"{t} a DM to myself")
    code, batch = run.finish()
    report("dm", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = batch["events"]
    assert (event["kind"], event["change"], event["author_id"]) == ("dms", "new", slack.user_id)
    assert t in event["text"] and event["permalink"].startswith("https://")


def test_thread_reply_wakes_the_waiter(slack: Slack, env: dict[str, str]) -> None:
    t = tag()
    parent = slack.send(f"{t} a question in a thread")
    run = Run(["--thread", f"{slack.channel}:{parent}", "--include-self", "--json", *connection()], env)
    run.wait_log("watching")
    sent_at = time.monotonic()
    reply = slack.send(f"{t} the answer", thread_ts=parent)
    code, batch = run.finish()
    report("thread", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = batch["events"]
    assert (event["ts"], event["thread_ts"], event["kind"]) == (reply, parent, "thread")


def test_only_the_chosen_emoji_wakes_the_waiter(slack: Slack, env: dict[str, str]) -> None:
    t = tag()
    message = slack.send(f"{t} please approve with a check mark")
    run = Run(["--reactions", f"{slack.channel}:{message}", "--emoji", "white_check_mark", "--include-self",
               "--json", *connection()], env)
    run.wait_log("watching")
    time.sleep(6)  # One poll first: reactions that exist at the start are the baseline.
    slack.react(message, "eyes")
    time.sleep(8)
    assert run.proc.poll() is None, "the eyes reaction must not fire"
    sent_at = time.monotonic()
    slack.react(message, "white_check_mark")
    code, batch = run.finish()
    report("reaction", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = batch["events"]
    assert (event["change"], event["emoji"], event["author_id"]) == ("reaction", "white_check_mark", slack.user_id)


def test_channel_watch_sees_a_reply_inside_one_of_its_threads(slack: Slack, env: dict[str, str]) -> None:
    t = tag()
    parent = slack.send(f"{t} an older message that gets a reply later")
    run = Run(["--channel", slack.channel, "--include-self", "--contains", f"{t} reply", "--json",
               *connection()], env)
    run.wait_log("watching")
    time.sleep(6)
    sent_at = time.monotonic()
    reply = slack.send(f"{t} reply in the thread", thread_ts=parent)
    code, batch = run.finish()
    report("channel thread reply", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = batch["events"]
    assert (event["kind"], event["ts"], event["thread_ts"]) == ("channel", reply, parent)


def test_named_follow_watch_runs_actions_once_and_resumes(slack: Slack, env: dict[str, str], tmp_path: Path) -> None:
    t = tag()
    posts: list[tuple[dict[str, str], bytes]] = []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            posts.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    exec_out = tmp_path / "exec.jsonl"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "defaults": {"include-self": True, **({"config-dir": CONFIG_DIR} if CONFIG_DIR else {})},
        "watches": {"e2e": {
            "channel": slack.channel, "contains": t, "follow": True, "json": True, "cooldown": 0,
            "exec": f"cat >> {exec_out}", "webhook": f"http://127.0.0.1:{server.server_port}/hook",
            "webhook-secret": "e2e-secret",
        }},
    }))
    try:
        run = Run(["--config", str(config), "e2e"], env)
        run.wait_log("e2e: watching")
        sent_at = time.monotonic()
        sent = slack.send(f"{t} for the named watch")
        run.wait_log("exec exited 0", seconds=WAIT_SECONDS)
        report("named follow watch", sent_at, run)
        run.stop()
        lines = exec_out.read_text().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["events"][0]["ts"] == sent
        (headers, body), = posts
        assert headers["X-Watch-Signature"] == "sha256=" + hmac.new(b"e2e-secret", body, hashlib.sha256).hexdigest()
        assert (tmp_path / "state" / "watch-slack" / "e2e.json").exists()

        again = Run(["--config", str(config), "e2e"], env)
        again.wait_log("e2e: watching")
        time.sleep(12)  # Two polls: the saved state must stop a repeat.
        again.stop()
        assert len(exec_out.read_text().splitlines()) == 1 and len(posts) == 1
    finally:
        server.shutdown()


def test_unreadable_target_exits_1(env: dict[str, str]) -> None:
    run = Run(["--thread", "C0000000000:1700000000.000001", "--max-failures", "2", "--interval", "1",
               *connection()], env)
    code, _ = run.finish(seconds=90)
    assert code == 1
    assert any("failed reads in a row" in line for line in run.log)


def test_timeout_exits_3(slack: Slack, env: dict[str, str]) -> None:
    message = slack.send(f"{tag()} nobody replies to this one")
    run = Run(["--thread", f"{slack.channel}:{message}", "--timeout", "8", *connection()], env)
    code, _ = run.finish(seconds=60)
    assert code == 3


def test_a_local_watch_slack_py_does_not_replace_the_command(tmp_path: Path, env: dict[str, str]) -> None:
    (tmp_path / "watch_slack.py").write_text("raise SystemExit('the local file ran')\n")
    done = subprocess.run([*COMMAND, "--help"], cwd=tmp_path, capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 0 and "--config" in done.stdout, done.stderr
