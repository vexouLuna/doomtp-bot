"""Bot admins kept in vex-auth, so vexoul.net's permissions page has them too (ADR-0040).

vex-auth's list is the one that counts. `global_admins` is this bot's copy: what it goes by, also while vex-auth is
down. A change made here goes to vex-auth first; one made there is picked up within `SYNC_S`.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from doomtp_bot.policy.repository import Actor

if TYPE_CHECKING:
    from doomtp_bot.policy.service import PolicyService

log = structlog.get_logger(__name__)

SYNC_S = 30
BOT_ADMIN = "bot_admin"
PERMISSIONS = [{"id": BOT_ADMIN, "label": "Bot admin"}]


class CentralError(Exception):
    """vex-auth couldn't be reached, or refused. The message is for whoever made the change."""


class ServiceHttp(Protocol):
    async def service(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        """A call to vex-auth's `/v2/service…`. Raises OSError or TimeoutError when it can't be reached."""
        ...


class CentralAdmins:
    def __init__(self, http: ServiceHttp, policy: PolicyService) -> None:
        self.http, self.policy = http, policy
        self._lock = asyncio.Lock()  # so a list read before a change here isn't applied after it
        self._reported = False

    async def _call(self, method: str, path: str = "", body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            status, answer = await self.http.service(method, path, body)
        except (OSError, TimeoutError) as exc:
            raise CentralError("the permissions service can't be reached, so nothing was changed") from exc
        if status not in (200, 204):
            raise CentralError(f"the permissions service refused ({status} {answer.get('code')})")
        return answer

    async def set(self, user_id: str, login: str, enabled: bool, actor: Actor) -> None:
        by = actor.user_id if actor.user_id and actor.user_id.isdigit() else None  # a password login has no Twitch id
        body = {"login": login, "permissions": [BOT_ADMIN] if enabled else [], "comment": True, "by": by}
        async with self._lock:
            await self._call("PUT", f"/people/{user_id}", body)
            await self.policy.mutate(lambda repo: repo.set_global_admin(user_id, login, enabled, actor))

    async def sync(self) -> None:
        async with self._lock:
            here = self.policy.global_admin_ids() - self.policy.owners
            if not self._reported:
                # `people` counts only the first time vex-auth hears of this bot: the admins from before it kept them.
                logins = await self.policy.global_admin_logins()
                people = [{"id": i, "login": logins.get(i) or i, "permissions": [BOT_ADMIN]} for i in sorted(here)]
                body = {"permissions": PERMISSIONS, "admins": sorted(self.policy.owners), "people": people}
                await self._call("PUT", "", body)
                self._reported = True
            items = (await self._call("GET", "/people"))["items"]
            there = {p["id"]: p["login"] or "" for p in items if BOT_ADMIN in p["permissions"]}
            actor = Actor(None, "system")
            for user_id in there.keys() - here - self.policy.owners:
                await self._apply(user_id, there[user_id], True, actor)
            for user_id in here - there.keys():
                await self._apply(user_id, "", False, actor)

    async def _apply(self, user_id: str, login: str, enabled: bool, actor: Actor) -> None:
        await self.policy.mutate(lambda repo: repo.set_global_admin(user_id, login, enabled, actor))
        log.info("central.admin", user=user_id, enabled=enabled)

    async def run(self) -> None:
        while True:
            try:
                await self.sync()
            except CentralError as exc:
                log.warning("central.sync_failed", error=str(exc))
            except Exception:
                log.exception("central.sync_failed")
            await asyncio.sleep(SYNC_S)
