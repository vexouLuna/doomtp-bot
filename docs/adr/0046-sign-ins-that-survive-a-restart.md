# ADR-0046: Web sign-ins that survive a restart

**Status:** Accepted, 2026-12-31
**Date:** 2026-12-31
**Deciders:** Project owner

## Context

Web sessions lived only in memory (ADR-0016, ADR-0017), so every release signed everyone out. Someone editing a
command found out when they saved: the save was refused and their text was gone. The owner asked for both to
be fixed (2026-12-31); doomtp-web keeps the text.

## Decision

- **Sign-ins through vex-auth are saved** in `web_sessions`: who, when, the vex-auth session's id, and a SHA-256
  of the cookie. Someone who reads the table can't sign in with it.
- **No role or channels are saved.** The first request after a restart asks vex-auth whether the session still
  stands and works out the access again. If vex-auth doesn't answer, that request is a 503, not a sign-out.
- **The eight hours run from the sign-in,** as before. Signing out, here or everywhere, deletes the row.
- **The CSRF token is derived from the cookie,** so a page that was open across the restart can still save.
- **Password sessions stay in memory.** Changing `ADMIN_PASSWORD` takes a restart, which must end them.
- **Direct Twitch sign-ins stay in memory** (`SIGNIN_PROVIDER=twitch`). Saving them would mean saving each user's
  Twitch tokens.

## Alternatives considered

- **A signed cookie with everything in it.** Nothing to store, but signing out couldn't end it.
- **Saving the role too.** One call less after a restart, but someone demoted meanwhile would keep the role for
  up to five minutes.
