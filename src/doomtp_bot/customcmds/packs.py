"""Packs: named sets of custom commands that publish as a unit (ADR-0012).

A channel accepts *the pack*, not a snapshot of its members, so adding a command to a published pack
makes it available immediately. The pack's name doubles as the module name, so `!module disable
blackjack` turns a whole game off in a channel.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from doomtp_bot.clock import now_ms
from doomtp_bot.customcmds.service import NAME_RE, CustomCommand, CustomCommandError, CustomCommandService
from doomtp_bot.lang.ast import invocations
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import DEFAULT_PREFIX
from doomtp_bot.policy.roles import BROADCASTER_RANK, BUILTIN_RANKS, GLOBAL
from doomtp_bot.storage.db import Connection, Row, fetch_all, fetch_one, transaction

# Every built-in module (a test keeps this in step with the registry) plus `custom`, the one custom commands
# share. Importing the registry here instead would be circular.
RESERVED_PACK_NAMES = frozenset(
    {
        "automation",
        "core",
        "core_admin",
        "custom",
        "customcmds",
        "help",
        "http",
        "basic",
        "logsearch",
        "moderation",
        "quotes",  # the quotes module, now the bot's derived pack of that name (ADR-0019)
        "triggers",  # the automation module's old name (ADR-0019), still in audit rows
        "variables",
    }
)


# The ranks a pack can set on a member (ADR-0033): the built-in ones a channel has. A channel's own roles
# don't exist in the others, and a pack is published to many.
PACK_ROLES = tuple(r for r, rank in sorted(BUILTIN_RANKS.items(), key=lambda kv: kv[1]) if rank <= BROADCASTER_RANK)


def new_pack_id() -> str:
    return "pk_" + secrets.token_hex(3)


@dataclass(frozen=True, slots=True)
class Pack:
    id: str
    owner_user_id: str
    name: str
    summary: str
    status: Literal["active", "deleted"]
    #: Set on a system pack (`core`): its version, which startup checks. None for every other pack.
    system_version: int | None = None

    @property
    def is_system(self) -> bool:
        return self.system_version is not None


class SystemPackError(CustomCommandError):
    """Chat and the API can't change a system pack: the pack script owns it (ADR-0019)."""

    def __init__(self, pack: Pack) -> None:
        super().__init__(f"{pack.name} is a system pack; only the pack script changes it")


@dataclass(frozen=True, slots=True)
class PackPublication:
    channel_id: str
    pack_id: str
    published_by: str
    status: Literal["active", "disabled"]

    @property
    def is_global(self) -> bool:
        return self.channel_id == GLOBAL


@dataclass(frozen=True, slots=True)
class Requirement:
    """One entry of a pack's requirements list (ADR-0042): another pack, or one command."""

    kind: Literal["pack", "command"]
    name: str
    owner_login: str
    pack_id: str | None  # the required pack, or the one the required command is reached through
    command_id: str | None
    commands: tuple[str, ...]  # what it lets the pack call now; empty once it was deleted or made internal


class PackService:
    """Pack storage. Command lookups go through the CustomCommandService it wraps."""

    def __init__(self, conn: Connection, commands: CustomCommandService) -> None:
        self.conn = conn
        self.commands = commands
        # Called after a pack is published, unpublished or deleted: the trigger cache follows where each
        # pack is published (ADR-0029). Wired in once the trigger service exists.
        self.on_published: Callable[[], Awaitable[None]] | None = None

    async def _published_changed(self) -> None:
        if self.on_published is not None:
            await self.on_published()

    # ── reads ───────────────────────────────────────────────────────────────
    @staticmethod
    def _pack(row: Row) -> Pack:
        return Pack(
            id=row["id"],
            owner_user_id=row["owner_user_id"],
            name=row["name"],
            summary=row["summary"] or "",
            status=row["status"],
            system_version=row["system_version"],
        )

    async def by_owner(self, owner_user_id: str, name: str) -> Pack | None:
        row = await fetch_one(
            self.conn,
            "SELECT * FROM custom_command_packs WHERE owner_user_id = %s AND name = %s AND status = 'active'",
            (owner_user_id, name.lower()),
        )
        return self._pack(row) if row else None

    async def by_id(self, pack_id: str) -> Pack | None:
        row = await fetch_one(self.conn, "SELECT * FROM custom_command_packs WHERE id = %s", (pack_id,))
        return self._pack(row) if row else None

    async def owned_by(self, owner_user_id: str) -> list[Pack]:
        rows = await fetch_all(
            self.conn,
            "SELECT * FROM custom_command_packs WHERE owner_user_id = %s AND status = 'active' ORDER BY name",
            (owner_user_id,),
        )
        return [self._pack(r) for r in rows]

    async def members(self, pack_id: str, *, internal: bool | None = None) -> list[CustomCommand]:
        """The pack's commands; `internal=False` only the ones a channel can type, `True` only its helpers."""
        flag = "" if internal is None else (" AND m.internal" if internal else " AND NOT m.internal")
        rows = await fetch_all(
            self.conn,
            f"{self._member_select()} JOIN custom_command_pack_members m ON m.command_id = c.id"
            f" WHERE m.pack_id = %s AND c.status = 'active'{flag} ORDER BY c.name",
            (pack_id,),
        )
        return [self.commands._command(r) for r in rows]

    async def member(self, pack_id: str, name: str) -> CustomCommand | None:
        """The pack's member `name`, internal or not, as its own commands' bodies call it."""
        row = await fetch_one(
            self.conn,
            f"{self._member_select()} JOIN custom_command_pack_members m ON m.command_id = c.id"
            " WHERE m.pack_id = %s AND c.status = 'active' AND c.name = %s",
            (pack_id, name.lower()),
        )
        return self.commands._command(row) if row else None

    async def required_commands(self, pack_id: str, name: str | None = None) -> list[tuple[CustomCommand, Pack | None]]:
        """The commands the pack's requirements let it call (ADR-0042), each with the pack it comes through;
        only those named `name`, when given. The earliest requirement comes first."""
        select = self.commands._SELECT.replace("SELECT c.*", self._WITH_PACK + ", m.role AS member_role", 1)
        rows = await fetch_all(
            self.conn,
            f"{select}"
            " JOIN custom_command_pack_requirements r ON r.pack_id = %s"
            " LEFT JOIN custom_command_packs k ON k.id = r.requires_pack_id AND k.status = 'active'"
            " LEFT JOIN custom_command_pack_members m ON m.pack_id = k.id AND m.command_id = c.id AND NOT m.internal"
            " WHERE c.status = 'active' AND c.id = COALESCE(r.requires_command_id, m.command_id)"
            " AND (r.requires_pack_id IS NULL OR m.command_id IS NOT NULL)"
            " AND (%s::text IS NULL OR c.name = %s) ORDER BY r.added_at, c.name, c.id",
            (pack_id, name and name.lower(), name and name.lower()),
        )
        return [(self.commands._command(r), self._pack_of(r) if r["pack_id_"] is not None else None) for r in rows]

    async def requirements(self, pack_id: str) -> list[Requirement]:
        """The pack's requirements list, oldest first."""
        rows = await fetch_all(
            self.conn,
            "SELECT r.requires_pack_id, r.requires_command_id, k.name AS pack_name, c.name AS command_name,"
            " COALESCE(c.owner_login, (SELECT o.owner_login FROM custom_commands o"
            "  WHERE o.owner_user_id = k.owner_user_id ORDER BY o.updated_at DESC LIMIT 1)) AS owner_login"
            " FROM custom_command_pack_requirements r"
            " LEFT JOIN custom_command_packs k ON k.id = r.requires_pack_id"
            " LEFT JOIN custom_commands c ON c.id = r.requires_command_id"
            " WHERE r.pack_id = %s ORDER BY r.added_at, k.name, c.name",
            (pack_id,),
        )
        found = await self.required_commands(pack_id)
        return [
            Requirement(
                kind="pack" if r["requires_command_id"] is None else "command",
                name=r["command_name"] or r["pack_name"],
                owner_login=r["owner_login"] or "",
                pack_id=r["requires_pack_id"],
                command_id=r["requires_command_id"],
                commands=tuple(
                    dict.fromkeys(
                        c.name
                        for c, p in found
                        if (p.id if p is not None else None) == r["requires_pack_id"]
                        and r["requires_command_id"] in (None, c.id)
                    )
                ),
            )
            for r in rows
        ]

    async def trigger_calls(self, pack_id: str) -> tuple[set[str], set[str]]:
        """The custom commands the pack's triggers may call (its public members and what it requires), and
        its internal members, which they may not (ADR-0032, ADR-0042)."""
        members = await self.members(pack_id)
        public = {c.name for c in members if not c.pack_internal}
        internal = {c.name for c in members if c.pack_internal}
        return public | ({c.name for c, _ in await self.required_commands(pack_id)} - internal), internal

    async def undeclared_calls(
        self, pack: Pack, everywhere: Callable[[str], bool], prefix: str = DEFAULT_PREFIX
    ) -> list[str]:
        """The commands the pack's bodies call that neither it nor its requirements have, and that don't run
        `everywhere`: those calls are refused when they run (ADR-0042)."""
        if pack.is_system:
            return []
        members = await self.members(pack.id)
        known = {c.name for c in members} | {c.name for c, _ in await self.required_commands(pack.id)}
        missing: set[str] = set()
        for member in members:
            try:
                body = self.commands.ast_for(member, prefix)
            except ParseError:  # saved under an older syntax; it doesn't run either
                continue
            missing |= {inv.name for inv in invocations(body) if not inv.personal} - known
        return sorted(name for name in missing if not everywhere(name))

    async def _pack_offering(self, command: CustomCommand) -> Pack | None:
        """The pack of its owner's that offers `command`, one published everywhere first."""
        row = await fetch_one(
            self.conn,
            "SELECT k.* FROM custom_command_packs k JOIN custom_command_pack_members m ON m.pack_id = k.id"
            " LEFT JOIN custom_command_pack_publications p"
            "  ON p.pack_id = k.id AND p.channel_id = %s AND p.status = 'active'"
            " WHERE m.command_id = %s AND NOT m.internal AND k.status = 'active' AND k.system_version IS NULL"
            " ORDER BY p.pack_id IS NULL, k.created_at, k.id LIMIT 1",
            (GLOBAL, command.id),
        )
        return self._pack(row) if row else None

    async def _published_globally(self, pack: Pack) -> bool:
        return any(k.id == pack.id and p.status == "active" for p, k in await self.publications_in(GLOBAL))

    def _member_select(self) -> str:
        """A command with its member row's rank and `internal`, for a query that joins
        `custom_command_pack_members m`."""
        columns = "SELECT c.*, m.role AS member_role, m.internal AS member_internal"
        return self.commands._SELECT.replace("SELECT c.*", columns, 1)

    async def system_pack(self, name: str) -> Pack | None:
        row = await fetch_one(
            self.conn,
            "SELECT * FROM custom_command_packs WHERE name = %s AND system_version IS NOT NULL AND status = 'active'",
            (name.lower(),),
        )
        return self._pack(row) if row else None

    async def system_members(self) -> list[tuple[CustomCommand, Pack, bool]]:
        """Every member of every system pack, with whether it is internal. They resolve by name with the
        sentinels, so no channel has to publish them (ADR-0019)."""
        select = self.commands._SELECT.replace("SELECT c.*", self._WITH_PACK + ", m.internal AS member_internal", 1)
        rows = await fetch_all(
            self.conn,
            f"{select}"
            " JOIN custom_command_pack_members m ON m.command_id = c.id"
            " JOIN custom_command_packs k ON k.id = m.pack_id"
            " WHERE k.system_version IS NOT NULL AND k.status = 'active' AND c.status = 'active'"
            " ORDER BY c.name",
        )
        return [(self.commands._command(r), self._pack_of(r), bool(r["member_internal"])) for r in rows]

    async def publications_in(
        self, channel_id: str, *, include_global: bool = False
    ) -> list[tuple[PackPublication, Pack]]:
        scopes = (channel_id, GLOBAL) if include_global else (channel_id,)
        placeholders = ", ".join("%s" for _ in scopes)
        rows = await fetch_all(
            self.conn,
            "SELECT k.*, p.channel_id, p.pack_id, p.published_by, p.status AS pub_status"
            " FROM custom_command_pack_publications p"
            f" JOIN custom_command_packs k ON k.id = p.pack_id WHERE p.channel_id IN ({placeholders})"
            " AND k.status = 'active' ORDER BY k.name",
            scopes,
        )
        return [
            (
                PackPublication(r["channel_id"], r["pack_id"], r["published_by"], r["pub_status"]),
                self._pack(r),
            )
            for r in rows
        ]

    _WITH_PACK = (
        "SELECT k.id AS pack_id_, k.owner_user_id AS pack_owner, k.name AS pack_name,"
        " k.summary AS pack_summary, k.status AS pack_status, k.system_version AS pack_system_version, c.*"
    )

    @staticmethod
    def _pack_of(row: Row) -> Pack:
        return Pack(
            row["pack_id_"],
            row["pack_owner"],
            row["pack_name"],
            row["pack_summary"] or "",
            row["pack_status"],
            row["pack_system_version"],
        )

    async def find_in_scope(self, channel_id: str, name: str) -> tuple[CustomCommand, Pack] | None:
        """A command named `name` offered by a pack published here, else by one published globally.
        Internal members aren't offered: only their own pack's bodies reach them."""
        select = self.commands._SELECT.replace("SELECT c.*", self._WITH_PACK + ", m.role AS member_role", 1)
        row = await fetch_one(
            self.conn,
            f"{select}"
            " JOIN custom_command_pack_members m ON m.command_id = c.id"
            " JOIN custom_command_packs k ON k.id = m.pack_id"
            " JOIN custom_command_pack_publications p ON p.pack_id = k.id"
            " WHERE p.channel_id IN (%s, %s) AND p.status = 'active' AND k.status = 'active'"
            " AND c.status = 'active' AND NOT m.internal AND c.name = %s"
            # `conflicts` keeps it to one per scope; old rows, the first
            " ORDER BY p.channel_id = %s, p.created_at, k.id LIMIT 1",
            (channel_id, GLOBAL, name.lower(), GLOBAL),
        )
        return (self.commands._command(row), self._pack_of(row)) if row else None

    # ── writes ──────────────────────────────────────────────────────────────
    async def create(
        self,
        *,
        owner_user_id: str,
        name: str,
        summary: str = "",
        actor_via: str = "chat",
        system_version: int | None = None,
        replaces_module: bool = False,
    ) -> Pack:
        """A new, empty pack. `system_version` makes it a system pack, which only the pack script does: a
        system pack joins the built-in module of its name, so the reserved names don't apply to it. Nor do
        they to a pack that took a module's place (`replaces_module`, also the script's: `quotes`), which
        keeps the module's name so its channels' toggles still apply."""
        name = name.lower()
        if not NAME_RE.match(name):
            raise CustomCommandError("pack names: lowercase letters, digits, _ and -, up to 32")
        if name in RESERVED_PACK_NAMES and system_version is None and not replaces_module:
            raise CustomCommandError(f"{name} is a built-in module name")
        if await self.by_owner(owner_user_id, name) is not None:
            raise CustomCommandError(f"you already have a pack named {name}")
        pack_id, ts = new_pack_id(), now_ms()
        async with transaction(self.conn):
            await self.conn.execute(
                "INSERT INTO custom_command_packs"
                " (id, owner_user_id, name, summary, system_version, created_at, updated_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (pack_id, owner_user_id, name, summary, system_version, ts, ts),
            )
            await self.commands._audit(actor_via, owner_user_id, "pack.create", pack_id, None, {"name": name})
        found = await self.by_id(pack_id)
        assert found is not None
        return found

    async def add_member(self, pack: Pack, command: CustomCommand, *, actor_via: str = "chat") -> None:
        if command.owner_user_id != pack.owner_user_id:
            raise CustomCommandError("a pack holds your own commands")
        async with transaction(self.conn):
            await self.conn.execute(
                "INSERT INTO custom_command_pack_members (pack_id, command_id, added_at)"
                " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (pack.id, command.id, now_ms()),
            )
            await self.commands._audit(
                actor_via, pack.owner_user_id, "pack.add", pack.id, None, {"command": command.name}
            )

    async def set_internal(
        self, pack: Pack, command: CustomCommand, internal: bool, *, actor_via: str = "chat"
    ) -> bool:
        """Make a member internal (callable only from its pack's bodies) or public again. False when it
        isn't a member or already was."""
        async with transaction(self.conn):
            cur = await self.conn.execute(
                "UPDATE custom_command_pack_members SET internal = %s"
                " WHERE pack_id = %s AND command_id = %s AND internal <> %s",
                (internal, pack.id, command.id, internal),
            )
            if cur.rowcount:
                await self.commands._audit(
                    actor_via,
                    pack.owner_user_id,
                    "pack.internal",
                    pack.id,
                    {"command": command.name, "internal": not internal},
                    {"command": command.name, "internal": internal},
                )
        return bool(cur.rowcount)

    async def set_role(self, pack: Pack, command: CustomCommand, role: str, *, actor_via: str = "chat") -> bool:
        """Set the rank a member needs wherever the pack is published (ADR-0033); `everyone` clears it. A
        channel can raise it with `!perm`, never lower it. False when it isn't a member or already was."""
        if role not in PACK_ROLES:
            raise CustomCommandError(f"a pack sets one of: {', '.join(PACK_ROLES)}")
        stored = None if role == "everyone" else role
        async with transaction(self.conn):
            row = await fetch_one(
                self.conn,
                "SELECT role FROM custom_command_pack_members WHERE pack_id = %s AND command_id = %s FOR UPDATE",
                (pack.id, command.id),
            )
            if row is None or row["role"] == stored:
                return False
            await self.conn.execute(
                "UPDATE custom_command_pack_members SET role = %s WHERE pack_id = %s AND command_id = %s",
                (stored, pack.id, command.id),
            )
            await self.commands._audit(
                actor_via,
                pack.owner_user_id,
                "pack.role",
                pack.id,
                {"command": command.name, "role": row["role"] or "everyone"},
                {"command": command.name, "role": role},
            )
        return True

    async def set_system_version(self, pack: Pack, version: int, *, actor_via: str = "script") -> None:
        async with transaction(self.conn):
            await self.conn.execute(
                "UPDATE custom_command_packs SET system_version = %s, updated_at = %s WHERE id = %s",
                (version, now_ms(), pack.id),
            )
            await self.commands._audit(
                actor_via, pack.owner_user_id, "pack.system", pack.id, pack.system_version, version
            )

    async def remove_member(self, pack: Pack, command: CustomCommand, *, actor_via: str = "chat") -> bool:
        async with transaction(self.conn):
            cur = await self.conn.execute(
                "DELETE FROM custom_command_pack_members WHERE pack_id = %s AND command_id = %s",
                (pack.id, command.id),
            )
            if cur.rowcount:
                await self.commands._audit(
                    actor_via, pack.owner_user_id, "pack.rm", pack.id, {"command": command.name}, None
                )
            return bool(cur.rowcount)

    async def require(
        self, pack: Pack, *, kind: str, name: str, owner_user_id: str | None = None, actor_via: str = "chat"
    ) -> Requirement:
        """Add a pack or a command to what `pack` may call (ADR-0042). `owner_user_id` says whose; without
        one it is the pack owner's own, else the one published everywhere. Someone else's has to be shared or
        published everywhere, as for linking and publishing it."""
        if pack.is_system:
            raise SystemPackError(pack)
        name, mine = name.lower(), pack.owner_user_id
        command: CustomCommand | None = None
        through: Pack | None = None
        if kind == "pack":
            through = await self.by_owner(owner_user_id or mine, name)
            if through is None and owner_user_id is None:
                through = next((k for p, k in await self.publications_in(GLOBAL) if k.name == name), None)
            if through is None:
                raise CustomCommandError(f"there is no pack named {name} to require")
            if through.id == pack.id:
                raise CustomCommandError("a pack can't require itself")
            if through.is_system:
                raise CustomCommandError(f"{name} is a system pack: every command can call it already")
            offered = await self.members(through.id, internal=False)
            shared = bool(offered) and all(c.shareable for c in offered)
            allowed = through.owner_user_id == mine or shared or await self._published_globally(through)
        else:
            command = await self.commands.by_owner(owner_user_id or mine, name)
            if command is None and owner_user_id is None:
                published = await self.commands.publication(GLOBAL, name)
                in_pack = None if published is not None else await self.find_in_scope(GLOBAL, name)
                command = published[1] if published is not None else in_pack[0] if in_pack is not None else None
            if command is None:
                raise CustomCommandError(f"there is no command named {name} to require")
            through = await self._pack_offering(command)
            if through is not None and through.id == pack.id:
                raise CustomCommandError(f"{command.name} is in {pack.name} already")
            allowed = (
                command.owner_user_id == mine
                or command.shareable
                or any(c.id == command.id for _, c in await self.commands.publications_in(GLOBAL))
                or (through is not None and await self._published_globally(through))
            )
        if not allowed:
            raise CustomCommandError(f"{name} isn't shared, so other packs can't require it")
        async with transaction(self.conn):
            await self.conn.execute(
                "INSERT INTO custom_command_pack_requirements (pack_id, requires_pack_id, requires_command_id, added_at)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (pack.id, through.id if through else None, command.id if command else None, now_ms()),
            )
            await self.commands._audit(actor_via, mine, "pack.require", pack.id, None, {"kind": kind, "name": name})
        wanted = (through.id if through else None, command.id if command else None)
        return next(r for r in await self.requirements(pack.id) if (r.pack_id, r.command_id) == wanted)

    async def unrequire(self, pack: Pack, requirement: Requirement, *, actor_via: str = "chat") -> bool:
        async with transaction(self.conn):
            cur = await self.conn.execute(
                "DELETE FROM custom_command_pack_requirements WHERE pack_id = %s"
                " AND requires_pack_id IS NOT DISTINCT FROM %s AND requires_command_id IS NOT DISTINCT FROM %s",
                (pack.id, requirement.pack_id, requirement.command_id),
            )
            if cur.rowcount:
                before = {"kind": requirement.kind, "name": requirement.name}
                await self.commands._audit(actor_via, pack.owner_user_id, "pack.unrequire", pack.id, before, None)
        return bool(cur.rowcount)

    async def delete(self, pack: Pack, *, actor_via: str = "chat") -> None:
        async with transaction(self.conn):
            await self.conn.execute(
                "UPDATE custom_command_packs SET status = 'deleted', updated_at = %s WHERE id = %s",
                (now_ms(), pack.id),
            )
            await self.commands._audit(actor_via, pack.owner_user_id, "pack.delete", pack.id, pack.name, None)
        await self._published_changed()

    async def conflicts(self, channel_id: str, pack: Pack) -> list[str]:
        """Member names already published in this channel by a different command, on its own or in
        another pack (ADR-0012). Internal members aren't offered, so they can't clash."""
        clashes: list[str] = []
        for member in await self.members(pack.id, internal=False):
            found = await self.commands.publication(channel_id, member.name)
            other = await fetch_one(
                self.conn,
                "SELECT 1 FROM custom_command_pack_publications p"
                " JOIN custom_command_packs k ON k.id = p.pack_id"
                " JOIN custom_command_pack_members m ON m.pack_id = k.id"
                " JOIN custom_commands c ON c.id = m.command_id"
                " WHERE p.channel_id = %s AND p.status = 'active' AND k.status = 'active' AND k.id <> %s"
                " AND c.status = 'active' AND NOT m.internal AND c.name = %s AND c.id <> %s",
                (channel_id, pack.id, member.name, member.id),
            )
            if (found is not None and found[1].id != member.id) or other is not None:
                clashes.append(member.name)
        return clashes

    async def publish(
        self, *, channel_id: str, pack: Pack, published_by: str, actor_via: str = "chat"
    ) -> PackPublication:
        if pack.is_system:
            raise SystemPackError(pack)  # it already resolves everywhere, ahead of any publication
        clashes = await self.conflicts(channel_id, pack)
        if clashes:
            raise CustomCommandError(f"already published here by another command: {', '.join(clashes)}")
        async with transaction(self.conn):
            await self.conn.execute(
                "INSERT INTO custom_command_pack_publications (channel_id, pack_id, published_by, created_at)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (channel_id, pack_id) DO UPDATE SET status = 'active',"
                " published_by = excluded.published_by",
                (channel_id, pack.id, published_by, now_ms()),
            )
            await self.commands._audit(
                actor_via,
                published_by,
                "pack.publish",
                pack.id,
                None,
                {"channel": channel_id, "name": pack.name},
                channel_id=channel_id,
            )
        await self._published_changed()
        return PackPublication(channel_id, pack.id, published_by, "active")

    async def unpublish(
        self, *, channel_id: str, pack: Pack, actor_user_id: str | None, actor_via: str = "chat"
    ) -> bool:
        async with transaction(self.conn):
            cur = await self.conn.execute(
                "DELETE FROM custom_command_pack_publications WHERE channel_id = %s AND pack_id = %s",
                (channel_id, pack.id),
            )
            if cur.rowcount:
                # Grants go with the publication, except for a member still published here another way.
                await self.conn.execute(
                    "DELETE FROM publication_write_grants WHERE channel_id = %s AND command_id IN"
                    " (SELECT command_id FROM custom_command_pack_members WHERE pack_id = %s)"
                    " AND command_id NOT IN (SELECT command_id FROM custom_command_publications"
                    "  WHERE channel_id = %s AND status <> 'orphaned')"
                    " AND command_id NOT IN (SELECT m.command_id FROM custom_command_pack_members m"
                    "  JOIN custom_command_pack_publications p ON p.pack_id = m.pack_id WHERE p.channel_id = %s)",
                    (channel_id, pack.id, channel_id, channel_id),
                )
                await self.commands._audit(
                    actor_via,
                    actor_user_id,
                    "pack.unpublish",
                    pack.id,
                    pack.name,
                    None,
                    channel_id=channel_id,
                )
        if cur.rowcount:
            await self.commands._grants_changed()
            await self._published_changed()
        return bool(cur.rowcount)


async def custom_modules(
    channel_id: str, packs: PackService | None, commands: CustomCommandService | None
) -> dict[str, Literal["pack", "custom"]]:
    """The module names custom commands bring to a channel, for `!module` and the API's module list.

    Every pack active here or globally, under its own name, and `custom` when any command is published
    here or globally one by one: those run under `custom` (`resolution.spec_for`), and so do personal
    aliases, which a channel can't list but does switch off with it.
    """
    found: dict[str, Literal["pack", "custom"]] = {}
    if packs is not None:
        for publication, pack in await packs.publications_in(channel_id, include_global=True):
            if publication.status == "active":
                found[pack.name] = "pack"
    if commands is not None:
        for scope in (channel_id, GLOBAL):
            if await commands.publications_in(scope):
                found["custom"] = "custom"
                break
    return found
