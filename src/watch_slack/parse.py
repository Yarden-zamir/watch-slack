"""Parse the text that the Slack MCP server returns, and parse command-line values.

The Slack MCP server answers in Markdown-like text, not JSON records. These parsers read the
three message layouts (channel read, thread read, search) and the reaction layout.
"""

import json
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo


@dataclass(slots=True)
class Message:
    ts: str
    author: str = ""
    author_id: str = ""
    time: str = ""
    text: str = ""
    channel: str = ""
    channel_id: str = ""
    permalink: str = ""
    thread_ts: str = ""
    is_parent: bool = False
    reply_count: int = 0
    latest_reply: str = ""  # Slack local time text of the newest reply, for example "2026-12-04 23:36:42 IST".


@dataclass(slots=True)
class Reaction:
    emoji: str
    user: str
    user_id: str


def payload_text(raw: str) -> tuple[str, str]:
    """Return (body, pagination_info) from a Slack MCP answer."""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw, ""
    if not isinstance(parsed, dict):
        return raw, ""
    for key in ("messages", "results", "result"):
        if isinstance(parsed.get(key), str):
            return parsed[key], str(parsed.get("pagination_info") or "")
    return raw, ""


def next_cursor(pagination: str) -> str:
    """Read the cursor from 'use cursor: `X`' or 'use cursor `X`'. Empty when there is no next page."""
    if "cursor" not in pagination or "`" not in pagination:
        return ""
    return pagination.split("`", 2)[1]


def split_person(value: str) -> tuple[str, str]:
    """'Name <mail> (ID: U1)' or 'Name (B1)' -> ('Name', 'U1')."""
    value = value.strip()
    person_id = ""
    if value.endswith(")") and "(" in value:
        person_id = value[value.rfind("(") + 1 : -1].removeprefix("ID:").strip()
    name = value.split(" <", 1)[0].split(" (", 1)[0].strip()
    return name, person_id


BLOCK_STARTS = ("=== Message from ", "--- Reply ", "### Result ", "=== THREAD PARENT")


def parse_messages(raw: str) -> tuple[list[Message], str]:
    """Parse a read_channel, read_thread or search answer. Return (messages, next page cursor)."""
    body, pagination = payload_text(raw)
    default_channel, default_channel_id = "", ""
    messages: list[Message] = []
    current: Message | None = None
    text_lines: list[str] = []

    def close() -> None:
        if current is not None and current.ts:
            current.text = "\n".join(text_lines).strip()
            messages.append(current)

    for line in body.splitlines():
        if line.startswith(BLOCK_STARTS):
            close()
            current, text_lines = Message(ts="", channel=default_channel, channel_id=default_channel_id), []
            current.is_parent = line.startswith("=== THREAD PARENT")
            if line.startswith("=== Message from "):
                header = line.removeprefix("=== Message from ").rstrip("= ").strip()
                who, _, when = header.rpartition(" at ")
                current.author, current.author_id = split_person(who)
                current.time = when.strip()
            continue
        if current is None:
            if line.startswith("Channel:"):
                default_channel, default_channel_id = split_person(line.split(":", 1)[1])
            continue
        if line.startswith("> ") or line == ">":
            content = line[2:]
            if content.startswith("Thread: ") and " repl" in content:
                current.reply_count = int(content.removeprefix("Thread: ").split(" ", 1)[0] or 0)
                if "(latest: " in content:
                    current.latest_reply = content.split("(latest: ", 1)[1].rstrip(")")
            elif not content.startswith("Reactions: "):
                text_lines.append(content)
        elif line.startswith("From:"):
            current.author, current.author_id = split_person(line.split(":", 1)[1])
        elif line.startswith("Time:"):
            current.time = line.split(":", 1)[1].strip()
        elif line.startswith(("Message TS:", "Message_ts:")):
            current.ts = line.split(":", 1)[1].strip()
        elif line.startswith("Channel:"):
            current.channel, current.channel_id = split_person(line.split(":", 1)[1])
        elif line.startswith("Participants:") and current.channel.endswith("DM"):
            names = [split_person(p)[0] for p in line.split(":", 1)[1].split("),")]
            current.channel = f"{current.channel}: {', '.join(n for n in names if n)}"
        elif line.startswith("Permalink:") and "](" in line:
            current.permalink = line.split("](", 1)[1].rsplit(")", 1)[0]
            current.thread_ts = parse_qs(urlsplit(current.permalink).query).get("thread_ts", [""])[0]
    close()
    return messages, next_cursor(pagination)


def parse_reactions(raw: str) -> list[Reaction]:
    """Parse ':+1: × 2 — alice (U1), bob (U2)' lines into one Reaction per user."""
    body, _ = payload_text(raw)
    reactions: list[Reaction] = []
    for line in body.splitlines():
        if not line.startswith(":") or " — " not in line:
            continue
        emoji = line[1:].split(":", 1)[0]
        for person in line.split(" — ", 1)[1].split("),"):
            user, user_id = split_person(person if person.endswith(")") else person + ")")
            if user_id:
                reactions.append(Reaction(emoji, user, user_id))
    return reactions


def parse_profile(raw: str) -> dict[str, str]:
    """'User ID: U1' lines -> {'User ID': 'U1', ...}."""
    body, _ = payload_text(raw)
    return {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in body.splitlines()) if v}


def ts_of(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        return 0.0


def slack_time_epoch(value: str, tz: ZoneInfo | None) -> float:
    """'2026-12-04 23:36:42 IST' in the user's Slack time zone -> epoch seconds. 0 when unreadable.

    The zone abbreviation is not used: abbreviations are ambiguous. Callers allow one hour of slack.
    """
    try:
        local = datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0.0
    return local.replace(tzinfo=tz).timestamp() if tz else local.astimezone().timestamp()


def parse_slack_url(url: str) -> tuple[str, str, str]:
    """Message or channel link -> (host, channel_id, message_ts). message_ts is the thread ts when present."""
    parts = urlsplit(url)
    path = [p for p in parts.path.split("/") if p]
    if "archives" not in path or path.index("archives") + 1 >= len(path):
        raise ValueError(f"not a Slack archives link: {url}")
    i = path.index("archives")
    channel_id = path[i + 1]
    message_ts = parse_qs(parts.query).get("thread_ts", [""])[0]
    if not message_ts and len(path) > i + 2 and path[i + 2].startswith("p"):
        digits = path[i + 2][1:]
        message_ts = f"{digits[:-6]}.{digits[-6:]}"
    return parts.netloc, channel_id, message_ts


def parse_message_ref(value: str) -> tuple[str, str, str]:
    """A message link or 'CHANNEL:TS' -> (host, channel_id, ts)."""
    if value.startswith("http"):
        host, channel_id, ts = parse_slack_url(value)
    else:
        host, (channel_id, _, ts) = "", value.partition(":")
    if not channel_id or not ts:
        raise ValueError(f"need a message link or CHANNEL:TS, got {value!r}")
    return host, channel_id, ts


def reaction_message_ts(value: str) -> tuple[str, str, str]:
    """Like parse_message_ref, but a reply link points at the reply itself, not its thread."""
    if not value.startswith("http"):
        return parse_message_ref(value)
    parts = urlsplit(value)
    segment = [p for p in parts.path.split("/") if p][-1]
    host, channel_id, _ = parse_slack_url(value)
    if not segment.startswith("p"):
        raise ValueError(f"need a message link, got {value!r}")
    digits = segment[1:]
    return host, channel_id, f"{digits[:-6]}.{digits[-6:]}"


UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> float:
    """'90' (seconds), '90m', '2h', '3d' -> seconds."""
    if value[:-1].isdigit() and value[-1] in UNITS:
        return int(value[:-1]) * UNITS[value[-1]]
    return float(value)


def parse_since(value: str) -> float:
    """'90m', '2h', '3d', a Slack ts, or an ISO date/time -> epoch seconds."""
    if value[-1:] in UNITS and value[:-1].isdigit():
        return time.time() - parse_duration(value)
    if value.replace(".", "", 1).isdigit():
        return float(value)
    return datetime.fromisoformat(value).astimezone().timestamp()
