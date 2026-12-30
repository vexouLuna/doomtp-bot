"""Alembic migrations (ADR-0022): every revision goes down and back up, and the bot checks where it stands."""

from __future__ import annotations

import json
from typing import Any

import psycopg
import pytest
from alembic import command

from doomtp_bot.storage import schema
from doomtp_bot.storage.db import Databases, check_schema, connect

# The schemas the revisions write: the bot's two, and vex-platform's `jobs` and `public.audit_log` (ADR-0027).
TOUCHED = ["bot", "chatlog", "jobs", "public"]


def _catalog(dsn: str) -> dict[str, Any]:
    """Everything a migration can change in the schemas it touches, apart from Alembic's own table."""
    with psycopg.connect(dsn) as conn:
        columns = conn.execute(
            "SELECT table_schema, table_name, column_name, data_type, is_nullable, column_default,"
            " generation_expression FROM information_schema.columns"
            " WHERE table_schema = ANY(%s) AND table_name <> 'alembic_version' ORDER BY 1, 2, 3",
            [TOUCHED],
        ).fetchall()
        indexes = conn.execute(
            "SELECT schemaname, indexname, indexdef FROM pg_indexes"
            " WHERE schemaname = ANY(%s) AND tablename <> 'alembic_version' ORDER BY 1, 2",
            [TOUCHED],
        ).fetchall()
        functions = conn.execute(
            "SELECT n.nspname, p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = ANY(%s)"
            # Not an extension's own (chatlog 0001 leaves `unaccent` installed in `public`).
            " AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e') ORDER BY 1, 2",
            [TOUCHED],
        ).fetchall()
    return {"columns": columns, "indexes": indexes, "functions": functions}


def _revisions(name: str) -> list[str]:
    """The schema's revisions, oldest first."""
    return [script.revision for script in reversed(list(schema._scripts(name).walk_revisions()))]


def _data_only(name: str, revision: str) -> bool:
    """A revision that moves rows and leaves the catalog alone says so with `data_only = True`."""
    return bool(getattr(schema._scripts(name).get_revision(revision).module, "data_only", False))


@pytest.mark.parametrize("name", schema.SCHEMAS)
def test_revisions_are_numbered_in_one_line(name: str) -> None:
    """Revision ids are NNNN and contiguous, so a revision's number says where it is in the line."""
    revisions = _revisions(name)
    assert revisions == [f"{n:04d}" for n in range(1, len(revisions) + 1)]
    assert schema.head(name) == revisions[-1]


@pytest.mark.parametrize("name", schema.SCHEMAS)
def test_every_revision_goes_down_and_back_up(empty_database: str, name: str) -> None:
    """Step up one revision at a time, then down again: each level looks the same both ways."""
    levels = ["base", *_revisions(name)]
    seen = {"base": _catalog(empty_database)}
    for revision in levels[1:]:
        command.upgrade(schema.config(name, empty_database), revision)
        seen[revision] = _catalog(empty_database)
    for previous, revision in zip(levels, levels[1:], strict=False):
        changed = seen[revision] != seen[previous]
        assert changed != _data_only(name, revision), f"{revision} changed nothing, or data_only changed tables"
    for previous in reversed(levels[:-1]):
        schema.downgrade(empty_database, {name: previous})
        assert _catalog(empty_database) == seen[previous], f"{name} down to {previous}"
    assert schema.upgrade(empty_database) == schema.heads()


def test_upgrade_twice_changes_nothing(empty_database: str) -> None:
    assert schema.upgrade(empty_database) == schema.heads()
    before = _catalog(empty_database)
    assert schema.upgrade(empty_database) == schema.heads()
    assert _catalog(empty_database) == before


def test_base_leaves_nothing_behind(empty_database: str) -> None:
    schema.upgrade(empty_database)
    schema.downgrade(empty_database, {"bot": "base", "chatlog": "base"})
    with psycopg.connect(empty_database) as conn:
        tables = conn.execute(
            "SELECT schemaname || '.' || tablename FROM pg_tables WHERE schemaname = ANY(%s) ORDER BY 1",
            [TOUCHED],
        ).fetchall()
        jobs = conn.execute("SELECT to_regnamespace('jobs')").fetchone()
    assert tables == [("bot.alembic_version",), ("chatlog.alembic_version",)]
    assert jobs == (None,)
    assert schema.current(empty_database) == {"bot": None, "chatlog": None}


def test_the_shared_audit_table_leaves_the_bots_own_in_place(empty_database: str) -> None:
    """0011 puts vex-platform's `audit_log` in `public` (ADR-0027): on the bot's own connection, an
    unqualified `audit_log` is still `bot.audit_log`."""
    schema.upgrade(empty_database)
    with psycopg.connect(empty_database) as conn:
        conn.execute("SET search_path TO bot, public")
        row = conn.execute(
            "SELECT to_regclass('audit_log') = to_regclass('bot.audit_log'),"
            " to_regclass('public.audit_log') IS NOT NULL, to_regclass('jobs.job_runs') IS NOT NULL"
        ).fetchone()
    assert row == (True, True, True)


def test_schema_migrations_is_gone_and_comes_back_going_down(empty_database: str) -> None:
    """Bot 0018 and chatlog 0009 drop the pre-Alembic table; a downgrade past them rebuilds it as revisions
    0001–0005 kept it, for an image from before ADR-0022."""
    schema.upgrade(empty_database)
    with psycopg.connect(empty_database) as conn:
        gone = conn.execute("SELECT to_regclass('bot.schema_migrations'), to_regclass('chatlog.schema_migrations')")
        assert gone.fetchone() == (None, None)
    schema.downgrade(empty_database, {"bot": "0002"})
    with psycopg.connect(empty_database) as conn:
        rows = conn.execute("SELECT version, name FROM bot.schema_migrations ORDER BY 1").fetchall()
    assert rows == [(1, "0001_init.sql"), (2, "0002_quotes.sql")]


async def test_the_bot_refuses_a_schema_behind_its_own(empty_database: str) -> None:
    schema.upgrade(empty_database)
    schema.downgrade(empty_database, {"bot": "0004"})
    with pytest.raises(schema.SchemaMismatch, match="doomtp-bot db upgrade"):
        await Databases.open(empty_database)
    dbs = await Databases.open(empty_database, migrate=True)
    await dbs.close()


async def test_the_bot_refuses_a_schema_a_newer_build_wrote(empty_database: str) -> None:
    schema.upgrade(empty_database)
    with psycopg.connect(empty_database) as conn:
        conn.execute("UPDATE chatlog.alembic_version SET version_num = '9999'")
    conn = await connect(empty_database, "chatlog")
    try:
        with pytest.raises(schema.SchemaMismatch, match="rollback"):
            await check_schema(conn, "chatlog")
    finally:
        await conn.close()


async def test_the_bot_refuses_an_empty_database(empty_database: str) -> None:
    with pytest.raises(schema.SchemaMismatch, match="at nothing"):
        await Databases.open(empty_database)


def test_heads_needs_no_database(capsys: pytest.CaptureFixture[str]) -> None:
    """`scripts/rollback.sh` asks the target image this, without settings or a database."""
    assert schema.cli(["heads"]) == 0
    assert capsys.readouterr().out.strip() == f"bot={schema.head('bot')} chatlog={schema.head('chatlog')}"


def test_the_command_line_moves_both_ways(empty_database: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert schema.cli(["--database-url", empty_database, "upgrade"]) == 0
    assert schema.cli(["--database-url", empty_database, "downgrade", "--bot", "0003"]) == 0
    assert schema.cli(["--database-url", empty_database, "current"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"bot={schema.head('bot')} chatlog={schema.head('chatlog')}"
    assert out[1] == out[2] == f"bot=0003 chatlog={schema.head('chatlog')}"


def test_the_triggers_module_moves_to_automation_and_back(empty_database: str) -> None:
    """0006 renames the module in its toggles and callbacks (ADR-0019), and keeps a row already renamed."""
    command.upgrade(schema.config("bot", empty_database), "0005")
    with psycopg.connect(empty_database) as conn:
        conn.execute(
            "INSERT INTO bot.module_toggles VALUES ('c1', 'triggers', false), ('c2', 'triggers', false),"
            " ('c2', 'automation', true), ('c1', 'quotes', false)"
        )
        conn.execute(
            "INSERT INTO bot.callbacks (channel_id, scope, kind, expr, syntax_version, updated_at)"
            " VALUES ('c1', 'module:triggers', 'on_denied', 'echo no', '1', 0)"
        )

    def rows() -> list[tuple[str, ...]]:
        with psycopg.connect(empty_database) as conn:
            toggles = conn.execute("SELECT channel_id, module, enabled::text FROM bot.module_toggles ORDER BY 1, 2")
            scopes = conn.execute("SELECT channel_id, scope FROM bot.callbacks ORDER BY 1, 2")
            return [*toggles.fetchall(), *scopes.fetchall()]

    command.upgrade(schema.config("bot", empty_database), "0006")
    assert rows() == [
        ("c1", "automation", "false"),
        ("c1", "quotes", "false"),
        ("c2", "automation", "true"),
        ("c2", "triggers", "false"),  # c2 already had an automation row, which wins
        ("c1", "module:automation"),
    ]
    schema.downgrade(empty_database, {"bot": "0005"})
    assert ("c1", "triggers", "false") in rows() and ("c1", "module:triggers") in rows()


def _quote_rows(dsn: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "SELECT channel_id, number, text, game, added_at, deleted_at IS NOT NULL FROM bot.quotes ORDER BY 1, 2"
        ).fetchall()


def test_quotes_move_into_the_bots_variables_and_back(empty_database: str) -> None:
    """0008 copies the live quotes into `publisher.channel.quotes` under the bot's account, keeps the last
    number given out, and drops the table (ADR-0019 item 9); down, the table comes back from them."""
    day = 1_790_006_400_000  # 2026-09-21 16:00 UTC, already the 22nd in Tokyo
    command.upgrade(schema.config("bot", empty_database), "0007")
    with psycopg.connect(empty_database) as conn:
        conn.execute(
            "INSERT INTO bot.oauth_tokens (identity, user_id, login, access_token, updated_at)"
            " VALUES ('bot', '999', 'thebot', 'x', 0)"
        )
        conn.execute(
            "INSERT INTO bot.channels (channel_id, login, timezone, added_at, updated_at) VALUES ('c1', 'one', 'Asia/Tokyo', 0, 0)"
        )
        conn.execute(
            "INSERT INTO bot.quotes (channel_id, number, text, game, added_by, added_at, deleted_at) VALUES"
            " ('c1', 1, 'first', 'Doom', '5', %(d)s, NULL), ('c1', 2, 'gone', NULL, '5', %(d)s, %(d)s),"
            " ('c1', 3, 'I meant to do that', NULL, '5', %(d)s, NULL), ('c1', 4, 'also gone', NULL, '5', %(d)s, %(d)s),"
            " ('c2', 1, 'elsewhere', NULL, '6', %(d)s, NULL)",
            {"d": day},
        )  # fmt: skip

    command.upgrade(schema.config("bot", empty_database), "0008")
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT to_regclass('bot.quotes')").fetchone() == (None,)
        stored = conn.execute(
            "SELECT key1, key2, name, value FROM bot.variables WHERE ns = 'publisher.channel' ORDER BY 2, 3"
        ).fetchall()
    assert stored == [
        ("999", "c1", "quote_next", "4"),
        ("999", "c1", "quotes", '{"1":{"text":"first","date":"2026-09-22","game":"Doom"},'
                                '"3":{"text":"I meant to do that","date":"2026-09-22"}}'),
        ("999", "c2", "quote_next", "1"),
        ("999", "c2", "quotes", '{"1":{"text":"elsewhere","date":"2026-09-21"}}'),
    ]  # fmt: skip

    schema.downgrade(empty_database, {"bot": "0007"})
    midnight = 1_790_035_200_000  # 2026-09-22 00:00 UTC
    assert _quote_rows(empty_database) == [
        ("c1", 1, "first", "Doom", midnight, False),
        ("c1", 3, "I meant to do that", None, midnight, False),
        ("c1", 4, "", None, 0, True),  # the last number stays taken
        ("c2", 1, "elsewhere", None, midnight - 86_400_000, False),
    ]
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT count(*) FROM bot.variables").fetchone() == (0,)


def test_quotes_need_the_bot_account_to_move(empty_database: str) -> None:
    command.upgrade(schema.config("bot", empty_database), "0007")
    with psycopg.connect(empty_database) as conn:
        conn.execute("INSERT INTO bot.quotes (channel_id, number, text, added_at) VALUES ('c1', 1, 'x', 0)")
    with pytest.raises(RuntimeError, match="no bot account"):
        command.upgrade(schema.config("bot", empty_database), "0008")
    assert _quote_rows(empty_database) == [("c1", 1, "x", None, 0, False)]  # nothing moved, nothing lost


def test_a_channel_with_many_quotes_gets_room_for_them(empty_database: str) -> None:
    """One channel's quotes are one value: the bot's cap and quota grow to fit it, with room to spare."""
    command.upgrade(schema.config("bot", empty_database), "0007")
    with psycopg.connect(empty_database) as conn:
        conn.execute(
            "INSERT INTO bot.oauth_tokens (identity, user_id, login, access_token, updated_at)"
            " VALUES ('bot', '999', 'thebot', 'x', 0)"
        )
        conn.execute(
            "INSERT INTO bot.quotes (channel_id, number, text, added_at)"
            " SELECT 'c1', n, repeat('q', 390), 0 FROM generate_series(1, 1000) n"
        )
    command.upgrade(schema.config("bot", empty_database), "0008")
    with psycopg.connect(empty_database) as conn:
        size = conn.execute("SELECT size_bytes FROM bot.variables WHERE name = 'quotes'").fetchone()
        limits = conn.execute(
            "SELECT quota_bytes, value_cap_bytes FROM bot.variable_limits WHERE owner_kind = 'publisher'"
        ).fetchone()
    assert size is not None and limits is not None
    assert size[0] > 262_144 and limits[1] == 2 * size[0]
    assert limits[0] is None  # ~420 KB still fits the 1 MB quota


def test_copies_of_a_moderation_event_go_keeping_the_earliest(empty_database: str) -> None:
    """0010 deletes the copies backfill and redeliveries stored, keeps the first, and refuses new ones."""
    command.upgrade(schema.config("chatlog", empty_database), "0009")
    with psycopg.connect(empty_database) as conn:
        conn.execute(
            "INSERT INTO chatlog.mod_events (id, channel_id, type, message_id, target_user_id, source, at, raw, raw_format) VALUES"
            " (1, 'c1', 'delete', 'm1', 'u1', 'eventsub', 1500, '{}', 'legacy'), (2, 'c1', 'delete', 'm1', 'u1', 'ivr-logs', 1400, '{}', 'legacy'),"
            " (3, 'c1', 'timeout', NULL, 'u1', 'eventsub', 2000, '{}', 'legacy'), (4, 'c1', 'timeout', NULL, 'u1', 'ivr-logs', 2000, '{}', 'legacy'),"
            " (5, 'c1', 'chat_clear', NULL, NULL, 'eventsub', 3000, '{}', 'legacy'), (6, 'c1', 'chat_clear', NULL, NULL, 'x', 3000, '{}', 'legacy'),"
            " (7, 'c2', 'chat_clear', NULL, NULL, 'eventsub', 3000, '{}', 'legacy'), (8, 'c1', 'timeout', NULL, 'u1', 'eventsub', 2001, '{}', 'legacy'),"
            # The same ban backfilled from IRC, then seen live by EventSub 800 ms later; and a later timeout.
            " (9, 'c1', 'user_clear', NULL, 'u2', 'ivr-logs', 4000, '{}', 'legacy'), (10, 'c1', 'ban', NULL, 'u2', 'eventsub', 4800, '{}', 'legacy'),"
            " (11, 'c1', 'timeout', NULL, 'u1', 'eventsub', 9000, '{}', 'legacy')"
        )
        conn.execute("UPDATE chatlog.mod_events SET moderator_user_id = 'mod1' WHERE id = 10")
    command.upgrade(schema.config("chatlog", empty_database), "0010")
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT id, type, moderator_user_id FROM chatlog.mod_events ORDER BY id").fetchall() == [
            (2, "delete", None),
            (3, "timeout", None),
            (5, "chat_clear", None),
            (7, "chat_clear", None),
            (9, "ban", "mod1"),
            (11, "timeout", None),
        ]
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO chatlog.mod_events (channel_id, type, target_user_id, at, raw, raw_format)"
                " VALUES ('c1', 'timeout', 'u1', 2000, '{}', 'legacy')"
            )


def test_deleted_names_are_reusable_and_the_downgrade_still_applies(empty_database: str) -> None:
    """0020 lets a deleted command's name be taken again; down, the deleted copy is renamed out of the way."""
    command.upgrade(schema.config("bot", empty_database), "0019")
    insert = (
        "INSERT INTO bot.custom_commands (id, owner_user_id, name, current_version, status, created_at, updated_at)"
        " VALUES (%s, 'u1', 'foo', 1, %s, 0, 0)"
    )
    with psycopg.connect(empty_database) as conn:
        conn.execute(insert, ("cc_old", "deleted"))
        conn.execute("INSERT INTO bot.custom_command_links VALUES ('u1', 'foo', 'cc_old', 0)")
    command.upgrade(schema.config("bot", empty_database), "0020")
    with psycopg.connect(empty_database) as conn:
        assert conn.execute("SELECT count(*) FROM bot.custom_command_links").fetchone() == (0,)
        conn.execute(insert, ("cc_new", "active"))
    with psycopg.connect(empty_database) as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, ("cc_dup", "active"))  # still one live command per name
    schema.downgrade(empty_database, {"bot": "0019"})
    with psycopg.connect(empty_database) as conn:
        names = conn.execute("SELECT id, name FROM bot.custom_commands ORDER BY id").fetchall()
    assert names == [("cc_new", "foo"), ("cc_old", "foo~cc_old")]


def test_a_channels_tier_becomes_what_its_broadcaster_granted(empty_database: str) -> None:
    """0025: `moderator` is no tier any more, and a grant that only reads is `elevated` (ADR-0007)."""
    command.upgrade(schema.config("bot", empty_database), "0024")
    before = {
        "a": ("basic", ["chat"]),
        "b": ("moderator", ["chat", "followers", "moderate"]),
        "c": ("full", ["bits", "chat", "moderate"]),
        "d": ("full", ["broadcast", "chat", "subs"]),
    }
    with psycopg.connect(empty_database) as conn:
        for channel, (tier, capabilities) in before.items():
            conn.execute(
                "INSERT INTO bot.channels (channel_id, login, tier, capabilities, added_at, updated_at)"
                " VALUES (%s, %s, %s, %s, 0, 0)",
                (channel, channel, tier, json.dumps(capabilities)),
            )

    def tiers() -> list[str]:
        with psycopg.connect(empty_database) as conn:
            return [tier for (tier,) in conn.execute("SELECT tier FROM bot.channels ORDER BY channel_id")]

    command.upgrade(schema.config("bot", empty_database), "0025")
    assert tiers() == ["basic", "basic", "elevated", "full"]
    schema.downgrade(empty_database, {"bot": "0024"})
    assert tiers() == [tier for tier, _ in before.values()]
