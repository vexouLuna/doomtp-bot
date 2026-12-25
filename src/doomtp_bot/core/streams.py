"""Who is live, by polling Helix (ADR-0007, architecture §10).

EventSub's `stream.online` costs nothing only with a broadcaster token, which the basic tier doesn't
have. So the bot asks Helix `Get Streams` for every joined channel at once, every minute, and turns the
differences into `StreamStatusChanged` events. That is one request per minute no matter how many
channels are joined, and it works in a channel where nobody authorized anything.

Live state is memory-only on purpose: it is stale the moment the process stops, and the first poll
after a restart rebuilds it. What outlives a restart is which stream each channel was last announced
with (`stream_announced`, by Helix's `started_at`), so a restart mid-stream doesn't go live again, and
every stream's start and end (`streams` in the chat log, ADR-0041), which the log shows.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import structlog

from doomtp_bot.clock import now_ms
from doomtp_bot.core.events import StreamStatusChanged
from doomtp_bot.storage.db import Connection, fetch_all, transaction

log = structlog.get_logger(__name__)

INTERVAL_S = 60.0
BATCH = 100  # Helix `Get Streams` takes up to 100 user_ids per request


class LiveSource(Protocol):
    async def fetch_live(self, channel_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Live channels among these ids, as id → {title, game, viewers, started_at}. Raises on failure."""
        ...


class JoinedChannels(Protocol):
    def active_channels(self) -> list[Any]: ...


@dataclass
class StreamStatus:
    """The live set, shared with anything that cares (timers, triggers, the API)."""

    streams: dict[str, dict[str, Any]] = field(default_factory=dict)

    def is_live(self, channel_id: str) -> bool:
        return channel_id in self.streams

    def info(self, channel_id: str) -> dict[str, Any]:
        return dict(self.streams.get(channel_id, {}))


def live_fields(status: StreamStatus | None, channel_id: str) -> dict[str, Any]:
    """The live part of a `ChannelInfo`, as keywords for `PolicyService.channel_info`. Empty when offline."""
    stream = status.streams.get(channel_id) if status is not None else None
    if stream is None:
        return {}
    started = stream.get("started_at")
    return {
        "live": True,
        "title": stream.get("title") or "",
        "game": stream.get("game") or "",
        "viewers": int(stream.get("viewers") or 0),
        "started_at": datetime.fromisoformat(started).timestamp() if started else None,
    }


class StreamHistory:
    """`streams` in the chat log: when each stream started and ended (ADR-0041)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    async def record(self, live: dict[str, dict[str, Any]], wanted: Sequence[str], at: int) -> None:
        """One poll's answer: `live` of the `wanted` channels at `at`. A stream no longer live ended when it was
        last seen, which also holds for one that ended while the bot was down. One that comes back reopens."""
        rows = [
            (channel_id, int(datetime.fromisoformat(info["started_at"]).timestamp() * 1000))
            for channel_id, info in live.items()
            if info.get("started_at")
        ]
        channels, starts = [r[0] for r in rows], [r[1] for r in rows]
        async with transaction(self.conn):
            await self.conn.execute(
                "UPDATE streams s SET ended_at = GREATEST(s.started_at, s.seen_at)"
                " WHERE s.ended_at IS NULL AND s.channel_id = ANY(%s) AND NOT EXISTS ("
                "SELECT 1 FROM unnest(%s::text[], %s::bigint[]) AS l(channel_id, started_at)"
                " WHERE l.channel_id = s.channel_id AND l.started_at = s.started_at)",
                (list(wanted), channels, starts),
            )
            await self.conn.execute(
                "INSERT INTO streams (channel_id, started_at, seen_at)"
                " SELECT l.channel_id, l.started_at, %s::bigint FROM unnest(%s::text[], %s::bigint[])"
                " AS l(channel_id, started_at)"
                " ON CONFLICT (channel_id, started_at) DO UPDATE SET seen_at = excluded.seen_at, ended_at = NULL",
                (at, channels, starts),
            )


class StreamPoller:
    """One task that asks Helix who is live and reports the changes."""

    def __init__(
        self,
        *,
        source: LiveSource,
        channels: JoinedChannels,
        status: StreamStatus,
        sink: Callable[[StreamStatusChanged], Awaitable[None]] | None = None,
        interval_s: float = INTERVAL_S,
        conn: Connection | None = None,
        history: StreamHistory | None = None,
    ) -> None:
        self.source = source
        self.history = history
        self.conn = conn  # where announced streams are kept; None keeps them in memory only
        self.channels = channels
        self.status = status
        self.sink = sink
        self.interval_s = interval_s
        self.last_error: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._announced: dict[str, str] | None = None  # channel id -> `started_at` of the stream announced

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="stream-poller")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.poll()
            except Exception:  # one bad poll must not end the loop
                log.exception("streams.poll_failed")
            await asyncio.sleep(self.interval_s)

    async def poll(self) -> list[StreamStatusChanged]:
        """One sweep. Returns the changes, which is what makes this testable without sleeping."""
        wanted = [c.channel_id for c in self.channels.active_channels()]
        if not wanted:
            self.status.streams.clear()
            return []
        found: dict[str, dict[str, Any]] = {}
        for start in range(0, len(wanted), BATCH):
            try:
                found.update(await self.source.fetch_live(wanted[start : start + BATCH]))
            except Exception as exc:
                # A failed request says nothing about who is live, so keep the last answer.
                self.last_error = repr(exc)
                log.warning("streams.fetch_failed", error=repr(exc))
                return []
        self.last_error = None
        if self.history is not None:
            try:  # the triggers must run even when the log can't be written
                await self.history.record(found, wanted, now_ms())
            except Exception:
                log.exception("streams.record_failed")
        return await self._apply(found, wanted)

    async def _apply(self, found: dict[str, dict[str, Any]], wanted: Sequence[str]) -> list[StreamStatusChanged]:
        at = now_ms()
        changes: list[StreamStatusChanged] = []
        announced = await self._load_announced()
        for channel_id, info in found.items():
            if channel_id not in self.status.streams:
                started = str(info.get("started_at") or "")
                if started and announced.get(channel_id) == started:
                    log.info("streams.still_live", channel=channel_id)  # a restart or a Helix blip, same stream
                else:
                    changes.append(StreamStatusChanged(channel_id, True, at))
                    await self._remember(channel_id, started, at)
            self.status.streams[channel_id] = info
        for channel_id in [c for c in self.status.streams if c not in found]:
            del self.status.streams[channel_id]
            if channel_id in wanted:  # a channel we parted isn't "offline", it's gone
                changes.append(StreamStatusChanged(channel_id, False, at))
        for change in changes:
            log.info("streams.changed", channel=change.channel_id, live=change.live)
            if self.sink is not None:
                await self.sink(change)
        return changes

    async def _load_announced(self) -> dict[str, str]:
        if self._announced is None:
            rows = [] if self.conn is None else await fetch_all(self.conn, "SELECT * FROM stream_announced")
            self._announced = {row["channel_id"]: row["started_at"] for row in rows}
        return self._announced

    async def _remember(self, channel_id: str, started_at: str, at: int) -> None:
        if not started_at:
            return
        assert self._announced is not None
        self._announced[channel_id] = started_at
        if self.conn is None:
            return
        try:  # losing this only risks one repeat announcement after a restart; never lose the event itself
            async with transaction(self.conn):
                await self.conn.execute(
                    "INSERT INTO stream_announced (channel_id, started_at, announced_at) VALUES (%s, %s, %s)"
                    " ON CONFLICT (channel_id) DO UPDATE"
                    " SET started_at = excluded.started_at, announced_at = excluded.announced_at",
                    (channel_id, started_at, at),
                )
        except Exception:
            log.exception("streams.remember_failed", channel=channel_id)
