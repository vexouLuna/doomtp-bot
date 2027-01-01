# ADR-0047: `after`, commands that run later

**Status:** Accepted, 2026-12-31
**Date:** 2026-12-31
**Deciders:** Project owner

## Context

The owner needed something to happen some time after an event: 5 seconds after the stream starts, 5 minutes after a
redemption (2026-12-31). Timers only repeat, and a run is cut off after 6 seconds, so no command can wait.

## Decision

- **A form, `after <time> [name=<name>] ( body )`** (spec §8.6), beside `foreach`. The body is ordinary language, so a
  mistake in it, or a command the person may not run, shows when it is scheduled. `after list` and `after cancel`
  are a command of the same name.
- **Blocks are saved** in `delayed_runs`, with what they read from the run they were in, and run when they are due,
  also when that was while the bot was down. Variables are read when the block runs.
- **Permission is asked again when it is due:** the trigger, every custom command on the way to the block, and the
  chatter's rank. One that may not run any more is dropped, and the Runs page says why.
- **A row is deleted before its block runs.** A crash at that moment loses one; the other order could run it twice,
  and a block can pay out points or time someone out.
- **A name replaces,** so a second redemption starts the wait again instead of adding one. Names are kept apart per
  pack, per owner, per channel's triggers and per chatter.
- **Limits:** 1 second to 24 hours; 100 waiting in a channel, of which 50 from chat and 10 from one chatter; 5 in a
  row. They are fixed until someone needs others.

## Consequences

- `after` is reserved as a command name. Nothing in production used it when this was written (checked 2026-12-31).
- A moderator who lost the role is noticed if they have spoken since, because badges only come with messages. Otherwise
  the roles they had when they scheduled it count.
- A timeout given while the bot is down doesn't cancel what that chatter left waiting.

## Alternatives considered

- **A delay setting on triggers.** One fixed time for the whole trigger, and nothing for commands.
- **A `wait` command.** It would hold a run open for minutes, past its time limit, and a restart would lose it.
- **A command taking its body as text.** Preflight couldn't see what it runs.
- **The job queue that backfills use.** It retries and keeps history, and would have needed the names, the limits and
  the cancelling on top.
