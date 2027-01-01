"""The saved delays (ADR-0047). In memory for the runner and `after list`; every change goes to the database first."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from doomtp_bot.clock import now_ms
from doomtp_bot.runtime.delays import DelayError, NewDelay
from doomtp_bot.storage.db import Connection, Row, fetch_all, fetch_one, transaction

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

MAX_PER_CHANNEL = 100
MAX_TYPED_PER_CHANNEL = 50  # so chatters can't take all the room a channel's triggers need
MAX_TYPED_PER_CHATTER = 10
_COLUMNS = "id, channel_id, owner, name, due_at, user_id, typed, message_id, body, state, created_at"


@dataclass(frozen=True, slots=True)
class Delayed:
    id: int
    channel_id: str
    owner: str
    name: str | None
    due_at: int
    user_id: str | None
    typed: bool
    message_id: str | None
    body: str
    state: str
    created_at: int


class DelayedRuns:
    def __init__(self, conn: Connection, clock_ms: Callable[[], int] = now_ms) -> None:
        self.conn = conn
        self.clock_ms = clock_ms
        self.changed = asyncio.Event()  # wakes the runner when something may be due sooner
        self._pending: dict[int, Delayed] = {}

    async def reload(self) -> None:
        rows = await fetch_all(self.conn, f"SELECT {_COLUMNS} FROM delayed_runs")
        self._pending = {row["id"]: _delayed(row) for row in rows}
        self.changed.set()

    def in_channel(self, channel_id: str) -> list[Delayed]:
        """What is waiting in a channel, soonest first."""
        return sorted((d for d in self._pending.values() if d.channel_id == channel_id), key=_order)

    def due(self) -> list[Delayed]:
        now = self.clock_ms()
        return sorted((d for d in self._pending.values() if d.due_at <= now), key=_order)

    def next_due_in_s(self) -> float | None:
        if not self._pending:
            return None
        return max(0.0, (min(d.due_at for d in self._pending.values()) - self.clock_ms()) / 1000)

    def check(self, new: NewDelay, pending: Sequence[NewDelay]) -> None:
        """Raises DelayError when there is no room for one more, `pending` being the run's own so far."""
        waiting: list[Delayed | NewDelay] = [*self.in_channel(new.channel_id), *pending]
        here = [
            d
            for d in waiting
            if new.name is None or (d.owner, d.name) != (new.owner, new.name)  # that one is replaced
        ]
        if len(here) >= MAX_PER_CHANNEL:
            raise DelayError(f"{MAX_PER_CHANNEL} are waiting in this channel already")
        if not new.typed:
            return
        typed = [d for d in here if d.typed]
        if len(typed) >= MAX_TYPED_PER_CHANNEL or sum(d.user_id == new.user_id for d in typed) >= MAX_TYPED_PER_CHATTER:
            raise DelayError("too many are waiting already")

    async def apply(self, new: Sequence[NewDelay], cancelled: Sequence[int]) -> None:
        """Save what a run scheduled, each named one in place of the last of that name, and drop what it cancelled."""
        now = self.clock_ms()
        saved: list[Delayed] = []
        async with transaction(self.conn):
            if cancelled:
                await self.conn.execute("DELETE FROM delayed_runs WHERE id = ANY(%s)", (list(cancelled),))
            for d in new:
                if d.name is not None:
                    await self.conn.execute(
                        "DELETE FROM delayed_runs WHERE channel_id = %s AND owner = %s AND name = %s",
                        (d.channel_id, d.owner, d.name),
                    )
                row = await fetch_one(
                    self.conn,
                    "INSERT INTO delayed_runs"
                    " (channel_id, owner, name, due_at, user_id, typed, message_id, body, state, created_at)"
                    f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_COLUMNS}",
                    (d.channel_id, d.owner, d.name, now + d.delay_s * 1000, d.user_id, d.typed, d.message_id,
                     d.body, d.state, now),
                )  # fmt: skip
                assert row is not None
                saved.append(_delayed(row))
        for delay_id in cancelled:
            self._pending.pop(delay_id, None)
        for s in saved:
            if s.name is not None:
                key = (s.channel_id, s.owner, s.name)
                self._pending = {i: d for i, d in self._pending.items() if (d.channel_id, d.owner, d.name) != key}
            self._pending[s.id] = s
        self.changed.set()

    async def take(self, delayed: Delayed) -> bool:
        """Remove one that is about to run, so a crash can lose it but never run it twice. False when it was
        cancelled or replaced meanwhile."""
        async with transaction(self.conn):
            cur = await self.conn.execute("DELETE FROM delayed_runs WHERE id = %s", (delayed.id,))
        self._pending.pop(delayed.id, None)
        return bool(cur.rowcount)

    async def moderated(self, channel_id: str, *, message_id: str | None = None, user_id: str | None = None) -> None:
        """A mod deleted the message, or timed out the chatter, that asked for these: they don't run."""
        gone = [
            d.id
            for d in self.in_channel(channel_id)
            if d.message_id is not None
            and (d.message_id == message_id or (user_id is not None and d.user_id == user_id))
        ]
        if gone:
            await self.apply((), gone)


def _order(d: Delayed) -> tuple[int, int]:
    return d.due_at, d.id


def _delayed(row: Row) -> Delayed:
    return Delayed(**{column: row[column] for column in _COLUMNS.split(", ")})
