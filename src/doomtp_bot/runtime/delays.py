"""What `after` leaves for later (ADR-0047): the block to run and everything it needs when it does.

The run only notes its delays, as it does its variable writes; they are saved when it ends, so a run that is
cancelled or times out schedules nothing. `delays/` keeps them in the database and runs them when they are due.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol

from doomtp_bot.lang.ast import (
    After,
    Arg,
    ForEach,
    IfElse,
    Node,
    Placeholder,
    Ref,
    Switch,
    arg_exprs,
    child_nodes,
    invocations,
    stores,
    walk_expr,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from doomtp_bot.runtime.context import ExecContext
    from doomtp_bot.runtime.executor import Scope
    from doomtp_bot.runtime.result import Result

MIN_DELAY_S = 1
MAX_DELAY_S = 24 * 3600
MAX_STATE_BYTES = 256 * 1024
MAX_CHAIN = 5  # a block that schedules a block that schedules a block…
NAME_RE = re.compile(r"[a-z0-9_-]{1,64}")


class DelayError(ValueError):
    """A delay that can't be kept; the message says why."""


@dataclass(frozen=True, slots=True)
class Call:
    """One custom command on the way to the block, looked up again when it is due."""

    alias: str
    personal: bool
    command_id: str


@dataclass(frozen=True, slots=True)
class NewDelay:
    channel_id: str
    owner: str  # whose names it shares: a pack's, a command owner's, the channel's triggers' or a chatter's
    name: str | None
    delay_s: int
    user_id: str | None
    typed: bool  # it came from a chat line, not from a trigger
    message_id: str | None
    body: str  # the block as written, for `after list` and the run log
    state: str  # JSON, read by `Runtime.resume`


class DelayStore(Protocol):
    """What the runtime asks of the saved delays (`delays/store.py`)."""

    def check(self, new: NewDelay, pending: Sequence[NewDelay]) -> None:
        """Raises DelayError when there is no room for it."""
        ...

    async def apply(self, new: Sequence[NewDelay], cancelled: Sequence[int]) -> None: ...


def owner_of(ctx: ExecContext) -> str:
    """Whose a delay's name is, so two packs can both have one named `wig`."""
    if ctx.calling_pack is not None:
        return f"pack:{ctx.calling_pack}"
    if ctx.publisher is not None:
        return f"owner:{ctx.publisher.id}"
    if ctx.trigger_id is not None:
        return "channel"
    return f"user:{ctx.invoker.id if ctx.invoker else ''}"


def _words(node: Node) -> Iterator[Arg]:
    match node:
        case IfElse(cond, _, _):
            yield cond
        case Switch(subject, cases, _):
            yield subject
            yield from (value for value, _ in cases)
        case ForEach(subject, _):
            yield subject or ()
        case After(delay, name, _):
            yield delay
            yield name or ()
    for child in child_nodes(node):
        yield from _words(child)


def _results_read(body: Node) -> set[int]:
    """The `N` of every `_N` in the block. Only those results are kept."""
    tops = [e for inv in invocations(body) for e in arg_exprs(inv)]
    tops += [part for word in _words(body) for part in word if isinstance(part, Placeholder)]
    tops += [step for store in stores(body) for step in store.target.path]
    roots = {e.root for top in tops for e in walk_expr(top) if isinstance(e, Ref)}
    return {int(root[1:]) for root in roots if root[0] == "_" and root != "_"}


def _result(result: Result | None) -> list[Any] | None:
    return None if result is None else [result.code, result.message, result.data]


def snapshot(node: After, ctx: ExecContext, scope: Scope, prev: Result | None) -> str:
    """Everything the block reads that won't be there later. Variables aren't: it reads them when it runs."""
    who = ctx.invoker
    wanted = _results_read(node.body)
    state = {
        "source": node.source,
        "at": node.at,
        "context": ctx.context.value,
        "prefix": node.prefix,
        "calls": [asdict(call) for call in ctx.calls],
        "invoker": None
        if who is None
        else {"id": who.id, "login": who.login, "display": who.display, "badges": sorted(who.badges)},
        "run_as_rank": ctx.run_as_rank,
        "trigger_id": ctx.trigger_id,
        "pack_id": ctx.pack_id,
        "message_id": ctx.message_id,
        "reply_to": ctx.reply_to,
        "event": ctx.event,
        "match": ctx.match,
        "args": asdict(scope.args),
        "item": None if scope.item_number == 0 else [scope.item, scope.item_number],
        "prev": _result(prev),
        "results": {n: _result(r) for n, r in scope.results.items() if n in wanted and n in scope.executed},
        "chain": ctx.delay_chain + 1,
    }
    text = json.dumps(state, default=str)
    if len(text) > MAX_STATE_BYTES:
        raise DelayError("the results it reads are too big to keep for later")
    return text


def find(node: Node, at: int) -> After | None:
    """The `after` at this place in its text."""
    if isinstance(node, After) and node.at == at:
        return node
    return next((found for child in child_nodes(node) if (found := find(child, at)) is not None), None)
