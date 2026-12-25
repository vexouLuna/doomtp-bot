# ADR-0041: Stream times in the chat log

**Status:** Accepted, 2026-12-24 (extends ADR-0025)
**Date:** 2026-12-24
**Deciders:** Project owner

## Context

The chat log says what was said, not whether the stream was live. The Helix poller sees every stream start
and end, but only the last start per channel was kept (`stream_announced`), and no end.

## Decision

- **Storage:** `streams` in the chat log, one row per channel and Helix `started_at`. Each poll moves
  `seen_at` for the live ones and closes the rest at their `seen_at`.
- **The end is when the stream was last seen live**, so it is up to a poll (a minute) early. The same rule
  gives an end to a stream that finished while the bot was down, early by up to the length of the downtime.
- **A stream that comes back with the same `started_at` reopens**, so a Helix blip leaves no false end.
- **Parting a channel ends nothing.** Its row stays open until the bot is back and sees otherwise.
- **The log** gains entries of kind `stream`, `type` `online` or `offline`, with `started_at` and `ended_at`.
  Anyone who may read the log gets them: Twitch shows the same to everyone.
- **Only when asked for:** a read without `kind` still returns messages, notifications and moderation. The
  VOD archive reads without `kind` and doesn't know the new one.

## Consequences

- Streams from before this release aren't in the log.
- One small write a minute while the bot is in a channel.
- The site has to send `kind` for every kind it shows, and needs a bot with this release: an older one
  answers `kind=stream` with a 422.
