"""Static semantics: resolution and all-or-nothing preflight (spec §5).

Cooldowns are not checked here since spec 1.1 — they fail the individual invocation at runtime.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from doomtp_bot.lang.ast import (
    After,
    And,
    Expr,
    ForEach,
    Group,
    IfElse,
    Invocation,
    Node,
    Or,
    Pipe,
    Placeholder,
    Ref,
    Store,
    Subst,
    Switch,
    arg_exprs,
    arg_substitutions,
    child_nodes,
    invocations,
    render_expr,
    substitutions,
    walk_expr,
)
from doomtp_bot.lang.parser import Context
from doomtp_bot.runtime.namespaces import bot_field_known, root_available
from doomtp_bot.runtime.result import Code, Result, error_result
from doomtp_bot.runtime.spec import InputMode
from doomtp_bot.runtime.variables import VariableError, key_for

if TYPE_CHECKING:
    from doomtp_bot.runtime.context import ExecContext
    from doomtp_bot.runtime.policy import Policy
    from doomtp_bot.runtime.resolver import Resolved, Resolver
    from doomtp_bot.runtime.variables import VariableAccess


@dataclass
class Preflight:
    ok: bool
    resolved: dict[int, Resolved] = field(default_factory=dict)
    # Resolutions inside each expanded custom command body, keyed by command id (ADR-0009).
    bodies: dict[str, dict[int, Resolved]] = field(default_factory=dict)
    result: Result | None = None
    failed_index: int | None = None
    failed_name: str | None = None
    commands: int = 0  # how many the run holds, each `foreach` body counted once
    # What one turn of a `foreach` counts, by the custom command it is in ("" for the line) and its place there.
    loops: dict[tuple[str, int], int] = field(default_factory=dict)


def first_invocations(node: Node, stdin: bool = False) -> list[Invocation]:
    """The invocations that can run first in `node`: an `ifelse` starts with either branch.

    `stdin` asks for those a pipe feeds: a `foreach` keeps the piped list to itself."""
    match node:
        case Invocation():
            return [node]
        case And(left, _) | Or(left, _) | Pipe(left, _):
            return first_invocations(left, stdin)
        case Group(inner) | Store(inner, _, _):
            return first_invocations(inner, stdin)
        case IfElse(_, then, else_):
            return first_invocations(then, stdin) + (first_invocations(else_, stdin) if else_ is not None else [])
        case Switch():
            return [inv for branch in node.branches for inv in first_invocations(branch, stdin)]
        case ForEach(_, body):
            return [] if stdin else first_invocations(body)
        case After(_, _, body):
            return [] if stdin else first_invocations(body)
    raise TypeError(f"not an AST node: {node!r}")


def stdin_receivers(node: Node) -> set[int]:
    """Invocation indexes that receive pipe stdin (the first evaluated invocation of each pipe's right side)."""
    found = {inv.index for inv in first_invocations(node.right, stdin=True)} if isinstance(node, Pipe) else set[int]()
    return found.union(*(stdin_receivers(child) for child in child_nodes(node)))


def placeholders_in(invocation: Invocation) -> Iterator[Placeholder]:
    """Every placeholder an invocation's arguments hold, fallbacks' and nested ones included."""
    for top in arg_exprs(invocation):
        for expr in walk_expr(top):
            if isinstance(expr, Placeholder):
                yield expr


def refs_in(expr: Expr) -> Iterator[Ref]:
    for e in walk_expr(expr):
        if isinstance(e, Ref):
            yield e


def check_expr(expr: Expr, index: int, ctx: ExecContext) -> tuple[str, str] | None:
    """(problem, reference) for the first name not valid here, else None (spec §5.2 check 4, §7.2).

    `index` is the invocation the expression belongs to, or for a `{!…}` the invocation holding it: that
    decides which `_N` have run. Every problem is reported as E_BAD_REFERENCE.
    """
    for ref in refs_in(expr):
        reference = "{" + render_expr(ref) + "}"
        root = ref.root
        if not root_available(root, ctx.context):
            return f"{{{root}}} is not available here", reference
        if root.startswith("_") and root != "_" and int(root[1:]) >= index:
            return f"{reference} refers to a command that runs later", reference
        if root in ("$item", "$itemnumber"):
            if not ctx.in_loop:
                return f"{{{root}}} is only there inside foreach ( … )", reference
            continue
        if root.startswith("$") and not bot_field_known(root, ref.path[0]):
            return f"{root} has no field {ref.path[0]}", reference
    return None


def exprs_of(invocation: Invocation) -> list[Expr]:
    return list(arg_exprs(invocation))


def preflight(
    node: Node,
    ctx: ExecContext,
    resolver: Resolver,
    policy: Policy,
    access: VariableAccess,
) -> Preflight:
    """Check the whole AST, including custom command bodies, before anything runs (spec §5.2).

    Bodies are expanded with the invoker's identity and the owner as publisher, so an inner command is
    checked against the person who typed it, never against the author (ADR-0009).
    """
    outcome = Preflight(ok=True)
    limits = ctx.limits
    counted = 0
    costs: dict[str, int] = {}  # a custom command's invocations, counted once per expansion of its body
    expanded: dict[str, tuple[bool, int]] = {}  # (inside a branch, nesting depth) a body was checked at

    def fail(index: int | None, name: str | None, result: Result) -> Preflight:
        return Preflight(False, outcome.resolved, outcome.bodies, result, index, name)

    def check_invocation(
        inv: Invocation,
        here: ExecContext,
        resolved_map: dict[int, Resolved],
        receives_stdin: set[int],
        stack: tuple[str, ...],
        holder_index: int | None = None,
        branch: bool = False,
    ) -> Preflight | None:
        failure = count(1)
        if failure is not None:
            return failure
        resolved = resolver.resolve(here, inv)
        if resolved is None and here.calling_pack is not None and not inv.personal:
            # Not 127: an unknown command is often silent, and the pack's owner has something to fix.
            problem = f"{inv.name} isn't in its pack or the pack's requirements (cc pack require)"
            return fail(inv.index, inv.name, Result.failure(Code.FAIL, problem))
        if resolved is None:
            return fail(inv.index, inv.name, Result.failure(Code.UNKNOWN, f"unknown command: {inv.name}"))
        resolved_map[inv.index] = resolved
        spec = resolved.spec
        decision = policy.check(here, spec)
        if not decision.allowed:
            if decision.code == Code.DENIED:
                needed = decision.info.get("required_role")
                message = f"that takes {needed} rank" if needed else "permission denied"
            else:
                message = f"unknown command: {inv.name}"
            refusal = Result.failure(decision.code, message, dict(decision.info))
            if not branch:
                return fail(inv.index, inv.name, refusal)
            # Inside an `ifelse` branch the condition decides whether it runs at all, so the refusal waits
            # for the branch to be chosen: `ifelse {$chatter.is_mod} ( shoutout … )` (spec §6.3).
            resolved_map[inv.index] = dataclasses.replace(resolved, refused=refusal)
            return check_exprs(inv, exprs_of(inv), inv.index if holder_index is None else holder_index, here)
        if spec.input is InputMode.NONE and inv.index in receives_stdin:
            return fail(
                inv.index,
                inv.name,
                error_result("E_INPUT_NOT_ACCEPTED", f"{inv.name} does not accept piped input", command=inv.name),
            )
        holder = inv.index if holder_index is None else holder_index
        failure = check_exprs(inv, exprs_of(inv), holder, here)
        if failure is not None:
            return failure
        for inner in substitutions(iter(exprs_of(inv))):
            failure = check_invocation(inner, here, resolved_map, receives_stdin, stack, holder, branch)
            if failure is not None:
                return failure
        if resolved.custom is not None:
            return check_body(inv, resolved, here, stack, branch)
        return None

    def count(n: int) -> Preflight | None:
        nonlocal counted
        counted += n
        if counted > limits.commands:
            return fail(
                None,
                None,
                error_result("E_TOO_MANY", f"too many commands (max {limits.commands})", max=limits.commands),
            )
        return None

    def check_exprs(inv: Invocation | None, exprs: list[Expr], index: int, here: ExecContext) -> Preflight | None:
        for expr in exprs:
            found = check_expr(expr, index, here)
            if found is not None:
                problem, reference = found
                return fail(
                    inv.index if inv else None,
                    inv.name if inv else None,
                    error_result("E_BAD_REFERENCE", problem, reference=reference),
                )
        return None

    def check_cond(
        form: IfElse | Switch | ForEach | After,
        here: ExecContext,
        resolved_map: dict[int, Resolved],
        stack: tuple[str, ...],
    ) -> Preflight | None:
        """`ifelse`'s condition, `switch`'s subject and case values, `foreach`'s list, or `after`'s time and name, run before any branch, so only
        commands before them have results."""
        if isinstance(form, IfElse):
            first, words = first_invocations(form.then)[0].index, [form.cond]
        elif isinstance(form, ForEach):
            first, words = first_invocations(form.body)[0].index, [form.subject or ()]
        elif isinstance(form, After):
            first, words = first_invocations(form.body)[0].index, [form.delay, form.name or ()]
        else:
            first, words = first_invocations(form.cases[0][1])[0].index, [form.subject, *(v for v, _ in form.cases)]
        for word in words:
            failure = check_exprs(None, [p for p in word if isinstance(p, Placeholder)], first, here)
            if failure is not None:
                return failure
            for inner in arg_substitutions(word):
                failure = check_invocation(inner, here, resolved_map, set(), stack, first)
                if failure is not None:
                    return failure
        return None

    def check_body(
        inv: Invocation, resolved: Resolved, here: ExecContext, stack: tuple[str, ...], branch: bool
    ) -> Preflight | None:
        target = resolved.custom
        assert target is not None
        if target.command_id in stack:
            return fail(inv.index, inv.name, error_result("E_CC_CYCLE", f"{inv.name} calls itself", command=inv.name))
        if len(stack) + 1 > limits.nesting and not target.system:  # a sentinel is never too deep
            return fail(
                inv.index,
                inv.name,
                error_result("E_CC_DEPTH", f"custom commands nested deeper than {limits.nesting}", max=limits.nesting),
            )
        body_ctx = dataclasses.replace(
            here,
            context=Context.BODY,
            publisher=target.publisher(inv.name),
            in_loop=False,  # `$item` belongs to the text the `foreach` is in
        )
        resolved_map = outcome.bodies.setdefault(target.command_id, {})
        seen = expanded.get(target.command_id)
        # Reuse an earlier expansion only if it was checked at least as strictly: not deferring refusals
        # (outside a branch) and no shallower, or its depth and refusal checks would be skipped here.
        if seen is not None and (branch or not seen[0]) and len(stack) <= seen[1]:
            return count(costs.get(target.command_id, 0))
        expanded[target.command_id] = (branch, len(stack))
        before = counted
        failure = walk(
            target.body,
            body_ctx,
            resolved_map,
            stdin_receivers(target.body),
            (*stack, target.command_id),
            branch,
        )
        costs[target.command_id] = counted - before
        return failure

    def check_store(store: Store, here: ExecContext) -> Preflight | None:
        target = store.target
        for step in target.path:
            if any(isinstance(e, Subst) for e in walk_expr(step)):
                return fail(
                    None,
                    None,
                    error_result("E_BAD_REFERENCE", "a store target can't run {!…}", reference=render_expr(target)),
                )
        after = max(inv.index for inv in invocations(store.inner)) + 1  # the path is read once inner ran
        failure = check_exprs(None, list(target.path), after, here)
        if failure is not None:
            return failure
        try:
            key_for(here, target.namespace, target.name)  # same addressability rules as the write itself
        except VariableError as exc:
            return fail(None, None, exc.result())
        if not access.can_write(here, target.namespace, target.name):
            variable = f"{target.namespace}.{target.name}"
            return fail(
                None,
                None,
                Result.failure(Code.DENIED, f"not allowed to write {variable}", {"variable": variable}),
            )
        return None

    def walk(
        n: Node,
        here: ExecContext,
        resolved_map: dict[int, Resolved],
        receives_stdin: set[int],
        stack: tuple[str, ...],
        branch: bool = False,
    ) -> Preflight | None:
        def sub(x: Node, in_branch: bool = branch) -> Preflight | None:
            return walk(x, here, resolved_map, receives_stdin, stack, in_branch)

        match n:
            case Invocation():
                return check_invocation(n, here, resolved_map, receives_stdin, stack, branch=branch)
            case And(left, right) | Or(left, right) | Pipe(left, right):
                return sub(left) or sub(right)
            case Group(inner):
                return sub(inner)
            case Store(inner, _, _):
                return sub(inner) or check_store(n, here)
            case IfElse(_, then, else_):
                branches: list[Node] = [then] if else_ is None else [then, else_]
                return check_cond(n, here, resolved_map, stack) or check_branches(branches, sub)
            case Switch():
                return check_cond(n, here, resolved_map, stack) or check_branches(list(n.branches), sub)
            case ForEach(_, body, at):
                failure = check_cond(n, here, resolved_map, stack)
                if failure is None:
                    before = counted
                    inside = dataclasses.replace(here, in_loop=True)
                    failure = walk(body, inside, resolved_map, receives_stdin, stack, branch)
                    outcome.loops[stack[-1] if stack else "", at] = counted - before
                return failure
            case After(_, _, body):  # checked now, so a mistake shows at once, and again when it is due
                return check_cond(n, here, resolved_map, stack) or sub(body)
        return None

    def check_branches(branches: list[Node], sub: Callable[[Node, bool], Preflight | None]) -> Preflight | None:
        """Every branch is checked, but only one runs, so an `ifelse` or `switch` counts as its largest."""
        nonlocal counted
        start, largest = counted, 0
        for branch in branches:
            counted = start
            failure = sub(branch, True)
            if failure is not None:
                return failure
            largest = max(largest, counted - start)
        counted = start + largest
        return None

    failure = walk(node, ctx, outcome.resolved, stdin_receivers(node), ())
    outcome.commands = counted
    return failure if failure is not None else outcome
