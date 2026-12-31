"""`foreach` (ADR-0045) and what it shares with the list commands."""

from __future__ import annotations

from typing import Any

import pytest

from doomtp_bot.lang.parser import Context
from doomtp_bot.runtime.result import Code, ErrorCode
from doomtp_bot.runtime.variables import InMemoryVariableStore, VarKey
from tests.runtime.helpers import make_runtime, run

STORED: dict[str, Any] = {
    "points": {"alice": 40, "bob": 7},
    "total": {"alice": 100},
    "names": ["bob", "cat"],
    "empty": {},
}


def stored() -> InMemoryVariableStore:
    store = InMemoryVariableStore()
    store.data.update({VarKey("channel", "c1", name=name): value for name, value in STORED.items()})
    return store


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("foreach {channel.points} ( echo {$item[key]} has {$item[value]} )", "alice has 40, bob has 7"),
        ("foreach [1,2,3] ( calc $item * 2 )", "2, 4, 6"),
        ("foreach [1,2,3] (echo {_})", "1, 2, 3"),  # `_` starts as the item too
        ("sort {channel.points} | foreach ( echo {$item[key]} )", "bob, alice"),
        ("sort {channel.points} | foreach {_} ( echo {$item[key]} )", "bob, alice"),
        ("sort {channel.points} && echo hi && foreach {_1} ( echo {$item[key]} )", "bob, alice"),
        ("foreach [1,2,3] ( calc $item * 2 ) | sum", "12"),
        ("foreach [1,2,3] ( ifelse {$item == 2} ( echo two ) )", "two"),
        ("foreach [1,2] ( foreach [3,4] ( echo {$item} ) && echo {$item} )", "1, 2"),
        ("foreach [1,2] ( foreach [[5,6]] ( foreach {$item} ( echo {$item} ) ) )", "5, 6, 5, 6"),
        ("foreach [] ( echo x )", None),
        ("sort [] | foreach {_} ( echo x )", None),  # an empty result is a list, not a missing value
        ("sort {channel.empty} | foreach ( echo x ) | jointext { _ }", None),
        ("foreach {channel.empty} ( echo x )", None),
        ("sort [] | len {_}", "0"),
        ("sort [5] && random {_}", "5"),
        ("foreach [7,3] ( echo #{$itemnumber}: {$item} )", "#1: 7, #2: 3"),
        ('foreach [7,3] ( echo #{$itemnumber}: {$item} ) | jointext " | "', "#1: 7 | #2: 3"),
        ("foreach [7,3] ( foreach [1,1] ( echo x ) && echo {$itemnumber} )", "1, 2"),
        ("foreach [7,3] ( calc $itemnumber * 10 )", "10, 20"),
        ("ifelse {true} ( foreach [1] ( echo {$item} ) )", "1"),
        ("foreach [1,2] ( ( ifelse {$item == 1} ( echo a ) ( true ) ) && echo {_1 ?? none} )", "a, none"),
    ],
)
async def test_what_it_says(line: str, said: str | None) -> None:
    assert ((await run(make_runtime(store=stored()), "!" + line)).send or None) == said


@pytest.mark.parametrize(
    ("line", "code", "said"),
    [
        ("foreach hello ( echo x )", ErrorCode.E_TYPE, "needs a list or map"),
        ("foreach ( echo x )", ErrorCode.E_TYPE, "needs a list or map"),
        ("foreach {channel.nope} ( echo x )", ErrorCode.E_MISSING_VALUE, "channel.nope"),
        ("echo {$item}", ErrorCode.E_BAD_REFERENCE, "inside foreach"),
        ("echo {$itemnumber}", ErrorCode.E_BAD_REFERENCE, "{$itemnumber} is only there inside foreach"),
        ("sort [] | echo {_}", ErrorCode.E_MISSING_VALUE, "{_}"),  # text still has nothing to show
        ("foreach {$item} ( echo x )", ErrorCode.E_BAD_REFERENCE, "inside foreach"),
        ("foreach [1] ( echo x ) && echo {$item}", ErrorCode.E_BAD_REFERENCE, "inside foreach"),
        ("foreach [1] ( nope )", Code.UNKNOWN, "unknown command"),
        ("foreach [1] ( where [1] _ == $item )", ErrorCode.E_BAD_REFERENCE, "{$item}"),
        ("foreach [3,0,x] ( calc 6 / $item )", ErrorCode.E_TYPE, "needs a list or map"),  # not JSON
        ("foreach [3,0,1] ( calc 6 / $item )", ErrorCode.E_DIV_ZERO, "zero"),  # stops there
    ],
)
async def test_what_it_refuses(line: str, code: int, said: str) -> None:
    report = await run(make_runtime(store=stored()), "!" + line)
    assert report.result.code == code and said in (report.result.message or "")


async def test_it_writes_a_value_per_item() -> None:
    """The request: add the day's scores to the all-time ones, item by item."""
    store = stored()
    line = "!foreach {channel.points} ( calc (channel.total[$item[key]] ?? 0) + $item[value] -> channel.total[$item[key]] )"
    report = await run(make_runtime(store=store), line)
    assert report.result.data == [140, 7]
    assert store.data[VarKey("channel", "c1", name="total")] == {"alice": 140, "bob": 7}


async def test_every_turn_counts_toward_the_command_limit() -> None:
    """32 by default, refused before the first item has acted; a nested loop is counted when reached."""
    fits = "[" + ",".join("1" for _ in range(32)) + "]"
    assert (await run(make_runtime(), f"!foreach {fits} ( true )")).result.ok
    for line in (
        f"!foreach {fits[:-1]},1] ( echo x -> channel.x )",
        f"!foreach {fits} ( echo x -> channel.x ) && echo y",
        "!foreach [1,2,3,4,5,6] ( foreach [1,2,3,4,5,6] ( echo x -> channel.x ) )",
    ):
        store = InMemoryVariableStore()
        report = await run(make_runtime(store=store), line)
        assert report.result.code == ErrorCode.E_TOO_MANY, line
        assert "[1,2,3" in line or store.data == {}
    assert (await run(make_runtime(), "!foreach [1,2,3,4,5] ( foreach [1,2,3,4,5,6] ( echo x ) )")).result.ok


async def test_a_body_may_hold_one() -> None:
    from doomtp_bot.runtime.executor import ScopeArgs

    report = await run(
        make_runtime(), "foreach {args} ( echo {$item} )", context=Context.BODY, scope_args=ScopeArgs.of(("[1,2]",))
    )
    assert report.send == "1, 2"
