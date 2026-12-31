"""The run limits as a bot admin set them (ADR-0043). In memory for every run; a change goes to the database
first and is audited."""

from __future__ import annotations

from dataclasses import replace

from doomtp_bot.audit.log import write_audit
from doomtp_bot.clock import now_ms
from doomtp_bot.runtime.limits import MAX_COMMANDS, MAX_NESTING, RunLimits
from doomtp_bot.storage.db import Connection, fetch_one, transaction


class RunLimitError(ValueError):
    """A limit out of range; the message says what fits."""


class RunLimitStore:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self._limits = RunLimits()

    async def reload(self) -> None:
        row = await fetch_one(self.conn, "SELECT commands, nesting FROM run_limits")
        if row is not None:
            self._limits = RunLimits(row["commands"], row["nesting"])

    def limits(self) -> RunLimits:
        return self._limits

    async def set(
        self, *, commands: int | None = None, nesting: int | None = None, actor: str | None, via: str
    ) -> RunLimits:
        before = self._limits
        new = replace(
            before,
            commands=before.commands if commands is None else commands,
            nesting=before.nesting if nesting is None else nesting,
        )
        if not 1 <= new.commands <= MAX_COMMANDS:
            raise RunLimitError(f"commands is a whole number from 1 to {MAX_COMMANDS}")
        if not 1 <= new.nesting <= MAX_NESTING:
            raise RunLimitError(f"nesting is a whole number from 1 to {MAX_NESTING}")
        async with transaction(self.conn):
            await self.conn.execute(
                "INSERT INTO run_limits (commands, nesting, updated_at, updated_by) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (id) DO UPDATE SET commands = excluded.commands, nesting = excluded.nesting,"
                " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                (new.commands, new.nesting, now_ms(), actor),
            )
            await write_audit(
                self.conn,
                action="run_limits.set",
                actor_user_id=actor,
                via=via,
                before=before.as_dict(),
                after=new.as_dict(),
            )
        await self.reload()
        return self._limits
