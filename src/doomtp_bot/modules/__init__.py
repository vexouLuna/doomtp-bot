"""Built-in command groups. Whether a group can be turned off is declared by its specs (CommandSpec.toggleable)."""

from __future__ import annotations

from doomtp_bot.runtime.registry import CommandRegistry


def builtin_registry() -> CommandRegistry:
    from doomtp_bot.modules import (
        automation,
        automod,
        basic,
        channels,
        core,
        core_admin,
        customcmds,
        delays,
        explain,
        filters,
        help,
        httpget,
        lists,
        logsearch,
        moderation,
        variables,
    )

    registry = CommandRegistry()
    for module in (
        core,
        core_admin,
        channels,
        help,
        basic,
        lists,
        variables,
        customcmds,
        filters,
        automod,
        moderation,
        logsearch,
        automation,
        delays,
        explain,
        httpget,
    ):
        registry.extend(module.COMMANDS)
    return registry
