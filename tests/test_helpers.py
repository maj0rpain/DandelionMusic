"""The shared test helpers' own tests: the import-reading helpers on small
sources under `tmp_path`, and the other shared helpers."""

import gc
import types
import weakref

import discord
import pytest
import sqlalchemy as sa
from discord.ext import commands

from musicbot import settings
from musicbot.commands.library import Library

from controller_seam import FakeSource, PlaybackVoiceClient
from db_seam import (
    FailingSessionFactory,
    in_memory_db,
    seed_whitelist,
    with_db,
)
from discord_fakes import command_of, shared_cog
from helpers import (
    assert_logged_with_traceback,
    RedirectFollower,
    attribute_names,
    dockerfile_commands,
    imported_names,
    imported_roots,
    names_taken_from,
    run,
    shell_commands,
    type_checking_imports,
    utf16_units,
)


def module_of(tmp_path, source):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    return types.SimpleNamespace(__file__=str(path))


GUARDED = """\
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from musicbot import song
    import yt_dlp
"""


def test_imports_and_from_imports_give_modules_and_pairs(tmp_path):
    module = module_of(tmp_path, "import a.b\nfrom c import d, e\n")
    assert imported_names(module) == {"a.b", "c", "c.d", "c.e"}


def test_a_relative_import_has_an_empty_module(tmp_path):
    module = module_of(tmp_path, "from . import x\n")
    assert imported_names(module) == {"", ".x"}


def test_skip_type_checking_skips_only_that_block(tmp_path):
    module = module_of(tmp_path, GUARDED)
    assert "yt_dlp" in imported_names(module)
    assert imported_names(module, skip_type_checking=True) == {
        "os",
        "typing",
        "typing.TYPE_CHECKING",
    }


def test_roots_reduce_names_to_their_first_part(tmp_path):
    module = module_of(tmp_path, "import a.b.c\nfrom d.e import f\n")
    assert imported_roots(module) == {"a", "d"}


def test_roots_honour_skip_type_checking(tmp_path):
    module = module_of(tmp_path, GUARDED)
    assert imported_roots(module) == {"os", "typing", "musicbot", "yt_dlp"}
    assert imported_roots(module, skip_type_checking=True) == {
        "os",
        "typing",
    }


def test_type_checking_imports_are_the_block_statements_in_order(tmp_path):
    module = module_of(tmp_path, GUARDED)
    assert type_checking_imports(module) == [
        "from musicbot import song",
        "import yt_dlp",
    ]


def test_type_checking_imports_are_empty_without_a_block(tmp_path):
    module = module_of(tmp_path, "import os\n")
    assert type_checking_imports(module) == []


def test_a_block_nested_in_a_function_is_skipped_and_read(tmp_path):
    source = (
        "def f():\n"
        "    if TYPE_CHECKING:\n"
        "        import hidden\n"
        "    import shown\n"
        "if TYPE_CHECKING:\n"
        "    import later\n"
    )
    module = module_of(tmp_path, source)
    assert imported_names(module, skip_type_checking=True) == {"shown"}
    assert type_checking_imports(module) == ["import hidden", "import later"]


def test_a_dotted_type_checking_test_is_recognised_by_neither(tmp_path):
    source = "import typing\nif typing.TYPE_CHECKING:\n    import seen\n"
    module = module_of(tmp_path, source)
    assert "seen" in imported_names(module, skip_type_checking=True)
    assert type_checking_imports(module) == []


def test_names_taken_from_a_module_are_only_that_modules_names(tmp_path):
    module = module_of(
        tmp_path, "from a.b import c, d as e\nfrom a import x\n"
    )
    assert names_taken_from(module, "a.b") == {"c", "d"}


@pytest.mark.parametrize(
    "whole",
    [
        "from a import b",
        "from a import b as x",
        "import a.b",
        "import a.b as x",
    ],
)
def test_taking_a_whole_module_gives_its_own_name(tmp_path, whole):
    module = module_of(tmp_path, f"from a.b import c\n{whole}\n")
    assert names_taken_from(module, "a.b") == {"c", "a.b"}


def test_attribute_names_are_name_dot_attr_pairs(tmp_path):
    module = module_of(tmp_path, "x = discord.ui.View\ny = a.b.c\n")
    assert attribute_names(module) == {"discord.ui", "a.b"}


def test_an_attribute_on_a_non_name_gives_nothing(tmp_path):
    module = module_of(tmp_path, "x = f().attr\ny = a[0].attr\n")
    assert attribute_names(module) == set()


def test_dockerfile_commands_normalise_keywords_and_spacing():
    text = "from x\nRun\tapt  get\n  Arg   A=1\nCMD\n"
    assert dockerfile_commands(text) == [
        "FROM x",
        "RUN apt  get",
        "ARG A=1",
        "CMD",
    ]


def test_dockerfile_commands_join_continuations_and_drop_noise():
    text = "# c\n\nRUN a \\\n  && b\n   # indented\n"
    assert dockerfile_commands(text) == ["RUN a    && b"]


def test_shell_commands_split_in_order_stripped_and_drop_empties():
    text = "a && && b\nc \\\n d && e\n"
    assert shell_commands(text) == ["a", "b", "c   d", "e"]


IN_FUNCTIONS = """\
import os


def f():
    import json
    from re import match


async def g():
    import abc


if os:
    import sys
"""


def test_module_level_only_skips_imports_inside_function_bodies(tmp_path):
    module = module_of(tmp_path, IN_FUNCTIONS)
    assert imported_names(module) >= {"json", "re", "re.match", "abc"}
    assert imported_names(module, module_level_only=True) == {"os", "sys"}


def test_roots_honour_module_level_only(tmp_path):
    module = module_of(tmp_path, IN_FUNCTIONS)
    assert imported_roots(module, module_level_only=True) == {"os", "sys"}


def test_failing_session_factory_fails_counts_and_then_runs_for_real():
    async def test(factory):
        failing = FailingSessionFactory(factory, "flush", ValueError("boom"))
        async with failing() as session:
            with pytest.raises(ValueError):
                await session.flush()
        assert failing.attempts == 1
        failing.failing = False
        async with failing() as session:
            await session.flush()
        assert failing.attempts == 2

        made = FailingSessionFactory(factory, "flush", lambda: KeyError("k"))
        async with made() as session:
            with pytest.raises(KeyError):
                await session.flush()

    with_db(test)


def test_logged_with_traceback_passes_when_message_precedes_it():
    assert_logged_with_traceback(
        "boom: failed\nTraceback (most recent call last):\n", "boom"
    )


def test_logged_with_traceback_fails_when_message_missing():
    with pytest.raises(AssertionError):
        assert_logged_with_traceback("Traceback (most recent)", "boom")


def test_logged_with_traceback_fails_when_message_follows_traceback():
    with pytest.raises(AssertionError):
        assert_logged_with_traceback("Traceback (most recent)\nboom", "boom")


def test_logged_with_traceback_fails_without_a_traceback():
    with pytest.raises(AssertionError):
        assert_logged_with_traceback("boom: failed\n", "boom")


def test_redirect_follower_looks_up_a_mapping_proxy_by_url():
    answers = types.MappingProxyType({"a": "A!", "b": "B!"})
    follower = RedirectFollower(answers)
    assert [run(follower("a")), run(follower("b"))] == ["A!", "B!"]
    assert follower.calls == ["a", "b"]


def test_redirect_follower_raises_an_exception_found_in_a_mapping_proxy():
    boom = RuntimeError("boom")
    follower = RedirectFollower(types.MappingProxyType({"a": boom}))
    with pytest.raises(RuntimeError) as caught:
        run(follower("a"))
    assert caught.value is boom


def test_redirect_follower_raises_key_error_for_a_url_absent_from_a_proxy():
    follower = RedirectFollower(types.MappingProxyType({"a": "A!"}))
    with pytest.raises(KeyError):
        run(follower("b"))


class OneCommandCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command()
    async def ping(self, ctx):
        pass


def test_shared_cog_gives_one_cog_per_class_over_no_bot():
    cog = shared_cog(Library)
    assert isinstance(cog, Library)
    assert cog.bot is None
    assert shared_cog(Library) is cog
    assert isinstance(shared_cog(OneCommandCog), OneCommandCog)


def test_command_of_a_class_reads_the_shared_cog():
    command = command_of(Library, "library browse")
    assert command in shared_cog(Library).walk_commands()


def test_command_of_an_instance_reads_that_instance():
    own = OneCommandCog(None)
    command = command_of(own, "ping")
    assert command is own.ping
    assert command is not command_of(OneCommandCog, "ping")


def test_utf16_units_counts_an_emoji_outside_the_basic_plane_twice():
    assert utf16_units("aé\U0001f600") == 4


@pytest.mark.parametrize("playing", [False, True])
def test_the_fake_voice_client_refuses_a_play_while_not_connected(playing):
    client = PlaybackVoiceClient()
    client.connected = False
    client.playing = playing

    with pytest.raises(discord.ClientException, match="Not connected"):
        client.play(FakeSource())

    assert client.played == []


def test_the_connected_fake_voice_client_refuses_a_play_while_playing():
    client = PlaybackVoiceClient()
    client.playing = True

    with pytest.raises(discord.ClientException, match="Already playing"):
        client.play(FakeSource())

    assert client.played == []


class CountingSettings:
    """A stand-in `settings` object, weakly referenceable: counts its
    `run_migrations` calls in `calls` and delegates each to the real one,
    or raises `error` while that is set."""

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def run_migrations(self, connection):
        self.calls += 1
        if self.error is not None:
            raise self.error
        settings.run_migrations(connection)


async def build_and_close(stand_in):
    async with in_memory_db(stand_in):
        pass


async def schema_rows(factory):
    async with factory() as session:
        rows = await session.execute(
            sa.text("SELECT type, name, tbl_name, sql FROM sqlite_master")
        )
        return [tuple(row) for row in rows]


async def row_count(factory, table):
    async with factory() as session:
        return await session.scalar(
            sa.select(sa.func.count()).select_from(sa.table(table))
        )


async def whitelisted_ids(factory):
    async with factory() as session:
        ids = await session.scalars(
            sa.select(settings.WhitelistedGuild.guild_id)
        )
        return list(ids)


def test_a_replayed_database_has_the_schema_of_the_migrated_empty_one():
    stand_in = CountingSettings()

    async def main():
        async with in_memory_db(stand_in) as factory:
            migrated = await schema_rows(factory)
            tables = [name for kind, name, *_ in migrated if kind == "table"]
            counts = {name: await row_count(factory, name) for name in tables}
        async with in_memory_db(stand_in) as factory:
            replayed = await schema_rows(factory)
        return migrated, replayed, counts

    migrated, replayed, counts = run(main())
    assert migrated
    assert replayed == migrated
    # a replay carries the schema only: a migration writing rows breaks it
    assert set(counts.values()) == {0}


def test_a_settings_object_is_migrated_once_for_all_its_databases():
    first, second = CountingSettings(), CountingSettings()

    async def main():
        await build_and_close(first)
        await build_and_close(first)
        assert first.calls == 1
        await build_and_close(second)

    run(main())
    assert (first.calls, second.calls) == (1, 1)


def test_a_failed_migration_propagates_and_is_run_again():
    stand_in = CountingSettings(error=RuntimeError("broken migration"))

    async def main():
        with pytest.raises(RuntimeError, match="broken migration"):
            await build_and_close(stand_in)
        stand_in.error = None
        async with in_memory_db(stand_in) as factory:
            await seed_whitelist(factory, 1)
            return await whitelisted_ids(factory)

    assert run(main()) == ["1"]
    assert stand_in.calls == 2


def test_a_committed_row_is_absent_from_the_next_database():
    stand_in = CountingSettings()

    async def main():
        async with in_memory_db(stand_in) as factory:
            await seed_whitelist(factory, 1)
        async with in_memory_db(stand_in) as factory:
            return await whitelisted_ids(factory)

    assert run(main()) == []


def test_a_dropped_settings_object_is_released():
    stand_in = CountingSettings()
    released = weakref.ref(stand_in)
    run(build_and_close(stand_in))
    del stand_in
    gc.collect()
    assert released() is None
