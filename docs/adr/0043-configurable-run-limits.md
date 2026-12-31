# ADR-0043: Run limits a bot admin can change

**Status:** Accepted, 2026-12-31
**Date:** 2026-12-31
**Deciders:** Project owner

## Context

A run could hold 16 commands (`MAX_INVOCATIONS`) and nest custom commands 3 deep (`MAX_CC_DEPTH`), both fixed
in the code. An ordinary pack, built from small internal commands that call each other, reached both. The
owner asked for both to be doubled and made configurable (2026-12-31).

## Decision

- **The defaults double:** 32 commands a run, custom commands 6 deep.
- **A bot admin changes them** for the whole bot: `!admin limit [commands|nesting <number>]`,
  `/api/v1/run-limits`, or the site's bot page. The change is audited and applies from the next run.
- **There are ceilings,** 100 commands and 12 deep: a deeper chain of bodies is deeper Python stack.
- **They live in `run_limits`,** one row, written the first time one is changed. Until then the code's defaults
  apply, so a later release can move them.
- **A run keeps the limits it started with** (`ExecContext.limits`): loading, preflight and `explain` agree.
- **Unchanged:** the 6 s a run may take, the 3 s a command may, 1000 expression steps, and `{!…}` 3 deep.

## Consequences

- A run can hold twice the commands, so one that calls slow commands reaches the 6 s limit more easily.
- `/api/v1/language` reports the limits in force, not constants, and the language page shows them.

## Alternatives considered

- **An environment variable.** Needs a restart and shell access; the bot's other limits are set in chat or on
  the site.
- **A limit per channel.** Nobody has asked, and a published pack should behave the same everywhere.
