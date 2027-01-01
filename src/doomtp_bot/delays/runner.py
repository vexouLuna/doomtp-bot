"""Runs the blocks `after` left for later, when they are due (ADR-0047).

Everything that decides whether a run may happen is asked again: the bot is in the channel and on, the trigger
it came from is still there and on, the chatter isn't ignored, their rank is today's, and each custom command it
was in can still be run. One that may not run is dropped, and the run log says why.

Blocks that came due while the bot was down run once it is back. A channel's run one at a time, in order.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any

import structlog

from doomtp_bot.chatlog.queries import badges_since
from doomtp_bot.core.streams import live_fields
from doomtp_bot.lang.ast import invocations
from doomtp_bot.runtime.engine import DelayGone, should_log_run
from doomtp_bot.runtime.result import Code
from doomtp_bot.runtime.spec import LogLevel

if TYPE_CHECKING:
    from doomtp_bot.chatlog.writer import ChatLogWriter
    from doomtp_bot.core.outbox import Outbox
    from doomtp_bot.core.streams import StreamStatus
    from doomtp_bot.delays.store import Delayed, DelayedRuns
    from doomtp_bot.moderation.index import ModerationIndex
    from doomtp_bot.policy.service import PolicyService
    from doomtp_bot.runtime.context import Chatter
    from doomtp_bot.runtime.engine import RunReport, Runtime
    from doomtp_bot.storage.db import Connection
    from doomtp_bot.triggers.service import TriggerService

log = structlog.get_logger(__name__)

TRIGGER_TYPE = "after"  # `{run.trigger}`, and "From" on the Runs page
MAX_CONCURRENT = 20
RETRY_S = 5.0


class DelayRunner:
    def __init__(
        self,
        *,
        store: DelayedRuns,
        runtime: Runtime,
        policy: PolicyService,
        outbox: Outbox,
        triggers: TriggerService | None = None,
        moderation: ModerationIndex | None = None,
        streams: StreamStatus | None = None,
        writer: ChatLogWriter | None = None,
        chatlog: Connection | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.policy = policy
        self.outbox = outbox
        self.triggers = triggers
        self.moderation = moderation
        self.streams = streams
        self.writer = writer
        self.chatlog = chatlog
        self._task: asyncio.Task[None] | None = None
        self._runs: set[asyncio.Task[None]] = set()
        self._slots = asyncio.Semaphore(MAX_CONCURRENT)
        self._locks: dict[str, asyncio.Lock] = {}

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="delays")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.drain()

    async def drain(self) -> None:
        while self._runs:
            await asyncio.gather(*list(self._runs), return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            self.store.changed.clear()
            try:
                await self.tick()
                wait = self.store.next_due_in_s()
            except Exception:  # the database, most likely: what is due stays due
                log.exception("delays.tick_failed")
                wait = RETRY_S
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.store.changed.wait(), wait)

    async def tick(self) -> None:
        """Start everything that is due."""
        for delayed in self.store.due():
            if await self.store.take(delayed):
                task = asyncio.create_task(self._run(delayed), name=f"delay-{delayed.id}")
                self._runs.add(task)
                task.add_done_callback(self._runs.discard)

    async def _run(self, delayed: Delayed) -> None:
        async with self._locks.setdefault(delayed.channel_id, asyncio.Lock()), self._slots:
            try:
                await self._run_now(delayed)
            except DelayGone as exc:
                log.info("delays.dropped", id=delayed.id, channel=delayed.channel_id, reason=str(exc))
                await self._log(delayed, Code.CANCELLED, None, 0, str(exc), None)
            except Exception:
                log.exception("delays.run_failed", id=delayed.id, channel=delayed.channel_id)

    async def _run_now(self, delayed: Delayed) -> None:
        channel_id, saved = delayed.channel_id, json.loads(delayed.state)
        settings = self.policy.channel_settings(channel_id)
        if settings is None or not settings.active or settings.status != "joined" or not settings.bot_enabled:
            raise DelayGone("the bot is off or not in the channel")
        if delayed.message_id is not None and delayed.user_id and self.policy.is_ignored(channel_id, delayed.user_id):
            raise DelayGone("the chatter is ignored")
        trigger_id = saved["trigger_id"]
        if trigger_id is not None and self.triggers is not None:
            trigger = self.triggers.get(channel_id, int(trigger_id))
            if trigger is None or not trigger.enabled:
                raise DelayGone("its trigger is off or gone")

        def invalidated() -> bool:
            return (
                self.moderation is not None
                and delayed.message_id is not None
                and self.moderation.is_invalidated(channel_id, delayed.message_id, delayed.user_id, delayed.created_at)
            )

        ctx = self.runtime.make_context(
            channel=self.policy.channel_info(channel_id, settings.login, **live_fields(self.streams, channel_id)),
            invoker=await self._chatter(delayed, saved["invoker"]),
            trigger_type=TRIGGER_TYPE,
            trigger_id=trigger_id,
            pack_id=saved["pack_id"],
            message_id=delayed.message_id,
            reply_to=saved["reply_to"],
            run_as_rank=saved["run_as_rank"],
            event=saved["event"],
            match=saved["match"],
            delay_chain=saved["chain"],
            is_cancelled=invalidated,
        )
        report = await self.runtime.resume(saved, delayed.body, ctx)
        if report.send:
            await self.outbox.send(channel_id, report.send, is_invalidated=invalidated, run_ref=ctx.run_id)
        if should_log_run(report, LogLevel.OUTPUT):
            cancelled = "moderated" if report.cancelled else None
            await self._log(delayed, report.result.code, report, report.duration_ms, cancelled, ctx.run_id)
        log.info("delays.ran", id=delayed.id, channel=channel_id, code=report.result.code)

    async def _chatter(self, delayed: Delayed, who: dict[str, Any] | None) -> Chatter | None:
        """Who asked, with the roles they have now: the badges on what they last said since, else those they had."""
        if who is None:
            return None
        badges = frozenset(who["badges"])
        if delayed.message_id is not None and self.chatlog is not None:
            newer = await badges_since(self.chatlog, delayed.channel_id, who["id"], delayed.created_at)
            badges = badges if newer is None else newer
        return self.policy.build_chatter(delayed.channel_id, who["id"], who["login"], who["display"], badges)

    async def _log(
        self,
        delayed: Delayed,
        code: int,
        report: RunReport | None,
        duration_ms: int,
        cancelled_reason: str | None,
        run_ref: str | None,
    ) -> None:
        if self.writer is None:
            return
        found = [] if report is None or report.ast is None else invocations(report.ast)
        await self.writer.command_run(
            channel_id=delayed.channel_id,
            user_id=delayed.user_id,
            trigger_type=TRIGGER_TYPE,
            trigger_id=str(delayed.id),
            expr=delayed.body,
            resolved=[{"index": i.index, "name": i.name, "personal": i.personal} for i in found],
            code=code,
            message=None if report is None else report.logged_message,
            duration_ms=duration_ms,
            cancelled_reason=cancelled_reason,
            run_ref=run_ref,
        )
