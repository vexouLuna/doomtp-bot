"""What a pack may call beyond its own commands: its requirements list (ADR-0042)."""

from __future__ import annotations

from typing import Any

import pytest

from doomtp_bot.core.outbox import Outbox
from doomtp_bot.filters.service import FilterService
from doomtp_bot.runtime.result import Code
from doomtp_bot.triggers.runner import TriggerRunner
from doomtp_bot.triggers.service import TriggerService
from tests.customcmds.test_customcmds import CHANNEL_ID, CHANNEL_LOGIN
from tests.customcmds.test_packs import Harness, h  # noqa: F401
from tests.fakes import SETUP
from tests.test_clocks_pack import clock  # noqa: F401
from tests.test_pack_triggers import Sender

pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture
async def redeem(h: Harness) -> Any:  # noqa: F811
    """Fires alice's pack trigger `go` (a redemption, by a chatter with no rank): what the bot said."""
    filters = FilterService(h.dbs.bot)
    await filters.reload()
    triggers = TriggerService(h.dbs.bot, filters=filters, scope=h.policy)
    await triggers.reload()
    triggers.parser_params = h.runtime.parser_params
    triggers.everywhere = lambda name: h.runtime.registry.get(name) is not None
    h.runtime.services.triggers = triggers  # type: ignore[attr-defined]
    h.packs.on_published = triggers.reload
    sender = Sender()
    runner = TriggerRunner(runtime=h.runtime, policy=h.policy, outbox=Outbox(sender, None))

    async def fire() -> list[str]:
        sender.sent.clear()
        for trigger in triggers.of_type(CHANNEL_ID, "redemption"):
            await runner.run(trigger, channel_login=CHANNEL_LOGIN, user=("555", "viewer", "Viewer"))
        return [text for _, text in sender.sent]

    return fire


async def _pack(h: Harness, body: str = "echo hi") -> None:  # noqa: F811
    await h.add("alice", "mine", body)
    await h.say("alice", "!cc pack create game")
    await h.say("alice", "!cc pack add game mine")
    await h.say("alice", "!cc pack share game on")


async def test_a_packs_trigger_starts_a_clock(h: Harness, redeem: Any) -> None:  # noqa: F811
    await _pack(h)
    add = "!cc pack trigger add game go event redemption clockstart bald 10m"
    refused = await h.say("alice", add) or ""
    assert "clockstart is none of them. Add it first: cc pack require <pack> clockstart" in refused
    added = await h.say("alice", "!cc pack require game pack clocks") or ""
    assert added.startswith("game can now call clock, clockadjust, clockalarm, clockpause")
    assert (await h.say("alice", add) or "").startswith("game trigger go added")
    published = await h.say("mod", "!cc publish pack @alice game") or ""
    assert "It also uses pack clocks (by @" in published
    # clockstart is for moderators; the pack that requires it runs it for a viewer's redemption.
    assert await redeem() == ["▶ bald started"]
    assert await h.say("alice", "!clock bald") == "▶ bald: 10m left"
    # A viewer typing it is still refused.
    report = await h.run("alice", "!clockstart other")
    assert report.result is not None and report.result.code == Code.DENIED

    # The list is read on every run.
    assert (await h.say("alice", "!cc pack unrequire game pack clocks") or "").startswith("game no longer requires")
    assert await redeem() == ["clockstart isn't in its pack or the pack's requirements (cc pack require)"]


async def test_a_trigger_calls_its_packs_internal_commands(h: Harness, redeem: Any) -> None:  # noqa: F811
    await _pack(h, "clockstart bald")
    await h.say("alice", "!cc pack internal game mine on")
    await h.say("alice", "!cc pack require game clockstart")
    added = await h.say("alice", "!cc pack trigger add game go event redemption mine") or ""
    assert added.startswith("game trigger go added")
    await h.say("mod", "!cc publish pack @alice game")
    assert await redeem() == ["▶ bald started"]
    report = await h.run("mod", "!mine")
    assert report.result is not None and report.result.code == Code.UNKNOWN  # chat still can't type it


async def test_the_channel_keeps_control_of_a_required_command(h: Harness, redeem: Any) -> None:  # noqa: F811
    await _pack(h)
    await h.say("alice", "!cc pack require game clockstart")
    await h.say("alice", "!cc pack trigger add game go event redemption clockstart bald")
    await h.say("mod", "!cc publish pack @alice game")
    assert await redeem() == ["▶ bald started"]
    await h.policy.mutate(lambda repo: repo.set_module_toggle(CHANNEL_ID, "clocks", False, SETUP))
    assert await redeem() == ["unknown command: clockstart"]
    await h.policy.mutate(lambda repo: repo.set_module_toggle(CHANNEL_ID, "clocks", None, SETUP))
    found = await h.packs.find_in_scope(CHANNEL_ID, "clockstart")
    assert found is not None
    await h.policy.mutate(lambda repo: repo.set_command_rule(CHANNEL_ID, found[0].id, "moderator", None, SETUP))
    assert await redeem() == []  # the channel's own `!perm` holds for the trigger too


async def test_a_body_calls_only_its_pack_and_its_requirements(h: Harness) -> None:  # noqa: F811
    await h.add("mod", "loose", "echo loose")
    await h.say("mod", "!cc publish loose")
    await _pack(h, "loose && echo done")
    info = await h.say("alice", "!cc pack info game") or ""
    assert "Its commands call loose, which it doesn't have: !cc pack require game <name>" in info
    await h.say("mod", "!cc publish pack @alice game")
    missing = "loose isn't in its pack or the pack's requirements (cc pack require)"
    assert await h.say("alice", "!mine") == missing  # published here, but not on the list

    private = await h.say("alice", "!cc pack require game @mod loose")
    assert private == "loose isn't shared, so other packs can't require it"
    await h.say("mod", "!cc share loose on")
    assert (await h.say("alice", "!cc pack require game @mod loose") or "").startswith("game can now call loose")
    assert "requires: loose (by @mod)" in (await h.say("alice", "!cc pack info game") or "")
    assert await h.say("alice", "!mine") == "done"
    await h.say("mod", "!cc unpublish loose")
    assert await h.say("alice", "!mine") == "done"  # needs no publication of its own
    await h.say("mod", "!cc rm loose")
    assert await h.say("alice", "!mine") == missing
    assert "loose (by @mod, gone)" in (await h.say("alice", "!cc pack info game") or "")


async def test_a_typed_command_keeps_the_typers_rank(h: Harness) -> None:  # noqa: F811
    """Only a trigger, which nobody types, passes the rank a required command's pack sets."""
    await _pack(h, "clockstart bald paused | echo {_[seconds]}s: {_.message}")
    await h.say("alice", "!cc pack require game clockstart")
    await h.say("mod", "!cc publish pack @alice game")
    report = await h.run("alice", "!mine")
    assert report.result is not None and report.result.code == Code.DENIED
    assert await h.say("mod", "!mine") == "0s: ⏸ bald is set, paused"


async def test_a_required_command_reaches_its_own_packs_helpers(h: Harness) -> None:  # noqa: F811
    await _pack(h, "clock bald")
    await h.say("alice", "!cc pack require game clock")
    await h.say("mod", "!cc publish pack @alice game")
    await h.say("mod", "!clockstart bald")
    assert await h.say("alice", "!mine") == "▶ bald: 0s"  # `clock` calls the internal `clock_show`


async def test_what_cannot_be_required(h: Harness) -> None:  # noqa: F811
    await _pack(h)
    for line, why in (
        ("pack game", "a pack can't require itself"),
        ("mine", "mine is in game already"),
        ("nothere", "there is no command named nothere to require"),
        ("clock_show", "there is no command named clock_show to require"),
        ("pack nothere", "there is no pack named nothere to require"),
    ):
        assert await h.say("alice", f"!cc pack require game {line}") == why
    assert await h.say("alice", "!cc pack unrequire game clock") == "game doesn't require clock"
    assert (await h.say("alice", "!cc pack require game") or "").startswith("usage: ")
