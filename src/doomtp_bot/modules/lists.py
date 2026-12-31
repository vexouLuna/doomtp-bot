"""`lists` module: sort, compare and combine lists and maps (ADR-0044). Like the sentinels they only work on
values, so they have no cooldown, role or switch.

A map counts as its entries, `{key, value}`, as it does for `random`. The list may be piped in instead of given.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from doomtp_bot.lang.ast import render_expr
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import parse_expression
from doomtp_bot.runtime import ops
from doomtp_bot.runtime.context import Args, CommandContext
from doomtp_bot.runtime.executor import Scope
from doomtp_bot.runtime.preflight import refs_in
from doomtp_bot.runtime.registry import Command, command
from doomtp_bot.runtime.result import CommandError, ErrorCode, Result
from doomtp_bot.runtime.spec import CommandSpec, Example, InputMode, LogLevel, Param
from doomtp_bot.runtime.values import collection, entries, is_entry, is_missing, render, show_item

MODULE = "lists"
_DIRECTIONS = ("asc", "desc")
_ITEMS = "[any]: the items; a map's are {key: str, value: any}"
_LIST = Param("1", "list", type="any", description="A list or map; left out, the one piped in")
_BY = "for each item, an expression where _ is the item: by _[points]"


def _spec(**kwargs: Any) -> CommandSpec:
    return CommandSpec(
        module=MODULE, log_level=LogLevel.OFF, input=InputMode.OPTIONAL, toggleable=False, fixed_policy=True, **kwargs
    )


# ── reading arguments ───────────────────────────────────────────────────────
class _Source(NamedTuple):
    items: list[Any]
    is_map: bool  # entries, `{key, value}`: a map's, or what an earlier command made of one
    rest: int  # the first argument after the list


def _source(args: Args, stdin: Result | None) -> _Source:
    """The items to work on: the first argument's, or the piped result's when that isn't a list or map."""
    for value, rest in ((args["list"], 1), (stdin.data if stdin is not None else None, 0)):
        found = collection(value)
        if isinstance(found, dict):
            return _Source(entries(found), True, rest)
        if found is not None:
            return _Source(found, bool(found) and all(map(is_entry, found)), rest)
    raise CommandError("expected a list or map")


def _numbers_or_items(args: Args, stdin: Result | None) -> _Source:
    """`max 3 7 5` as well as `max {channel.scores}`."""
    words = args.values
    if words and words[0].lower() != "by" and collection(args["list"]) is None:
        return _Source([ops.literal(word) for word in words], False, len(words))
    return _source(args, stdin)


def _values(source: _Source) -> list[Any]:
    return [item["value"] for item in source.items] if source.is_map else source.items


# ── results ─────────────────────────────────────────────────────────────────
def _said(items: list[Any]) -> Result:
    return Result.success(", ".join(show_item(item) for item in items), items)


def _empty() -> CommandError:
    return CommandError("nothing to pick from: it's empty", ErrorCode.E_EMPTY, {"error": "E_EMPTY"})


# ── order ───────────────────────────────────────────────────────────────────
def _order(value: Any) -> tuple[int, float, str]:
    """Numbers (and numeric text) by size, then text by the alphabet, capitals ignored."""
    number = ops.as_number(value)
    if number is not None:
        return 0, number, ""
    if isinstance(value, (list, dict)):
        raise CommandError("lists and maps have no order: say what to go by, like by _[points]", ErrorCode.E_TYPE)
    return 1, 0, render(value).casefold()


def _how(args: Args, start: int, usage: str) -> tuple[str | None, str | None]:
    """`[asc|desc] [by <expression>]`, the direction first or last: (direction, expression)."""
    words, end, direction = args.values, len(args.values), None
    if start < end and words[start].lower() in _DIRECTIONS:
        direction, start = words[start].lower(), start + 1
    elif start < end and words[-1].lower() in _DIRECTIONS:
        direction, end = words[-1].lower(), end - 1
    if start == end:
        return direction, None
    if words[start].lower() != "by" or start + 1 == end:
        raise CommandError(f"usage: {usage}")
    return direction, _typed(args, start + 1, end)


def _typed(args: Args, start: int, end: int) -> str:
    """The expression in arguments `start` to `end`."""
    if end - start == 1:  # quoted as a whole, or a single word
        return args.values[start]
    # Several: the text as typed, so the quotes inside it are still there.
    return args.raw_text[args.raw_offsets[start] : args.raw_offsets[end] if end < len(args.values) else None]


async def _evaluate(ctx: CommandContext, items: list[Any], text: str) -> list[Any]:
    """The expression's value for each item, with `_` as the item."""
    try:
        expr = parse_expression(text)
    except ParseError as exc:
        raise CommandError(f"{text}: {exc.hint or exc}", ErrorCode[exc.code.value]) from exc
    for ref in refs_in(expr):
        if (
            ref.root in ("arg", "args", "$item", "$itemnumber") or ref.root[1:].isdigit()
        ):  # the caller's, which only its own text can read
            name = render_expr(ref)
            raise CommandError(
                f'{name} needs braces here: {{{name}}}, or "{{{name}}}" for text', ErrorCode.E_BAD_REFERENCE
            )
    runtime = ctx.exec.services.runtime
    assert runtime is not None
    return [
        await runtime.executor.evaluate(expr, ctx.exec, Scope({}), Result.success(render(item), item)) for item in items
    ]


async def _ranked(ctx: CommandContext, source: _Source, by: str | None) -> tuple[list[tuple[Any, Any]], list[Any]]:
    """Each item with what it is ordered by, and the items that have nothing to order by."""
    keys = _values(source) if by is None else await _evaluate(ctx, source.items, by)
    pairs = list(zip(source.items, keys, strict=True))
    ranked = [(item, _order(key)) for item, key in pairs if not is_missing(key)]
    if by is not None and pairs and not ranked:
        raise CommandError(f"no item has a value for {by}", ErrorCode.E_MISSING_VALUE)
    return ranked, [item for item, key in pairs if is_missing(key)]


SORT_USAGE = "sort [list] [asc|desc] [by <expression>]"


@command(
    _spec(
        name="sort",
        summary="Put a list or map in order",
        description=(
            "Smallest first, or biggest first with desc. Numbers come before text, and items with nothing to "
            f"go by come last. A map is ordered by its values. by sets the order yourself: {_BY}, or "
            "by _[wins] / _[games]. For a map, _ is an entry: by _[key], or by _[value][points]. "
            "Then {_[0]} is the first item, {_[1]} the second, {_[-1]} the last."
        ),
        params=(_LIST, Param("2+", "order", description="asc or desc, then by and an expression")),
        data_schema={"": _ITEMS},
        examples=(
            Example("{sign}sort [3,10,7] desc | echo first {_[0]}, second {_[1]}", "first 10, second 7"),
            Example(
                "{sign}sort {channel.points} desc | echo {_[0][key]} leads with {_[0][value]}", "alice leads with 40"
            ),
            Example("{sign}sort {channel.players} desc by _[wins] / _[games]", "(the players, best win rate first)"),
        ),
    )
)
async def sort_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source = _source(args, stdin)
    direction, by = _how(args, source.rest, SORT_USAGE)
    ranked, rest = await _ranked(ctx, source, by)
    ranked.sort(key=lambda pair: pair[1], reverse=direction == "desc")
    return _said([item for item, _ in ranked] + rest)


def _extreme(name: str, pick: Callable[..., Any], word: str) -> Command:
    usage = f"{name} [list or numbers] [by <expression>]"

    async def handler(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
        source = _numbers_or_items(args, stdin)
        direction, by = _how(args, source.rest, usage)
        if direction is not None:
            raise CommandError(f"usage: {usage}")
        ranked, _ = await _ranked(ctx, source, by)
        if not ranked:
            raise _empty()
        item = pick(ranked, key=lambda pair: pair[1])[0]
        return Result.success(show_item(item), item)

    handler.__name__ = f"{name}_cmd"
    return command(
        _spec(
            name=name,
            summary=f"The {word} of some numbers, or of a list or map",
            description=f"The first one when several are equal. by goes by something else: {_BY}.",
            params=(_LIST, Param("2+", "more", description="More numbers, or by and an expression")),
            data_schema={"": "any: the item; for a map {key: str, value: any}"},
            examples=(
                Example(f"{{sign}}{name} 3 10 7", "10" if name == "max" else "3"),
                Example(f"{{sign}}{name} {{channel.points}} | echo {{_[key]}}", "alice" if name == "max" else "bob"),
            ),
        )
    )(handler)


max_cmd = _extreme("max", max, "biggest")
min_cmd = _extreme("min", min, "smallest")


@command(
    _spec(
        name="sum",
        summary="Add up some numbers, or a list or a map's values",
        params=(_LIST, Param("2+", "more", description="More numbers")),
        data_schema={"": "int or float"},
        examples=(Example("{sign}sum [3,10,7]", "20"),),
    )
)
async def sum_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    total = _total(_values(_numbers_or_items(args, stdin)), "sum")
    return Result.success(render(total), total)


@command(
    _spec(
        name="avg",
        summary="The average of some numbers, or of a list or a map's values",
        params=(_LIST, Param("2+", "more", description="More numbers")),
        data_schema={"": "float"},
        examples=(Example("{sign}avg 3 10 8", "7"),),
    )
)
async def avg_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    values = _values(_numbers_or_items(args, stdin))
    if not values:
        raise _empty()
    mean = _total(values, "avg") / len(values)
    return Result.success(render(mean), mean)


@command(
    _spec(
        name="len",
        summary="How many items a list or map has",
        description="Inside a placeholder, :len does the same: {channel.points:len}.",
        params=(_LIST,),
        data_schema={"": "int"},
        examples=(
            Example("{sign}len [3,10,7]", "3"),
            Example("{sign}where {channel.points} _[value] > 10 | len", "2"),
        ),
    )
)
async def len_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source = _source(args, stdin)
    if args.values[source.rest :]:
        raise CommandError("usage: len [list]")
    count = len(source.items)
    return Result.success(str(count), count)


def _total(values: Sequence[Any], name: str) -> int | float:
    return ops.checked(sum(ops.number(value, name) for value in values))


# ── picking and arranging ───────────────────────────────────────────────────
def _per_item(args: Args, stdin: Result | None, name: str) -> tuple[_Source, str]:
    source = _source(args, stdin)
    if source.rest == len(args.values):
        raise CommandError(f"usage: {name} [list] <expression>")
    return source, _typed(args, source.rest, len(args.values))


@command(
    _spec(
        name="where",
        summary="The items of a list or map that pass a test",
        description=(
            "Keeps an item when the expression is true for it, with _ as the item: _ > 10, or _[wins] >= 3. For a "
            "map, _ is an entry: _[value] > 10. An item the expression has no value for is left out."
        ),
        params=(_LIST, Param("2+", "expression", description="The test, e.g. _ > 10")),
        data_schema={"": _ITEMS},
        examples=(
            Example("{sign}where [3,10,7] _ > 5", "10, 7"),
            Example("{sign}where {channel.points} _[value] >= 10 | sort desc", "alice: 40, cat: 12"),
        ),
    )
)
async def where_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source, test = _per_item(args, stdin, "where")
    values = await _evaluate(ctx, source.items, test)
    kept = zip(source.items, values, strict=True)
    return _said([item for item, value in kept if not is_missing(value) and ops.holds(value)])


@command(
    _spec(
        name="each",
        summary="Change every item of a list or map",
        description=(
            "A list of what the expression gives for each item, with _ as the item: _ * 2, or _[name]. For a map, _ "
            "is an entry, {key, value}. Fails if an item has no value for it; give one with ??, as in _[wins] ?? 0."
        ),
        params=(_LIST, Param("2+", "expression", description="What to make of each, e.g. _ * 2")),
        data_schema={"": "[any]: the new items"},
        examples=(
            Example("{sign}each [1,2,3] _ * 2", "2, 4, 6"),
            Example("{sign}sort {channel.points} desc | each _[key]", "alice, cat, bob"),
        ),
    )
)
async def each_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source, change = _per_item(args, stdin, "each")
    values = await _evaluate(ctx, source.items, change)
    for item, value in zip(source.items, values, strict=True):
        if is_missing(value):
            raise CommandError(f"{change} has no value for {show_item(item)[:50]}", ErrorCode.E_MISSING_VALUE)
    return _said(values)


@command(
    _spec(
        name="take",
        summary="The first few items of a list, or the last few",
        params=(_LIST, Param("2", "count", description="How many; -3 is the last three")),
        data_schema={"": _ITEMS},
        examples=(Example("{sign}sort [3,10,7,1] desc | take 3", "10, 7, 3"),),
    )
)
async def take_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source = _source(args, stdin)
    words = args.values[source.rest :]
    count = ops.as_number(words[0]) if len(words) == 1 else None
    if not isinstance(count, int):
        raise CommandError("usage: take [list] <count>")
    return _said(source.items[:count] if count >= 0 else source.items[count:])


def _arrange(
    name: str, summary: str, change: Callable[[CommandContext, list[Any]], list[Any]], example: Example
) -> Command:
    async def handler(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
        source = _source(args, stdin)
        if args.values[source.rest :]:
            raise CommandError(f"usage: {name} [list]")
        return _said(change(ctx, source.items))

    handler.__name__ = f"{name}_cmd"
    spec = _spec(name=name, summary=summary, params=(_LIST,), data_schema={"": _ITEMS}, examples=(example,))
    return command(spec)(handler)


def _same(value: Any) -> tuple[str, Any]:
    """What two items share when `==` calls them equal, so 1, 1.0 and the text 1 are one item."""
    number = ops.as_number(value)
    if number is not None:
        return "number", number
    if isinstance(value, (list, dict)):
        return "json", json.dumps(value, sort_keys=True)
    return "text", render(value)


def _unique(items: list[Any]) -> list[Any]:
    first: dict[Any, Any] = {}
    for item in items:
        first.setdefault(_same(item), item)
    return list(first.values())


# ── sets ────────────────────────────────────────────────────────────────────
def _outside(items: list[Any], other: list[Any]) -> list[Any]:
    there = {_same(item) for item in other}
    return [item for item in items if _same(item) not in there]


def _inside(items: list[Any], other: list[Any]) -> list[Any]:
    there = {_same(item) for item in other}
    return [item for item in items if _same(item) in there]


def _set(name: str, summary: str, combine: Callable[[list[Any], list[Any]], list[Any]], said: str) -> Command:
    async def handler(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
        given = [args["left"], args["right"]]
        if len(args.values) == 1 and stdin is not None:  # the left list is piped in
            given = [stdin.data, args["left"]]
        left, right = (collection(value) for value in given)
        if not isinstance(left, list) or not isinstance(right, list):
            raise CommandError(f"{name} needs two lists; {{x:keys}} and {{x:values}} give a map's")
        return _said(_unique(combine(left, right)))

    handler.__name__ = f"{name}_cmd"
    return command(
        _spec(
            name=name,
            summary=summary,
            description="Each item once, in the order they came. With one list, the other is the one piped in.",
            params=(Param("1", "left", type="any", required=True), Param("2", "right", type="any")),
            data_schema={"": "[any]: the items"},
            examples=(Example(f"{{sign}}{name} [1,2,3] [2,3,4]", said),),
        )
    )(handler)


# ── maps ────────────────────────────────────────────────────────────────────
_BOTH: dict[str, Callable[[Any, Any], Any]] = {
    "replace": lambda old, new: new,
    "keep": lambda old, new: old,
    "add": lambda old, new: ops.checked(ops.number(old, "add") + ops.number(new, "add")),
    "max": lambda old, new: max(old, new, key=_order),
    "min": lambda old, new: min(old, new, key=_order),
}


def _merged(left: dict[str, Any], right: dict[str, Any], how: str) -> dict[str, Any]:
    out = dict(left)
    for key, new in right.items():
        old = out.get(key)
        if key not in out:
            out[key] = new
        elif how in ("add", "max", "min") and isinstance(old, dict) and isinstance(new, dict):
            out[key] = _merged(old, new, how)  # {wins, games} for each player
        else:
            out[key] = _BOTH[how](old, new)
    return out


def _as_map(value: Any) -> dict[str, Any] | None:
    """A map, or the entries `sort` or `where` made of one; so `[]` is an empty map."""
    found = collection(value)
    if isinstance(found, list) and all(map(is_entry, found)):
        return {render(entry["key"]): entry["value"] for entry in found}
    return found if isinstance(found, dict) else None


@command(
    _spec(
        name="merge",
        summary="Put two maps together",
        description=(
            "Every key of both. For a key in both, the second map's value replaces the first's, or: add adds the two "
            "numbers, max and min pick one, and keep leaves the first. Use ?? [] for a map that may not exist yet. "
            "With one map, the first is the one piped in."
        ),
        params=(
            Param("1", "left", type="any", required=True),
            Param("2", "right", type="any"),
            Param("3", "how", description="add, max, min, keep or replace"),
        ),
        data_schema={"": "map: the keys and values of both"},
        examples=(
            Example("{sign}merge {channel.alltime ?? []} {channel.today} add -> channel.alltime", "alice: 47, bob: 9"),
        ),
    )
)
async def merge_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    given, how = [args["left"], args["right"], args["how"]][: len(args.values)], "replace"
    if args.values[-1].lower() in _BOTH:
        how = args.values[-1].lower()
        given.pop()
    if len(given) == 1 and stdin is not None:
        given.insert(0, stdin.data)
    maps = [_as_map(value) for value in given]
    if len(maps) != 2 or maps[0] is None or maps[1] is None:
        raise CommandError("merge needs two maps, then maybe add, max, min, keep or replace")
    merged = _merged(maps[0], maps[1], how)
    return Result.success(", ".join(show_item(entry) for entry in entries(merged)), merged)


# ── text ────────────────────────────────────────────────────────────────────
@command(
    _spec(
        name="split",
        summary="Cut text into a list",
        description=(
            "Cuts at every separator, or at spaces without one. Spaces around an item and empty items go. It is "
            'also how to type a list of words, as chat drops the quotes of ["a","b"].'
        ),
        params=(
            Param("1", "text", required=True, description="The text; quote it if it has spaces"),
            Param("2", "separator", description="What to cut at"),
        ),
        data_schema={"": "[str]: the pieces"},
        examples=(Example('{sign}split "red, green, blue" , | echo {_[1]}', "green"),),
    )
)
async def split_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    pieces = args["text"].split(args["separator"] or None)
    return _said([piece.strip() for piece in pieces if piece.strip()])


@command(
    _spec(
        name="jointext",
        summary="Put a list together as text",
        description="Joined with a comma and a space, or with the separator given; quote one that has spaces.",
        params=(_LIST, Param("2+", "separator", description="What goes between the items")),
        data_schema={"": "str: the text"},
        examples=(Example('{sign}jointext [1,2,3] " > "', "1 > 2 > 3"),),
    )
)
async def jointext_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    source = _source(args, stdin)
    text = (" ".join(args.values[source.rest :]) or ", ").join(show_item(item) for item in source.items)
    return Result.success(text, text)


def _shuffled(ctx: CommandContext, items: list[Any]) -> list[Any]:
    return ctx.rng.sample(items, len(items))


COMMANDS: tuple[Command, ...] = (
    sort_cmd,
    max_cmd,
    min_cmd,
    sum_cmd,
    avg_cmd,
    len_cmd,
    where_cmd,
    each_cmd,
    take_cmd,
    _arrange(
        "reverse", "Turn a list around", lambda _, items: items[::-1], Example("{sign}reverse [1,2,3]", "3, 2, 1")
    ),
    _arrange("shuffle", "Mix up a list", _shuffled, Example("{sign}shuffle [1,2,3]", "2, 3, 1")),
    _arrange(
        "unique", "A list without its repeats", lambda _, items: _unique(items), Example("{sign}unique [1,2,1]", "1, 2")
    ),
    _set("union", "The items in either list", lambda a, b: a + b, "1, 2, 3, 4"),
    _set("intersect", "The items in both lists", _inside, "2, 3"),
    _set("difference", "The items of the first list that aren't in the second", _outside, "1"),
    _set("symdiff", "The items in only one of the lists", lambda a, b: _outside(a, b) + _outside(b, a), "1, 4"),
    merge_cmd,
    split_cmd,
    jointext_cmd,
)
