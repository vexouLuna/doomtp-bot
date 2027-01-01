"""`after` (ADR-0047): scheduling, names, cancelling, limits, and what is asked again when a block is due."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from doomtp_bot.core.outbox import Outbox, SendResult
from doomtp_bot.customcmds.packs import PackService
from doomtp_bot.customcmds.resolution import CustomCommandLoader
from doomtp_bot.customcmds.service import CustomCommandService
from doomtp_bot.delays import store as store_module
from doomtp_bot.delays.runner import DelayRunner
from doomtp_bot.delays.store import DelayedRuns
from doomtp_bot.filters.service import FilterService
from doomtp_bot.modules import builtin_registry
from doomtp_bot.modules.services import BotServices
from doomtp_bot.policy.service import PolicyService
from doomtp_bot.runtime.engine import RunReport, Runtime
from doomtp_bot.runtime.result import Code, ErrorCode
from doomtp_bot.storage.db import Databases
from doomtp_bot.triggers.runner import TriggerRunner
from doomtp_bot.triggers.service import TriggerService
from doomtp_bot.variables.store import PostgresVariableStore
from tests.fakes import SETUP, TickingClock, policy_with_channels

HERE = ("100", "doomtp")
OWNER = "900"
PEOPLE = {"mod": "300", "alice": "400", "bob": "401", "owner": OWNER}


@dataclass
class Sender:
    sent: list[str] = field(default_factory=list)

    async def send_chat(self, channel_id: str, text: str, reply_to: str | None) -> SendResult:
        self.sent.append(text)
        return SendResult(f"t{len(self.sent)}")


@dataclass
class Log:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def command_run(self, **row: Any) -> None:
        self.rows.append(row)


@dataclass
class Harness:
    dbs: Databases
    policy: PolicyService
    customcmds: CustomCommandService
    packs: PackService
    triggers: TriggerService
    now: list[int]
    sender: Sender = field(default_factory=Sender)
    log: Log = field(default_factory=Log)

    async def boot(self) -> None:
        """What a start of the bot does; a second one is a restart."""
        self.delayed = DelayedRuns(self.dbs.bot, clock_ms=lambda: self.now[0])
        await self.delayed.reload()
        self.runtime = Runtime(
            builtin_registry(),
            policy=self.policy,
            store=PostgresVariableStore(self.dbs.bot),
            custom=CustomCommandLoader(self.customcmds, self.packs),
            services=BotServices(
                policy=self.policy,
                customcmds=self.customcmds,
                packs=self.packs,
                triggers=self.triggers,
                delays=self.delayed,
            ),
        )
        self.triggers.parser_params = self.runtime.parser_params
        outbox = Outbox(self.sender, None)
        self.trigger_runner = TriggerRunner(runtime=self.runtime, policy=self.policy, outbox=outbox)
        self.runner = DelayRunner(
            store=self.delayed,
            runtime=self.runtime,
            policy=self.policy,
            outbox=outbox,
            triggers=self.triggers,
            writer=self.log,  # type: ignore[arg-type]
        )

    async def run(self, who: str, text: str, message_id: str | None = "m1") -> RunReport:
        channel = dataclasses.replace(self.policy.channel_info(*HERE), prefix="!")
        badges = frozenset({"moderator"} if who == "mod" else ())
        chatter = self.policy.build_chatter(HERE[0], PEOPLE[who], who, who.title(), badges)
        ctx = self.runtime.make_context(channel=channel, invoker=chatter, message_id=message_id)
        report = await self.runtime.run(text, ctx)
        assert report is not None
        return report

    async def say(self, who: str, text: str) -> str | None:
        return (await self.run(who, text)).send

    async def later(self, seconds: int) -> list[str]:
        """What the bot says once `seconds` more have passed."""
        self.now[0] += seconds * 1000
        already = len(self.sender.sent)
        await self.runner.tick()
        await self.runner.drain()
        return self.sender.sent[already:]

    async def command(self, name: str, body: str, *, publish: bool = True) -> Any:
        made = await self.customcmds.create(
            owner_user_id=OWNER, owner_login="owner", name=name, body=body, channel_id=HERE[0], prefix="!"
        )
        if publish:
            await self.customcmds.publish(channel_id=HERE[0], name=name, command=made, published_by=OWNER)
        return made


@pytest.fixture
async def h(dbs: Databases) -> AsyncIterator[Harness]:
    policy = await policy_with_channels(dbs.bot, HERE, joined=True, clock=TickingClock())
    filters = FilterService(dbs.bot)
    await filters.reload()
    customcmds = CustomCommandService(dbs.bot, filters=filters)
    packs = PackService(dbs.bot, customcmds)
    triggers = TriggerService(dbs.bot, filters=filters, scope=policy)
    await triggers.reload()
    packs.on_published = triggers.reload
    harness = Harness(dbs, policy, customcmds, packs, triggers, [1_000_000])
    await harness.boot()
    yield harness


# ── when, and with what ─────────────────────────────────────────────────────
async def test_a_block_runs_when_it_is_due_and_once(h: Harness) -> None:
    assert await h.say("alice", "!after 5s ( echo hi {$chatter.display} )") is None
    assert await h.later(4) == []
    assert await h.later(1) == ["hi Alice"]
    assert await h.later(60) == []
    assert [(r["trigger_type"], r["code"], r["expr"]) for r in h.log.rows] == [
        ("after", 0, "( echo hi {$chatter.display} )")
    ]


async def test_the_rest_of_the_line_runs_now(h: Harness) -> None:
    assert await h.say("alice", "!after 1m (echo later) && echo now") == "now"
    assert await h.later(60) == ["later"]


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("echo one && echo two && after 5s (echo {_1} {_2} {_})", "one two two"),
        ("echo one | after 5s (echo {_} | echo {_} {_1} {_2})", "one one one"),
        ("foreach [7,8] ( after 5s (echo #{$itemnumber} {$item}) )", "#1 7|#2 8"),
        ("foreach [7,8] ( after {$item}s name=n{$item} (echo {$item}) )", "7|8"),
        ("after 5s (ifelse {1 < 2} (echo yes) (echo no))", "yes"),
        ("after 2s (after 3s (echo nested))", "nested"),
        ("calc 2 + 3 -> channel.wait && after {channel.wait} (echo waited {_})", "waited 5"),
        ('echo "a | b" && after 5s (echo "( {_1}")', "( a | b"),
    ],
)
async def test_it_reads_what_was_there_when_it_was_scheduled(h: Harness, line: str, said: str) -> None:
    report = await h.run("mod", "!" + line)
    assert report.result.ok, report.result
    got = await h.later(8)
    got += await h.later(3)
    assert "|".join(got) == said


async def test_variables_are_read_when_it_runs(h: Harness) -> None:
    await h.say("mod", "!echo old -> channel.word && after 5s (echo {channel.word})")
    await h.say("mod", "!echo new -> channel.word")
    assert await h.later(5) == ["new"]


async def test_a_restart_keeps_them_and_runs_the_overdue_ones(h: Harness) -> None:
    await h.command("tea", "after {arg.1} name=tea (echo {$chatter.name}: {arg.2+raw} by {$publisher.name})")
    await h.say("alice", "!tea 5m green tea")
    await h.say("alice", "!after 2h (echo much later)")
    await h.boot()
    assert await h.later(3600) == ["alice: green tea by owner"]
    assert await h.later(3600) == ["much later"]


async def test_the_loop_wakes_for_a_sooner_one_and_stops(h: Harness) -> None:
    h.runner.start()
    await asyncio.sleep(0)
    await h.say("alice", "!after 1s (echo soon)")
    h.now[0] += 1000
    h.delayed.changed.set()
    for _ in range(200):
        if h.sender.sent:
            break
        await asyncio.sleep(0.01)
    await h.runner.stop()
    assert h.sender.sent == ["soon"]


@pytest.mark.parametrize("time", ["0s", "25h", "soon", "-5", "1.5"])
async def test_times_outside_a_second_and_a_day_are_refused(h: Harness, time: str) -> None:
    report = await h.run("alice", f"!after {time} (echo x)")
    assert report.result.code == Code.USAGE and "from 1s to 24h" in (report.send or "")


async def test_the_block_is_checked_when_it_is_scheduled(h: Harness) -> None:
    assert (await h.run("alice", "!after 5s (nope)")).result.code == Code.UNKNOWN
    assert (await h.run("alice", "!after 5s (module disable x)")).result.code == Code.DENIED
    assert (await h.run("alice", "!after 5s (echo {$item})")).result.code == ErrorCode.E_BAD_REFERENCE
    assert (await h.run("alice", "!after {channel.nope} (echo x)")).result.code == ErrorCode.E_MISSING_VALUE
    assert h.delayed.in_channel(HERE[0]) == []


async def test_explain_schedules_nothing(h: Harness) -> None:
    channel = dataclasses.replace(h.policy.channel_info(*HERE), prefix="!")
    ctx = h.runtime.make_context(channel=channel, invoker=None, dry_run=True)
    report = await h.runtime.run("!after 5s (echo x)", ctx)
    assert report is not None and report.result.ok
    assert h.delayed.in_channel(HERE[0]) == []


# ── names, listing and cancelling ───────────────────────────────────────────
async def test_a_name_replaces_the_one_before_it(h: Harness) -> None:
    await h.say("alice", "!after 5m name=wig (echo first)")
    await h.later(200)
    await h.say("alice", "!after 5m name=WIG (echo second)")
    assert await h.later(200) == []
    assert await h.later(100) == ["second"]


async def test_names_belong_to_who_scheduled_them(h: Harness) -> None:
    await h.say("alice", "!after 5m name=wig (echo hers)")
    await h.say("bob", "!after 5m name=wig (echo his)")
    assert await h.say("bob", "!after cancel wig") == "cancelled wig"
    assert await h.later(300) == ["hers"]


async def test_a_moderator_sees_and_cancels_any(h: Harness) -> None:
    await h.say("alice", "!after 90s name=wig (echo a)")
    await h.say("bob", "!after 1h (echo b)")
    first, second = h.delayed.in_channel(HERE[0])
    assert await h.say("mod", "!after list") == f"#{first.id} wig in 1m 30s, #{second.id} in 1h"
    assert await h.say("alice", f"!after cancel #{second.id}") == f"no delay #{second.id}"
    assert await h.say("mod", f"!after cancel #{second.id}") == f"cancelled #{second.id}"
    assert await h.say("mod", "!after cancel all") == "cancelled 1 delays"
    assert await h.say("mod", "!after list") == "nothing is waiting"
    assert await h.say("mod", "!after cancel all") == "nothing is waiting"
    await h.boot()
    assert await h.later(3600) == []


async def test_a_run_can_cancel_what_it_just_scheduled(h: Harness) -> None:
    assert await h.say("alice", "!after 5s name=a (echo x) && after cancel a") == "cancelled a"
    assert await h.later(5) == []
    await h.say("alice", "!after 5s name=a (echo old)")
    await h.say("alice", "!after cancel a && after 5s name=a (echo new)")
    assert await h.later(5) == ["new"]


async def test_cancel_works_inside_a_placeholder(h: Harness) -> None:
    await h.say("alice", "!after 5s name=a (echo x)")
    assert await h.say("alice", "!echo {!after cancel a}[cancelled]") is not None
    assert await h.later(5) == []


# ── limits ──────────────────────────────────────────────────────────────────
async def test_a_chatter_can_only_leave_so_many(h: Harness) -> None:
    for n in range(store_module.MAX_TYPED_PER_CHATTER):
        assert (await h.run("alice", f"!after 5m name=n{n} (echo x)")).result.ok
    refused = await h.run("alice", "!after 5m (echo x)")
    assert refused.result.code == Code.FAIL and "too many are waiting" in (refused.send or "")
    assert (await h.run("alice", "!after 6m name=n0 (echo x)")).result.ok  # it replaces one
    assert (await h.run("bob", "!after 5m (echo x)")).result.ok


async def test_a_loop_counts_its_own(h: Harness) -> None:
    line = "!foreach [1,2,3,4,5,6,7,8,9,10,11] ( after 5m (echo x) )"
    assert "too many are waiting" in ((await h.run("alice", line)).send or "")


async def test_a_chain_ends(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    line = "echo end"
    for _ in range(7):
        line = f"after 1s ({line})"
    await h.say("alice", "!" + line)
    for _ in range(10):
        await h.later(1)
    assert "one after another" in h.sender.sent[-1] and "end" not in h.sender.sent


async def test_a_command_cannot_schedule_itself(h: Harness) -> None:
    await h.command("again", "after 1s (again)")
    assert (await h.run("alice", "!again")).result.code == ErrorCode.E_CC_CYCLE


# ── what is asked again when it is due ──────────────────────────────────────
def dropped(h: Harness) -> list[str | None]:
    return [r["cancelled_reason"] for r in h.log.rows if r["code"] == Code.CANCELLED]


async def test_an_unpublished_command_leaves_nothing_behind(h: Harness) -> None:
    await h.command("tea", "after 5m (echo tea)")
    await h.say("alice", "!tea")
    await h.customcmds.unpublish(channel_id=HERE[0], name="tea", actor_user_id=OWNER)
    assert await h.later(300) == []
    assert dropped(h) == ["tea isn't available here any more"]


async def test_a_command_someone_may_no_longer_run_does_not(h: Harness) -> None:
    made = await h.command("tea", "after 5m (echo tea)")
    await h.say("alice", "!tea")
    await h.policy.mutate(lambda repo: repo.set_command_rule(HERE[0], made.id, "moderator", None, SETUP))
    assert await h.later(300) == []
    assert dropped(h) == ["tea may not be run any more"]


async def test_turning_after_off_stops_new_ones(h: Harness) -> None:
    await h.policy.mutate(lambda repo: repo.set_command_toggle(HERE[0], "after", SETUP, enabled=False))
    assert not (await h.run("mod", "!after 5s (echo x)")).result.ok


async def test_a_moderated_chatter_or_message(h: Harness) -> None:
    await h.run("alice", "!after 5m (echo a)", message_id="m1")
    await h.run("bob", "!after 5m (echo b)", message_id="m2")
    await h.run("bob", "!after 5m (echo c)", message_id="m3")
    await h.delayed.moderated(HERE[0], message_id="m2")
    await h.delayed.moderated(HERE[0], user_id=PEOPLE["alice"])
    await h.boot()
    assert await h.later(300) == ["c"]


async def test_an_ignored_chatter(h: Harness) -> None:
    await h.say("alice", "!after 5m (echo a)")
    await h.policy.mutate(lambda repo: repo.set_ignored(HERE[0], PEOPLE["alice"], "alice", True, SETUP))
    assert await h.later(300) == []
    assert dropped(h) == ["the chatter is ignored"]


async def test_the_bot_switched_off(h: Harness) -> None:
    await h.say("alice", "!after 5m (echo a)")
    await h.policy.mutate(lambda repo: repo.set_channel_field(HERE[0], "bot_enabled", False, SETUP))
    assert await h.later(300) == []
    assert dropped(h) == ["the bot is off or not in the channel"]


# ── triggers and packs ──────────────────────────────────────────────────────
async def test_a_trigger_delays_with_its_event(h: Harness) -> None:
    trigger = await h.triggers.add(
        channel_id=HERE[0], type_="redemption", expr="after 5m name=wig (echo {event.user.name} is done)",
        match={}, run_as_rank=80, created_by="300", prefix="!", via="chat",
    )  # fmt: skip
    for who in ("alice", "bob"):
        event = {"user": {"id": PEOPLE[who], "name": who}}
        await h.trigger_runner.run(trigger, channel_login=HERE[1], event=event, user=(PEOPLE[who], who, who))
        await h.later(60)
    await h.boot()
    assert await h.later(240) == ["bob is done"]

    await h.trigger_runner.run(trigger, channel_login=HERE[1], event={"user": {"name": "x"}})
    await h.triggers.set_enabled(
        channel_id=HERE[0], trigger_id=trigger.id, enabled=False, actor_user_id="300", via="chat"
    )
    assert await h.later(300) == []
    assert dropped(h) == ["its trigger is off or gone"]


async def test_a_pack_trigger_and_its_internal_commands(h: Harness) -> None:
    pack = await h.packs.create(owner_user_id=OWNER, name="timerpack", actor_via="script")
    for name, body in (
        ("begin", "after 5s name=go (finish {arg.1})"),
        ("finish", "echo done {arg.1} -> publisher.channel.last | echo {_}"),
    ):
        made = await h.command(name, body, publish=False)
        await h.packs.add_member(pack, made)
        await h.packs.set_internal(pack, made, True)
    await h.triggers.install_pack_trigger(
        pack_id=pack.id, key="live", type_="stream_online", expr="begin {event.title}", schedule={},
        run_as_rank=0, created_by=OWNER,
    )  # fmt: skip
    await h.packs.publish(channel_id=HERE[0], pack=pack, published_by=OWNER, actor_via="script")
    (trigger,) = h.triggers.event_triggers(HERE[0], "stream_online", {})
    await h.trigger_runner.run(trigger, channel_login=HERE[1], event={"title": "doom"})
    assert [d.owner for d in h.delayed.in_channel(HERE[0])] == [f"pack:{pack.id}"]
    await h.boot()
    assert await h.later(5) == ["done doom"]

    await h.trigger_runner.run(trigger, channel_login=HERE[1], event={"title": "doom"})
    await h.packs.unpublish(channel_id=HERE[0], pack=pack, actor_user_id=OWNER)
    assert await h.later(5) == []
    assert dropped(h) == ["its trigger is off or gone"]


async def test_a_pack_trigger_delays_its_own_command(h: Harness) -> None:
    """`after 5s (stream_start)` as the trigger itself, saved the way the site saves it."""
    pack = await h.packs.create(owner_user_id=OWNER, name="timerpack", actor_via="script")
    made = await h.command("begin", "echo {event.title} -> publisher.channel.last | echo began {_}", publish=False)
    await h.packs.add_member(pack, made)
    await h.packs.set_internal(pack, made, True)
    h.triggers.everywhere = lambda name: h.runtime.registry.get(name) is not None
    await h.triggers.set_pack_trigger(
        pack_id=pack.id, key="live", type_="stream_online", expr="after 5s (begin)",
        commands=await h.packs.trigger_calls(pack.id), actor_user_id=OWNER, via="web",
    )  # fmt: skip
    await h.packs.publish(channel_id=HERE[0], pack=pack, published_by=OWNER, actor_via="script")
    (trigger,) = h.triggers.event_triggers(HERE[0], "stream_online", {})
    await h.trigger_runner.run(trigger, channel_login=HERE[1], event={"title": "doom"})
    await h.boot()
    assert await h.later(4) == []
    assert await h.later(1) == ["began doom"]
