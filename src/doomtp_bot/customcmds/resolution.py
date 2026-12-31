"""Turning stored custom commands into things the runtime can resolve (spec §5.1, ADR-0009).

The runtime's preflight is synchronous, so every custom command an expression could reach — including
the ones inside other bodies — is loaded and parsed *before* preflight, then handed over as a resolver.

System packs (ADR-0019) are the exception: their members are sentinels, loaded once at startup into a
`SystemResolver`, which the runtime uses as its base resolver.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

import structlog

from doomtp_bot.customcmds.packs import Pack, PackService
from doomtp_bot.customcmds.params import to_params
from doomtp_bot.customcmds.service import CustomCommand, CustomCommandError, CustomCommandService, Publication
from doomtp_bot.lang.ast import Invocation, Node, Placeholder, Text, endings, invocations
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import DEFAULT_PREFIX
from doomtp_bot.policy.roles import BUILTIN_RANKS, GLOBAL
from doomtp_bot.runtime.preflight import MAX_CC_DEPTH
from doomtp_bot.runtime.resolver import CustomTarget, Resolved, Resolver, Source
from doomtp_bot.runtime.spec import CommandSpec, InputMode, LogLevel, Param

if TYPE_CHECKING:
    from doomtp_bot.customcmds.system import Derived
    from doomtp_bot.runtime.context import ExecContext

log = structlog.get_logger(__name__)

MODULE = "custom"


def _result_fields(ending: Invocation | None) -> dict[str, str] | None:
    """The fields a `result` ending returns, by key, with "any" for a value that is one placeholder."""
    if ending is None or ending.name != "result" or ending.personal:
        return None
    fields: dict[str, str] = {}
    for arg in ending.args:
        first = arg[0] if arg else None
        if not isinstance(first, Text):
            continue
        if len(arg) == 1 and first.value == "--":
            break
        key, eq, _ = first.value.partition("=")
        if eq and key.isidentifier():
            lone = len(arg) == 2 and first.value == f"{key}=" and isinstance(arg[1], Placeholder)
            fields[key] = "any" if lone else "str"
    fields["message"] = "str?"
    return fields


@lru_cache(maxsize=1024)
def returns(body: str) -> dict[str, str]:
    """A custom command's `data_schema`, read from its body (ADR-0037 G9): the union of the fields its
    `result` endings return, `key?` for one that not every ending returns. Empty with no `result` ending."""
    try:
        found = [_result_fields(e) for e in endings(CustomCommandService.parse_body(body, DEFAULT_PREFIX))]
    except (ParseError, CustomCommandError):
        return {}
    results = [f for f in found if f is not None]
    if not results:
        return {}
    types: dict[str, str] = {}
    for fields in results:
        for key, kind in fields.items():
            types[key] = kind if types.get(key, kind) == kind else "any"
    every = len(results) == len(found)
    shown = [f"{k}{'' if every and all(k in f for f in results) else '?'}: {t}" for k, t in types.items()]
    return {"": "{" + ", ".join(shown) + "}"}


def spec_for(
    name: str, command: CustomCommand, publication: Publication | None, pack: Pack | None = None
) -> CommandSpec:
    """A CommandSpec for a custom command. `policy_key` is the command id, so permissions and cooldowns
    follow the command rather than the name it happens to be published under.

    A command reached through a pack takes the pack's name as its module, so `!module disable <pack>`
    turns the whole set off in a channel (ADR-0012), and the rank the pack sets on it as a floor no channel
    rule goes under (ADR-0033). A system pack's members are sentinels instead: never
    switched off, role everyone, no cooldowns, not logged (spec §8, ADR-0019).
    """
    summary = command.summary or f"custom command by @{command.owner_login}"
    params = to_params(command.params) or (
        Param("1+", "arguments", required=False, description="passed to the command body"),
    )
    if pack is not None and pack.is_system:
        return CommandSpec(
            name=name,
            module=pack.name,
            summary=summary,
            description=command.body,
            params=params,
            input=InputMode.OPTIONAL,
            data_schema=returns(command.body),
            log_level=LogLevel.OFF,
            policy_key=command.id,
            toggleable=False,
            fixed_policy=True,
        )
    floor = command.pack_role if pack is not None else None  # the pack's rank on it (ADR-0033)
    return CommandSpec(
        name=name,
        module=pack.name if pack is not None else MODULE,
        summary=summary,
        description=command.body,
        params=params,
        input=InputMode.OPTIONAL,
        data_schema=returns(command.body),
        required_role=floor or (publication.required_role if publication else None) or "everyone",
        min_role=floor,
        log_level=LogLevel.INVOCATIONS,
        policy_key=command.id,
    )


def _target(command: CustomCommand, body: Node, publication: str | None, pack: Pack | None) -> CustomTarget:
    return CustomTarget(
        command_id=command.id,
        owner_id=command.owner_user_id,
        owner_login=command.owner_login,
        name=command.name,
        version=command.version,
        body=body,
        publication=publication,
        pack_id=pack.id if pack is not None else None,
        system=pack is not None and pack.is_system,
    )


def _for_pack_trigger(spec: CommandSpec) -> CommandSpec:
    """A required command as another pack's trigger runs it (ADR-0042). Nobody typed the trigger, so the rank
    the command's own pack sets on it, up to moderator, doesn't stop it. A channel's `!perm` still does, and
    what the body calls is still checked at the trigger's rank."""
    if spec.min_role is None or BUILTIN_RANKS[spec.min_role] > BUILTIN_RANKS["moderator"]:
        return spec
    return dataclasses.replace(spec, required_role="everyone", min_role=None)


class SystemResolver:
    """The system packs' members, then the built-ins (ADR-0019). The members are sentinels, so they
    resolve ahead of every other name, in every channel, without being published. An internal member
    resolves only inside the body of a command from its own pack."""

    def __init__(self, base: Resolver, members: Iterable[tuple[CustomCommand, Pack, bool]] = ()) -> None:
        self.base = base
        self.public: dict[str, tuple[CustomCommand, Pack]] = {}
        self.internal: dict[tuple[str, str], tuple[CustomCommand, Pack]] = {}
        self._asts: dict[tuple[str, int, str], Node] = {}
        self.replace(members)

    def replace(self, members: Iterable[tuple[CustomCommand, Pack, bool]]) -> None:
        public: dict[str, tuple[CustomCommand, Pack]] = {}
        internal: dict[tuple[str, str], tuple[CustomCommand, Pack]] = {}
        for command, pack, is_internal in members:
            if is_internal:
                internal[(pack.id, command.name)] = (command, pack)
            else:
                public[command.name] = (command, pack)
        self.public, self.internal = public, internal

    @classmethod
    async def load(cls, base: Resolver, packs: PackService) -> SystemResolver:
        return cls(base, await packs.system_members())

    async def reload(self, packs: PackService) -> None:
        """Read the system packs again, after the pack script changed them."""
        self.replace(await packs.system_members())

    @classmethod
    def from_derived(
        cls, base: Resolver, pack_name: str, derived: Iterable[Derived], *, version: int = 1
    ) -> SystemResolver:
        """A system pack straight from its definitions, with no database: tests and dry runs."""
        pack = Pack(f"system:{pack_name}", "bot", pack_name, "", "active", version)
        members = [
            (
                CustomCommand(
                    id=f"{pack_name}:{d.name}",
                    owner_user_id="bot",
                    owner_login="bot",
                    name=d.name,
                    body=d.body,
                    version=1,
                    summary=d.summary,
                    visibility="shareable",
                    status="active",
                    params=d.params(),
                ),
                pack,
                d.internal,
            )
            for d in derived
        ]
        return cls(base, members)

    def specs(self) -> list[CommandSpec]:
        """The members anyone can type, for listings of the built-ins: they are sentinels like `true`."""
        return [spec_for(name, command, None, pack) for name, (command, pack) in sorted(self.public.items())]

    def resolve(self, ctx: ExecContext, invocation: Invocation) -> Resolved | None:
        return self.resolve_name(ctx, invocation.name, invocation.personal)

    def resolve_name(self, ctx: ExecContext, name: str, personal: bool = False) -> Resolved | None:
        if not personal:
            member = self.public.get(name)
            pack_id = ctx.calling_pack
            if member is None and pack_id is not None:
                member = self.internal.get((pack_id, name))
            if member is not None:
                return self._resolved(ctx, name, *member)
        return self.base.resolve_name(ctx, name, personal)

    def _resolved(self, ctx: ExecContext, name: str, command: CustomCommand, pack: Pack) -> Resolved | None:
        prefix = ctx.channel.prefix
        key = (command.id, command.version, prefix)
        body = self._asts.get(key)
        if body is None:
            try:
                body = self._asts[key] = CustomCommandService.parse_body(command.body, prefix)
            except Exception as exc:  # the pack script checks bodies, so this is an install gone wrong
                log.warning("customcmd.system_body_unparsable", command_id=command.id, error=repr(exc))
                return None
        target = _target(command, body, command.name, pack)
        return Resolved(spec_for(name, command, None, pack), custom=target, source="system")


def system_specs(resolver: Resolver) -> list[CommandSpec]:
    """The system packs' commands, when the runtime resolves them (ADR-0019)."""
    return resolver.specs() if isinstance(resolver, SystemResolver) else []


def is_custom(spec: CommandSpec) -> bool:
    """A custom command published one by one or in a user's pack: its rules are keyed by its id. System pack
    members carry an id too, but they are sentinels with fixed rules."""
    return spec.policy_key is not None and not spec.fixed_policy


async def published_specs(
    channel_id: str, commands: CustomCommandService | None, packs: PackService | None
) -> dict[str, CommandSpec]:
    """The custom commands a channel's chat reaches by name, as `!perm`, `!cooldown` and `!cmd` change them.

    Every name goes to what the runtime would resolve it to (spec §5.1): this channel's publication, a
    global one, then a pack published here, then a global pack. A publication that is switched off here
    (`cc disable`) is still listed, so its rules can be set before it's on again. Built-ins and system
    pack members take a name first; the caller checks those. The spec's `policy_key` is the command id, so
    a rule follows the command, not the name.
    """
    found: dict[str, CommandSpec] = {}
    scopes = (GLOBAL,) if channel_id == GLOBAL else (GLOBAL, channel_id)
    # Lowest priority first: a later entry for the same name wins.
    if packs is not None:
        for scope in scopes:
            for publication, pack in await packs.publications_in(scope):
                if publication.status != "active" or pack.is_system:
                    continue
                for command in await packs.members(pack.id, internal=False):
                    found[command.name] = spec_for(command.name, command, None, pack)
    if commands is not None:
        for scope in scopes:
            for pub, command in await commands.publications_in(scope):
                if command.status == "active":
                    found[pub.name] = spec_for(pub.name, command, pub)
    return found


@dataclass(frozen=True, slots=True)
class _Key:
    name: str
    personal: bool
    #: Set for a name a pack's command body or trigger calls: only that pack's members and requirements.
    pack_id: str | None = None


class PreloadedResolver:
    """Built-in first, then whatever the loader found for this expression (spec §5.1). A pack's command
    bodies and triggers reach the pack's own members and its requirements, and nothing else (ADR-0042)."""

    def __init__(self, base: Resolver, entries: dict[_Key, Resolved]) -> None:
        self.base = base
        self.entries = entries

    def resolve(self, ctx: ExecContext, invocation: Invocation) -> Resolved | None:
        return self.resolve_name(ctx, invocation.name, invocation.personal)

    def resolve_name(self, ctx: ExecContext, name: str, personal: bool = False) -> Resolved | None:
        if not personal:
            found = self.base.resolve_name(ctx, name)
            if found is not None:
                return found
            return self.entries.get(_Key(name, False, ctx.calling_pack))
        return self.entries.get(_Key(name, personal))


class CustomCommandLoader:
    """Loads and parses every custom command an expression can reach, then builds a resolver."""

    def __init__(
        self,
        service: CustomCommandService,
        packs: PackService | None = None,
    ) -> None:
        self.service = service
        self.packs = packs

    async def resolver_for(self, ctx: ExecContext, node: Node, base: Resolver) -> Resolver:
        entries: dict[_Key, Resolved] = {}
        pending = self._names(node, ctx.calling_pack)
        seen: set[_Key] = set()
        for _ in range(MAX_CC_DEPTH + 1):
            wanted = [key for key in pending if key not in seen]
            if not wanted:
                break
            pending = []
            for key in wanted:
                seen.add(key)
                if not key.personal and base.resolve_name(ctx, key.name) is not None:
                    continue  # a built-in or system pack member of that name wins (spec §5.1)
                resolved = await self._lookup(ctx, key)
                if resolved is None:
                    continue
                entries[key] = resolved
                assert resolved.custom is not None
                pack_id = None if resolved.custom.system else resolved.custom.pack_id
                pending.extend(self._names(resolved.custom.body, pack_id))
        return PreloadedResolver(base, entries) if entries else base

    @staticmethod
    def _names(node: Node, pack_id: str | None) -> list[_Key]:
        return [_Key(inv.name, inv.personal, None if inv.personal else pack_id) for inv in invocations(node)]

    async def _lookup(self, ctx: ExecContext, key: _Key) -> Resolved | None:
        publication: Publication | None = None
        pack: Pack | None = None
        source: Source = "personal"
        command: CustomCommand | None = None
        required = False
        if key.pack_id is not None:
            if self.packs is None:
                return None
            source = "publication"
            command = await self.packs.member(key.pack_id, key.name)
            if command is not None:
                pack = await self.packs.by_id(key.pack_id)
                if pack is None:
                    return None
            else:
                offered = await self.packs.required_commands(key.pack_id, key.name)
                if not offered:
                    return None
                (command, pack), required = offered[0], True
        elif key.personal:  # `@name` addresses the invoker's own alias, skipping every publication
            command = await self._personal(ctx, key.name)
        else:
            found = await self.service.publication_in_scope(ctx.channel.id, key.name)
            if found is not None:
                publication, command, source = found[0], found[1], "publication"
            elif self.packs is not None:
                in_pack = await self.packs.find_in_scope(ctx.channel.id, key.name)
                if in_pack is not None:
                    command, pack, source = in_pack[0], in_pack[1], "publication"
            if command is None:
                command = await self._personal(ctx, key.name)
        if command is None:
            return None
        try:
            body = self.service.ast_for(command, ctx.channel.prefix)
        except Exception as exc:  # a body saved by an older syntax version
            log.warning("customcmd.body_unparsable", command_id=command.id, error=repr(exc))
            return None
        name = publication.name if publication else (command.name if pack or required else None)
        target = _target(command, body, name, pack)
        spec = spec_for(key.name, command, publication, pack)
        if required and ctx.pack_id is not None:
            spec = _for_pack_trigger(spec)
        return Resolved(spec, custom=target, source=source)

    async def _personal(self, ctx: ExecContext, alias: str) -> CustomCommand | None:
        if ctx.invoker is None:
            return None
        return await self.service.personal(ctx.invoker.id, alias)
