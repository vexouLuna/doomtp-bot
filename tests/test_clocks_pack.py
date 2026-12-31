"""The `clocks` pack: named timers as commands the bot publishes, kept in `publisher.channel.clocks`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from doomtp_bot.core.outbox import Outbox
from doomtp_bot.filters.service import FilterService
from doomtp_bot.runtime.result import Code
from doomtp_bot.triggers.runner import TriggerRunner
from doomtp_bot.triggers.service import TriggerService
from doomtp_bot.triggers.timers import ChatActivity, TimerScheduler
from scripts.starter_pack import CLOCKS, CLOCKS_PACK, MAX_CLOCKS
from tests.customcmds.test_customcmds import CHANNEL_ID
from tests.customcmds.test_packs import OTHER_CHANNEL, Harness, h  # noqa: F401
from tests.fakes import SETUP, FakeClock
from tests.test_pack_triggers import Sender
from tests.test_starter_pack import _install

START = 1_800_000_000


@pytest.fixture
async def clock(h: Harness, monkeypatch: pytest.MonkeyPatch) -> FakeClock:  # noqa: F811
    """The pack installed, and the time of every run in the test's hands."""
    now = FakeClock(START)
    make = h.runtime.make_context

    def make_context(**kwargs: Any) -> Any:
        return make(**({"clock": now} | kwargs))

    monkeypatch.setattr(h.runtime, "make_context", make_context)
    assert f"publish {CLOCKS_PACK} globally" in await _install(h)
    return now


async def test_a_clock_counts_up_and_stands_still_while_paused(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    assert await h.say("alice", "!clock") == "no clocks. Start one with !clockstart <name> [length]"
    assert await h.say("mod", "!clockstart run") == "▶ run started"
    assert await h.say("alice", "!clock run") == "▶ run: 0s"
    clock.now += 65
    assert await h.say("alice", "!clock run") == "▶ run: 1m 5s"
    assert await h.say("mod", "!clockresume run") == "run is already running"
    assert await h.say("mod", "!clockpause run") == "⏸ run: 1m 5s"
    clock.now += 3600
    assert await h.say("mod", "!clockpause run") == "run is already paused"
    assert await h.say("mod", "!clockresume run") == "▶ run: 1m 5s"
    clock.now += 10
    assert await h.say("mod", "!clockpause run") == "⏸ run: 1m 15s"  # a second pause adds to the first
    assert await h.say("mod", "!clockstop run") == "⏹ stopped: ⏸ run: 1m 15s"
    gone = await h.run("alice", "!clock run")
    assert gone.send == "there is no clock named run"
    assert gone.result is not None and gone.result.code == Code.NOT_FOUND


async def test_a_clock_paused_at_zero_can_be_resumed(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    await h.say("mod", "!clockstart run")
    assert await h.say("mod", "!clockpause run") == "⏸ run: 0s"
    clock.now += 60
    assert await h.say("mod", "!clockresume run") == "▶ run: 0s"
    clock.now += 5
    assert await h.say("alice", "!clock run") == "▶ run: 5s"


async def test_clocks_run_on_their_own(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    await h.say("mod", "!clockstart raid 10m")
    await h.say("mod", "!clockstart run")
    clock.now += 180
    assert await h.say("mod", "!clockpause raid") == "⏸ raid: 7m left"
    clock.now += 60
    assert await h.say("alice", "!clock raid") == "⏸ raid: 7m left"
    assert await h.say("alice", "!clock run") == "▶ run: 4m"
    assert await h.say("alice", "!clock") == "clocks: raid, run"
    assert await h.say("alice", "!clock", OTHER_CHANNEL) == "no clocks. Start one with !clockstart <name> [length]"
    assert await h.say("mod", "!clockstart raid 5m") == "▶ raid started"  # starts it over
    assert await h.say("alice", "!clock raid") == "▶ raid: 5m left"


@pytest.mark.parametrize("paused", [False, True])
async def test_adjust_moves_the_time_run(h: Harness, clock: FakeClock, paused: bool) -> None:  # noqa: F811
    icon = "⏸" if paused else "▶"
    await h.say("mod", "!clockstart run")
    await h.say("mod", "!clockstart raid 10m")
    clock.now += 300
    if paused:
        await h.say("mod", "!clockpause run")
        await h.say("mod", "!clockpause raid")
    assert await h.say("mod", "!clockadjust run - 2m") == f"{icon} run: 3m"
    assert await h.say("mod", "!clockadjust run + 1m30s") == f"{icon} run: 4m 30s"
    assert await h.say("mod", "!clockadjust raid - 2m") == f"{icon} raid: 7m left"  # run less, so more is left
    assert await h.say("mod", "!clockadjust run - 10m") == "run has only run 4m 30s"
    assert await h.say("mod", "!clockadjust run - 4m30s") == f"{icon} run: 0s"
    assert await h.say("mod", "!clockadjust raid + 1h") == "⏰ raid: time's up"


async def test_bad_input_changes_nothing(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    usage = "usage: !clockstart <name> [length] [paused], like !clockstart raid 10m"
    assert await h.say("mod", "!clockstart 10m") == usage  # the name was forgotten
    assert await h.say("mod", "!clockstart " + "x" * 26) == usage
    for line in ("!clockstart", "!clockstart raid soon", "!clockadjust raid -2m", "!clockpause"):
        report = await h.run("mod", line)
        assert report.result is not None and report.result.code == Code.USAGE, line
    for line in ("!clockpause nope", "!clockresume nope", "!clockstop nope", "!clockadjust nope - 2m"):
        assert await h.say("mod", line) == "there is no clock named nope", line
    assert (await h.say("mod", "!clockadjust nope x 2m") or "").startswith("usage: !clockadjust <name> <+|-> <time>")
    assert (await h.say("alice", "!clock") or "").startswith("no clocks")


async def test_what_would_break_the_alarm_is_refused(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    for name in (r"a\"b", r"a\\b"):
        assert await h.say("mod", f"!clockstart {name}") == "a clock's name can't have \" or \\ in it"
    huge = "9" * 18
    assert await h.say("mod", f"!clockstart raid {huge}") == "a clock counts down from at most 100 days"
    assert await h.say("mod", "!clockstart raid 2400h") == "▶ raid started"
    assert await h.say("mod", f"!clockadjust raid + {huge}") == "adjust by at most 100 days"
    assert await h.say("alice", "!clock raid") == "▶ raid: 100d left"


async def test_a_channel_has_a_limited_number_of_clocks(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    for i in range(MAX_CLOCKS):
        assert await h.say("mod", f"!clockstart c{i}") == f"▶ c{i} started"
    assert await h.say("mod", "!clockstart more") == (
        f"there are {MAX_CLOCKS} clocks already. Stop one first: c0, c1, c2, c3, c4"
    )
    assert await h.say("mod", "!clockstart c0 5m") == "▶ c0 started"  # starting one over still works
    await h.say("mod", "!clockstop c1")
    assert await h.say("mod", "!clockstart more") == "▶ more started"


async def test_only_moderators_change_clocks(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    await h.say("mod", "!clockstart run")
    for derived in CLOCKS:
        if derived.name == "clock":
            continue
        report = await h.run("alice", f"!{derived.name} run - 1s")
        expected = Code.UNKNOWN if derived.internal else Code.DENIED
        assert report.result is not None and report.result.code == expected, derived.name
    assert await h.say("alice", "!clock run") == "▶ run: 0s"


@pytest.fixture
async def tick(h: Harness, clock: FakeClock) -> Callable[[], Awaitable[list[str]]]:  # noqa: F811
    """`!timer add 60s clockalarm` in the channel; each call is its next firing, and gives what it said."""
    await h.policy.mutate(lambda repo: repo.set_channel_field(CHANNEL_ID, "status", "joined", SETUP))
    filters = FilterService(h.dbs.bot)
    await filters.reload()
    triggers = TriggerService(h.dbs.bot, filters=filters, scope=h.policy)
    await triggers.reload()
    triggers.parser_params = h.runtime.parser_params
    h.runtime.services.triggers = triggers  # type: ignore[attr-defined]
    assert (await h.say("mod", "!timer add 60s clockalarm") or "").endswith("every 60s")
    sender, mono = Sender(), FakeClock()
    runner = TriggerRunner(runtime=h.runtime, policy=h.policy, outbox=Outbox(sender, None))
    scheduler = TimerScheduler(triggers=triggers, runner=runner, policy=h.policy, activity=ChatActivity(), clock=mono)
    await scheduler.tick()

    async def fire() -> list[str]:
        sender.sent.clear()
        mono.now += 61
        assert len(await scheduler.tick()) == 1
        return [text for _, text in sender.sent]

    return fire


async def test_the_alarm_rings_once_for_each_countdown(
    h: Harness,  # noqa: F811
    clock: FakeClock,
    tick: Callable[[], Awaitable[list[str]]],
) -> None:
    assert await tick() == []  # no clocks yet
    for line in ("up", "paused 1m", "first 2m", "later 1h", "second 2m"):
        await h.say("mod", f"!clockstart {line}")
    await h.say("mod", "!clockpause paused")
    clock.now += 119
    assert await tick() == []
    clock.now += 1
    assert await h.say("alice", "!clock first") == "⏰ first: time's up"  # exact, before the alarm
    rung = await tick() + await tick()  # one a firing
    assert sorted(rung) == ["⏰ first: time's up!", "⏰ second: time's up!"]
    assert await tick() == []
    assert await h.say("alice", "!clock") == "clocks: up, paused, later"
    assert await h.say("alice", "!clock paused") == "⏸ paused: 1m left"


@pytest.mark.parametrize(
    "name",
    ["boss-1", '"my raid"', "1st", "it's", "🔥", "a.b", "a]b", "a+b", "_", "chatter.x", r"\{x}", "true"],
)
async def test_any_name_can_ring_and_be_stopped(
    h: Harness,  # noqa: F811
    clock: FakeClock,
    tick: Callable[[], Awaitable[list[str]]],
    name: str,
) -> None:
    said = name.strip('"').removeprefix("\\")
    await h.say("mod", f"!clockstart {name} 1m")
    await h.say("mod", "!clockstart after 1m")
    clock.now += 60
    assert sorted(await tick() + await tick()) == sorted([f"⏰ {said}: time's up!", "⏰ after: time's up!"])
    assert await tick() == []
    assert await h.say("mod", f"!clockstart {name}") == f"▶ {said} started"
    assert await h.say("mod", f"!clockstop {name}") == f"⏹ stopped: ▶ {said}: 0s"
    assert (await h.say("alice", "!clock") or "").startswith("no clocks")


async def test_the_last_clock_a_channel_can_have_rings_too(
    h: Harness,  # noqa: F811
    clock: FakeClock,
    tick: Callable[[], Awaitable[list[str]]],
) -> None:
    for i in range(MAX_CLOCKS):
        await h.say("mod", f"!clockstart c{i}" + (" 1m" if i == MAX_CLOCKS - 1 else ""))
    clock.now += 60
    assert await tick() == [f"⏰ c{MAX_CLOCKS - 1}: time's up!"]


async def test_a_clock_can_be_set_paused(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    assert await h.say("mod", "!clockstart run paused") == "⏸ run is set, paused"
    assert await h.say("mod", "!clockstart raid 10m paused") == "⏸ raid is set, paused"
    clock.now += 60
    assert await h.say("alice", "!clock run") == "⏸ run: 0s"
    assert await h.say("alice", "!clock raid") == "⏸ raid: 10m left"
    assert await h.say("mod", "!clockresume raid") == "▶ raid: 10m left"
    clock.now += 60
    assert await h.say("alice", "!clock raid") == "▶ raid: 9m left"
    assert await h.say("mod", "!clockstart raid 90") == "▶ raid started"  # a bare number is seconds
    assert await h.say("alice", "!clock raid") == "▶ raid: 1m 30s left"
    for bad in ("raid paused 10m", "raid 10m stopped", "raid -5", "raid 1.5", "raid " + "9" * 19):
        report = await h.run("mod", f"!clockstart {bad}")
        assert report.result is not None and report.result.code == Code.USAGE, bad


async def test_a_clock_returns_its_time_in_parts(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    parts = "echo {_1[name]} {_1[seconds]} {_1[milliseconds]} {_1[running]} {_1[length]}"
    clock.now += 0.4
    assert await h.say("mod", f"!clockstart run && {parts}") == "run 0 0 true 0"
    assert await h.say("mod", f"!clockstart raid 1m paused && {parts}") == "raid 60 60000 false 60"
    clock.now += 65.25
    assert await h.say("alice", f"!clock run && {parts}") == "run 65 65250 true 0"
    await h.say("mod", "!clockresume raid")
    clock.now += 0.25
    assert await h.say("mod", f"!clockpause raid && {parts}") == "raid 60 59750 false 60"
    assert await h.say("alice", "!clock raid") == "⏸ raid: 1m left"  # rounded up, as `seconds` is
    assert await h.say("mod", f"!clockstop raid && {parts}") == "raid 60 59750 false 60"
    await h.say("mod", "!clockstart raid 1s")
    clock.now += 2
    assert await h.say("alice", f"!clock raid && {parts}") == "raid 0 0 true 1"


async def test_a_clock_from_before_milliseconds_still_runs(h: Harness, clock: FakeClock) -> None:  # noqa: F811
    await h.say("mod", "!clockstart raid 10m")
    await h.dbs.bot.execute(
        "UPDATE variables SET value = %s WHERE name = 'clocks'",
        (f'{{"raid":{{"from":{START},"held":0,"len":600}}}}',),
    )
    clock.now += 60.5
    assert await h.say("alice", "!clock raid") == "▶ raid: 9m left"
    assert await h.say("mod", "!clockpause raid") == "⏸ raid: 9m left"
