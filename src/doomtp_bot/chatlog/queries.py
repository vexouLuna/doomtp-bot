"""Reads over the chat log that more than one caller needs (architecture §3.3).

The writer (`writer.py`) owns every write; this module owns the shared reads. Full-text search is here
because the API and the `logsearch` command ask the same question with different audiences: the API
answers an API key or an admin session and sees the whole record, deletions included; chat sees only
what is still visible in chat, so a search never brings back what moderators removed.
"""

from __future__ import annotations

import json
from typing import Any

from doomtp_bot.chatlog import events
from doomtp_bot.storage.db import Connection, fetch_all, fetch_one

MAX_QUERY_CHARS = 200

_SEARCH = (
    "SELECT m.message_id, m.user_login, m.text, m.sent_at, m.deleted_at, m.raw, m.raw_format"
    " FROM messages m"
    # websearch_to_tsquery takes whatever a person types: an odd query matches nothing instead of
    # raising (ADR-0014). 'simple', unaccented, as the generated tsv column is.
    " WHERE m.tsv @@ websearch_to_tsquery('simple', chatlog_unaccent(%s))"
    " AND m.channel_id = %s"
)
# In chat: nothing deleted, cleared by a timeout or ban, sent by the bot, or a command to it.
_VISIBLE = " AND m.deleted_at IS NULL AND m.cleared_at IS NULL AND NOT m.is_self AND NOT m.is_command"


async def search_messages(
    conn: Connection,
    channel_id: str,
    query: str,
    *,
    limit: int = 50,
    visible_only: bool = False,
    user_login: str | None = None,
) -> list[dict[str, Any]]:
    """The newest messages in `channel_id` matching `query`, newest first, optionally by one chatter."""
    sql = _SEARCH + (_VISIBLE if visible_only else "") + (" AND m.user_login = %s" if user_login else "")
    params: tuple[Any, ...] = (query[:MAX_QUERY_CHARS], channel_id)
    if user_login:
        params += (user_login.lower(),)
    rows = await fetch_all(conn, sql + " ORDER BY m.sent_at DESC LIMIT %s", (*params, limit))
    return [_found(row) for row in rows]


def _found(row: dict[str, Any]) -> dict[str, Any]:
    """A search hit, with the display name the chatter had when they sent it."""
    event = events.message(row.pop("raw_format"), row.pop("raw"))
    return row | {"display_name": event.get("chatter_user_name")}


async def latest_badges(conn: Connection, user_id: str) -> list[tuple[str, str | None]]:
    """(channel_id, badges JSON) of `user_id`'s newest logged message in each channel.

    Seeds the bot's badge cache at startup, so it knows where it is a VIP before it speaks (ADR-0019).
    """
    sql = (
        "SELECT DISTINCT ON (channel_id) channel_id, raw, raw_format FROM messages"
        " WHERE user_id = %s ORDER BY channel_id, sent_at DESC"
    )
    rows = await fetch_all(conn, sql, (user_id,))
    return [
        (row["channel_id"], json.dumps(events.message(row["raw_format"], row["raw"]).get("badges") or []))
        for row in rows
    ]


async def badges_since(conn: Connection, channel_id: str, user_id: str, since_ms: int) -> frozenset[str] | None:
    """The badge set ids on what `user_id` last said here after `since_ms`, or None if they said nothing."""
    row = await fetch_one(
        conn,
        "SELECT raw, raw_format FROM messages WHERE channel_id = %s AND user_id = %s AND sent_at > %s"
        " ORDER BY sent_at DESC LIMIT 1",
        (channel_id, user_id, since_ms),
    )
    if row is None:
        return None
    badges = events.message(row["raw_format"], row["raw"]).get("badges") or []
    return frozenset(str(b["set_id"]) for b in badges)
