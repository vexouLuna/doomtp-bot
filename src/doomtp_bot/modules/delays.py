"""`after`: run commands later (ADR-0047).

Scheduling is grammar (`after 5m ( … )`, lang/parser.py), because its block is checked like any other. What is
left here is the command of that name: `after list` and `after cancel`. Its spec is also what a channel turns off
or limits to a role, and the executor asks the same policy before it schedules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from doomtp_bot.modules._common import rank
from doomtp_bot.modules.services import service
from doomtp_bot.policy.roles import MODERATOR_RANK
from doomtp_bot.runtime.context import Args, CommandContext
from doomtp_bot.runtime.delays import owner_of
from doomtp_bot.runtime.registry import Command, command
from doomtp_bot.runtime.result import Code, CommandError, Result
from doomtp_bot.runtime.spec import CommandSpec, Example, Param

if TYPE_CHECKING:
    from doomtp_bot.delays.store import Delayed

USAGE = "after <time> [name=<name>] ( commands ) | after list | after cancel <name|#id|all>"
SHOWN = 10


def _text(seconds: int) -> str:
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, secs = divmod(rest, 60)
    return " ".join(f"{n}{unit}" for n, unit in ((hours, "h"), (minutes, "m"), (secs, "s")) if n) or "0s"


def _whole_channel(ctx: CommandContext) -> bool:
    """A moderator typing it themselves reaches every delay here; a command only its own (or its pack's)."""
    return ctx.exec.publisher is None and ctx.exec.trigger_type == "chat" and rank(ctx) >= MODERATOR_RANK


@command(
    CommandSpec(
        name="after",
        module="automation",
        summary="Run commands later: after 5m ( echo time's up )",
        description=f"{USAGE}. The time is from 1s to 24h. A name makes a later one replace it, and lets "
        "after cancel stop it. Spec §8.6.",
        params=(Param("1+", "arguments", description=USAGE),),
        data_schema={
            "list": "[{id: int, name: str | none, in: int, commands: str}]",
            "cancel": "{cancelled: int}",
            "schedule": "{name: str | none, in: int, at: int}",
        },
        examples=(
            Example("{sign}after 5m ( echo time's up )", ""),
            Example("{sign}after 5m name=wig ( echo wig off )", ""),
            Example("{sign}after cancel wig", "cancelled wig"),
        ),
    )
)
async def after_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    store = service(ctx, "delays")
    values = [v.lower() for v in args.values]
    mine = [d for d in store.in_channel(ctx.channel.id) if _whole_channel(ctx) or d.owner == owner_of(ctx.exec)]
    mine = [d for d in mine if d.id not in ctx.exec.cancelled_delays]
    if values == ["list"]:
        return _listing(mine, store.clock_ms())
    if len(values) != 2 or values[0] != "cancel":
        raise CommandError(f"usage: {USAGE}")
    wanted = values[1]
    found = [d.id for d in mine if wanted in ("all", d.name, f"#{d.id}")]
    # What this run scheduled itself isn't saved yet, so it is only forgotten.
    kept = [d for d in ctx.exec.delays if wanted != "all" and d.name != wanted]
    count = len(found) + len(ctx.exec.delays) - len(kept)
    if not count:
        return Result.failure(Code.NOT_FOUND, "nothing is waiting" if wanted == "all" else f"no delay {wanted}")
    if not ctx.exec.dry_run:
        ctx.exec.cancelled_delays.extend(found)
        ctx.exec.delays[:] = kept
    return Result.success(
        f"cancelled {count} delays" if wanted == "all" else f"cancelled {wanted}", {"cancelled": count}
    )


def _listing(delays: list[Delayed], now_ms: int) -> Result:
    if not delays:
        return Result.success("nothing is waiting", [])
    left = {d.id: max(0, (d.due_at - now_ms) // 1000) for d in delays}
    shown = [f"#{d.id}{' ' + d.name if d.name else ''} in {_text(left[d.id])}" for d in delays[:SHOWN]]
    more = f" and {len(delays) - SHOWN} more" if len(delays) > SHOWN else ""
    data = [{"id": d.id, "name": d.name, "in": left[d.id], "commands": d.body} for d in delays]
    return Result.success(", ".join(shown) + more, data)


COMMANDS: tuple[Command, ...] = (after_cmd,)
