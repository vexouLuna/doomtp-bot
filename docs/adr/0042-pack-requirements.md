# ADR-0042: Pack requirements

**Status:** Accepted, 2026-12-30
**Date:** 2026-12-30
**Deciders:** Project owner
**Amends:** ADR-0032

## Context

A pack couldn't build on another one. Its triggers were refused any command that isn't its own or a built-in
(ADR-0032), so a pack could not start a clock from the `clocks` pack. Its command bodies could name anything,
but what they reached was whatever the channel happened to publish under that name.

The owner asked for a list of requirements on a pack, with every outside command on it, checked again when a
command runs (2026-12-30).

## Decision

- **A pack has a requirements list.** An entry is another pack (all its public commands, later ones too) or
  one command. `cc pack require|unrequire <pack> [pack] [@owner] <name>`; `cc pack info` shows the list.
  Without `@owner` it is the caller's own, else the one published everywhere.
- **Someone else's has to be shared or published everywhere**, the rule linking and publishing already have.
- **The list is the whole of it.** In a pack's bodies and triggers a name is a built-in, a member, or a
  required command. Anything else fails and says what to add. A channel's publication can no longer stand in
  for, or shadow, what a pack calls. `@name` in a body stays the chatter's own alias.
- **It is read on every run**, so an entry taken off, deleted or made internal stops working at once. A
  trigger is also checked when it is written; `cc pack add` and `cc pack info` name calls that are missing.
- **The channel doesn't have to publish what a pack requires.** Publishing the pack says what it uses.
  `!module disable <required pack>` and the channel's `!perm` still apply to the required commands.
- **A required command keeps its own pack**: its helpers, its own requirements and its `publisher.*`.

### Internal commands

ADR-0032 refused a pack's internal commands in its triggers, because a trigger looked names up as chat does.
It now looks in its own pack first, so a trigger may call them (2026-12-31). Internal means only that chat, and
other packs, can't call it.

### Ranks

A pack trigger runs at everyone's rank, and `clockstart` is for moderators, so the list alone would not have
been enough. In a pack trigger's run, a required command's pack rank (ADR-0033) is not asked for, up to
moderator:

- nobody typed the trigger, and a moderator accepted it by publishing the pack;
- built-ins inside the required command are still checked at everyone's rank, so this gives no `timeout` or
  `ban`: it reaches only what custom commands keep, such as clocks;
- a rank the channel set with `!perm` still holds, and so does a pack rank above moderator.

A command somebody types is unchanged: everything inside it is checked against the person who typed it.

## Consequences

- A pack whose commands call something outside it has to list it. No published pack did when this was decided.
- A required command that writes `channel.*` still needs `cc grant`, which finds it only if it is published in
  the channel or everywhere.
- The owner of a required command can change or delete it at any time, as with a link.
- A listener or redemption trigger lets any viewer start what it calls. That is the pack owner's choice, and
  the channel's when it publishes the pack.

## Action Items

1. [x] `custom_command_pack_requirements`, resolution, the trigger check, chat and
   `PUT`/`DELETE /me/packs/{name}/requirements/{pack|command}/{target}`.
2. [ ] doomtp-web: the requirements list in My packs.
