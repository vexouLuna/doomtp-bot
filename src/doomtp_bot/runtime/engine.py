"""Runtime facade: text in → parse → preflight → execute → commit → output decision (ADR-0005)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import structlog

from doomtp_bot.core import metrics
from doomtp_bot.lang.ast import Invocation, Node
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import Context, NotACommand, ParserParams, parse, preprocess_line, strip_prefix
from doomtp_bot.runtime.context import ChannelInfo, Chatter, ExecContext, Publisher, RunCancelled
from doomtp_bot.runtime.delays import Call, find
from doomtp_bot.runtime.executor import Executor, Scope, ScopeArgs
from doomtp_bot.runtime.limits import RunLimits
from doomtp_bot.runtime.namespaces import is_reserved_var_name
from doomtp_bot.runtime.output import CallbackKind, Origin, decide_output
from doomtp_bot.runtime.policy import AllowAllPolicy, Policy
from doomtp_bot.runtime.preflight import preflight
from doomtp_bot.runtime.registry import CommandRegistry
from doomtp_bot.runtime.resolver import BuiltinResolver, CustomTarget, Resolver
from doomtp_bot.runtime.result import Code, Result, error_result
from doomtp_bot.runtime.services import Services
from doomtp_bot.runtime.spec import LogLevel
from doomtp_bot.runtime.values import UserResolver
from doomtp_bot.runtime.variables import (
    AllowAllAccess,
    InMemoryVariableStore,
    VariableAccess,
    VariableError,
    VariableSession,
    VariableStore,
    WriteOp,
)

log = structlog.get_logger(__name__)

EXPR_TIMEOUT_S = 6.0


class DelayGone(Exception):
    """A block left for later may not run any more (ADR-0047); the message says why."""


@dataclass
class RunReport:
    expr: str
    result: Result
    origin: Origin
    send: str | None = None
    callback: CallbackKind | None = None
    failed_index: int | None = None
    failed_name: str | None = None
    executed: list[int] = field(default_factory=list)
    #: The custom commands this run actually reached, in the order they ran (ADR-0009 edit notices).
    customs: list[CustomTarget] = field(default_factory=list)
    committed: list[WriteOp] = field(default_factory=list)
    cancelled: bool = False
    duration_ms: int = 0
    ast: Node | None = None
    sent: list[str] = field(default_factory=list)  # what commands sent themselves, not through `send`

    @property
    def logged_message(self) -> str | None:
        """The run log's message: the result's, or else the lines a command such as `mecho` sent."""
        return self.result.message if self.result.message is not None or not self.sent else "\n".join(self.sent)


def should_log_run(report: RunReport, level: LogLevel) -> bool:
    """Per-command log level (architecture §4.5)."""
    code = report.result.code
    if level is LogLevel.OFF:
        return False
    if level is LogLevel.ALL:
        return True
    if code in (Code.UNKNOWN, Code.COOLDOWN, Code.DENIED):
        return False
    if level is LogLevel.ERRORS:
        return code != Code.OK
    if level is LogLevel.OUTPUT:
        return code != Code.OK or bool(report.send) or bool(report.sent) or bool(report.committed)
    return True


def _record_executed(report: RunReport, scope: Scope) -> None:
    """What ran, and which of it came from a custom command."""
    report.executed = list(scope.executed)
    report.customs = [
        resolved.custom
        for index in report.executed
        if (resolved := scope.resolved.get(index)) is not None and resolved.custom is not None
    ]


class CustomLoader(Protocol):
    """Loads custom commands for one expression before preflight runs (ADR-0009)."""

    async def resolver_for(self, ctx: ExecContext, node: Node, base: Resolver) -> Resolver: ...


class CallbackProvider(Protocol):
    def callback_expr(self, ctx: ExecContext, command: str | None, module: str | None, kind: str) -> str | None: ...


class Runtime:
    def __init__(
        self,
        registry: CommandRegistry,
        *,
        policy: Policy | None = None,
        resolver: Resolver | None = None,
        store: VariableStore | None = None,
        access: VariableAccess | None = None,
        resolve_user: UserResolver | None = None,
        callbacks: CallbackProvider | None = None,
        custom: CustomLoader | None = None,
        services: Services | None = None,
        expr_timeout: float = EXPR_TIMEOUT_S,
        limits: Callable[[], RunLimits] = RunLimits,
    ) -> None:
        self.registry = registry
        self.policy: Policy = policy or AllowAllPolicy()
        self.resolver: Resolver = resolver or BuiltinResolver(registry)
        self.store: VariableStore = store or InMemoryVariableStore()
        self.access: VariableAccess = access or AllowAllAccess()
        self.resolve_user = resolve_user
        self.callbacks = callbacks
        self.custom = custom
        self.services = services or Services()
        self.services.registry, self.services.runtime = registry, self
        self.expr_timeout = expr_timeout
        self.limits = limits
        self.executor = Executor(self.policy)

    # ── context construction ────────────────────────────────────────────────
    def make_context(
        self,
        *,
        channel: ChannelInfo,
        invoker: Chatter | None,
        context: Context = Context.LINE,
        **kwargs: Any,
    ) -> ExecContext:
        kwargs.setdefault("resolve_user", self.resolve_user)
        kwargs.setdefault("services", self.services)
        kwargs.setdefault("limits", self.limits())
        return ExecContext(
            context=context,
            channel=channel,
            invoker=invoker,
            variables=VariableSession(self.store, self.access),
            **kwargs,
        )

    def parser_params(self, prefix: str) -> ParserParams:
        return ParserParams(
            prefix=prefix, raw_tail_from=self.registry.raw_tail_from, reserved_var_names=is_reserved_var_name
        )

    # ── entry point ─────────────────────────────────────────────────────────
    async def run(
        self,
        text: str,
        ctx: ExecContext,
        *,
        reply_parent_login: str | Sequence[str] | None = None,
        scope_args: ScopeArgs | None = None,
        publisher: Publisher | None = None,
        stdin: Result | None = None,
    ) -> RunReport | None:
        """Run an expression. Returns None only for Line-context text that isn't a command."""
        started = time.monotonic()
        if publisher is not None:
            ctx.publisher = publisher
        if ctx.context is Context.LINE:
            text = preprocess_line(text, reply_parent_login)
        try:
            node = parse(text, ctx.context, self.parser_params(ctx.channel.prefix))
        except NotACommand:
            return None
        except ParseError as exc:
            visible = self._first_command_permitted(text, ctx)
            failure = error_result(str(exc.code), str(exc), column=exc.column)
            report = RunReport(text, failure, "parse")
            report.send = decide_output(
                report.result,
                origin="parse",
                context=ctx.context,
                quiet_errors=ctx.channel.quiet_errors,
                parse_error_visible=visible,
            ).send
            return self._finish(report, started, ctx)
        return await self._run_node(text, node, ctx, started, Scope({}, scope_args), stdin)

    async def resume(self, saved: dict[str, Any], body: str, ctx: ExecContext) -> RunReport:
        """Run a block `after` left for later (ADR-0047), in a context made for now. The commands it was in are
        looked up again on the way, as the invoker reaches them today. Raises DelayGone when it may not run."""
        started = time.monotonic()
        try:
            node = parse(saved["source"], Context(saved["context"]), self.parser_params(saved["prefix"]))
        except (ParseError, NotACommand):  # saved by another version of the language
            raise DelayGone("its text can't be read any more") from None
        found = find(node, saved["at"])
        if found is None:
            raise DelayGone("its text can't be read any more")
        for call in saved["calls"]:
            wanted = Invocation(1, call["alias"], call["personal"], (), None, (0, 0))
            resolver = self.resolver
            if self.custom is not None:
                resolver = await self.custom.resolver_for(ctx, wanted, resolver)
            resolved = resolver.resolve(ctx, wanted)
            if resolved is None or resolved.custom is None or resolved.custom.command_id != call["command_id"]:
                raise DelayGone(f"{call['alias']} isn't available here any more")
            if not self.policy.check(ctx, resolved.spec).allowed:
                raise DelayGone(f"{call['alias']} may not be run any more")
            ctx.publisher, ctx.calls = resolved.custom.publisher(call["alias"]), (*ctx.calls, Call(**call))
        ctx.context = Context(saved["context"])
        args = saved["args"]
        scope = Scope(
            {},
            ScopeArgs(tuple(args["values"]), args["raw_text"], tuple(args["raw_offsets"]), args["params"]),
        )
        if saved["item"] is not None:
            (scope.item, scope.item_number), ctx.in_loop = saved["item"], True
        scope.results = {int(n): Result(*result) for n, result in saved["results"].items()}
        scope.executed = list(scope.results)
        prev = None if saved["prev"] is None else Result(*saved["prev"])
        return await self._run_node(body, found.body, ctx, started, scope, None, prev)

    async def _run_node(
        self,
        text: str,
        node: Node,
        ctx: ExecContext,
        started: float,
        scope: Scope,
        stdin: Result | None,
        prev: Result | None = None,
    ) -> RunReport:
        """Preflight, execution and what follows. `scope` comes with its arguments, and for a delayed block the
        results from before it."""
        before = len(scope.executed)
        resolver = self.resolver
        if self.custom is not None:
            resolver = await self.custom.resolver_for(ctx, node, resolver)
        pre = preflight(node, ctx, resolver, self.policy, ctx.variables.access)
        if not pre.ok:
            assert pre.result is not None
            report = RunReport(
                text,
                pre.result,
                "preflight",
                failed_index=pre.failed_index,
                failed_name=pre.failed_name,
                ast=node,
            )
            await self._settle(report, ctx)
            return self._finish(report, started, ctx)

        ctx.commands, ctx.loops = pre.commands, pre.loops
        scope.resolved, scope.bodies = pre.resolved, pre.bodies
        report = RunReport(text, Result(), "runtime", ast=node)
        try:
            async with asyncio.timeout(self.expr_timeout):
                report.result = await self.executor.run(node, ctx, scope, stdin, prev)
        except RunCancelled:
            ctx.variables.discard()
            report.result = Result.failure(Code.CANCELLED, "cancelled by moderation")
            report.cancelled = True
            metrics.RUNS_CANCELLED.inc(reason="moderated")
        except TimeoutError:
            ctx.variables.discard()
            report.result = Result.failure(Code.TIMEOUT, "timed out")
            metrics.RUNS_CANCELLED.inc(reason="timeout")
        else:
            if ctx.dry_run:  # !explain --run: nothing it wrote is kept (spec §9)
                ctx.variables.discard()
            else:
                try:
                    report.committed = await ctx.variables.commit(ctx)
                    if ctx.services.delays is not None and (ctx.delays or ctx.cancelled_delays):
                        await ctx.services.delays.apply(ctx.delays, ctx.cancelled_delays)
                except VariableError as exc:
                    log.warning("variables.commit_failed", run_id=ctx.run_id, error=exc.message)
                    report.result = exc.result()
        scope.executed = scope.executed[before:]
        _record_executed(report, scope)
        await self._settle(report, ctx)
        return self._finish(report, started, ctx)

    # ── helpers ─────────────────────────────────────────────────────────────
    async def _settle(self, report: RunReport, ctx: ExecContext) -> None:
        """Decide output; for silent denials/cooldowns, run the configured callback (ADR-0006 §3)."""
        self._decide(report, ctx)
        if report.callback is None or self.callbacks is None or ctx.in_callback:
            return
        # A denial from preflight and a cooldown from the invocation that hit it (spec 1.1) both carry
        # their `{denied.*}` / `{cooldown.*}` fields on the Result.
        info = dict(report.result.data) if isinstance(report.result.data, dict) else {}
        # By canonical name, the way cooldown rules are keyed: a callback set for `command:random` has
        # to fire when someone types one of its aliases too.
        command = info.get("command") or report.failed_name
        module = None
        if command:
            resolved = self.resolver.resolve_name(ctx, command)
            module = resolved.spec.module if resolved else None
        expr = self.callbacks.callback_expr(ctx, command, module, report.callback)
        if not expr:
            return
        sub_ctx = self.make_context(
            channel=ctx.channel,
            invoker=ctx.invoker,
            context=Context.CALLBACK,
            in_callback=True,
            cooldown=info if report.callback == "on_cooldown" else {},
            denied=info if report.callback == "on_denied" else {},
            run_as_rank=ctx.run_as_rank,
            trigger_type=ctx.trigger_type,
            trigger_id=ctx.trigger_id,  # the trigger's own cooldown buckets
            message_id=ctx.message_id,
            dry_run=ctx.dry_run,  # a callback inside `!explain --run` keeps nothing either
            is_cancelled=ctx.is_cancelled,
            rng=ctx.rng,
            clock=ctx.clock,
            bot=ctx.bot,
        )
        sub = await self.run(expr, sub_ctx)
        if sub is not None:
            report.send = sub.send

    def _decide(self, report: RunReport, ctx: ExecContext) -> None:
        decision = decide_output(
            report.result,
            origin=report.origin,
            context=ctx.context,
            failed_index=report.failed_index,
            quiet_errors=ctx.channel.quiet_errors,
        )
        report.send, report.callback = decision.send, decision.callback

    @staticmethod
    def _finish(report: RunReport, started: float, ctx: ExecContext) -> RunReport:
        report.duration_ms = int((time.monotonic() - started) * 1000)
        report.sent = list(ctx.sent)
        if not ctx.dry_run:  # !explain --run is a look, not a run
            metrics.RUNS.inc(code=report.result.code)
        return report

    def _first_command_permitted(self, text: str, ctx: ExecContext) -> bool:
        """§3.4: parse errors are shown only if the first command resolves and the invoker may run it."""
        rest = strip_prefix(re.sub(r"^(?:\(\s+)*", "", text), ctx.channel.prefix)
        match = re.match(r"(@?)([A-Za-z0-9][A-Za-z0-9_-]*)", rest)
        if match is None:
            return False
        resolved = self.resolver.resolve_name(ctx, match.group(2).lower(), personal=bool(match.group(1)))
        return resolved is not None and self.policy.is_permitted(ctx, resolved.spec)
