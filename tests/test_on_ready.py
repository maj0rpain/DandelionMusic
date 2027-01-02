"""on_ready on a real MusicBot: a failing step is logged and never keeps
the bot from becoming ready, and the leaves and auto-joins run at the same
time once it is."""

import asyncio

import pytest

from config import config
from musicbot import guild_whitelist
from db_seam import run_musicbot
from developer_fakes import LeavingGuild
from helpers import Hold, assert_logged_with_traceback


def three_guilds():
    return [LeavingGuild(1, "one"), LeavingGuild(2, "two"), LeavingGuild(3)]


def test_failed_registration_is_isolated(monkeypatch, capsys):
    out = run_musicbot(monkeypatch, guilds=three_guilds(), fail_register={2})
    cap = capsys.readouterr()
    assert out.registered == [1, 3]
    assert_logged_with_traceback(cap.err, "Registration failed for guild two:")
    assert "Joined one" in cap.out and "Joined guild3" in cap.out
    assert "Joined two" not in cap.out
    assert out.ready and out.started


def test_failed_whitelist_load_fails_closed(monkeypatch, capsys):
    async def boom(factory):
        raise RuntimeError("db down")

    monkeypatch.setattr(guild_whitelist, "load", boom)
    guilds = three_guilds()
    out = run_musicbot(monkeypatch, guilds=guilds)
    err = capsys.readouterr().err
    assert out.registered == []
    assert not any(g.left for g in guilds)
    assert_logged_with_traceback(err, "Loading the whitelist failed:")
    assert out.ready and out.started


def test_failed_settings_load_still_registers_every_guild(monkeypatch, capsys):
    out = run_musicbot(monkeypatch, guilds=three_guilds(), fail_settings=True)
    err = capsys.readouterr().err
    assert out.registered == [1, 2, 3]
    assert_logged_with_traceback(err, "Loading settings failed:")
    assert out.ready and out.started


class HeldLeavingGuild(LeavingGuild):
    """A guild whose leave() first awaits `hold()`."""

    def __init__(self, id, hold):
        super().__init__(id)
        self.hold = hold

    async def leave(self):
        await self.hold()
        await super().leave()


def test_ready_while_a_leave_and_an_auto_join_are_held(monkeypatch, capsys):
    leave, auto_join = Hold(), Hold()
    guilds = [HeldLeavingGuild(1, leave), LeavingGuild(2)]

    async def scenario(bot):
        on_ready = asyncio.ensure_future(bot.on_ready())
        await leave.entered.wait()
        await auto_join.entered.wait()
        assert bot.absolutely_ready.done()
        assert config.STARTUP_COMPLETE_MESSAGE in capsys.readouterr().out
        leave.release.set()
        auto_join.release.set()
        await on_ready

    run_musicbot(monkeypatch, [2], guilds, scenario, on_auto_join=auto_join)


def test_every_leave_and_auto_join_starts_before_any_finishes(monkeypatch):
    # nobody passes the barrier until all five wait at it
    barrier = asyncio.Barrier(5)
    leaving = [HeldLeavingGuild(id, barrier.wait) for id in (1, 2)]
    joining = [LeavingGuild(id) for id in (3, 4, 5)]

    out = run_musicbot(
        monkeypatch,
        [3, 4, 5],
        leaving + joining,
        on_auto_join=lambda guild: barrier.wait(),
    )

    assert all(g.left for g in leaving)
    assert sorted(out.auto_joined) == [3, 4, 5]


@pytest.mark.parametrize("last", ["leave", "auto-join"])
def test_on_ready_returns_only_once_every_step_has_finished(monkeypatch, last):
    steps = {"leave": Hold(), "auto-join": Hold()}
    held = steps.pop(last)
    (other,) = steps.values()
    other.release.set()
    leave, auto_join = (held, other) if last == "leave" else (other, held)

    async def scenario(bot):
        on_ready = asyncio.ensure_future(bot.on_ready())
        await held.entered.wait()
        # time enough for an on_ready that does not wait to return
        for _ in range(10):
            await asyncio.sleep(0)
        assert not on_ready.done()
        held.release.set()
        await on_ready

    run_musicbot(
        monkeypatch,
        [2],
        [HeldLeavingGuild(1, leave), LeavingGuild(2)],
        scenario,
        on_auto_join=auto_join,
    )


def test_a_failed_auto_join_step_is_logged_and_stops_no_other_guild(
    monkeypatch, capsys
):
    completed = []

    async def auto_join(guild):
        if guild.name == "bad join":
            raise RuntimeError("join step broke")
        # a turn later, so a batch the failure stopped never gets here
        await asyncio.sleep(0)
        completed.append(guild.id)

    guilds = [LeavingGuild(1, "bad join"), LeavingGuild(2), LeavingGuild(3)]
    run_musicbot(monkeypatch, [1, 2], guilds, on_auto_join=auto_join)

    err = capsys.readouterr().err
    assert completed == [2]
    assert guilds[2].left
    assert_logged_with_traceback(err, "Auto-join failed for guild bad join:")
    assert "RuntimeError: join step broke" in err


def test_a_failed_leave_stops_no_auto_join(monkeypatch, capsys):
    guilds = [
        LeavingGuild(1, "bad leave", fail=True),
        LeavingGuild(2),
        LeavingGuild(3),
    ]
    out = run_musicbot(monkeypatch, [3], guilds)

    err = capsys.readouterr().err
    assert guilds[1].left
    assert out.auto_joined == [3]
    assert_logged_with_traceback(err, "Leaving guild bad leave failed:")


def test_only_registered_guilds_are_auto_joined(monkeypatch):
    guilds = [LeavingGuild(id) for id in (1, 2, 3, 4)]
    out = run_musicbot(monkeypatch, [1, 3, 4], guilds, fail_register={3})
    assert sorted(out.auto_joined) == [1, 4]


def test_no_auto_join_when_the_whitelist_load_fails(monkeypatch):
    async def boom(factory):
        raise RuntimeError("db down")

    monkeypatch.setattr(guild_whitelist, "load", boom)
    out = run_musicbot(monkeypatch, guilds=three_guilds())
    assert out.auto_joined == []


class BreakingWhitelist:
    """Admits guild 1, refuses guild 2 and raises for any other."""

    def admits(self, guild_id):
        if guild_id > 2:
            raise RuntimeError("whitelist broke")
        return guild_id == 1


def test_a_sweep_that_raises_leaves_and_joins_no_guild(monkeypatch, capsys):
    async def load(factory):
        return BreakingWhitelist()

    async def scenario(bot):
        with pytest.raises(RuntimeError, match="whitelist broke"):
            await bot.on_ready()

    monkeypatch.setattr(guild_whitelist, "load", load)
    guilds = three_guilds()
    out = run_musicbot(monkeypatch, guilds=guilds, scenario=scenario)

    assert out.registered == [1]
    assert out.auto_joined == []
    assert not any(g.left for g in guilds)
    assert config.STARTUP_COMPLETE_MESSAGE in capsys.readouterr().out
    assert out.ready and out.started


def test_registering_a_guild_makes_no_auto_join(monkeypatch, tmp_path):
    # the real controller makes its backup directory in the cwd
    monkeypatch.chdir(tmp_path)
    guild = LeavingGuild(1)

    async def scenario(bot):
        await bot.register(guild)
        assert bot.sessions.controller(guild) is not None

    out = run_musicbot(monkeypatch, scenario=scenario, real_registration=True)
    assert out.auto_joined == []
