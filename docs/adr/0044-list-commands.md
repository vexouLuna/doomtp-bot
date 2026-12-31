# ADR-0044: Commands that sort, compare and combine lists

**Status:** Accepted, 2026-12-31
**Date:** 2026-12-31
**Deciders:** Project owner

## Context

Variables hold lists and maps, but the language could only index them, count them and pick a random item. A
custom command couldn't find the biggest value, the second biggest, or a leaderboard's top three. The owner
asked for sorting (either way, and in a custom order, for lists and maps), max, min, join, union and the
other list and set operations, then for filtering a list, changing every item and
joining maps (2026-12-31).

## Decision

- **A `lists` module of small commands:** `sort`, `max`, `min`, `sum`, `avg`, `where`, `each`, `take`, `reverse`,
  `shuffle`, `unique`, `union`, `intersect`, `difference`, `symdiff`, `merge`, `split` and `jointext` (spec §8.4).
- **`len`** (added the same day) is `:len` as a command, to end a pipe with.
- **They behave like sentinels:** always on, no cooldown, role `everyone`, not logged. A pack can rely on them in
  every channel.
- **A custom order is an expression, `by _[wins] / _[games]`,** evaluated once per item with `_` as the item.
  `where` and `each` take the same. `_` already means the value at hand, so there is no new root and no lambda syntax.
- **That expression only reads.** Its text may come from chat (`by {arg.1}`), and preflight never saw it, so
  `{!…}` is refused, as in `:template`.
- **A map counts as its `{key, value}` entries,** the shape `random` returns, because a sorted map has to be
  read by position.
- **`merge` puts two maps together,** and says what to do with a key in both: `add` for a day's scores into the
  all-time ones, or `max`, `min`, `keep`. Replacing is the default, as merging maps does elsewhere.
- **A bare `{_1}` is its list here.** Everywhere else it stays the message, which these commands couldn't read.
- **The list can be piped in,** so steps chain: `sort {channel.points} desc | take 3`.
- **`jointext`, not `join`,** and **`where`, not `filter`:** `!join` adds the bot to a channel and `!filter` is the
  word filter.

## Consequences

- Nineteen names become built-in and win over a custom command of the same name. None was in use in production
  when this was written, aliases and unpublished commands included (checked 2026-12-31).
- A result held at most 4096 bytes, about 200 chatters' scores, so an all-time board would have stopped merging or
  sorting as it grew. The limit is 64 KB now, for every command; nothing stores or logs that data.
- An expression costs a few of the run's 1000 expression steps per item, so a long list with a long expression can
  reach that limit.
- `random`'s help showed a list typed as `["rock","paper"]`, which never worked: chat arguments lose their
  quotes. It shows `split` now.

## Alternatives considered

- **Accessors** (`{channel.points:sort}`). Short for one step, but they take no expression and don't chain
  with a pipe.
- **One `list` command with subcommands.** Avoids taking names, but `list sort` reads worse than `sort`, and no
  name was in use.
- **Sorting with a custom command as the key.** One command run per item would use up the run's limit on
  commands.
