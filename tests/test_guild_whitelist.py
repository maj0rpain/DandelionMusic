"""The guild whitelist, which now lives in the database.

It used to be config.GUILD_WHITELIST, rewritten into .env by
Config.save(). That mechanism produced five separate bugs - a leaked
BOT_TOKEN, a colour that changed on every save, a tuple setting that
broke the next startup, writes landing in the wrong directory, and a
removal that did not persist - so the whole write-back path is gone and
these tests cover what replaced it.
"""

import contextlib
import logging
import types

import pytest
from discord.ext import commands
from sqlalchemy.exc import IntegrityError

from config import config
from musicbot.commands.developer import Developer
from musicbot import guild_whitelist
from musicbot.guild_whitelist import (
    Outcome,
    WhitelistChange,
    add,
    import_env_whitelist,
    load,
    remove,
)
from musicbot.settings import (
    ENV_WHITELIST_IMPORTED,
    BotState,
)
from db_seam import FailingSessionFactory, seed_whitelist, with_db
from developer_fakes import FakeBot, FakeCtx, LeavingGuild
from discord_fakes import run_command_checks
from helpers import run

DISCORD_MESSAGE_LIMIT = 2000


def _race_after_first_listed(monkeypatch, competing):
    """Make a competing write land right after the first `_listed` read.

    The first call makes the real read, restores the real `_listed`,
    awaits `competing()` once and returns the now stale read."""
    real_listed = guild_whitelist._listed

    async def racing_listed(session):
        found = await real_listed(session)
        monkeypatch.setattr(guild_whitelist, "_listed", real_listed)
        await competing()
        return found

    monkeypatch.setattr(guild_whitelist, "_listed", racing_listed)


async def _marker(factory):
    """The `BotState` row recording the env import, or None."""
    async with factory() as session:
        return await session.get(BotState, ENV_WHITELIST_IMPORTED)


class TestAdmission:
    def test_empty_whitelist_is_disabled_and_admits_every_guild(self):
        whitelist = with_db(load)
        assert not whitelist.enabled
        assert whitelist.admits(111)
        assert list(whitelist) == []

    def test_listed_whitelist_admits_only_listed_guilds(self):
        async def scenario(factory):
            await seed_whitelist(factory, 222, 111)
            return await load(factory)

        whitelist = with_db(scenario)
        assert whitelist.enabled
        assert whitelist.admits(111) and whitelist.admits(222)
        assert not whitelist.admits(333)
        assert list(whitelist) == [111, 222]

    def test_ids_survive_as_ints(self):
        """Stored as strings to dodge integer overflow, like every
        other Discord id in the schema - but callers compare against
        guild.id, which is an int."""
        big = 609212921897025557

        async def scenario(factory):
            await seed_whitelist(factory, big)
            return await load(factory)

        whitelist = with_db(scenario)
        assert list(whitelist) == [big]
        assert whitelist.admits(big)


class TestChanges:
    def test_first_add_enables_and_leaves_the_other_present_guilds(self):
        async def scenario(factory):
            change = await add(factory, 10, [10, 20, 30])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.ENABLED, (20, 30))
        assert listed == [10]

    def test_enabling_with_no_other_guild_leaves_none(self):
        change = with_db(lambda f: add(f, 10, [10]))
        assert change == WhitelistChange(Outcome.ENABLED, ())

    def test_add_to_an_enabled_whitelist_updates_and_leaves_none(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10)
            change = await add(factory, 20, [10, 20, 30])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.UPDATED, ())
        assert listed == [10, 20]

    def test_add_of_a_listed_guild_changes_nothing(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10)
            change = await add(factory, 10, [10, 20])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.ALREADY_LISTED, ())
        assert listed == [10]

    def test_a_non_clash_integrity_error_on_add_is_re_raised(self):
        error = IntegrityError("flush", {}, Exception("boom"))

        async def scenario(factory):
            with pytest.raises(IntegrityError) as raised:
                await add(
                    FailingSessionFactory(factory, "flush", error), 20, []
                )
            return raised.value, await load(factory)

        raised, loaded = with_db(scenario)
        assert raised is error
        assert not loaded.ids

    def test_a_concurrent_add_of_the_same_guild_is_already_listed(
        self, monkeypatch
    ):
        async def scenario(factory):
            _race_after_first_listed(
                monkeypatch, lambda: seed_whitelist(factory, 20)
            )
            change = await add(factory, 20, [20])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.ALREADY_LISTED, ())
        assert listed == [20]

    def test_guard_refuses_and_writes_nothing(self):
        async def scenario(factory):
            change = await add(factory, 20, [10, 20], protect=10)
            return change, await load(factory)

        change, whitelist = with_db(scenario)
        assert change == WhitelistChange(Outcome.WOULD_LEAVE_HERE, ())
        assert not whitelist.enabled

    def test_guard_allows_adding_the_protected_guild(self):
        change = with_db(lambda f: add(f, 10, [10, 20], protect=10))
        assert change == WhitelistChange(Outcome.ENABLED, (20,))

    def test_guard_does_not_apply_from_a_dm(self):
        change = with_db(lambda f: add(f, 20, [10, 20], protect=None))
        assert change == WhitelistChange(Outcome.ENABLED, (10,))

    def test_guard_does_not_apply_on_an_enabled_whitelist(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10)
            return await add(factory, 20, [10, 20, 30], protect=30)

        change = with_db(scenario)
        assert change == WhitelistChange(Outcome.UPDATED, ())

    def test_remove_of_one_of_several_leaves_that_guild_if_present(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10, 11)
            change = await remove(factory, 10, [10, 30])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.UPDATED, (10,))
        assert listed == [11]

    def test_remove_of_a_guild_not_present_leaves_none(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10, 11)
            return await remove(factory, 10, [30])

        change = with_db(scenario)
        assert change == WhitelistChange(Outcome.UPDATED, ())

    def test_remove_of_the_last_id_disables_and_leaves_none(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10)
            change = await remove(factory, 10, [10, 30])
            return change, await load(factory)

        change, whitelist = with_db(scenario)
        assert change == WhitelistChange(Outcome.DISABLED, ())
        assert not whitelist.enabled

    def test_remove_of_an_unlisted_guild_changes_nothing(self):
        async def scenario(factory):
            await seed_whitelist(factory, 10)
            change = await remove(factory, 11, [10, 11])
            return change, list(await load(factory))

        change, listed = with_db(scenario)
        assert change == WhitelistChange(Outcome.NOT_LISTED, ())
        assert listed == [10]

    def test_remove_from_an_empty_whitelist_is_not_listed(self):
        change = with_db(lambda f: remove(f, 10, [10]))
        assert change.outcome is Outcome.NOT_LISTED


class TestEnvImport:
    def test_imports_the_env_var_once(self, monkeypatch):
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111, 222])

        async def scenario(factory):
            await import_env_whitelist(factory)
            return list(await load(factory))

        assert with_db(scenario) == [111, 222]

    def test_a_concurrent_import_losing_the_race_rolls_back_quietly(
        self, monkeypatch, capsys
    ):
        """Two processes sharing one database can both pass the marker
        check; the loser's commit hits IntegrityError and must not take
        startup down or print a second notice."""
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111, 222])

        async def scenario(factory):
            _race_after_first_listed(
                monkeypatch, lambda: import_env_whitelist(factory)
            )
            await import_env_whitelist(factory)  # must not raise
            marker = await _marker(factory)
            return list(await load(factory)), marker

        listed, marker = with_db(scenario)
        assert listed == [111, 222]
        assert marker is not None
        assert capsys.readouterr().out.count("Imported 2 guild(s)") == 1

    def test_import_is_idempotent(self, monkeypatch):
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111])

        async def scenario(factory):
            await import_env_whitelist(factory)
            await import_env_whitelist(factory)
            return list(await load(factory))

        assert with_db(scenario) == [111]

    def test_emptying_the_whitelist_survives_a_restart(self, monkeypatch):
        """The reason the marker row exists. Keying the import off "the
        table is empty" would resurrect every id from .env the next time
        the bot started, which is the same class of bug as the removal
        that used not to persist."""
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111, 222])

        async def scenario(factory):
            await import_env_whitelist(factory)
            for guild_id in (111, 222):
                await remove(factory, guild_id, [])
            await import_env_whitelist(factory)  # the next startup
            return await load(factory)

        assert not with_db(scenario).enabled

    def test_tolerates_rows_that_already_exist(self, monkeypatch, capsys):
        """A missing marker does not imply an empty table: a restored
        backup can have rows without the marker. Inserting blindly
        raised IntegrityError out of MusicBot.start() and the bot never
        logged in."""
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111, 222])

        async def scenario(factory):
            await seed_whitelist(factory, 111)
            await import_env_whitelist(factory)  # must not raise
            return list(await load(factory)), await _marker(factory)

        listed, marker = with_db(scenario)
        assert listed == [111, 222]
        assert marker.value == "2"
        assert "Imported 2 guild(s)" in capsys.readouterr().out

    @pytest.mark.parametrize("entries", [[111, 111], ["111", 111]])
    def test_duplicate_entries_import_each_guild_once(
        self, monkeypatch, capsys, entries
    ):
        monkeypatch.setattr(config, "GUILD_WHITELIST", entries)

        async def scenario(factory):
            await import_env_whitelist(factory)
            marker = await _marker(factory)
            return list(await load(factory)), marker

        listed, marker = with_db(scenario)
        assert listed == [111]
        assert marker is not None and marker.value == "1"
        assert "Imported 1 guild(s)" in capsys.readouterr().out

    def test_an_integrity_error_without_a_marker_is_re_raised(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111])
        error = IntegrityError("commit", {}, Exception("boom"))

        async def scenario(factory):
            with pytest.raises(IntegrityError) as raised:
                await import_env_whitelist(
                    FailingSessionFactory(factory, "commit", error)
                )
            marker = await _marker(factory)
            return raised.value, marker, await load(factory)

        raised, marker, loaded = with_db(scenario)
        assert raised is error
        assert marker is None
        assert not loaded.ids
        assert "Imported" not in capsys.readouterr().out

    def test_marker_is_written_even_with_an_empty_env_var(self, monkeypatch):
        monkeypatch.setattr(config, "GUILD_WHITELIST", [])

        async def scenario(factory):
            await import_env_whitelist(factory)
            return await _marker(factory)

        assert with_db(scenario) is not None

    def test_a_later_env_edit_is_ignored(self, monkeypatch):
        """Once imported the variable is inert - the database owns the
        whitelist, and two sources of truth is what this replaced."""
        monkeypatch.setattr(config, "GUILD_WHITELIST", [111])

        async def scenario(factory):
            await import_env_whitelist(factory)
            monkeypatch.setattr(config, "GUILD_WHITELIST", [111, 333])
            await import_env_whitelist(factory)
            return list(await load(factory))

        assert with_db(scenario) == [111]


class ReplyFailed(Exception):
    """A reply that could not be sent."""


class OrderedCtx(FakeCtx):
    """A context logging each reply; once `deliverable` messages were
    sent, the next raises `ReplyFailed` (None: every one is sent)."""

    def __init__(self, bot, log, guild=None, deliverable=None):
        super().__init__(bot, guild=guild)
        self.log = log
        self.deliverable = deliverable

    async def send(self, text):
        if len(self.sent) == self.deliverable:
            raise ReplyFailed
        self.log.append(("send", text))
        await super().send(text)


def group(bot=None):
    cog = Developer(bot)
    return cog, next(
        c for c in cog.get_commands() if c.name == "guild_whitelist"
    )


def command(guilds, listed, name, arg=None, invoking=None, deliverable=None):
    """Run `d!gw <name> <arg>` over a real in-memory database holding
    `listed`; return (replies, event log, ids listed afterwards). With
    `deliverable`, only that many messages can be sent, and the failed
    reply's exception must leave the command."""
    log = []
    for g in guilds:
        g.log = log

    async def scenario(factory):
        await seed_whitelist(factory, *listed)
        bot = FakeBot(guilds, DbSession=factory)
        cog, grp = group(bot)
        ctx = OrderedCtx(bot, log, guild=invoking, deliverable=deliverable)
        if name is None:
            # discord.py rebinds the cog's show callback to its Command,
            # which only knows its cog once the cog is added to a bot
            cog._show_guild_whitelist_callback.cog = cog
            await grp.callback(cog, ctx)
        else:
            kwargs = {} if arg is None else {"id": arg}
            outcome = (
                contextlib.nullcontext()
                if deliverable is None
                else pytest.raises(ReplyFailed)
            )
            with outcome:
                await grp.get_command(name).callback(cog, ctx, **kwargs)
        return ctx.sent, list(await load(factory))

    sent, after = with_db(scenario)
    return sent, log, after


def left(guilds):
    return [g.id for g in guilds if g.left]


class TestShow:
    @pytest.mark.parametrize("name", [None, "show"])
    def test_disabled(self, name):
        sent, _, _ = command([LeavingGuild(1)], [], name)
        assert sent == ["Whitelist is disabled."]

    @pytest.mark.parametrize("name", [None, "show"])
    def test_lists_ids_with_the_names_of_present_guilds(self, name):
        sent, _, _ = command([LeavingGuild(10, "ten")], [11, 10], name)
        assert sent == ["```\n\u200b10 ten\n11\n```"]

    @pytest.mark.parametrize("name", [None, "show"])
    def test_a_long_whitelist_is_paged_with_every_guild_whole(self, name):
        first_id = 100_000_000_000_000_000
        ids = list(range(first_id, first_id + 120))
        present = [LeavingGuild(id_, f"Guild of {id_}") for id_ in ids[::2]]
        sent, _, _ = command(present, ids, name)

        assert len(sent) > 1
        assert all(len(message) <= 2000 for message in sent)
        prefix, suffix = "```\n\u200b", "\n```"
        shown = []
        for message in sent:
            assert message.startswith(prefix) and message.endswith(suffix)
            page = message.removeprefix(prefix).removesuffix(suffix)
            shown += page.split("\n")
        names = {g.id: f" {g.name}" for g in present}
        assert shown == [f"{id_}{names.get(id_, '')}" for id_ in ids]


def guilds_too_many_for_one_message():
    """60 guilds with ids and names as long as Discord's get."""
    return [LeavingGuild(10**18 + i, f"{i:0100}") for i in range(60)]


class TestAddCommand:
    def test_enabling_leaves_the_other_guilds_after_replying(self):
        added, other = LeavingGuild(10, "addedname"), LeavingGuild(
            20, "othername"
        )
        guilds = [added, other]
        sent, log, after = command(guilds, [], "add", "10")
        assert sent == [
            "Whitelist updated, the whitelist is now enabled."
            " Leaving these guilds:",
            "```\n\u200b20 othername\n```",
        ]
        assert log == [("send", m) for m in sent] + [("leave", 20)]
        assert left(guilds) == [20] and after == [10]

    def test_a_failed_reply_still_leaves_the_other_guilds(self):
        guilds = [LeavingGuild(10), LeavingGuild(20), LeavingGuild(30)]
        _, _, after = command(guilds, [], "add", "10", deliverable=0)
        assert left(guilds) == [20, 30] and after == [10]

    def test_a_long_leaving_list_is_sent_over_several_messages(self):
        others = guilds_too_many_for_one_message()
        guilds = [LeavingGuild(10), *others]
        sent, log, _ = command(guilds, [], "add", "10")
        ids = [g.id for g in others]
        assert len(sent) > 2
        assert all(len(m) <= DISCORD_MESSAGE_LIMIT for m in sent)
        listed = "\n".join(sent).splitlines()
        lines = [line.removeprefix("\u200b") for line in listed]
        named = [line for line in lines if line[:1].isdigit()]
        assert named == [f"{g.id} {g.name}" for g in others]
        assert log[len(sent) :] == [("leave", id_) for id_ in ids]
        assert left(guilds) == ids

    def test_a_reply_failing_partway_still_leaves_every_other_guild(self):
        others = guilds_too_many_for_one_message()
        guilds = [LeavingGuild(10), *others]
        sent, _, after = command(guilds, [], "add", "10", deliverable=1)
        assert len(sent) == 1
        assert left(guilds) == [g.id for g in others] and after == [10]

    def test_enabling_with_no_other_guild_names_none(self):
        g = LeavingGuild(10, "addedname")
        sent, _, _ = command([g], [], "add", "10")
        assert sent == ["Whitelist updated, the whitelist is now enabled."]
        assert not g.left

    def test_updating_an_enabled_whitelist_leaves_nobody(self):
        guilds = [LeavingGuild(10), LeavingGuild(20)]
        sent, _, after = command(guilds, [10], "add", "30")
        assert sent == ["Whitelist updated."]
        assert left(guilds) == [] and after == [10, 30]

    def test_already_listed(self):
        guilds = [LeavingGuild(10)]
        sent, _, after = command(guilds, [10], "add", "10")
        assert sent == ["That guild is already whitelisted."]
        assert left(guilds) == [] and after == [10]

    def test_refused_when_it_would_leave_the_invoking_guild(self):
        here, other = LeavingGuild(10), LeavingGuild(20)
        sent, _, after = command([here, other], [], "add", "20", invoking=here)
        assert sent == [
            "That would make the bot leave this guild, so nothing was"
            " changed. Add this guild's id first."
        ]
        assert left([here, other]) == [] and after == []

    def test_from_a_dm_there_is_no_guard(self):
        guilds = [LeavingGuild(10), LeavingGuild(20)]
        sent, _, after = command(guilds, [], "add", "20", invoking=None)
        assert sent[0].startswith("Whitelist updated, the whitelist is now")
        assert left(guilds) == [10] and after == [20]

    def test_a_failed_leave_is_logged_and_the_rest_are_left(self, capsys):
        bad, good = LeavingGuild(10, "badname", fail=True), LeavingGuild(20)
        keep = LeavingGuild(30)
        command([bad, good, keep], [], "add", "30")
        assert good.left and not bad.left
        assert "badname" in capsys.readouterr().err


class TestRemoveCommand:
    def test_one_of_several_replies_then_leaves_that_guild(self):
        guilds = [LeavingGuild(10), LeavingGuild(11)]
        sent, log, after = command(guilds, [10, 11], "remove", "10")
        assert sent == ["Whitelist updated, leaving the guild."]
        assert log[0][0] == "send" and log[1:] == [("leave", 10)]
        assert left(guilds) == [10] and after == [11]

    def test_a_failed_reply_still_leaves_the_removed_guild(self):
        guilds = [LeavingGuild(10), LeavingGuild(11)]
        _, _, after = command(guilds, [10, 11], "remove", "10", deliverable=0)
        assert left(guilds) == [10] and after == [11]

    def test_takes_the_last_word_of_the_argument(self):
        guilds = [LeavingGuild(10)]
        _, _, after = command(guilds, [10, 11], "remove", "name 10")
        assert left(guilds) == [10] and after == [11]

    def test_one_of_several_not_present_leaves_nobody(self):
        guilds = [LeavingGuild(12)]
        sent, _, _ = command(guilds, [10, 11], "remove", "10")
        assert sent == ["Whitelist updated."] and left(guilds) == []

    def test_last_id_disables_and_leaves_nobody(self):
        g = LeavingGuild(10)
        sent, _, after = command([g], [10], "remove", "10")
        assert sent == [
            "Whitelist updated. The whitelist is now empty and"
            " therefore disabled."
        ]
        assert not g.left and after == []

    def test_the_lockout_guard_does_not_apply_to_remove(self):
        here = LeavingGuild(10)
        other = LeavingGuild(11)
        sent, _, after = command(
            [here, other], [10, 11], "remove", "10", invoking=here
        )
        assert sent == ["Whitelist updated, leaving the guild."]
        assert left([here, other]) == [10] and after == [11]

    def test_not_listed(self):
        g = LeavingGuild(11)
        sent, _, after = command([g], [10], "remove", "11")
        assert sent == ["That guild is not whitelisted."]
        assert not g.left and after == [10]


@pytest.mark.parametrize("name", [None, "show", "add", "remove"])
def test_whitelist_commands_admit_every_owner_and_refuse_others(
    monkeypatch, name
):
    monkeypatch.setattr(config, "EXTRA_OWNERS", [5])
    cog, grp = group()
    cmd = grp if name is None else grp.get_command(name)
    bot = FakeBot([])

    async def check(author_id):
        ctx = FakeCtx(bot, author_id)
        await run_command_checks(cmd, ctx)

    run(check(5))
    run(check(1))
    with pytest.raises(commands.NotOwner):
        run(check(99))


def test_leave_guilds_skips_an_id_the_bot_is_not_in_silently(capsys):
    present = LeavingGuild(10)
    bot = FakeBot([present])
    run(bot.leave_guilds([99, 10]))
    assert present.left
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


class RaisingGuilds:
    def __iter__(self):
        raise AssertionError("guilds were read")


class NoLookupBot(FakeBot):
    async def is_owner(self, user):
        raise AssertionError("is_owner was called")


def suggest(bot, user_id, current):
    cog = Developer(bot)
    user = types.SimpleNamespace(id=user_id)
    interaction = types.SimpleNamespace(user=user)
    return run(cog._guild_whitelist_remove_autocomplete(interaction, current))


class TestRemoveAutocomplete:
    def test_non_owner_gets_nothing_and_no_guild_is_read(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(config, "EXTRA_OWNERS", [5])
        guilds = [LeavingGuild(10, "Alpha"), LeavingGuild(11, "Beta")]
        with caplog.at_level(logging.DEBUG, logger="musicbot"):
            assert suggest(FakeBot(guilds), 99, "") == []
            assert suggest(FakeBot(RaisingGuilds()), 99, "a") == []
        assert caplog.records == []

    def test_extra_owner_gets_choices_without_an_owner_lookup(
        self, monkeypatch
    ):
        monkeypatch.setattr(config, "EXTRA_OWNERS", [5])
        guilds = [LeavingGuild(10, "Alpha"), LeavingGuild(11, "Beta")]
        choices = suggest(NoLookupBot(guilds), 5, "ALPH")
        assert [(c.name, c.value) for c in choices] == [("Alpha 10", "10")]

    def test_application_owner_gets_first_25_matches_by_id(self, monkeypatch):
        monkeypatch.setattr(config, "EXTRA_OWNERS", [])
        guilds = [LeavingGuild(700 + i, f"g{i}") for i in range(30)]
        choices = suggest(FakeBot(guilds, owner_id=1), 1, "7")
        assert [c.value for c in choices] == [str(700 + i) for i in range(25)]
