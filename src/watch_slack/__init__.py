"""Watch Slack with no model calls, through the Slack connection that Claude Code already has."""

from watch_slack.cli import main
from watch_slack.watcher import Config, Event, Watcher, WatchError, watch

__all__ = ["Config", "Event", "WatchError", "Watcher", "main", "watch"]
