"""Sign-ins through vex-auth, kept across a restart (ADR-0046).

The database holds who signed in and when, under a hash of the cookie. What they may do is not kept: a session
that comes back is checked with vex-auth first, so nobody returns to a role they lost or after signing out.
The password's sessions and direct Twitch sign-ins stay in memory: the first must end when the password
changes, and the second would put a user's Twitch tokens in the database.
"""

from __future__ import annotations

import aiohttp
import structlog

from doomtp_bot.api.keys import fingerprint
from doomtp_bot.api.sessions import AdminAuth, Session
from doomtp_bot.clock import now_ms
from doomtp_bot.storage.db import Connection, fetch_one, transaction
from doomtp_bot.twitch.auth import OAuthError
from doomtp_bot.twitch.signin import Grant, TokenRevoked, TwitchSignIn, VexSignIn

log = structlog.get_logger(__name__)


class SessionUnchecked(Exception):
    """vex-auth didn't answer, so a saved session can be neither used nor thrown away yet."""


class SessionStore:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    async def save(self, session: Session, ttl_s: float) -> None:
        grant = session.grant
        if not isinstance(grant, Grant) or grant.sid is None:
            return
        now = now_ms()
        async with transaction(self.conn):
            await self.conn.execute("DELETE FROM web_sessions WHERE created_at < %s", (now - int(ttl_s * 1000),))
            await self.conn.execute(
                "INSERT INTO web_sessions (token_hash, user_id, user_login, vex_sid, created_at)"
                " VALUES (%s, %s, %s, %s, %s)",
                (fingerprint(session.token), grant.user_id, grant.login, grant.sid, now),
            )

    async def has(self, token: str) -> bool:
        row = await fetch_one(self.conn, "SELECT 1 FROM web_sessions WHERE token_hash = %s", (fingerprint(token),))
        return row is not None

    async def delete(self, token: str | None) -> None:
        if token:
            async with transaction(self.conn):
                await self.conn.execute("DELETE FROM web_sessions WHERE token_hash = %s", (fingerprint(token),))

    async def restore(self, token: str, auth: AdminAuth, signin: TwitchSignIn | None) -> Session | None:
        """The session this cookie had before a restart, with the access its user has now."""
        if not isinstance(signin, VexSignIn):
            return None
        row = await fetch_one(
            self.conn,
            "SELECT user_id, user_login, vex_sid, created_at FROM web_sessions WHERE token_hash = %s",
            (fingerprint(token),),
        )
        if row is None:
            return None
        age_s = max(0.0, (now_ms() - row["created_at"]) / 1000)
        if age_s > auth.ttl_s:
            return None
        grant = Grant(row["user_id"], row["user_login"], "", None, sid=row["vex_sid"])
        try:
            access = await signin.access(grant)
        except TokenRevoked:
            await self.delete(token)
            return None
        except (OAuthError, aiohttp.ClientError, TimeoutError) as exc:
            log.warning("session.restore_failed", user=grant.login, error=str(exc))
            raise SessionUnchecked from exc
        if not await self.has(token):  # signed out while vex-auth was asked
            return None
        return auth.session(token) or auth.login(
            role=access.role,
            user_id=grant.user_id,
            user_login=grant.login,
            channels=access.channels,
            grant=grant,
            checked_at=signin.clock(),
            token=token,
            age_s=age_s,
        )
