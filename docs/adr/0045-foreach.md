# ADR-0045: `foreach`, a loop over a list or map

**Status:** Accepted, 2026-12-31
**Date:** 2026-12-31
**Deciders:** Project owner

## Context

The list commands (ADR-0044) turn lists into other lists, but nothing could run a command for each item. The
owner asked for that: for each item in a list or map, do something (2026-12-31).

## Decision

- **A form, `foreach [list] ( body )`,** beside `ifelse` and `switch` (spec §8.5). The body is ordinary language:
  preflight checks its commands, permissions and variable writes once, before anything runs.
- **The item is `{$item}`.** `_` changes after the body's first command, so the item needs its own name. It has a
  `$` because `[item]` already means the key `item`, and `channel.count[item]` would have silently counted that.
- **`{$itemnumber}`** (added the same day) counts the items from 1, for a numbered list.
- **Every turn counts toward the run's command limit,** 32 unless a bot admin changed it (ADR-0043). A list that is
  too long is refused before its first item acts, so a
  loop never stops halfway for that reason, unless a loop inside it is what goes over: that is known only when
  it is reached.
- **It stops at the first failure,** as `&&` does.
- **It returns the list of results,** with their messages joined, because a run sends one message.

## Consequences

- `foreach` is reserved as a command name. None had it in production when this was written (checked 2026-12-31).
- A one-command body covers 32 items by default and 100 at most. For arithmetic over a bigger map, `merge` and
  `each` do the whole of it as one command.
- Cooldowns apply inside the loop, so a body can't call a command that has one more than once. Skipping them would
  let anyone in chat get around a cooldown by typing a loop.

## Alternatives considered

- **A command taking its body as text.** Preflight couldn't see what it runs.
- **No limit on turns.** Six seconds of a moderation command is a lot of people timed out by one line.
- **`foreach name in list ( … )`.** Nested loops would read better, but it adds a root per loop and more grammar.
