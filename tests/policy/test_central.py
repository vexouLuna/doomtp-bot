"""Bot admins kept in vex-auth (ADR-0040)."""

from __future__ import annotations

from typing import Any

import pytest

from doomtp_bot.policy.central import BOT_ADMIN, CentralAdmins, CentralError
from doomtp_bot.policy.repository import Actor
from doomtp_bot.policy.service import PolicyService
from doomtp_bot.storage.db import Databases
from tests.fakes import policy_with_channels

OWNER = "400"


class FakeService:
    """vex-auth's `/v2/service`: it takes `people` the first time only, and 404s before that."""

    def __init__(self) -> None:
        self.people: dict[str, dict[str, Any]] | None = None
        self.admins: list[str] = []
        self.by: list[str | None] = []
        self.down = False

    async def service(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        if self.down:
            raise ConnectionError("down")
        if method == "PUT" and not path:
            assert body is not None
            self.admins = body["admins"]
            if self.people is None:
                self.people = {p["id"]: p for p in body["people"]}
            return 204, {}
        if self.people is None:
            return 404, {"code": "not_found"}
        if method == "GET":
            return 200, {"items": list(self.people.values())}
        assert body is not None
        user_id = path.rsplit("/", 1)[1]
        self.by.append(body["by"])
        if body["permissions"]:
            self.people[user_id] = {"id": user_id, "login": body["login"], "permissions": body["permissions"]}
        else:
            self.people.pop(user_id, None)
        return 204, {}


@pytest.fixture
async def policy(dbs: Databases) -> PolicyService:
    return await policy_with_channels(dbs.bot)


@pytest.fixture
async def central(policy: PolicyService) -> CentralAdmins:
    policy.owners = frozenset({OWNER})
    policy.central = CentralAdmins(FakeService(), policy)
    return policy.central


def fake(central: CentralAdmins) -> FakeService:
    assert isinstance(central.http, FakeService)
    return central.http


async def test_it_hands_over_its_admins_then_follows_the_list(central: CentralAdmins, policy: PolicyService) -> None:
    for user_id, login in (("200", "friend"), (OWNER, "boss")):
        await policy.mutate(lambda repo, u=user_id, n=login: repo.set_global_admin(u, n, True, Actor(OWNER)))
    await central.sync()
    there = fake(central)
    assert there.admins == [OWNER]
    assert there.people == {"200": {"id": "200", "login": "friend", "permissions": [BOT_ADMIN]}}
    # Changed on vexoul.net: one gone, one new, one without it.
    there.people = {
        "201": {"id": "201", "login": "new", "permissions": [BOT_ADMIN]},
        "202": {"id": "202", "login": None, "permissions": []},
    }
    await central.sync()
    assert policy.global_admin_ids() - policy.owners == {"201"}
    assert (await policy.global_admin_logins())["201"] == "new"


async def test_a_change_here_goes_there_first(central: CentralAdmins, policy: PolicyService) -> None:
    await central.sync()
    await policy.set_global_admin("200", "friend", True, Actor(OWNER, "chat"))
    await policy.set_global_admin("201", "other", True, Actor("admin", "web"))  # a password login
    assert fake(central).by == [OWNER, None]
    await central.sync()
    assert policy.global_admin_ids() == {"200", "201"}
    fake(central).down = True
    with pytest.raises(CentralError):
        await policy.set_global_admin("200", "friend", False, Actor(OWNER, "chat"))
    with pytest.raises(CentralError):
        await central.sync()
    assert policy.global_admin_ids() == {"200", "201"}  # nothing changes, and nobody loses it while it is down


async def test_an_unknown_service_is_not_an_empty_list(central: CentralAdmins, policy: PolicyService) -> None:
    await policy.mutate(lambda repo: repo.set_global_admin("200", "friend", True, Actor(OWNER)))
    await central.sync()
    fake(central).people = None  # vex-auth lost its database
    with pytest.raises(CentralError):
        await central.sync()
    assert policy.global_admin_ids() == {"200"}
