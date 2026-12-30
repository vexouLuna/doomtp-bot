"""Stream status by Helix polling, and the capability probe (ADR-0007, architecture §10)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from doomtp_bot.app.bot import Bot
from doomtp_bot.channels.capabilities import CapabilityProbe, granted_by, tier_for
from doomtp_bot.channels.manager import ChannelManager
from doomtp_bot.core.events import StreamStatusChanged
from doomtp_bot.core.streams import StreamHistory, StreamPoller, StreamStatus
from doomtp_bot.policy.repository import Actor
from doomtp_bot.policy.service import PolicyService
from doomtp_bot.storage.db import Databases, fetch_all
from doomtp_bot.twitch.auth import BROADCASTER_SCOPES, ELEVATED_SCOPES
from tests.fakes import policy_with_channels

CHANNEL_ID, CHANNEL_LOGIN = "100", "doomtp"
OTHER_ID, OTHER_LOGIN = "200", "friend"
LIVE = {"title": "modding the bot", "game": "Science", "viewers": 12, "started_at": "2026-09-19T10:00:00Z"}


@dataclass
class FakeHelix:
    """Stands in for TwitchService: who is live, and whether a moderator-only subscription is allowed."""

    live: dict[str, dict[str, Any]] = field(default_factory=dict)
    moderator_in: set[str] = field(default_factory=set)
    fail: Exception | None = None
    calls: int = 0

    async def fetch_live(self, channel_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return {k: v for k, v in self.live.items() if k in channel_ids}

    async def try_moderator_subscription(self, channel_id: str) -> bool:
        return channel_id in self.moderator_in


@dataclass
class FakeSessions:
    async def start_session(self, channel_id: str) -> None: ...

    async def end_session(self, channel_id: str, reason: str) -> None: ...


@dataclass
class FakeSubscriber:
    bot_id: str | None = "1"
    failing: set[str] = field(default_factory=set)

    async def subscribe_channel(self, channel_id: str) -> list[str]:
        return ["chat.message"] if channel_id in self.failing else []

    async def unsubscribe_channel(self, channel_id: str) -> None: ...


@dataclass
class Harness:
    policy: PolicyService
    channels: ChannelManager
    helix: FakeHelix
    status: StreamStatus
    poller: StreamPoller
    seen: list[StreamStatusChanged]


@pytest.fixture
async def h(dbs: Databases) -> AsyncIterator[Harness]:
    policy = await policy_with_channels(dbs.bot, (CHANNEL_ID, CHANNEL_LOGIN), (OTHER_ID, OTHER_LOGIN))
    channels = ChannelManager(policy, FakeSubscriber(), FakeSessions())
    helix, status, seen = FakeHelix(), StreamStatus(), []

    async def sink(event: StreamStatusChanged) -> None:
        seen.append(event)

    poller = StreamPoller(source=helix, channels=channels, status=status, sink=sink, conn=dbs.bot)
    yield Harness(policy, channels, helix, status, poller, seen)


# ── the poller ─────────────────────────────────────────────────────────────
async def test_going_live_and_offline_is_reported_once(h: Harness) -> None:
    h.helix.live = {CHANNEL_ID: LIVE}
    assert [(c.channel_id, c.live) for c in await h.poller.poll()] == [(CHANNEL_ID, True)]
    assert h.status.is_live(CHANNEL_ID) and not h.status.is_live(OTHER_ID)
    assert h.status.info(CHANNEL_ID)["game"] == "Science"

    assert await h.poller.poll() == []  # still live: nothing to report

    h.helix.live = {}
    assert [(c.channel_id, c.live) for c in await h.poller.poll()] == [(CHANNEL_ID, False)]
    assert not h.status.is_live(CHANNEL_ID)
    assert [(c.channel_id, c.live) for c in h.seen] == [(CHANNEL_ID, True), (CHANNEL_ID, False)]


async def test_a_failed_request_never_declares_everybody_offline(h: Harness) -> None:
    h.helix.live = {CHANNEL_ID: LIVE}
    await h.poller.poll()

    h.helix.fail = RuntimeError("helix is down")
    assert await h.poller.poll() == []
    assert h.status.is_live(CHANNEL_ID)  # the last answer stands
    assert h.poller.last_error is not None

    h.helix.fail = None
    assert await h.poller.poll() == []  # recovering doesn't re-announce what we already knew


async def test_parting_a_channel_is_not_an_offline_event(h: Harness) -> None:
    h.helix.live = {CHANNEL_ID: LIVE}
    await h.poller.poll()
    await h.channels.part(CHANNEL_ID, Actor(None, "test"))

    assert await h.poller.poll() == []
    assert not h.status.is_live(CHANNEL_ID)


async def test_a_restart_mid_stream_does_not_announce_it_again(h: Harness) -> None:
    """The live map is memory-only, so a new process sees the stream as new; `stream_announced` knows."""
    h.helix.live = {CHANNEL_ID: LIVE}
    assert [c.live for c in await h.poller.poll()] == [True]

    after_restart = StreamPoller(source=h.helix, channels=h.channels, status=StreamStatus(), conn=h.poller.conn)
    assert await after_restart.poll() == []
    assert after_restart.status.is_live(CHANNEL_ID)  # still live, only not announced

    h.helix.live = {CHANNEL_ID: {**LIVE, "started_at": "2026-09-20T10:00:00Z"}}  # the next day's stream
    fresh = StreamPoller(source=h.helix, channels=h.channels, status=StreamStatus(), conn=h.poller.conn)
    assert [(c.channel_id, c.live) for c in await fresh.poll()] == [(CHANNEL_ID, True)]


async def test_a_helix_blip_does_not_announce_the_same_stream_twice(h: Harness) -> None:
    h.helix.live = {CHANNEL_ID: LIVE}
    await h.poller.poll()
    h.helix.live = {}
    await h.poller.poll()
    h.helix.live = {CHANNEL_ID: LIVE}
    assert await h.poller.poll() == []
    assert [c.live for c in h.seen] == [True, False]


# ── the history (ADR-0041) ────────────────────────────────────────────────
START = 1_789_812_000_000  # LIVE's started_at
MIN = 60_000


async def _streams(dbs: Databases) -> list[tuple[Any, ...]]:
    rows = await fetch_all(dbs.chatlog, "SELECT * FROM streams ORDER BY channel_id, started_at")
    return [(r["channel_id"], r["started_at"], r["seen_at"], r["ended_at"]) for r in rows]


async def test_a_stream_ends_when_it_was_last_seen_and_reopens_if_it_comes_back(dbs: Databases) -> None:
    history, both = StreamHistory(dbs.chatlog), [CHANNEL_ID, OTHER_ID]
    await history.record({CHANNEL_ID: LIVE}, both, START + MIN)
    await history.record({CHANNEL_ID: LIVE}, both, START + 2 * MIN)
    assert await _streams(dbs) == [(CHANNEL_ID, START, START + 2 * MIN, None)]

    await history.record({}, both, START + 90 * MIN)  # the first poll after a long downtime
    assert await _streams(dbs) == [(CHANNEL_ID, START, START + 2 * MIN, START + 2 * MIN)]

    await history.record({CHANNEL_ID: LIVE}, both, START + 91 * MIN)  # a Helix blip: the same stream
    assert await _streams(dbs) == [(CHANNEL_ID, START, START + 91 * MIN, None)]


async def test_a_new_stream_closes_the_one_before_and_a_parted_channel_is_left_alone(dbs: Databases) -> None:
    history = StreamHistory(dbs.chatlog)
    await history.record({CHANNEL_ID: LIVE, OTHER_ID: LIVE}, [CHANNEL_ID, OTHER_ID], START + MIN)
    later = {**LIVE, "started_at": "2026-09-20T10:00:00Z"}
    next_start = START + 24 * 60 * MIN
    await history.record({CHANNEL_ID: later}, [CHANNEL_ID], next_start + MIN)
    assert await _streams(dbs) == [
        (CHANNEL_ID, START, START + MIN, START + MIN),
        (CHANNEL_ID, next_start, next_start + MIN, None),
        (OTHER_ID, START, START + MIN, None),
    ]


async def test_the_poller_records_and_a_log_that_fails_does_not_stop_the_triggers(h: Harness, dbs: Databases) -> None:
    h.poller.history = StreamHistory(dbs.chatlog)
    h.helix.live = {CHANNEL_ID: LIVE}
    await h.poller.poll()
    assert [row[:2] for row in await _streams(dbs)] == [(CHANNEL_ID, START)]

    async def broken(*_: Any) -> None:
        raise RuntimeError("no database")

    h.poller.history.record = broken  # type: ignore[method-assign]
    h.helix.live = {}
    assert [c.live for c in await h.poller.poll()] == [False]


# ── the capability probe ───────────────────────────────────────────────────
def test_tier_follows_the_capabilities() -> None:
    assert tier_for(frozenset({"chat"})) == "basic"
    assert tier_for(frozenset({"chat", "moderate", "followers"})) == "basic"  # a moderator has no tier of its own
    for read in ("redemptions", "subs", "bits"):
        assert tier_for(frozenset({"chat", read})) == "elevated"
        assert tier_for(frozenset({"chat", "moderate", read})) == "elevated"
    for change in ("broadcast", "raids"):
        assert tier_for(frozenset({"chat", change})) == "full"


async def test_the_probe_finds_where_the_bot_is_a_moderator(h: Harness) -> None:
    h.helix.moderator_in = {CHANNEL_ID}
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)

    found = await probe.probe_all()
    assert found[CHANNEL_ID] == frozenset({"chat", "moderate", "followers"})
    assert found[OTHER_ID] == frozenset({"chat"})

    modded = h.policy.channel_settings(CHANNEL_ID)
    assert modded is not None and "moderate" in modded.capabilities and modded.tier == "basic"
    assert h.policy.channel_settings(OTHER_ID).tier == "basic"  # type: ignore[union-attr]


async def test_the_probe_leaves_what_the_broadcaster_granted_alone(h: Harness) -> None:
    await h.policy.mutate(
        lambda repo: repo.set_channel_field(CHANNEL_ID, "capabilities", {"chat", "redemptions"}, Actor(None, "x"))
    )
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)

    assert "redemptions" in await probe.probe(CHANNEL_ID)
    assert h.policy.channel_settings(CHANNEL_ID).tier == "elevated"  # type: ignore[union-attr]


async def test_a_broadcaster_grant_adds_to_what_the_probe_found(h: Harness) -> None:
    """The connect flow (ADR-0007 item 5): granted scopes become capabilities the probe won't undo."""
    h.helix.moderator_in = {CHANNEL_ID}
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)
    await probe.probe(CHANNEL_ID)

    granted = await probe.grant(CHANNEL_ID, granted_by(["channel:read:redemptions", "bits:read"]))
    assert granted == frozenset({"chat", "moderate", "followers", "redemptions", "bits"})
    assert h.policy.channel_settings(CHANNEL_ID).tier == "elevated"  # type: ignore[union-attr]
    assert await probe.probe(CHANNEL_ID) == granted  # the hourly probe leaves the grant alone

    kept = await probe.revoke_grant(CHANNEL_ID)
    assert kept == frozenset({"chat", "moderate", "followers"})  # being a mod isn't theirs to take back
    assert h.policy.channel_settings(CHANNEL_ID).tier == "basic"  # type: ignore[union-attr]


async def test_a_new_grant_replaces_the_one_before(h: Harness) -> None:
    """Connecting again with less takes the rest back: the stored token no longer covers it."""
    h.helix.moderator_in = {CHANNEL_ID}
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)
    await probe.probe(CHANNEL_ID)

    assert "broadcast" in await probe.grant(CHANNEL_ID, granted_by(BROADCASTER_SCOPES))
    assert h.policy.channel_settings(CHANNEL_ID).tier == "full"  # type: ignore[union-attr]
    reads = await probe.grant(CHANNEL_ID, granted_by(ELEVATED_SCOPES))
    assert reads == frozenset({"chat", "moderate", "followers", "redemptions", "subs", "bits"})
    assert h.policy.channel_settings(CHANNEL_ID).tier == "elevated"  # type: ignore[union-attr]


async def test_send_limits_follow_the_moderator_role_not_the_tier(h: Harness) -> None:
    bot: Any = Bot(SimpleNamespace())  # type: ignore[arg-type]
    bot.policy, bot.twitch = h.policy, SimpleNamespace(bot_id="999", bot_login="bot")
    h.helix.moderator_in = {OTHER_ID}
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)
    await probe.probe_all()
    await probe.grant(CHANNEL_ID, granted_by(BROADCASTER_SCOPES))

    assert bot.rate_for(CHANNEL_ID) == (20, 30.0)  # full, but not a moderator
    assert bot.rate_for(OTHER_ID) == (90, 30.0)  # basic, and a moderator
    bot.twitch.bot_id = CHANNEL_ID
    assert bot.rate_for(CHANNEL_ID) == (90, 30.0)  # the bot's own channel


async def test_joining_a_channel_probes_it(h: Harness) -> None:
    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)
    h.channels.on_joined = probe.probe
    h.helix.moderator_in = {"900"}

    await h.channels.join("900", "newcomer", Actor(None, "test"))
    assert "moderate" in h.policy.channel_settings("900").capabilities  # type: ignore[union-attr]


async def test_the_probe_says_when_the_bot_becomes_or_stops_being_a_moderator(h: Harness) -> None:
    """`bot_modded` and `bot_unmodded` (ADR-0034): only a change, never every hourly probe."""
    seen: list[tuple[str, bool]] = []

    async def on_moderator(channel_id: str, modded: bool) -> None:
        seen.append((channel_id, modded))

    probe = CapabilityProbe(policy=h.policy, channels=h.channels, prober=h.helix)
    probe.on_moderator = on_moderator
    await probe.probe_all()
    h.helix.moderator_in = {CHANNEL_ID}
    await probe.probe_all()
    await probe.probe_all()
    h.helix.moderator_in = set()
    await probe.probe_all()
    assert seen == [(CHANNEL_ID, True), (CHANNEL_ID, False)]


async def test_a_join_someone_asked_for_says_so_and_a_failed_one_does_not(h: Harness) -> None:
    joined: list[str] = []

    async def on_join(channel_id: str) -> None:
        joined.append(channel_id)

    h.channels.on_join = on_join
    assert await h.channels.join("300", "newcomer", Actor(None, "test")) == []
    h.channels.subscriber.failing.add("400")  # type: ignore[union-attr]
    assert await h.channels.join("400", "broken", Actor(None, "test")) == ["chat.message"]
    await h.channels.subscribe_all()  # a start subscribes every channel again: no join there
    assert joined == ["300"]
