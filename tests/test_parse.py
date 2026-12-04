"""Contract tests for the Slack MCP text layouts. Fixture text copies the real layouts with made-up data."""

import json

import pytest

from watch_slack.parse import (
    next_cursor,
    parse_message_ref,
    parse_messages,
    parse_reactions,
    reaction_message_ts,
)

CHANNEL_READ = json.dumps({
    "messages": (
        "Channel: #ops (C111)\n\n"
        "=== Message from Ann Lee <ann@example.com> (U1) at 2026-12-04 10:00:00 IST === \n"
        "Message TS: 1796366540.000100\n"
        "> deploy is red\n"
        "> second line\n"
        "> Thread: 2 replies (latest: 2026-12-04 10:05:00 IST)\n"
        "> Reactions: eyes (1)\n\n"
        "=== Message from Status Bot (B9) at 2026-12-04 09:00:00 IST === \n"
        "Message TS: 1796362940.000200\n"
        "> all green\n"
    ),
    "pagination_info": "There are more messages available. To view the next page, use cursor: `abc=`\n",
})

THREAD_READ = json.dumps({
    "messages": (
        "=== THREAD PARENT MESSAGE ===\nFrom: Ann Lee <ann@example.com> (U1)\nTime: 2026-12-04 10:00:00 IST\n"
        "Message TS: 1796366540.000100\n> deploy is red\n\n=== THREAD REPLIES (1 total) ===\n\n"
        "--- Reply 1 of 1 ---\nFrom: Bo Park <bo@example.com> (U2)\nTime: 2026-12-04 10:05:00 IST\n"
        "Message TS: 1796366840.000300\n> looking\n"
    ),
})

SEARCH = json.dumps({
    "results": (
        "# Search Results for: \n\n## Messages (1 results)\n### Result 1 of 1\n"
        "Channel: Group DM (ID: G5)\nParticipants: Ann Lee (ID: U1), Me Myself (ID: U0)\n"
        "From: Ann Lee <ann@example.com> (ID: U1) \nTime: 2026-12-04 10:00:00 IST\n"
        "Message_ts: 1796366540.000100\n"
        "Permalink: [link](https://acme.slack.com/archives/G5/p1796366540000100?thread_ts=1796360000.000001&cid=G5)\n"
        "Text: \n> hi <@U0|Me>\n\n---\n\n"
    ),
    "pagination_info": "For the next page of results use cursor `Q1VS`\n",
})


def test_channel_read() -> None:
    messages, cursor = parse_messages(CHANNEL_READ)
    assert cursor == "abc="
    first, bot = messages
    assert (first.ts, first.author, first.author_id, first.channel_id) == ("1796366540.000100", "Ann Lee", "U1", "C111")
    assert first.text == "deploy is red\nsecond line"
    assert (first.reply_count, first.latest_reply) == (2, "2026-12-04 10:05:00 IST")
    assert (bot.author, bot.author_id, bot.reply_count) == ("Status Bot", "B9", 0)


def test_thread_read() -> None:
    parent, reply = parse_messages(THREAD_READ)[0]
    assert parent.is_parent and not reply.is_parent
    assert (reply.ts, reply.author_id, reply.text) == ("1796366840.000300", "U2", "looking")


def test_search() -> None:
    messages, cursor = parse_messages(SEARCH)
    assert cursor == "Q1VS"
    (m,) = messages
    assert (m.channel_id, m.author_id, m.thread_ts) == ("G5", "U1", "1796360000.000001")
    assert m.channel == "Group DM: Ann Lee, Me Myself"


def test_reactions() -> None:
    raw = json.dumps({"result": "Reactions on message:\n\n:+1: × 2 — ann (U1), bo (U2)\n:eyes: × 1 — bo (U2)"})
    got = [(r.emoji, r.user_id) for r in parse_reactions(raw)]
    assert got == [("+1", "U1"), ("+1", "U2"), ("eyes", "U2")]
    assert parse_reactions(json.dumps({"result": "No reactions found on this message."})) == []


def test_links() -> None:
    reply = "https://acme.slack.com/archives/C1/p1796366840000300?thread_ts=1796366540.000100&cid=C1"
    assert parse_message_ref(reply) == ("acme.slack.com", "C1", "1796366540.000100")  # The whole thread.
    assert reaction_message_ts(reply) == ("acme.slack.com", "C1", "1796366840.000300")  # The reply itself.
    assert parse_message_ref("C1:1796366540.000100") == ("", "C1", "1796366540.000100")
    with pytest.raises(ValueError):
        parse_message_ref("C1")


def test_no_cursor() -> None:
    assert next_cursor("There are no more messages available.\n") == ""
