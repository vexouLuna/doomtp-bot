# ADR-0040: Bot admins in vex-auth

**Status:** Accepted, 2026-12-19 (amends ADR-0006 and ADR-0023)
**Date:** 2026-12-19
**Deciders:** Project owner

## Context

vexoul.net has one page with everyone's permissions on every site, kept by vex-auth. The bot's admins
(`!admin add`) were only in the bot's own database, so that page could neither show nor change them.

## Options

1. The page calls the bot's API. Each service then needs its own sign-in and origin rules for that page.
2. The bot reads its admins from vex-auth on every check. Chat commands would then stop for admins
   whenever vex-auth is down.
3. vex-auth keeps the list and the bot keeps a copy.

## Decision

Option 3, with `SIGNIN_PROVIDER=vex` only. Anyone else running the bot is unaffected.

- At a start the bot reports its permission (`bot_admin`) and its owners (`BOT_OWNER_IDS`), whom the page
  shows and can't change. The admins it already had go along and count the first time only.
- `!admin add|remove` and `/api/v1/admins` change vex-auth's list first, then `global_admins`. If vex-auth
  can't be reached they say so and change nothing.
- Every 30 seconds (`SYNC_S`) the bot brings `global_admins` in line with vex-auth's list, and audits each
  difference as `system`.
- Roles in a channel stay in the bot: they are the broadcaster's.

## Consequences

- Taking a bot admin away on the page takes up to 30 seconds.
- While vex-auth is down the bot goes on with the admins it last knew, so one removed there meanwhile
  stays until it is back.
