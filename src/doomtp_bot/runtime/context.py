"""Execution context: who is running what, where, with which services (spec §6, ADR-0005)."""

from __future__ import annotations

import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from doomtp_bot.lang.parser import DEFAULT_PREFIX, Context
from doomtp_bot.runtime.limits import RunLimits
from doomtp_bot.runtime.services import Services
from doomtp_bot.runtime.values import UserResolver
from doomtp_bot.runtime.variables import ANY, DeclaredVariables

if TYPE_CHECKING:
    from doomtp_bot.runtime.delays import Call, NewDelay
    from doomtp_bot.runtime.result import Result
    from doomtp_bot.runtime.spec import CommandSpec
    from doomtp_bot.runtime.variables import VariableSession


@dataclass(frozen=True, slots=True)
class ChannelInfo:
    id: str
    login: str
    display: str = ""
    prefix: str = DEFAULT_PREFIX
    timezone: str = "UTC"
    live: bool = False
    title: str = ""
    game: str = ""
    viewers: int = 0
    started_at: float | None = None  # unix seconds
    quiet_errors: bool = False
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Chatter:
    id: str
    login: str
    display: str = ""
    badges: frozenset[str] = frozenset()  # badge set_ids, e.g. {"moderator", "subscriber"}
    roles: tuple[str, ...] = ("everyone",)
    rank: int = 0

    @property
    def is_sub(self) -> bool:
        return "subscriber" in self.roles

    @property
    def is_vip(self) -> bool:
        return "vip" in self.roles

    @property
    def is_mod(self) -> bool:
        return self.rank >= 80


@dataclass(frozen=True, slots=True)
class Publisher:
    """Owner of the running custom command (Body context)."""

    id: str
    login: str
    display: str = ""
    command_id: str = ""
    command_name: str = ""
    alias: str = ""
    version: int = 0
    publication: str | None = None  # set when running through a channel publication (vs. a personal link)
    pack_id: str | None = None  # the pack the command was reached through, whose members and requirements it calls


class RunCancelled(Exception):
    """Moderation cancelled the run (code 130, spec §6.7)."""


@dataclass
class ExecContext:
    """Everything an expression evaluation needs. One instance per run (shared by nested scopes)."""

    context: Context
    channel: ChannelInfo
    invoker: Chatter | None
    variables: VariableSession
    trigger_type: str = "chat"
    trigger_id: str | None = None
    pack_id: str | None = None  # the pack whose trigger this run is
    message_id: str | None = None
    # The message the asking one replied to, for commands that act on it (`delete`, `pin`): its
    # `message_id` and its sender's `id`, `name` and `display`.
    reply_to: dict[str, str] | None = None
    publisher: Publisher | None = None
    event: dict[str, Any] = field(default_factory=dict)
    match: dict[str, Any] = field(default_factory=dict)
    cooldown: dict[str, Any] = field(default_factory=dict)
    denied: dict[str, Any] = field(default_factory=dict)
    bot: dict[str, Any] = field(default_factory=dict)
    resolve_user: UserResolver | None = None
    run_as_rank: int | None = None  # triggers run at a fixed rank instead of the event user's (architecture §7)
    in_callback: bool = False  # callbacks never trigger other callbacks
    # `!explain --run`: evaluate, but commit no writes, no cooldowns, and send nothing (spec §9).
    dry_run: bool = False
    services: Services = field(default_factory=Services)
    limits: RunLimits = RunLimits()  # as they stood when the run began (ADR-0043)
    is_cancelled: Callable[[], bool] = lambda: False
    rng: random.Random = field(default_factory=random.Random)
    clock: Callable[[], float] = time.time
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    expr_ops: int = 0  # expression steps so far this run (ADR-0018 D8k)
    commands: int = 0  # counted by preflight, plus what each `foreach` repeats (ADR-0045)
    loops: dict[tuple[str, int], int] = field(default_factory=dict)  # what one turn of each `foreach` counts
    in_loop: bool = False  # preflight only: `$item` can be read here
    subst_depth: int = 0  # `{!...}` invocations currently open
    calls: tuple[Call, ...] = ()  # the custom commands being run, outermost first
    delays: list[NewDelay] = field(default_factory=list)  # what `after` scheduled, saved when the run ends (ADR-0047)
    cancelled_delays: list[int] = field(default_factory=list)  # what `after cancel` stops, likewise
    delay_chain: int = 0  # how many `after` blocks led to this run
    sent: list[str] = field(default_factory=list)  # lines a command sent itself (`mecho`), for the run log

    @property
    def calling_pack(self) -> str | None:
        """The pack whose command body or trigger is running, whose members and requirements it may call."""
        return self.publisher.pack_id if self.publisher is not None else self.pack_id

    def ensure_not_cancelled(self) -> None:
        if self.is_cancelled():
            raise RunCancelled

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=UTC)


@dataclass(frozen=True, slots=True)
class Args:
    """Arguments delivered to a command handler after expansion and validation (spec §5.3)."""

    values: tuple[str, ...]
    params: dict[str, Any]
    raw_tail: str | None = None
    # The arguments as typed and where each starts in it, for a body run on them (`{arg.N+raw}`).
    raw_text: str = ""
    raw_offsets: tuple[int, ...] = ()

    def __getitem__(self, name: str) -> Any:
        return self.params[name]

    def get(self, name: str, default: Any = None) -> Any:
        value = self.params.get(name)
        return default if value is None else value


@dataclass
class CommandContext:
    """What a command handler sees."""

    exec: ExecContext
    name: str
    prev: Result | None = None  # the Result visible as {_} (spec §6.4)
    spec: CommandSpec | None = None  # the built-in running; its reads/writes bound `variables`

    @property
    def channel(self) -> ChannelInfo:
        return self.exec.channel

    @property
    def invoker(self) -> Chatter | None:
        return self.exec.invoker

    @property
    def rng(self) -> random.Random:
        return self.exec.rng

    @property
    def variables(self) -> DeclaredVariables:
        """The run's variables, limited to what this command's spec declares (architecture §4.2)."""
        if self.spec is None:
            return DeclaredVariables(self.exec.variables, self.name, (ANY,), (ANY,))
        return DeclaredVariables(self.exec.variables, self.spec.name, self.spec.reads, self.spec.writes)

    def ensure_not_cancelled(self) -> None:
        self.exec.ensure_not_cancelled()
