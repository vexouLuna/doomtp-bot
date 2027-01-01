"""Dynamic semantics: evaluation, placeholder expansion, argument binding (spec §6–§7)."""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog

from doomtp_bot import __version__
from doomtp_bot.core import metrics
from doomtp_bot.core.build import BUILD, uptime_s
from doomtp_bot.lang.ast import (
    Access,
    After,
    And,
    ArgSource,
    Binary,
    Compare,
    Expr,
    ForEach,
    Group,
    IfElse,
    Index,
    Invocation,
    Lit,
    Node,
    Or,
    Part,
    Pipe,
    Placeholder,
    Ref,
    Span,
    Store,
    Subst,
    Switch,
    Text,
    Unary,
    VarRef,
    invocations,
    render_expr,
    render_placeholder,
)
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import Context, parse_template
from doomtp_bot.runtime import formats, ops
from doomtp_bot.runtime.context import Args, CommandContext, ExecContext, RunCancelled
from doomtp_bot.runtime.delays import (
    MAX_CHAIN,
    MAX_DELAY_S,
    MIN_DELAY_S,
    NAME_RE,
    Call,
    DelayError,
    NewDelay,
    owner_of,
    snapshot,
)
from doomtp_bot.runtime.ops import ExprError, as_number
from doomtp_bot.runtime.result import (
    ERROR_CODES,
    MAX_DATA_BYTES,
    Code,
    CommandError,
    ErrorCode,
    Result,
    error_result,
)
from doomtp_bot.runtime.values import (
    MISSING,
    ConversionError,
    Keyed,
    Shown,
    collection,
    convert,
    descend,
    entries,
    is_missing,
    render,
    result_value,
    show_item,
)
from doomtp_bot.runtime.variables import VariableError, WriteOp, key_for

if TYPE_CHECKING:
    from doomtp_bot.core.schedule import NextStreams
    from doomtp_bot.runtime.policy import Decision, Policy
    from doomtp_bot.runtime.resolver import Resolved
    from doomtp_bot.runtime.spec import CommandSpec

log = structlog.get_logger(__name__)

_WHOLE = re.compile(r"-?(0|[1-9][0-9]*)")

STAGE_TIMEOUT_S = 3.0
MAX_EXPR_OPS = 1000  # expression steps per run (ADR-0018 D8k)
MAX_SUBST_DEPTH = 3  # `{!…}` inside `{!…}` (ADR-0018 D8d)


@lru_cache(maxsize=256)
def _template(text: str) -> tuple[Part, ...]:
    return parse_template(text)


class MissingValue(Exception):
    def __init__(self, reference: str) -> None:
        super().__init__(reference)
        self.reference = reference


class SubstFailed(Exception):
    """A `{!…}` invocation failed; the invocation holding it ends with the same Result."""

    def __init__(self, result: Result) -> None:
        super().__init__(result.message)
        self.inner = result

    def result(self) -> Result:
        return self.inner


class OnCooldown(Exception):
    """An invocation its cooldown refused (spec §5.2). Carries the `{cooldown.*}` fields."""

    def __init__(self, decision: Decision) -> None:
        super().__init__(decision.reason)
        self.decision = decision

    @classmethod
    def unless_allowed(cls, decision: Decision) -> None:
        if not decision.allowed:
            raise cls(decision)


@dataclass(frozen=True, slots=True)
class ScopeArgs:
    """Arguments of the enclosing custom command or trigger, for {arg.*} (spec §7.3)."""

    values: tuple[str, ...] = ()
    raw_text: str = ""
    raw_offsets: tuple[int, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_text(cls, text: str) -> ScopeArgs:
        """Split free text (e.g. a redemption input) on whitespace, remembering offsets for +raw."""
        words = list(re.finditer(r"\S+", text))
        return cls(tuple(w.group() for w in words), text, tuple(w.start() for w in words))

    @classmethod
    def of(cls, values: tuple[str, ...], params: dict[str, Any] | None = None) -> ScopeArgs:
        """Arguments already split into words, with no source text to keep: `+raw` is `+` here."""
        return cls(values, " ".join(values), _offsets(values), params or {})

    @classmethod
    def typed(
        cls,
        values: tuple[str, ...],
        params: dict[str, Any],
        sources: tuple[ArgSource, ...],
        expanded: dict[Span, str],
    ) -> ScopeArgs:
        """An invocation's arguments with the text they were typed as, for `{arg.N+raw}` (spec §7.3).

        Quotes, escapes and the spacing between arguments are kept from the source. A placeholder is
        replaced by the text it expanded to, so a body that passes `{arg.2+raw}` on hands the next
        command exactly what it was given. Without a source per argument, it is `of`.
        """
        if len(sources) != len(values):
            return cls.of(values, params)
        text: list[str] = []
        offsets: list[int] = []
        at = 0
        for i, source in enumerate(sources):
            if i:
                text.append(source.gap)
                at += len(source.gap)
            offsets.append(at)
            for part in source.parts:
                chunk = part if isinstance(part, str) else expanded[part.span]
                text.append(chunk)
                at += len(chunk)
        return cls(values, "".join(text), tuple(offsets), params)

    @classmethod
    def rest_of(cls, args: Args, first: int, params: dict[str, Any]) -> ScopeArgs:
        """A handler's arguments from index `first` on, keeping their typed text (`cc run <id> …`)."""
        values = args.values[first:]
        if len(args.raw_offsets) != len(args.values) or not values:
            return cls.of(values, params)
        cut = args.raw_offsets[first]
        return cls(values, args.raw_text[cut:], tuple(o - cut for o in args.raw_offsets[first:]), params)


def _offsets(values: tuple[str, ...]) -> tuple[int, ...]:
    """Offsets of each value inside `" ".join(values)`, so `{arg.N+raw}` can slice it."""
    offsets, at = [], 0
    for value in values:
        offsets.append(at)
        at += len(value) + 1
    return tuple(offsets)


class Scope:
    """One expression scope: numbered results and scope arguments (spec §6.4)."""

    def __init__(
        self,
        resolved: dict[int, Resolved],
        args: ScopeArgs | None = None,
        bodies: dict[str, dict[int, Resolved]] | None = None,
        command_id: str = "",
    ) -> None:
        self.resolved = resolved
        self.args = args or ScopeArgs()
        self.bodies = bodies or {}  # resolutions inside each custom command body, by command id
        self.command_id = command_id  # whose body this is; "" for a line
        self.item: Any = MISSING  # `$item`, inside a `foreach`
        self.item_number = 0  # `$itemnumber`, from 1
        self.results: dict[int, Result] = {}
        self.executed: list[int] = []


class Executor:
    def __init__(self, policy: Policy, stage_timeout: float = STAGE_TIMEOUT_S) -> None:
        self.policy = policy
        self.stage_timeout = stage_timeout

    async def run(
        self, node: Node, ctx: ExecContext, scope: Scope, stdin: Result | None = None, prev: Result | None = None
    ) -> Result:
        """`prev` is the first `{_}` when it isn't `stdin`'s: a block `after` left for later."""
        return await self._eval(node, ctx, scope, prev=stdin if prev is None else prev, stdin=stdin)

    # ── §6.3 evaluation ─────────────────────────────────────────────────────
    async def _eval(
        self, node: Node, ctx: ExecContext, scope: Scope, prev: Result | None, stdin: Result | None
    ) -> Result:
        match node:
            case Invocation():
                return await self._invoke(node, ctx, scope, prev, stdin)
            case Pipe(left, right):
                r = await self._eval(left, ctx, scope, prev, stdin)
                return r if not r.ok else await self._eval(right, ctx, scope, r, r)
            case And(left, right):
                r = await self._eval(left, ctx, scope, prev, stdin)
                return r if not r.ok else await self._eval(right, ctx, scope, r, None)
            case Or(left, right):
                r = await self._eval(left, ctx, scope, prev, stdin)
                return r if r.ok else await self._eval(right, ctx, scope, r, None)
            case Group(inner):
                return await self._eval(inner, ctx, scope, prev, stdin)
            case IfElse(cond, then, else_):
                try:
                    chosen = ops.holds(await self.argument(cond, ctx, scope, prev))
                except (MissingValue, ExprError, SubstFailed) as exc:
                    return expression_failure(exc)
                branch = then if chosen else else_
                if branch is None:
                    return Result.success()
                return await self._eval(branch, ctx, scope, prev, stdin)
            case Switch(subject, cases, default):
                # The subject once, then each case value until one equals it, as `==` does (ADR-0037).
                try:
                    value = await self.argument(subject, ctx, scope, prev)
                    picked = default
                    for case, group in cases:
                        if ops.compare("==", value, await self.argument(case, ctx, scope, prev)):
                            picked = group
                            break
                except (MissingValue, ExprError, SubstFailed) as exc:
                    return expression_failure(exc)
                if picked is None:
                    return Result.success()
                return await self._eval(picked, ctx, scope, prev, stdin)
            case ForEach():
                return await self._for_each(node, ctx, scope, prev, stdin)
            case After():
                return await self._after(node, ctx, scope, prev)
            case Store(inner, target, append):
                r = await self._eval(inner, ctx, scope, prev, stdin)
                if not r.ok:
                    return r
                value = r.data if r.data is not None else r.message
                if value is None:
                    return r
                try:
                    path = tuple([store_key(await self._key(k, ctx, scope, r)) for k in target.path])
                    key = key_for(ctx, target.namespace, target.name)
                    await ctx.variables.buffer(WriteOp("append" if append else "set", key, value, path))
                except (MissingValue, ExprError, SubstFailed) as exc:
                    return expression_failure(exc)
                except VariableError as exc:
                    return exc.result()
                return r
        raise TypeError(f"not an AST node: {node!r}")

    async def _for_each(
        self, node: ForEach, ctx: ExecContext, scope: Scope, prev: Result | None, stdin: Result | None
    ) -> Result:
        """The body once per item, stopping at the first that fails (ADR-0045)."""
        try:
            given = stdin.data if node.subject is None and stdin is not None else None
            if node.subject is not None:
                given = await self.argument(node.subject, ctx, scope, prev, whole=True)
        except (MissingValue, ExprError, SubstFailed) as exc:
            return expression_failure(exc)
        found = collection(given)
        if found is None:
            return error_result("E_TYPE", "foreach needs a list or map")
        items = entries(found)
        # Preflight counted the body once. The rest is refused as a whole, before the first item has acted.
        cost = ctx.loops[scope.command_id, node.at]
        total = ctx.commands + max(len(items) - 1, 0) * cost
        if total > ctx.limits.commands:
            limit = ctx.limits.commands
            problem = f"foreach over {len(items)} items takes {total} commands (max {limit})"
            return error_result("E_TOO_MANY", problem, max=limit)
        ctx.commands = total
        inside = [inv.index for inv in invocations(node.body)]
        outer, data, said = (scope.item, scope.item_number), list[Any](), list[str]()
        try:
            for number, item in enumerate(items, 1):
                ctx.ensure_not_cancelled()
                for index in inside:  # `{_N}` never reads what the item before this one left
                    scope.results.pop(index, None)
                scope.item, scope.item_number = item, number
                result = await self._eval(node.body, ctx, scope, Result.success(show_item(item), item), None)
                if not result.ok:
                    return result
                if result.data is not None or result.message is not None:
                    data.append(result.message if result.data is None else result.data)
                if result.message:
                    said.append(result.message)
        finally:
            scope.item, scope.item_number = outer
        done = Result.success(", ".join(said), data)
        if done.data_size() > MAX_DATA_BYTES:
            return error_result("E_DATA_TOO_LARGE", "foreach produced too much data")
        return done

    async def _after(self, node: After, ctx: ExecContext, scope: Scope, prev: Result | None) -> Result:
        """Note the block for later (ADR-0047). It says nothing, so a trigger that schedules one stays quiet."""
        store, registry = ctx.services.delays, ctx.services.registry
        command = registry.get("after") if registry is not None else None
        if command is not None:  # a channel turns it off, or limits who may use it, as it does any command
            decision = self.policy.check(ctx, command.spec)
            if not decision.allowed:
                said = "permission denied" if decision.code == Code.DENIED else "after is turned off here"
                return Result.failure(decision.code, said, dict(decision.info))
        try:
            delay = await self.argument(node.delay, ctx, scope, prev)
            given = None if node.name is None else await self.argument(node.name, ctx, scope, prev)
            delay_s = await convert(delay, "duration", minimum=MIN_DELAY_S, maximum=MAX_DELAY_S)
        except (MissingValue, ExprError, SubstFailed) as exc:
            return expression_failure(exc)
        except ConversionError:
            return Result.failure(Code.USAGE, "after: the time is from 1s to 24h, such as 30s, 5m or 1h30m")
        name = None if given is None else render(given).lower()
        if name is not None and NAME_RE.fullmatch(name) is None:
            return Result.failure(Code.USAGE, "after: a name is letters, digits, _ and -, up to 64")
        done = Result.success(None, {"name": name, "in": delay_s, "at": int(ctx.clock()) + delay_s})
        if ctx.dry_run:
            return done
        if store is None or ctx.in_callback or (ctx.publisher is not None and not ctx.calls):
            return Result.failure(Code.FAIL, "after can't be used here")  # a callback, or `cc run`
        if ctx.delay_chain >= MAX_CHAIN:
            return Result.failure(Code.FAIL, f"after: at most {MAX_CHAIN} delays one after another")
        try:
            new = NewDelay(
                channel_id=ctx.channel.id,
                owner=owner_of(ctx),
                name=name,
                delay_s=delay_s,
                user_id=ctx.invoker.id if ctx.invoker else None,
                typed=ctx.trigger_id is None,
                message_id=ctx.message_id,
                body=node.text,
                state=snapshot(node, ctx, scope, prev),
            )
            store.check(new, ctx.delays)
        except DelayError as exc:
            return Result.failure(Code.FAIL, f"after: {exc}")
        ctx.delays.append(new)
        return done

    async def _invoke(
        self, inv: Invocation, ctx: ExecContext, scope: Scope, prev: Result | None, stdin: Result | None
    ) -> Result:
        ctx.ensure_not_cancelled()
        resolved = scope.resolved[inv.index]
        spec = resolved.spec
        if resolved.refused is not None:  # an `ifelse` branch the invoker may not run was chosen
            scope.results[inv.index] = resolved.refused
            return resolved.refused
        try:
            # Cooldowns are this invocation's own failure, not the line's (spec §6.3, 1.1), so `||` can
            # route around one and a branch that never runs never trips one. Looked at before the
            # arguments, so a command on cooldown stays silent even when it is typed wrong — the cooldown
            # is still what keeps a spammed command quiet.
            OnCooldown.unless_allowed(self.policy.check_cooldown(ctx, spec))
            values: tuple[str, ...]
            params: dict[str, Any]
            expanded: dict[Span, str] = {}  # what each placeholder in the arguments rendered to
            if inv.expr is not None:
                # `check` and `calc` take one expression; its value is the argument (ADR-0018 D8e/g).
                value = await self.evaluate(inv.expr, ctx, scope, prev)
                if is_missing(value):
                    raise MissingValue(render_expr(inv.expr))
                values, params = (render(value),), {"value": value}
            else:
                whole = {p.index for p in spec.params if p.type in ("any", "list", "map") and not p.variadic}
                raws = [
                    await self.argument(arg, ctx, scope, prev, expanded, whole=n in whole)
                    for n, arg in enumerate(inv.args, 1)
                ]
                values = tuple(render(raw) for raw in raws)
                params = await self.bind(spec, values, ctx, tuple(raws))
            # And claimed with no await before it runs: expanding the arguments can wait on the database,
            # and a burst of the same command must not all get through a shared bucket in that gap.
            # !explain --run starts none, so the look above already said everything (spec §9).
            if not ctx.dry_run:
                OnCooldown.unless_allowed(self.policy.claim_cooldown(ctx, spec))
        except OnCooldown as exc:
            result = Result.failure(exc.decision.code, "on cooldown", dict(exc.decision.info))
            if not ctx.dry_run:
                metrics.COOLDOWN_REJECTIONS.inc(tier=exc.decision.info.get("tier", ""))
        except (MissingValue, ExprError, SubstFailed) as exc:
            result = expression_failure(exc)
        except UsageError as exc:
            result = Result.failure(Code.USAGE, f"usage: {ctx.channel.prefix}{spec.usage()} ({exc})")
        else:
            typed = ScopeArgs.typed(values, params, inv.sources, expanded)
            args = Args(values, params, inv.raw_tail, typed.raw_text, typed.raw_offsets)
            cmd_ctx = CommandContext(ctx, inv.name, prev, spec)
            try:
                async with asyncio.timeout(self.stage_timeout):
                    if resolved.custom is not None:
                        result = await self._run_body(resolved, inv, ctx, scope, typed, stdin)
                    elif spec.side_effects and ctx.dry_run:
                        # It would act on Twitch, and `!explain --run` changes nothing (spec §9).
                        result = Result.success("", {"not_run": f"{inv.name} acts on Twitch"})
                    else:
                        assert resolved.handler is not None
                        if spec.side_effects:
                            # Its stage, not the end of the run, is when it acts, so the moderation index
                            # gets a last say after the arguments were expanded (architecture §4.3).
                            ctx.ensure_not_cancelled()
                        result = await resolved.handler(cmd_ctx, args, stdin)
                # 100–1023 are runtime-reserved (spec §6.2); commands must not *return* them. A handler can
                # still raise CommandError for a code the runtime owns: 126/128, or an E_* error. A body's
                # E_* error or cooldown came from the runtime itself, so it reaches the caller unchanged
                # (ADR-0018, spec §6.3); a refusal inside a body is a reply, "that takes <role> rank" (ADR-0033).
                from_body = resolved.custom is not None and (result.code in ERROR_CODES or result.code == Code.COOLDOWN)
                if result.code >= 100 and not from_body:
                    log.warning("command.reserved_code", command=spec.name, code=result.code)
                    result = Result(Code.FAIL, result.message, result.data)
            except (CommandError, ExprError) as exc:
                result = exc.result()
            except TimeoutError:
                result = Result.failure(Code.TIMEOUT, f"{inv.name} timed out")
            except (RunCancelled, asyncio.CancelledError):
                raise
            except Exception:
                log.exception("command.crashed", command=spec.name, run_id=ctx.run_id)
                result = Result.failure(Code.FAIL, f"{inv.name} failed")
            if result.data_size() > MAX_DATA_BYTES:
                result = error_result("E_DATA_TOO_LARGE", f"{inv.name} produced too much data")
            scope.executed.append(inv.index)
        scope.results[inv.index] = result
        return result

    async def _run_body(
        self,
        resolved: Resolved,
        inv: Invocation,
        ctx: ExecContext,
        scope: Scope,
        args: ScopeArgs,
        stdin: Result | None,
    ) -> Result:
        """Run a custom command's body in its own scope (ADR-0009).

        The body runs **as the invoker** — every inner command was checked against them in preflight —
        with the owner as `publisher`, which is what the variable rules key off. Both are restored
        afterwards, so a nested body can't leak its publisher into the expression around it.
        """
        target = resolved.custom
        assert target is not None
        body_scope = Scope(scope.bodies.get(target.command_id, {}), args, scope.bodies, target.command_id)
        publisher, context, calls = ctx.publisher, ctx.context, ctx.calls
        ctx.publisher, ctx.context = target.publisher(inv.name), Context.BODY
        ctx.calls = (*calls, Call(inv.name, inv.personal, target.command_id))
        try:
            return await self._eval(target.body, ctx, body_scope, prev=stdin, stdin=stdin)
        finally:
            ctx.publisher, ctx.context, ctx.calls = publisher, context, calls

    # ── §5.3 argument binding ───────────────────────────────────────────────
    async def bind(
        self,
        spec: CommandSpec,
        values: tuple[str, ...],
        ctx: ExecContext,
        raws: tuple[Any, ...] | None = None,
    ) -> dict[str, Any]:
        """Convert arguments to the spec's params. `raws` are the values before rendering, so a list or
        map from a single placeholder reaches a `list`/`map` param untouched (ADR-0018 D4f)."""
        bound: dict[str, Any] = {}
        has_variadic = any(p.variadic for p in spec.params)
        if not has_variadic and len(values) > len(spec.params):
            raise UsageError("too many arguments" if spec.params else "takes no arguments")
        for p in spec.params:
            i = p.index - 1
            raw: Any
            if p.variadic:
                raw = " ".join(values[i:]) if len(values) > i else None
            elif i < len(values):
                raw = raws[i] if raws is not None else values[i]
            else:
                raw = None
            if raw is None or (p.variadic and raw == ""):
                if p.required:
                    raise UsageError(f"{p.name} is required")
                bound[p.name] = p.default
                continue
            try:
                bound[p.name] = await convert(
                    raw,
                    p.type,
                    choices=p.choices,
                    resolve_user=ctx.resolve_user,
                    minimum=p.min,
                    maximum=p.max,
                    max_len=p.max_len,
                )
            except ConversionError as exc:
                raise UsageError(f"{p.name}: {exc}") from exc
        return bound

    # ── §7.3 expansion and §2.7 expressions ─────────────────────────────────
    async def argument(
        self,
        arg: tuple[Part, ...],
        ctx: ExecContext,
        scope: Scope,
        prev: Result | None,
        expanded: dict[Span, str] | None = None,
        whole: bool = False,
    ) -> Any:
        """An argument's value: a lone placeholder keeps its value's type, anything else is text.

        `expanded` collects the text each placeholder rendered to, by span, for `ScopeArgs.typed`. `whole` is for
        a taker of lists and maps: a bare `{_}` brings its result's along, and an empty one is not missing.
        """
        if _is_lone(arg):
            ph: Placeholder = arg[0]  # type: ignore[assignment]
            if whole and ph.fallback is None and isinstance(ph.expr, Ref) and ph.expr.root.startswith("_"):
                result = self.result_ref(ph.expr.root, scope, prev)
                if not ph.expr.path and result is not None and isinstance(result.data, (list, dict)):
                    shown = Shown(result.message or "", result.data)
                    if expanded is not None:
                        expanded[ph.span] = shown
                    return shown
            value = await self.placeholder_value(ph, ctx, scope, prev)
            if expanded is not None:
                expanded[ph.span] = render(value)
            return value
        if _is_keyed(arg):  # `key={…}`: text, but `result` keeps the value (ADR-0037)
            key: Text = arg[0]  # type: ignore[assignment]
            ph = arg[1]  # type: ignore[assignment]
            value = await self.placeholder_value(ph, ctx, scope, prev)
            text = render(value)
            if expanded is not None:
                expanded[ph.span] = text
            return Keyed(key.value + text, value)
        return await self.expand(arg, ctx, scope, prev, expanded)

    async def expand(
        self,
        parts: tuple[Part, ...],
        ctx: ExecContext,
        scope: Scope,
        prev: Result | None,
        expanded: dict[Span, str] | None = None,
    ) -> str:
        out: list[str] = []
        for part in parts:
            if isinstance(part, Text):
                out.append(part.value)
            else:
                text = render(await self.placeholder_value(part, ctx, scope, prev))
                if expanded is not None:
                    expanded[part.span] = text
                out.append(text)
        return "".join(out)

    async def placeholder_value(self, ph: Placeholder, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        """A top-level placeholder: its value, its `??` text, or MissingValue."""
        value = await self.evaluate(ph, ctx, scope, prev)
        if is_missing(value):
            raise MissingValue(render_placeholder(ph))
        return value

    async def evaluate(self, expr: Expr, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        """The value of an expression, or MISSING. Type errors and the like raise ExprError (ADR-0018)."""
        ctx.expr_ops += 1
        if ctx.expr_ops > MAX_EXPR_OPS:
            raise ExprError(ErrorCode.E_EXPR_BUDGET, f"too many operations (max {MAX_EXPR_OPS} per run)")
        match expr:
            case Lit(value):
                return value
            case Ref():
                return await self.ref_value(expr, ctx, scope, prev)
            case VarRef(namespace, name, path):
                try:
                    key = key_for(ctx, namespace, name)
                except VariableError:
                    return MISSING
                value = await ctx.variables.get(key)
                for step in path:
                    value = ops.index(value, await self._key(step, ctx, scope, prev))
                return value
            case Index(target, key):
                base = await self._operand(target, ctx, scope, prev)
                return ops.index(base, await self._key(key, ctx, scope, prev))
            case Access(target, name, choices):
                value = await self._operand(target, ctx, scope, prev)
                if is_missing(value):
                    return MISSING
                if name == "len":
                    return ops.length(value)
                if name == "keys":
                    return ops.keys(value)
                if name == "values":
                    return ops.values(value)
                if name == "template":
                    return await self.template(value, ctx, scope, prev)
                if name == "human":
                    return ops.human(value)
                # ADR-0037 (amended): every `:kind` is `format <kind>`. Only `:duration` on text that isn't a
                # number (`1h30m`) stays the cast that reads it into seconds.
                if name in formats.KINDS and not (name == "duration" and as_number(value) is None):
                    return formats.apply(name, value, choices[0] if choices else None, ctx.channel.timezone, ctx.now())
                try:
                    return await convert(value, name, choices=choices, resolve_user=ctx.resolve_user)
                except ConversionError:
                    return MISSING
            case Unary(op, operand):
                value = await self.evaluate(operand, ctx, scope, prev)
                return MISSING if is_missing(value) else ops.apply_unary(op, value)
            case Binary("??", left, right):
                value = await self.evaluate(left, ctx, scope, prev)
                return await self.evaluate(right, ctx, scope, prev) if is_missing(value) else value
            case Binary(("and" | "or") as op, left, right):
                value = await self.evaluate(left, ctx, scope, prev)
                if is_missing(value) or ops.truthy(value) == (op == "or"):
                    return value
                return await self.evaluate(right, ctx, scope, prev)
            case Binary(op, left, right):
                a = await self.evaluate(left, ctx, scope, prev)
                b = await self.evaluate(right, ctx, scope, prev)
                return MISSING if is_missing(a) or is_missing(b) else ops.apply_binary(op, a, b)
            case Compare(first, rest):
                a = await self.evaluate(first, ctx, scope, prev)
                if is_missing(a):
                    return MISSING
                for op, operand in rest:
                    b = await self.evaluate(operand, ctx, scope, prev)
                    if is_missing(b):
                        return MISSING
                    if not ops.compare(op, a, b):
                        return False
                    a = b
                return True
            case Subst(inv):
                return await self.substitute(inv, ctx, scope, prev)
            case Placeholder(inner, fallback, _):
                value = await self.evaluate(inner, ctx, scope, prev)
                if not is_missing(value) or fallback is None:
                    return value
                return await self.expand(fallback, ctx, scope, prev)
        raise TypeError(f"not an expression: {expr!r}")

    async def template(self, value: Any, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        """`:template` (ADR-0019): a stored string's placeholders, rendered here. A value the template needs
        but can't find makes the whole template missing, so its `??` wording takes over."""
        try:
            parts = _template(ops.template_text(value))
        except ParseError as exc:
            raise ExprError(ErrorCode[exc.code.value], f"template: {exc.hint}") from exc
        try:
            return await self.expand(parts, ctx, scope, prev)
        except MissingValue:
            return MISSING

    async def _key(self, expr: Expr, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        key = await self.evaluate(expr, ctx, scope, prev)
        if is_missing(key):
            raise MissingValue(render_expr(expr))
        return key

    async def _operand(self, expr: Expr, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        """What `[ ]` and `:` work on. A bare result (`_`, `_2`) is its data, even a list or a map."""
        if isinstance(expr, Ref) and not expr.path and expr.root.startswith("_"):
            result = self.result_ref(expr.root, scope, prev)
            if result is None:
                return MISSING
            if result.data is not None:
                return result.data
            return MISSING if result.message is None else result.message
        return await self.evaluate(expr, ctx, scope, prev)

    async def substitute(self, inv: Invocation, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        """`{!cmd args}`: run one invocation; its data, or else its message, is the value (ADR-0018 D8d)."""
        if ctx.subst_depth >= MAX_SUBST_DEPTH:
            raise ExprError(ErrorCode.E_SUBST_DEPTH, f"{{!…}} nested more than {MAX_SUBST_DEPTH} deep")
        ctx.subst_depth += 1
        try:
            result = await self._invoke(inv, ctx, scope, prev, None)
        finally:
            ctx.subst_depth -= 1
        if not result.ok:
            raise SubstFailed(result)
        if result.data is not None:
            return result.data
        return MISSING if result.message is None else result.message

    @staticmethod
    def result_ref(root: str, scope: Scope, prev: Result | None) -> Result | None:
        if root == "_":
            return prev
        n = int(root[1:])
        return scope.results.get(n) if n in scope.executed else None

    async def ref_value(self, ref: Ref, ctx: ExecContext, scope: Scope, prev: Result | None) -> Any:
        root, path = ref.root, ref.path
        if root.startswith("_"):
            result = self.result_ref(root, scope, prev)
            return MISSING if result is None else result_value(result, path)
        if root == "$channel" and path[:1] == ("next_stream",):
            return descend(await self.next_stream(ctx), path[1:])
        if root == "$item":
            return scope.item
        if root == "$itemnumber":
            return scope.item_number
        if root.startswith("$"):
            fields = self.bot_fields(ctx, root[1:])
            return MISSING if fields is None else descend(fields, path)
        if root == "arg":
            return self.arg_value(scope.args, path)
        if root == "args":
            return self.arg_value(scope.args, ("1+",))
        if root in ("event", "match", "cooldown", "denied"):
            return descend(getattr(ctx, root), path)
        if root == "run":
            return descend({"id": ctx.run_id, "trigger": ctx.trigger_type}, path)
        if root == "cmd":
            pub = ctx.publisher
            if pub is None:
                return MISSING
            fields = {
                "name": pub.command_name,
                "alias": pub.alias,
                "id": pub.command_id,
                "version": pub.version,
                "owner": pub.login,
            }
            return descend(fields, path)
        return MISSING

    @staticmethod
    def arg_value(args: ScopeArgs, path: tuple[str, ...]) -> Any:
        head, *rest = path
        if head == "count":
            return len(args.values) if not rest else MISSING
        if head.endswith(("+", "+raw")):
            raw = head.endswith("+raw")
            n = int(head.removesuffix("raw").removesuffix("+"))
            if n < 1 or n > len(args.values):
                return MISSING
            if raw and args.raw_offsets:
                return args.raw_text[args.raw_offsets[n - 1] :]
            return " ".join(args.values[n - 1 :])
        if head.isdigit():
            n = int(head)
            return descend(args.values[n - 1], rest) if 1 <= n <= len(args.values) else MISSING
        if head in args.params:
            return descend(args.params[head], rest)
        return MISSING

    @staticmethod
    async def next_stream(ctx: ExecContext) -> Any:
        """`$channel.next_stream`, asked of Helix only when a command reads it (core/schedule.py)."""
        schedule: NextStreams | None = ctx.services.schedule
        found = None if schedule is None else await schedule.next_stream(ctx.channel.id, ctx.clock())
        return MISSING if found is None else found

    def bot_fields(self, ctx: ExecContext, root: str) -> dict[str, Any] | None:
        """The `$` fields (ADR-0018 D11). A field with nothing to show is MISSING."""
        if root == "chatter":
            who = ctx.invoker
            if who is None:
                return None
            return {
                "id": who.id,
                "name": who.login,
                "display": who.display or who.login,
                "rank": who.rank,
                "roles": list(who.roles),
                "is_sub": who.is_sub,
                "is_vip": who.is_vip,
                "is_mod": who.is_mod,
            }
        if root == "channel":
            ch = ctx.channel
            uptime = int(ctx.clock() - ch.started_at) if ch.live and ch.started_at else MISSING
            return {
                "id": ch.id,
                "name": ch.login,
                "display": ch.display or ch.login,
                "prefix": ch.prefix,
                "live": ch.live,
                "title": ch.title or MISSING,
                "game": ch.game or MISSING,
                "viewers": ch.viewers,
                "uptime": uptime,
            }
        if root == "publisher":
            pub = ctx.publisher
            if pub is None:
                return None
            return {"id": pub.id, "name": pub.login, "display": pub.display or pub.login}
        if root == "bot":
            return {
                "name": "doomtp-bot",
                "id": "",
                "version": __version__,
                # The tag (or branch) and commit the image was built from; missing when run from a checkout.
                "release": BUILD.release or MISSING,
                "commit": BUILD.short_commit or MISSING,
                "uptime": uptime_s(),
                **ctx.bot,
            }
        if root == "now":
            return self.now_fields(ctx)
        return None

    @staticmethod
    def now_fields(ctx: ExecContext) -> dict[str, Any]:
        moment = ctx.now()
        with contextlib.suppress(ZoneInfoNotFoundError, ValueError):  # unknown zone (or no tzdata) → UTC
            moment = moment.astimezone(ZoneInfo(ctx.channel.timezone))
        return {
            "iso": moment.isoformat(timespec="seconds"),
            "unix": int(moment.timestamp()),
            "unix_ms": round(moment.timestamp() * 1000),
            "date": moment.date().isoformat(),
            "time": moment.strftime("%H:%M"),
            "weekday": moment.strftime("%A"),
        }


def expression_failure(exc: MissingValue | ExprError | SubstFailed) -> Result:
    """The Result an invocation ends with when one of its expressions failed."""
    if isinstance(exc, MissingValue):
        return error_result("E_MISSING_VALUE", f"missing value: {exc.reference}", reference=exc.reference)
    return exc.result()


def store_key(value: Any) -> str | int:
    """A path step of a store target: a whole number indexes a list, anything else is a map key."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = render(value)
    return int(text) if _WHOLE.fullmatch(text) else text


def _is_lone(arg: tuple[Part, ...]) -> bool:
    return len(arg) == 1 and isinstance(arg[0], Placeholder)


KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _is_keyed(arg: tuple[Part, ...]) -> bool:
    return (
        len(arg) == 2
        and isinstance(arg[0], Text)
        and KEY_RE.fullmatch(arg[0].value) is not None
        and isinstance(arg[1], Placeholder)
    )


class UsageError(Exception):
    """Arguments that don't fit the spec. Callers of `bind` turn it into a usage failure."""
