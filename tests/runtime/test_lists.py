"""The `lists` commands (ADR-0044): order, picks, sets and text."""

from __future__ import annotations

from typing import Any

import pytest

from doomtp_bot.lang.parser import Context
from doomtp_bot.modules import lists
from doomtp_bot.runtime.executor import ScopeArgs
from doomtp_bot.runtime.result import Code, ErrorCode
from doomtp_bot.runtime.spec import Example
from doomtp_bot.runtime.variables import InMemoryVariableStore, VarKey
from tests.runtime.helpers import make_runtime, run

PLAYERS = [{"n": "ann", "wins": 3, "games": 10}, {"n": "bob", "wins": 2, "games": 4}, {"n": "cat", "wins": 5}]
STORED: dict[str, Any] = {
    "nums": [3, "10", 7.5],
    "points": {"alice": 40, "bob": 7, "cat": 12},
    "players": PLAYERS,
    "nested": {"alice": {"pts": 1}, "bob": {"pts": 9}},
    "names": ["bob", "Alice", "cat"],
    "gaps": [2, None, 1],
    "none": [],
    "words": {"alice": "x"},
    "today": {"alice": 7, "dan": 1},
    "twins": [{"a": 1, "b": 2}, {"b": 2, "a": 1}],
}


async def say(text: str, **kwargs: Any) -> str | None:
    store = InMemoryVariableStore()
    store.data.update({VarKey("channel", "c1", name=name): value for name, value in STORED.items()})
    return (await run(make_runtime(store=store), text, **kwargs)).send


@pytest.mark.parametrize(
    ("line", "said"),
    [
        # the request this came from: the biggest, the second biggest
        ("sort {channel.nums} desc | echo {_[0]} then {_[1]}", "10 then 7.5"),
        ("sort {channel.nums}", "3, 7.5, 10"),
        ("sort {channel.nums} asc", "3, 7.5, 10"),
        ("sort [3,1,2] DESC", "3, 2, 1"),
        ("sort {channel.names}", "Alice, bob, cat"),
        ('split "b,2,a,10" , | sort', "2, 10, a, b"),
        ("sort {channel.gaps} desc", "2, 1, "),  # nothing to go by: last, whichever way
        ("sort {channel.none}", None),
        # maps
        ("sort {channel.points} desc", "alice: 40, cat: 12, bob: 7"),
        ("sort {channel.points} | echo {_[0][key]}={_[0][value]}", "bob=7"),
        ("sort {channel.points} desc by _[key]", "cat: 12, bob: 7, alice: 40"),
        ("sort {channel.nested} by _[value][pts] desc | echo {_[0][key]}", "bob"),
        # a custom order
        ("sort {channel.players} by _[wins] | echo {_[0][n]}", "bob"),
        ("sort {channel.players} desc by _[wins] / _[games] | echo {_[0][n]} {_[1][n]} {_[2][n]}", "bob ann cat"),
        ('sort {channel.players} desc by "(_[wins] + 1) * 2" | echo {_[0][n]}', "cat"),
        ('sort {channel.players} desc by _[n] == "ann" | echo {_[0][n]}', "ann"),
        ("sort {channel.names} by _:len | echo {_[-1]}", "Alice"),
        ("sort [1,2,3,4] by _ % 2", "2, 4, 1, 3"),  # equal ones keep their order
        ("sort [1,2,3,4] desc by _ % 2", "1, 3, 2, 4"),
        ("max 3 10 7", "10"),
        ("max -5", "-5"),
        ("min {channel.nums}", "3"),
        ("max {channel.points} | echo {_[key]}", "alice"),
        ("min {channel.players} by _[wins] | echo {_[n]}", "bob"),
        ("sort {channel.nums} | max", "10"),
        ("where {channel.nums} _ > 5", "10, 7.5"),
        ("where {channel.points} _[value] >= 10 | sort desc", "alice: 40, cat: 12"),
        ('where {channel.players} _[n] != "bob" and _[wins] >= 3 | each _[n]', "ann, cat"),
        ("where {channel.players} _[games] > 0 | each _[n]", "ann, bob"),  # cat has no games
        ("where {channel.names} _ in channel.points:keys", "bob, cat"),
        ('echo bob | where {channel.names} _ == "{_1}"', "bob"),
        ("where {channel.points} _[value] > 10 | max | echo {_[key]}", "alice"),
        ("sort {channel.points} | take 2 | sum", "19"),
        ("where [1,2] _ > 5", None),
        ("each [1,2,3] _ * 2", "2, 4, 6"),
        ("each {channel.points} _[value] + 1", "41, 8, 13"),
        ("each {channel.players} _[games] ?? 0 | sum", "14"),
        ("sort {channel.points} desc | each _[key]", "alice, cat, bob"),
        ('split "a bb" | each _:len', "1, 2"),
        ("sum {channel.points}", "59"),
        ("sum 1 2.5", "3.5"),
        ("sum []", "0"),
        ("avg 3 10 8", "7"),
        ("len {channel.nums}", "3"),
        ("len {channel.points}", "3"),
        ("len {channel.none}", "0"),
        ("where {channel.points} _[value] > 10 | len", "2"),
        ("sort [2,1] && len {_1}", "2"),
        ("sort {channel.nums} desc | take 2", "10, 7.5"),
        ("take [1,2,3] -2", "2, 3"),
        ("take [1,2,3] 0", None),
        ("reverse [1,2,3]", "3, 2, 1"),
        ("unique [1,1.0,2] | echo {_:len}", "2"),
        ("unique {channel.twins} | echo {_:len}", "1"),
        ("shuffle [1,2,3] | sort", "1, 2, 3"),
        ("union [1,2,3] [2,3,4]", "1, 2, 3, 4"),
        ("intersect [1,2,3] [2,3,4]", "2, 3"),
        ("difference [1,2,3] [2,3,4]", "1"),
        ("symdiff [1,2,3] [2,3,4]", "1, 4"),
        ("sort [2,1] | union [5]", "1, 2, 5"),
        ("union {channel.points:keys} {channel.names}", "alice, bob, cat, Alice"),
        ("merge {channel.points} {channel.today} add", "alice: 47, bob: 7, cat: 12, dan: 1"),
        ("merge {channel.points} {channel.today}", "alice: 7, bob: 7, cat: 12, dan: 1"),
        ("merge {channel.points} {channel.today} keep", "alice: 40, bob: 7, cat: 12, dan: 1"),
        ("merge {channel.points} {channel.today} MIN", "alice: 7, bob: 7, cat: 12, dan: 1"),
        ("merge {channel.points} {channel.today} max | echo {_[alice]}", "40"),
        ("merge {channel.nope ?? []} {channel.today} add", "alice: 7, dan: 1"),
        ("merge {channel.nested} {channel.nested} add | echo {_[bob][pts]}", "18"),
        ("where {channel.today} _[value] > 5 | merge {channel.points} add | echo {_[alice]}", "47"),
        ("merge {channel.points} {channel.today} add | sort desc | take 1", "alice: 47"),
        ("sort [2,1] && split b,a , && union {_1} {_2}", "1, 2, b, a"),  # a bare result is its list here
        ("sort [2,1] && echo so {_1}", "so 1, 2"),
        ('split "red, green,, blue" , | echo {_[1]}', "green"),
        ('split "a b  c" | echo {_:len}', "3"),
        ('jointext [1,2] " > "', "1 > 2"),
        ("sort {channel.points} | jointext", "bob: 7, cat: 12, alice: 40"),
    ],
)
async def test_what_they_say(line: str, said: str | None) -> None:
    assert (await say("!" + line) or None) == said


@pytest.mark.parametrize(
    ("line", "code", "said"),
    [
        ("sort hello", Code.USAGE, "expected a list or map"),
        ("sort [1] sideways", Code.USAGE, "usage: sort"),
        ("sort [1] by", Code.USAGE, "usage: sort"),
        ("sort {channel.players}", ErrorCode.E_TYPE, "say what to go by"),
        ("sort {channel.players} by _[score]", ErrorCode.E_MISSING_VALUE, "no item has a value for _[score]"),
        ("sort [1] by _ +", ErrorCode.E_EXPR_SYNTAX, "_ +:"),
        ('sort [1] by "{!random 1-6}"', None, None),
        ("where [1] _ == arg.1", ErrorCode.E_BAD_REFERENCE, "{arg.1}"),
        ("echo 1 | where [1] _ == _1", ErrorCode.E_BAD_REFERENCE, "{_1}"),
        ("where [1]", Code.USAGE, "usage: where"),
        ("each [1] _[x]", ErrorCode.E_TYPE, "can't index"),
        ("each {channel.players} _[games]", ErrorCode.E_MISSING_VALUE, "_[games] has no value for"),
        ("where [1] _ >", ErrorCode.E_EXPR_SYNTAX, "_ >:"),
        ("max []", ErrorCode.E_EMPTY, "it's empty"),
        ("avg []", ErrorCode.E_EMPTY, "it's empty"),
        ("sum 1 x", ErrorCode.E_TYPE, "sum needs numbers"),
        ("take [1,2]", Code.USAGE, "usage: take"),
        ("len hello", Code.USAGE, "expected a list or map"),
        ("len", Code.USAGE, "expected a list or map"),
        ("union [1] {channel.points}", Code.USAGE, "needs two lists"),
        ("union [1]", Code.USAGE, "needs two lists"),
        ("merge {channel.points}", Code.USAGE, "needs two maps"),
        ("merge add", Code.USAGE, "needs two maps"),
        ("merge {channel.points} {channel.nums}", Code.USAGE, "needs two maps"),
        ("merge {channel.points} {channel.words} add", ErrorCode.E_TYPE, "add needs numbers"),
    ],
)
async def test_what_they_refuse(line: str, code: int | None, said: str | None) -> None:
    if code is None:  # a placeholder runs before `sort` does, so only its text gets here
        assert await say("!" + line) == "1"
        return
    store = InMemoryVariableStore()
    store.data.update({VarKey("channel", "c1", name=name): value for name, value in STORED.items()})
    report = await run(make_runtime(store=store), "!" + line)
    assert report.result.code == code and said is not None and said in (report.result.message or "")


@pytest.mark.parametrize(
    "example",
    [e for c in lists.COMMANDS if c.spec.name != "shuffle" for e in c.spec.examples if "{channel." not in e.invocation],
    ids=lambda e: e.invocation,
)
async def test_the_examples_say_what_they_claim(example: Example) -> None:
    assert await say(example.rendered("!").invocation) == example.output


async def test_an_order_from_chat_cannot_run_a_command() -> None:
    """`by {arg.1}` hands `sort` text nobody checked in preflight, so it may only read."""
    args = ScopeArgs.of(("{!random 1-6}",))
    assert "can't run" in (await say("sort [2,1] by {arg.1}", context=Context.BODY, scope_args=args) or "")


async def test_sorting_leaves_the_stored_list_alone() -> None:
    store, key = InMemoryVariableStore(), VarKey("channel", "c1", name="nums")
    store.data[key] = [3, 1, 2]
    await run(make_runtime(store=store), "!sort {channel.nums} && shuffle {channel.nums} && reverse {channel.nums}")
    assert store.data[key] == [3, 1, 2]


async def test_an_all_time_score_board_of_hundreds_can_be_merged_and_sorted() -> None:
    store = InMemoryVariableStore()
    store.data[VarKey("channel", "c1", name="total")] = {f"chatter_number_{n}": n for n in range(1000)}
    line = "!merge {channel.total} {channel.total} add -> channel.total && sort {channel.total} desc | take 2"
    report = await run(make_runtime(store=store), line)
    assert report.send == "chatter_number_999: 1998, chatter_number_998: 1996"
