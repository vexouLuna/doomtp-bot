"""`customcmds` module: `!cc` — create, share, link and publish custom commands (ADR-0009).

Edits are live everywhere, so linking and publishing someone else's command answers with a warning
saying exactly that. Publishing and granting are channel-moderator actions by default; the thresholds
are the channel's `create_min_role`, `publish_min_role` and `grant_min_role`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from doomtp_bot.customcmds import params
from doomtp_bot.customcmds.packs import PACK_ROLES, Pack, PackService, Requirement, SystemPackError
from doomtp_bot.customcmds.resolution import spec_for
from doomtp_bot.customcmds.service import (
    CustomCommand,
    CustomCommandService,
    Publication,
    missing_grants,
)
from doomtp_bot.lang.ast import invocations
from doomtp_bot.lang.errors import ParseError
from doomtp_bot.lang.parser import Context
from doomtp_bot.modules._common import need, policy_of, rank, reject_filtered, user_arg
from doomtp_bot.modules.automation import (
    EVENT_TYPES,
    capability_note,
    cooldowns_text,
    leading_arg,
    timer_schedule,
    trigger_what,
)
from doomtp_bot.modules.services import service, services
from doomtp_bot.policy.roles import BOT_ADMIN_RANK, GLOBAL
from doomtp_bot.runtime.context import Args, CommandContext, Publisher
from doomtp_bot.runtime.executor import ScopeArgs, UsageError
from doomtp_bot.runtime.registry import Command, command
from doomtp_bot.runtime.result import Code, CommandError, Result
from doomtp_bot.runtime.spec import CommandSpec, Cooldown, Example, LogLevel, Param
from doomtp_bot.triggers.service import NO_CHATTER, Trigger, TriggerError, TriggerService, parse_duration

if TYPE_CHECKING:
    from doomtp_bot.runtime.engine import Runtime
    from doomtp_bot.variables.access import VariableAccessPolicy

MODULE = "customcmds"
USAGE = (
    "cc add <name> <expression> | edit <name> <expression> | rm <name> | list | info <name> |"
    " versions <name> | revert <name> <version> | share <name> on|off |"
    " param <name> <pos> name=<n> [type=…] [required=yes] <description> | describe <name> <summary> |"
    " run <id> [args…] |"
    " pack create|add|rm|share|list|info|delete <pack> [commands…] | pack internal <pack> <commands…> on|off |"
    " pack role <pack> <commands…> <role> |"
    " pack require|unrequire <pack> [pack] [@owner] <name> |"
    " pack trigger list|add|rm|on|off|cooldown <pack> … |"
    " publish pack <pack> [global] |"
    " link <@owner name|name> [alias] | unlink <alias> | publish <name> [as <name>] | unpublish <name> |"
    " disable|enable <name> | grant <name> <variable> | revoke <name> <variable>"
)
PACK_TRIGGER_USAGE = (
    'cc pack trigger list <pack> | add <pack> <key> listen </regex/|"regex"> <expression>'
    " | add <pack> <key> event <type> <expression>"
    " | add <pack> <key> timer <every> [jitter=<d>] [only_live] [min_lines=<n>] <expression>"
    ' | add <pack> <key> cron "<m h dom mon dow>" <expression>'
    " | rm|on|off <pack> <key> | cooldown <pack> <key> [<channel> [<user>]]"
)
EDIT_WARNING = "⚠ {owner} can edit or delete it at any time; edits apply at once."


def _service(ctx: CommandContext) -> CustomCommandService:
    return service(ctx, "customcmds")


def _access(ctx: CommandContext) -> VariableAccessPolicy:
    return service(ctx, "variable_access")


def _packs(ctx: CommandContext) -> PackService:
    return service(ctx, "packs")


def _triggers(ctx: CommandContext) -> TriggerService:
    return service(ctx, "triggers")


def _trigger_keys(ctx: CommandContext, pack: Pack) -> list[str]:
    """The pack's own triggers (ADR-0032), where the trigger service runs."""
    triggers: TriggerService | None = services(ctx).triggers
    return [t.pack_key for t in triggers.pack_triggers(pack.id)] if triggers is not None else []


def _scope(ctx: CommandContext, words: list[str]) -> str:
    """`global` after the names of a publish makes it a derived command, for bot admins only (ADR-0012).
    `words` is `publish|unpublish <name> [as <name>] [global]` or `… pack [@owner] <name> [global]`, so a
    command or pack that is itself called `global` isn't read as the flag."""
    at = 2
    if len(words) > 1 and words[1].lower() == "pack":
        at = 4 if len(words) > 2 and words[2].startswith("@") else 3
    elif len(words) > 2 and words[2].lower() == "as":
        at = 4
    if len(words) > at and words[at].lower() == "global":
        if rank(ctx) < BOT_ADMIN_RANK:
            raise CommandError("only bot admins can publish globally", Code.DENIED)
        return GLOBAL
    return ctx.channel.id


def _where(scope: str) -> str:
    return "everywhere" if scope == GLOBAL else "here"


def _invoker(ctx: CommandContext) -> tuple[str, str]:
    if ctx.invoker is None:
        raise CommandError("cc needs a chatter")
    return ctx.invoker.id, ctx.invoker.login


def _may(ctx: CommandContext, setting: str) -> bool:
    """Is the caller at or above the channel's threshold for this action?"""
    return rank(ctx) >= BOT_ADMIN_RANK or policy_of(ctx).reaches_setting_role(ctx.exec, setting)


async def _own(ctx: CommandContext, name: str) -> CustomCommand:
    user_id, _ = _invoker(ctx)
    found = await _service(ctx).by_owner(user_id, name)
    if found is None:
        raise CommandError(f"you don't have a command named {name}")
    return found


async def _publication_here(ctx: CommandContext, name: str) -> tuple[Publication, CustomCommand]:
    found = await _service(ctx).publication(ctx.channel.id, name)
    if found is None:
        raise CommandError(f"{name} isn't published here")
    return found


async def _reachable_here(ctx: CommandContext, name: str) -> CustomCommand:
    """Whatever this channel gets under that name, in the order the runtime resolves it: this channel's
    publication, a global one, then a pack published here or globally (spec 5.1).

    Grants are per command, so a derived command that arrives globally is granted in this channel like
    any other (ADR-0012).
    """
    found = await _service(ctx).publication_in_scope(ctx.channel.id, name)
    if found is not None:
        return found[1]
    in_pack = await _packs(ctx).find_in_scope(ctx.channel.id, name)
    if in_pack is None:
        raise CommandError(f"{name} isn't published here")
    return in_pack[0]


# ── the subcommands ─────────────────────────────────────────────────────────
async def _add(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    if not _may(ctx, "create_min_role"):
        raise CommandError("you can't create commands here", Code.DENIED)
    body = args.raw_tail or " ".join(v[2:])
    if not body:
        raise CommandError(f"usage: {USAGE}")
    user_id, login = _invoker(ctx)
    created = await _service(ctx).create(
        owner_user_id=user_id,
        owner_login=login,
        name=v[1],
        body=body,
        channel_id=ctx.channel.id,
        prefix=ctx.channel.prefix,
    )
    return Result.success(
        f"created {ctx.channel.prefix}{created.name} ({created.id}). "
        f"{ctx.channel.prefix}cc publish {created.name} offers it here.",
        {"id": created.id, "name": created.name},
    )


async def _edit(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    command = await _own(ctx, v[1])
    body = args.raw_tail or " ".join(v[2:])
    if not body:
        raise CommandError(f"usage: {USAGE}")
    updated = await _service(ctx).edit(command, body, channel_id=ctx.channel.id, prefix=ctx.channel.prefix)
    links, publications = await _service(ctx).usage_of(command.id)
    where = f"{links} alias{'es' if links != 1 else ''}, {publications} channel{'s' if publications != 1 else ''}"
    return Result.success(f"{command.name} is now v{updated.version}, live in {where}", updated.version)


async def _rm(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    command = await _own(ctx, v[1])
    links, publications = await _service(ctx).delete(command)
    return Result.success(f"deleted {command.name}; {links} alias(es) and {publications} channel(s) stopped working")


async def _list(ctx: CommandContext, v: list[str], args: Args) -> Result:
    user_id, _ = _invoker(ctx)
    service = _service(ctx)
    owned = await service.owned_by(user_id)
    linked = [(alias, c) for alias, c in await service.linked_by(user_id) if c.owner_user_id != user_id]
    parts = [f"yours: {', '.join(c.name for c in owned) or 'none'}"]
    if linked:
        parts.append("linked: " + ", ".join(f"{alias} (by @{c.owner_login})" for alias, c in linked))
    return Result.success(
        "; ".join(parts),
        {"owned": [c.name for c in owned], "linked": {alias: c.id for alias, c in linked}},
    )


async def _info(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    service = _service(ctx)
    name = v[1]
    found = await service.publication(ctx.channel.id, name)
    publication, command = found if found else (None, None)
    if command is None:
        user_id, _ = _invoker(ctx)
        command = await service.personal(user_id, name) or await service.by_owner(user_id, name)
    if command is None:
        return Result.failure(Code.NOT_FOUND, f"no command named {name} here")
    links, publications = await service.usage_of(command.id)
    spec = spec_for(command.name, command, publication)
    text = (
        f"{ctx.channel.prefix}{spec.usage()} ({command.id}) by @{command.owner_login}, v{command.version}, "
        f"{links} alias(es), {publications} channel(s). "
        f"{params.describe(params.to_params(command.params))}: {command.body}"
    )
    if publication is not None and publication.last_run_version not in (None, command.version):
        text += f" (changed since v{publication.last_run_version} by @{command.owner_login})"
    return Result.success(
        text,
        {
            "id": command.id,
            "owner": command.owner_login,
            "version": command.version,
            "body": command.body,
            "published_as": publication.name if publication else None,
        },
    )


async def _versions(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    command = await _own(ctx, v[1])
    history = await _service(ctx).versions(command.id)
    listing = ", ".join(f"v{version}: {body}" for version, body, _ in history[:5])
    return Result.success(f"{command.name}: {listing}", [v for v, _, _ in history])


async def _revert(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 3, USAGE)
    command = await _own(ctx, v[1])
    if not (v[2].isascii() and v[2].isdigit() and len(v[2]) <= 9):  # int() refuses some isdigit() strings
        raise CommandError("version must be a number")
    updated = await _service(ctx).revert(command, int(v[2]), channel_id=ctx.channel.id, prefix=ctx.channel.prefix)
    return Result.success(f"{command.name} reverted to v{v[2]}, now v{updated.version}: {updated.body}")


async def _param(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc param <name> <pos> name=<n> [type=…] [required=yes] "<description>"`, or `<pos> remove`."""
    need(v, 3, USAGE)
    command = await _own(ctx, v[1])
    position = v[2]
    if len(v) > 3 and v[3].lower() == "remove":
        rows = params.remove(command.params, position)
    else:
        reject_filtered(ctx, " ".join(v[3:]))
        assignments, description = params.split_declaration(" ".join(v[3:]))
        try:
            rows = params.declare(command.params, position, assignments, description)
        except params.ParamError as exc:
            raise CommandError(str(exc)) from exc
    updated = await _service(ctx).set_params(command, rows)
    declared = params.to_params(updated.params)
    spec = spec_for(command.name, updated, None)
    return Result.success(
        f"{ctx.channel.prefix}{spec.usage()}. {params.describe(declared)}",
        [dict(r) for r in rows],
    )


async def _describe(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 3, USAGE)
    command = await _own(ctx, v[1])
    summary = " ".join(v[2:])
    reject_filtered(ctx, summary)
    await _service(ctx).set_summary(command, summary)
    return Result.success(f"{command.name}: {summary}")


async def _pack(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc pack create|add|rm|list|info|delete <pack> [commands…]`, `cc pack internal <pack> <cmd…> on|off`."""
    need(v, 2, USAGE)
    action, packs, (user_id, _) = v[1].lower(), _packs(ctx), _invoker(ctx)
    if action == "trigger":
        return await _pack_trigger(ctx, v, args)
    if action == "list":
        owned = await packs.owned_by(user_id)
        sizes = [(p, len(await packs.members(p.id))) for p in owned]
        listing = ", ".join(f"{p.name} ({n})" for p, n in sizes) or "none"
        return Result.success(f"your packs: {listing}", [p.name for p in owned])
    need(v, 3, USAGE)
    name = v[2].lower()
    if action == "create":
        reject_filtered(ctx, name, " ".join(v[3:]))
        created = await packs.create(owner_user_id=user_id, name=name, summary=" ".join(v[3:]))
        return Result.success(
            f"created pack {created.name}. Add commands with {ctx.channel.prefix}cc pack add {created.name} <command…>"
        )
    pack = await packs.by_owner(user_id, name)
    if pack is None:
        raise CommandError(f"you have no pack named {name}")
    if action == "info":
        members = await packs.members(pack.id)
        published = [
            ("everywhere" if p.is_global else "here")
            for p, k in await packs.publications_in(ctx.channel.id, include_global=True)
            if k.id == pack.id and p.status == "active"
        ]
        where = "system pack" if pack.is_system else (", ".join(published) or "not published here")
        shown = [
            c.name + "".join(f" ({tag})" for tag in ("internal" if c.pack_internal else None, c.pack_role) if tag)
            for c in members
        ]
        keys = _trigger_keys(ctx, pack)
        requires = await packs.requirements(pack.id)
        return Result.success(
            f"{pack.name}: {', '.join(shown) or 'empty'} ({where})"
            + (f"; triggers: {', '.join(keys)}" if keys else "")
            + (f"; requires: {', '.join(map(_requirement_text, requires))}" if requires else "")
            + await _undeclared_note(ctx, pack),
            {
                "pack": pack.name,
                "commands": [c.name for c in members],
                "internal": sorted(c.name for c in members if c.pack_internal),
                "roles": {c.name: c.pack_role for c in members if c.pack_role},
                "published": published,
                "triggers": keys,
                "requires": [_requirement_data(r) for r in requires],
            },
        )
    if pack.is_system:
        raise SystemPackError(pack)
    if action == "internal":
        return await _pack_internal(ctx, packs, pack, v[3:], user_id)
    if action == "role":
        return await _pack_role(ctx, packs, pack, v[3:], user_id)
    if action in ("require", "unrequire"):
        return await _pack_require(ctx, packs, pack, v[3:], add=action == "require")
    if action == "delete":
        await packs.delete(pack)
        return Result.success(f"deleted pack {pack.name}; it is no longer published anywhere")
    if action == "share":
        need(v, 4, USAGE)
        if v[3].lower() not in ("on", "off"):
            raise CommandError(f"usage: {ctx.channel.prefix}cc pack share <pack> on|off")
        shareable = v[3].lower() == "on"
        members = await packs.members(pack.id)
        for member in members:
            await _service(ctx).set_visibility(member, shareable)
        state = "shareable" if shareable else "private"
        return Result.success(
            f"{pack.name} and its {len(members)} command(s) are {state}"
            + (
                f"; mods can {ctx.channel.prefix}cc publish pack @{ctx.invoker.login if ctx.invoker else ''} {pack.name}"
                if shareable
                else ""
            )
        )
    if action not in ("add", "rm"):
        raise CommandError(f"usage: {USAGE}")
    need(v, 4, USAGE)
    changed: list[str] = []
    for member in await _owned(ctx, user_id, v[3:]):
        if action == "add":
            await packs.add_member(pack, member)
            changed.append(member.name)
        elif await packs.remove_member(pack, member):
            changed.append(member.name)
    verb = "added to" if action == "add" else "removed from"
    return Result.success(
        f"{', '.join(changed) or 'nothing'} {verb} {pack.name}" + await _undeclared_note(ctx, pack), changed
    )


def _requirement_text(requirement: Requirement) -> str:
    kind = "pack " if requirement.kind == "pack" else ""
    gone = "" if requirement.commands else ", gone"
    return f"{kind}{requirement.name} (by @{requirement.owner_login}{gone})"


def _requirement_data(requirement: Requirement) -> dict[str, Any]:
    return {
        "kind": requirement.kind,
        "name": requirement.name,
        "owner": requirement.owner_login,
        "commands": list(requirement.commands),
    }


async def _undeclared_note(ctx: CommandContext, pack: Pack) -> str:
    """Say which commands the pack's bodies call that neither it nor its requirements have: those calls are
    refused when they run (ADR-0042)."""
    if pack.is_system:
        return ""
    packs, runtime = _packs(ctx), service(ctx, "runtime")
    members = await packs.members(pack.id)
    known = {c.name for c in members} | {c.name for c, _ in await packs.required_commands(pack.id)}
    missing: set[str] = set()
    for member in members:
        try:
            body = _service(ctx).ast_for(member, ctx.channel.prefix)
        except ParseError:  # saved under an older syntax; it doesn't run either
            continue
        missing |= {
            inv.name
            for inv in invocations(body)
            if not inv.personal and inv.name not in known and runtime.resolver.resolve_name(ctx.exec, inv.name) is None
        }
    if not missing:
        return ""
    names = ", ".join(sorted(missing))
    return (
        f". ⚠ Its commands call {names}, which it doesn't have: {ctx.channel.prefix}cc pack require {pack.name} <name>"
    )


async def _pack_require(ctx: CommandContext, packs: PackService, pack: Pack, rest: list[str], *, add: bool) -> Result:
    """`cc pack require|unrequire <pack> [pack] [@owner] <name>`: what else its commands and triggers may
    call (ADR-0042)."""
    words = list(rest)
    kind = "pack" if len(words) > 1 and words[0].lower() == "pack" else "command"
    if kind == "pack":
        words.pop(0)
    owner = words.pop(0) if len(words) > 1 and words[0].startswith("@") else None
    if len(words) != 1:
        verb = "require" if add else "unrequire"
        raise CommandError(f"usage: {ctx.channel.prefix}cc pack {verb} <pack> [pack] [@owner] <name>")
    name = words[0].lower()
    if add:
        owner_id = (await user_arg(ctx, owner))["id"] if owner is not None else None
        added = await packs.require(pack, kind=kind, name=name, owner_user_id=owner_id)
        note = "" if added.owner_login == _invoker(ctx)[1] else " " + EDIT_WARNING.format(owner=f"@{added.owner_login}")
        return Result.success(
            f"{pack.name} can now call {', '.join(added.commands)} (by @{added.owner_login}).{note}",
            _requirement_data(added),
        )
    login = owner.lstrip("@").lower() if owner is not None else None
    found = next(
        (
            r
            for r in await packs.requirements(pack.id)
            if (r.kind, r.name) == (kind, name) and login in (None, r.owner_login)
        ),
        None,
    )
    if found is None:
        raise CommandError(f"{pack.name} doesn't require {name}")
    await packs.unrequire(pack, found)
    return Result.success(
        f"{pack.name} no longer requires {name}" + await _undeclared_note(ctx, pack), _requirement_data(found)
    )


def _pack_trigger_data(trigger: Trigger) -> dict[str, Any]:
    return {
        "key": trigger.pack_key,
        "type": trigger.type,
        "enabled": trigger.enabled,
        "expr": trigger.expr,
        "match": trigger.match,
        "schedule": trigger.schedule,
        "cooldown_s": trigger.cooldown_s,
        "user_cooldown_s": trigger.user_cooldown_s,
    }


def _pack_trigger_spec(kind: str, rest: str) -> tuple[str, dict[str, Any], dict[str, Any], str]:
    """`listen /re/ …`, `event <type> …`, `timer <every> …` or `cron "<…>" …` → type, match, schedule and
    expression, as `!listen`, `!event` and `!timer` read them."""
    if kind == "listen":
        regex, expr = leading_arg(rest, PACK_TRIGGER_USAGE, slashes=True)
        return "listener", {"regex": regex}, {}, expr
    if kind == "event":
        type_, _, expr = rest.strip().partition(" ")
        if type_.lower() not in EVENT_TYPES or not expr.strip():
            raise CommandError(f"usage: {PACK_TRIGGER_USAGE}")
        return type_.lower(), {}, {}, expr.strip()
    if kind == "timer":
        every, _, tail = rest.strip().partition(" ")
        schedule, expr = timer_schedule(every, tail, PACK_TRIGGER_USAGE)
        return "timer", {}, schedule, expr
    if kind == "cron":
        text, expr = leading_arg(rest, PACK_TRIGGER_USAGE)
        return "cron", {}, {"cron": text.strip()}, expr
    raise CommandError(f"usage: {PACK_TRIGGER_USAGE}")


async def _pack_trigger(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc pack trigger …`: the pack's own triggers, which run wherever the pack is published and its module
    is on (ADR-0032). Only the pack's owner changes them."""
    need(v, 4, PACK_TRIGGER_USAGE)
    action, (user_id, _) = v[2].lower(), _invoker(ctx)
    packs, triggers = _packs(ctx), _triggers(ctx)
    pack = await packs.by_owner(user_id, v[3])
    if pack is None:
        raise CommandError(f"you have no pack named {v[3].lower()}")
    if pack.is_system:
        raise SystemPackError(pack)
    if action == "list":
        found = triggers.pack_triggers(pack.id)
        if not found:
            return Result.success(f"{pack.name} has no triggers", [])
        return Result.success(
            "; ".join(
                f"{t.pack_key}:{trigger_what(t)}{'' if t.enabled else ' (off)'}"
                + (f" [{cooldowns_text(t)}]" if t.cooldown_s or t.user_cooldown_s else "")
                + f" → {t.expr}"
                for t in found
            ),
            [_pack_trigger_data(t) for t in found],
        )
    need(v, 5, PACK_TRIGGER_USAGE)
    key = v[4].lower()
    missing = CommandError(f"{pack.name} has no trigger {key}")
    try:
        if action == "rm":
            if not await triggers.remove_pack_trigger(pack_id=pack.id, key=key, actor_user_id=user_id, via="chat"):
                raise missing
            return Result.success(f"removed {pack.name} trigger {key}")
        if action in ("on", "off"):
            if not await triggers.set_pack_trigger_enabled(
                pack_id=pack.id, key=key, enabled=action == "on", actor_user_id=user_id, via="chat"
            ):
                raise missing
            return Result.success(f"{pack.name} trigger {key} is {action} wherever {pack.name} is")
        if action == "cooldown":
            current = triggers.pack_trigger(pack.id, key)
            if current is None:
                raise missing
            if len(v) == 5:
                return Result.success(f"{key}: {cooldowns_text(current)}", _pack_trigger_data(current))
            if len(v) > 7 or (len(v) == 7 and current.type in NO_CHATTER):
                raise CommandError(f"usage: {PACK_TRIGGER_USAGE}")
            updated = await triggers.set_pack_trigger_cooldowns(
                pack_id=pack.id,
                key=key,
                cooldown_s=parse_duration(v[5]),
                user_cooldown_s=parse_duration(v[6]) if len(v) == 7 else None,
                actor_user_id=user_id,
                via="chat",
            )
            if updated is None:
                raise missing
            return Result.success(f"{key}: {cooldowns_text(updated)}", _pack_trigger_data(updated))
        if action != "add":
            raise CommandError(f"usage: {PACK_TRIGGER_USAGE}")
        need(v, 6, PACK_TRIGGER_USAGE)
        type_, match, schedule, expr = _pack_trigger_spec(v[5].lower(), args.raw_tail or " ".join(v[6:]))
        commands, internal = await packs.trigger_calls(pack.id)
        trigger, new = await triggers.set_pack_trigger(
            pack_id=pack.id,
            key=key,
            type_=type_,
            expr=expr,
            match=match,
            schedule=schedule,
            commands=commands,
            internal=internal,
            actor_user_id=user_id,
            via="chat",
        )
    except TriggerError as exc:
        raise CommandError(str(exc)) from exc
    return Result.success(
        f"{pack.name} trigger {key} {'added' if new else 'replaced'}: it runs wherever {pack.name} is published"
        f" and its module is on{capability_note(type_)}",
        _pack_trigger_data(trigger),
    )


async def _owned(
    ctx: CommandContext, user_id: str, names: list[str], members: set[str] | None = None, pack: Pack | None = None
) -> list[CustomCommand]:
    """The caller's commands by name, every one found (and in `members`, when given) before any changes."""
    found: list[CustomCommand] = []
    for command_name in names:
        command = await _service(ctx).by_owner(user_id, command_name)
        if command is None:
            raise CommandError(f"you don't have a command named {command_name}; nothing changed")
        if members is not None and pack is not None and command.name not in members:
            raise CommandError(f"{command.name} isn't in {pack.name}; nothing changed")
        found.append(command)
    return found


async def _pack_internal(ctx: CommandContext, packs: PackService, pack: Pack, rest: list[str], user_id: str) -> Result:
    """An internal member runs only from the bodies of its pack's other commands (ADR-0019)."""
    if len(rest) < 2 or rest[-1].lower() not in ("on", "off"):
        raise CommandError(f"usage: {ctx.channel.prefix}cc pack internal <pack> <command…> on|off")
    internal = rest[-1].lower() == "on"
    commands = await _owned(ctx, user_id, rest[:-1], {c.name for c in await packs.members(pack.id)}, pack)
    changed: list[str] = []
    for member in commands:
        if await packs.set_internal(pack, member, internal):
            changed.append(member.name)
    state = "internal: only its commands can call them" if internal else "public again"
    return Result.success(f"{', '.join(changed) or 'nothing'} in {pack.name} now {state}", changed)


async def _pack_role(ctx: CommandContext, packs: PackService, pack: Pack, rest: list[str], user_id: str) -> Result:
    """The rank a member needs wherever the pack is published: a floor a channel can raise, not lower
    (ADR-0033)."""
    if len(rest) < 2:
        raise CommandError(f"usage: {ctx.channel.prefix}cc pack role <pack> <command…> <{'|'.join(PACK_ROLES)}>")
    role = rest[-1].lower()
    if role not in PACK_ROLES:
        raise CommandError(f"a pack sets one of: {', '.join(PACK_ROLES)}")
    commands = await _owned(ctx, user_id, rest[:-1], {c.name for c in await packs.members(pack.id)}, pack)
    changed: list[str] = []
    for member in commands:
        if await packs.set_role(pack, member, role):
            changed.append(member.name)
    rank = "open to everyone" if role == "everyone" else f"{role} and up, wherever it's published"
    return Result.success(f"{', '.join(changed) or 'nothing'} in {pack.name} now {rank}", changed)


async def _share(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 3, USAGE)
    command = await _own(ctx, v[1])
    if v[2].lower() not in ("on", "off"):
        raise CommandError(f"usage: {ctx.channel.prefix}cc share <name> on|off")
    shareable = v[2].lower() == "on"
    await _service(ctx).set_visibility(command, shareable)
    how = f"anyone can {ctx.channel.prefix}cc link @{command.owner_login} {command.name}"
    return Result.success(
        f"{command.name} is {'shareable' if shareable else 'private'}" + (f"; {how}" if shareable else "")
    )


async def _link(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc link <name>` links what this channel publishes; `cc link @owner <name>` links theirs."""
    need(v, 2, USAGE)
    service, user_id = _service(ctx), _invoker(ctx)[0]
    if v[1].startswith("@"):
        need(v, 3, USAGE)
        owner = await user_arg(ctx, v[1])
        command = await service.by_owner(owner["id"], v[2])
        if command is None or not command.shareable:
            raise CommandError(f"@{owner['name']} has no shared command named {v[2]}")
        alias = v[3] if len(v) > 3 else command.name
    else:
        _, command = await _publication_here(ctx, v[1])
        alias = v[2] if len(v) > 2 else v[1]
    if command.owner_user_id == user_id:
        raise CommandError("that's your own command")
    reject_filtered(ctx, alias)
    await service.link(user_id=user_id, alias=alias, command=command)
    warning = EDIT_WARNING.format(owner=f"@{command.owner_login}")
    return Result.success(
        f'linked "{command.name}" (by @{command.owner_login}) as {ctx.channel.prefix}{alias}. {warning}',
        {"alias": alias, "id": command.id},
    )


async def _unlink(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    user_id, _ = _invoker(ctx)
    removed = await _service(ctx).unlink(user_id=user_id, alias=v[1])
    return Result.success(f"unlinked {v[1]}" if removed else f"you have no alias named {v[1]}")


def _grant_warning(ctx: CommandContext, commands: list[CustomCommand], scope: str) -> str:
    """Say up front which writes stay denied until a mod grants them, and how to grant them."""
    runtime: Runtime = service(ctx, "runtime")
    parser = runtime.parser_params(ctx.channel.prefix)
    wanted = missing_grants(commands, scope, parser, lambda channel, command: _access(ctx).granted(channel, command))
    if not wanted:
        return ""
    listed = "; ".join(f"{name} writes {', '.join(writes)}" for name, writes in sorted(wanted.items()))
    where = " in each channel that enables it" if scope == GLOBAL else ""
    first = next(iter(sorted(wanted)))
    return (
        f" ⚠ {listed}; those writes are denied{where} until a mod allows them:"
        f" {ctx.channel.prefix}cc grant {first} {wanted[first][0]}."
    )


async def _publish(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc publish <own name|alias> [as <name>] [global]`, or `cc publish pack <name> [global]`."""
    need(v, 2, USAGE)
    scope = _scope(ctx, v)
    if scope != GLOBAL and not _may(ctx, "publish_min_role"):
        raise CommandError("you can't publish commands here", Code.DENIED)
    if v[1].lower() == "pack":
        return await _publish_pack(ctx, v, scope)
    service, (user_id, _) = _service(ctx), _invoker(ctx)
    command = await service.by_owner(user_id, v[1]) or await service.personal(user_id, v[1])
    if command is None:
        raise CommandError(f"you have no command or alias named {v[1]}")
    name = v[3] if len(v) > 3 and v[2].lower() == "as" else command.name
    reject_filtered(ctx, name)
    await service.publish(channel_id=scope, name=name, command=command, published_by=user_id)
    text = f'published "{command.name}" (by @{command.owner_login}) as {ctx.channel.prefix}{name} {_where(scope)}.'
    if command.owner_user_id != user_id:
        text += " " + EDIT_WARNING.format(owner=f"@{command.owner_login}")
    return Result.success(text + _grant_warning(ctx, [command], scope), {"name": name})


async def _resolve_pack(ctx: CommandContext, v: list[str], at: int, *, publishing: bool = True) -> Any:
    """`<name>` is the caller's own pack; `@owner <name>` is someone else's, if they shared its commands.
    Only publishing needs that: unpublishing must still work once the owner unshares or empties it."""
    user_id, _ = _invoker(ctx)
    packs = _packs(ctx)
    if v[at].startswith("@"):
        need(v, at + 2, USAGE)
        owner = await user_arg(ctx, v[at])
        pack = await packs.by_owner(owner["id"], v[at + 1])
        if pack is None:
            raise CommandError(f"@{owner['name']} has no pack named {v[at + 1]}")
        members = await packs.members(pack.id)
        if publishing and (not members or not all(c.shareable for c in members)):
            raise CommandError(f"@{owner['name']} hasn't shared every command in {pack.name}")
        return pack
    pack = await packs.by_owner(user_id, v[at])
    if pack is None:
        raise CommandError(f"you have no pack named {v[at]}")
    return pack


async def _publish_pack(ctx: CommandContext, v: list[str], scope: str) -> Result:
    need(v, 3, USAGE)
    user_id, _ = _invoker(ctx)
    packs = _packs(ctx)
    pack = await _resolve_pack(ctx, v, 2)
    members = await packs.members(pack.id)
    if not members:
        raise CommandError(f"{pack.name} has no commands yet")
    await packs.publish(channel_id=scope, pack=pack, published_by=user_id)
    names = ", ".join(c.name for c in members)
    owner_note = ""
    if pack.owner_user_id != user_id:
        owners = {c.owner_login for c in members}
        owner_note = " " + EDIT_WARNING.format(owner="@" + ", @".join(sorted(owners)))
    keys = _trigger_keys(ctx, pack)
    # A pack's triggers run on their own wherever it is published (ADR-0032), so publishing says so.
    triggers = (
        f" ⚠ Its trigger(s) {', '.join(keys)} run {_where(scope)} on their own;"
        f" {ctx.channel.prefix}module disable {pack.name} turns them off."
        if keys
        else ""
    )
    requires = await packs.requirements(pack.id)
    uses = f" It also uses {', '.join(map(_requirement_text, requires))}." if requires else ""
    return Result.success(
        f"published pack {pack.name} {_where(scope)} ({names}).{owner_note} "
        f"⚠ Commands and triggers added to the pack later appear {_where(scope)} too."
        + uses
        + triggers
        + _grant_warning(ctx, list(members), scope),
        {"pack": pack.name, "commands": [c.name for c in members], "triggers": keys},
    )


async def _unpublish(ctx: CommandContext, v: list[str], args: Args) -> Result:
    need(v, 2, USAGE)
    scope = _scope(ctx, v)
    if scope != GLOBAL and not _may(ctx, "publish_min_role"):
        raise CommandError("you can't unpublish commands here", Code.DENIED)
    user_id, _ = _invoker(ctx)
    if v[1].lower() == "pack":
        need(v, 3, USAGE)
        pack = await _resolve_pack(ctx, v, 2, publishing=False)
        if not await _packs(ctx).unpublish(channel_id=scope, pack=pack, actor_user_id=user_id):
            raise CommandError(f"{pack.name} isn't published {_where(scope)}")
        return Result.success(f"unpublished pack {pack.name} {_where(scope)}; its write grants went too")
    if await _service(ctx).unpublish(channel_id=scope, name=v[1], actor_user_id=user_id) is None:
        raise CommandError(f"{v[1]} isn't published {_where(scope)}")
    return Result.success(f"unpublished {v[1]} {_where(scope)}; its write grants there were revoked too")


async def _set_status(ctx: CommandContext, v: list[str], enabled: bool) -> Result:
    need(v, 2, USAGE)
    if not _may(ctx, "publish_min_role"):
        raise CommandError("only channel moderators can do that", Code.DENIED)
    user_id, _ = _invoker(ctx)
    changed = await _service(ctx).set_publication_status(
        channel_id=ctx.channel.id,
        name=v[1],
        status="active" if enabled else "disabled",
        actor_user_id=user_id,
    )
    if not changed:
        raise CommandError(f"{v[1]} isn't published here")
    return Result.success(f"{v[1]} {'enabled' if enabled else 'disabled'} here")


async def _grant(ctx: CommandContext, v: list[str], granted: bool) -> Result:
    """Let a published command write one exact channel variable (variable-access-matrix.md §4)."""
    need(v, 3, USAGE)
    if not _may(ctx, "grant_min_role"):
        raise CommandError("only channel moderators can grant variable writes", Code.DENIED)
    command = await _reachable_here(ctx, v[1])
    user_id, _ = _invoker(ctx)
    try:
        await _access(ctx).set_grant(ctx.channel.id, command.id, v[2].lower(), granted, user_id)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    if not granted:
        return Result.success(f"{v[1]} can no longer write {v[2]}")
    return Result.success(
        f"{v[1]} can now write {v[2]}. ⚠ That stays true after future edits by @{command.owner_login}."
    )


async def _run(ctx: CommandContext, v: list[str], args: Args) -> Result:
    """`cc run <id> [args…]` runs a command by its id, skipping name resolution (ADR-0009 §5).

    The owner's escape hatch: try a command that is published nowhere, or one whose name a built-in
    has taken. A *shared* command runs for anybody this way — the same door `cc link @owner <name>`
    opens — and a private one stays private.

    Typed in chat only. A body that could reach `cc run` would recurse past the depth and cycle
    checks preflight does for names, and `{sign}cc run` inside a body is not a thing anyone needs.
    """
    need(v, 2, USAGE)
    if ctx.exec.context is not Context.LINE:
        raise CommandError("cc run only works typed in chat")
    user_id, _ = _invoker(ctx)
    command = await _service(ctx).by_id(v[1])
    if command is None:
        raise CommandError(f"no command with id {v[1]}")
    if command.owner_user_id != user_id and not command.shareable:
        raise CommandError(f"{command.id} isn't shared", Code.DENIED)

    runtime: Runtime = service(ctx, "runtime")
    values = tuple(v[2:])
    body_ctx = runtime.make_context(
        channel=ctx.channel,
        invoker=ctx.invoker,
        context=Context.BODY,
        trigger_type=ctx.exec.trigger_type,
        message_id=ctx.exec.message_id,
        run_as_rank=ctx.exec.run_as_rank,
        dry_run=ctx.exec.dry_run,
        is_cancelled=ctx.exec.is_cancelled,
        rng=ctx.exec.rng,
        clock=ctx.exec.clock,
        bot=ctx.exec.bot,
    )
    spec = spec_for(command.name, command, None)
    try:
        params = await runtime.executor.bind(spec, values, body_ctx)
    except UsageError as exc:
        raise CommandError(f"usage: {ctx.channel.prefix}{spec.usage()} ({exc})") from exc
    report = await runtime.run(
        command.body,
        body_ctx,
        scope_args=ScopeArgs.rest_of(args, 2, params),
        publisher=Publisher(
            id=command.owner_user_id,
            login=command.owner_login,
            command_id=command.id,
            command_name=command.name,
            alias=command.name,
            version=command.version,
        ),
    )
    if report is None:  # Body context parses everything, or fails loudly
        raise CommandError(f"{command.id} has an empty body")
    if report.result.code >= 100:  # timed out, denied, an E_* error: the runtime owns those codes
        result = report.result
        raise CommandError(result.message or f"{command.id} didn't finish", result.code, result.data)
    return report.result


_SUBCOMMANDS = {
    "add": _add,
    "edit": _edit,
    "rm": _rm,
    "delete": _rm,
    "list": _list,
    "info": _info,
    "versions": _versions,
    "revert": _revert,
    "share": _share,
    "param": _param,
    "pack": _pack,
    "describe": _describe,
    "run": _run,
    "link": _link,
    "unlink": _unlink,
    "publish": _publish,
    "unpublish": _unpublish,
}


@command(
    CommandSpec(
        name="cc",
        data_schema={
            "add": "{id: str, name: str}",
            "edit": "int: the new version",
            "list": "{owned: [str], linked: {alias: id}}",
            "info": "{id: str, owner: str, version: int, body: str, published_as: str?}",
            "versions": "[int]",
            "param": "[{position: str, name: str, type?: str, required?: bool, description?: str}]",
            "pack list": "[str]",
            "pack info": "{pack: str, commands: [str], internal: [str], roles: {command: role}, published: [str], triggers: [str], requires: [{kind: str, name: str, owner: str, commands: [str]}]}",
            "pack require, unrequire": "{kind: str, name: str, owner: str, commands: [str]}",
            "pack add, remove, internal, role": "[str]: the commands changed",
            "pack trigger list": "[{key: str, type: str, enabled: bool, expr: str, match: map, schedule: map, cooldown_s: int, user_cooldown_s: int}]",
            "pack trigger add, cooldown": "{key: str, type: str, enabled: bool, expr: str, match: map, schedule: map, cooldown_s: int, user_cooldown_s: int}",
            "link": "{alias: str, id: str}",
            "publish": "{name: str}",
            "publish pack": "{pack: str, commands: [str], triggers: [str]}",
            "run": "whatever the command run returns",
            "other forms": "none",
        },
        module=MODULE,
        summary="Create and share custom commands",
        description=USAGE,
        params=(Param("1+", "arguments", description=USAGE),),
        examples=(
            Example("{sign}cc add hype echo {$chatter.display} is hyped!", "created {sign}hype (cc_7f3k2)"),
            Example("{sign}cc publish hype", 'published "hype" as {sign}hype'),
            Example(
                "{sign}cc run cc_7f3k2 world",
                "hello world",
                note="runs a command by id, whatever it is published as",
            ),
        ),
        default_cooldowns={"everyone": Cooldown(tier_s=0, user_s=5)},
        log_level=LogLevel.INVOCATIONS,
    ),
    raw_tail_subcommands=(("add", 3), ("edit", 3), ("pack trigger add", 7)),
)
async def cc_cmd(ctx: CommandContext, args: Args, stdin: Result | None) -> Result:
    values = list(args.values)
    need(values, 1, USAGE)
    action = values[0].lower()
    handler: Any = _SUBCOMMANDS.get(action)
    if handler is not None:
        return await handler(ctx, values, args)  # type: ignore[no-any-return]
    if action in ("disable", "enable"):
        return await _set_status(ctx, values, action == "enable")
    if action in ("grant", "revoke"):
        return await _grant(ctx, values, action == "grant")
    raise CommandError(f"usage: {USAGE}")


COMMANDS: tuple[Command, ...] = (cc_cmd,)
