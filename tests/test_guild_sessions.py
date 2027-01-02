"""GuildSessions, the per-guild registry of settings and controllers.

Built on fake guilds, a fake controller factory and a fake settings
loader: the registry only ever calls the factory, the loader and the
controller's dispose() and register_voice_channel(), so nothing here
needs Discord or a database.
"""

import asyncio
from types import SimpleNamespace

import discord
import pytest

from config import config
from musicbot.sessions import GuildSessions
from controller_helpers import _settle, sleep_forever
from discord_fakes import FakePanel
from helpers import Hold, run


async def _failing_dispose(*args, **kwargs):
    raise RuntimeError("dispose failed")


class FakeGuild:
    def __init__(self, guild_id):
        self.id = guild_id
        self.name = f"guild {guild_id}"
        self.voice_channels = []
        self.voice_client = None
        self.me = None

    def get_channel(self, channel_id):
        return None


class FakeSettings:
    def __init__(self, guild):
        self.guild = guild
        # a vc_timeout means no auto-join
        self.vc_timeout = True
        self.start_voice_channel = None
        self.command_channel = None
        self.user_must_be_in_vc = False


class FakeController:
    def is_disconnecting(self):
        return False

    def __init__(self, guild, panel=None):
        self.guild = guild
        self.panel = panel
        self.disposed = False
        # the channels register_voice_channel() was called with, and an
        # async callable it then awaits, which may wait or raise
        self.joins = []
        self.on_join = None

    async def dispose(self, reason="left guild"):
        self.disposed = True

    async def register_voice_channel(self, channel):
        self.joins.append(channel)
        if self.on_join is not None:
            await self.on_join()


class Factory:
    """Builds FakeControllers, or raises while `fail` is set."""

    def __init__(self):
        self.fail = False
        self.built = []

    def __call__(self, guild, panel):
        if self.fail:
            raise RuntimeError("controller factory failed")
        controller = FakeController(guild, panel)
        self.built.append(controller)
        return controller


async def load_settings(guilds):
    return {guild: FakeSettings(guild) for guild in guilds}


@pytest.fixture
def factory():
    return Factory()


@pytest.fixture
def sessions(factory):
    return GuildSessions(lambda guild: FakePanel(), factory, load_settings)


def test_get_or_create_registers_settings_and_a_controller(sessions):
    guild = FakeGuild(1)

    controller = run(sessions.get_or_create(guild))

    assert sessions.controller(guild) is controller
    assert sessions.settings(guild).guild is guild


def test_get_or_create_returns_the_existing_controller(sessions, factory):
    guild = FakeGuild(1)

    async def scenario():
        return (
            await sessions.get_or_create(guild),
            await sessions.get_or_create(guild),
        )

    first, second = run(scenario())

    assert first is second
    assert factory.built == [first]


def test_a_failing_factory_leaves_the_guild_settings_only(sessions, factory):
    guild = FakeGuild(1)
    factory.fail = True

    with pytest.raises(RuntimeError):
        run(sessions.get_or_create(guild))

    assert sessions.controller(guild) is None
    assert sessions.settings(guild).guild is guild


def test_load_settings_fills_the_settings_half_only(sessions):
    guilds = [FakeGuild(1), FakeGuild(2)]

    run(sessions.load_settings(guilds))

    for guild in guilds:
        assert sessions.settings(guild).guild is guild
        assert sessions.controller(guild) is None
    assert list(sessions) == []


def test_discard_disposes_the_controller_and_drops_both_halves(controller):
    # a real AudioController (tests/controller_seam.py), so dispose()
    # is the real one: its timer and pending tasks must not survive
    guild = controller.guild
    sessions = GuildSessions(
        lambda guild: FakePanel(), lambda g, panel: controller, load_settings
    )

    async def scenario():
        controller.bot.loop = asyncio.get_running_loop()
        await sessions.get_or_create(guild)
        await controller.timer.start()
        timer_task = controller.timer._task
        started = []

        controller.add_task(sleep_forever(started))
        await asyncio.sleep(0)
        (pending,) = started

        await sessions.discard(guild)
        for _ in range(10):
            await asyncio.sleep(0)
        return timer_task, pending

    timer_task, pending = run(scenario())

    assert timer_task.cancelled()
    assert pending.cancelled()
    assert sessions.controller(guild) is None
    assert sessions.settings(guild) is None


def test_discard_drops_both_halves_even_when_dispose_raises(sessions):
    guild = FakeGuild(1)

    async def scenario():
        controller = await sessions.get_or_create(guild)
        controller.dispose = _failing_dispose
        await sessions.discard(guild)

    with pytest.raises(RuntimeError):
        run(scenario())

    assert sessions.controller(guild) is None
    assert sessions.settings(guild) is None


def test_discard_of_a_settings_only_guild_drops_its_settings(sessions):
    guild = FakeGuild(1)

    async def scenario():
        await sessions.load_settings([guild])
        await sessions.discard(guild)

    run(scenario())

    assert sessions.settings(guild) is None


def test_iteration_no_longer_yields_a_discarded_controller(sessions):
    kept, dropped = FakeGuild(1), FakeGuild(2)

    async def scenario():
        kept_controller = await sessions.get_or_create(kept)
        await sessions.get_or_create(dropped)
        await sessions.discard(dropped)
        return kept_controller

    kept_controller = run(scenario())

    assert list(sessions) == [kept_controller]


def test_reset_replaces_the_controller_and_keeps_the_settings(sessions):
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        settings = sessions.settings(guild)
        new = await sessions.reset(guild)
        return old, settings, new

    old, settings, new = run(scenario())

    assert old.disposed
    assert new is not old
    assert sessions.controller(guild) is new
    assert sessions.settings(guild) is settings


def test_reset_builds_the_new_controller_once_dispose_has_returned(
    sessions, factory
):
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        disposing, disposed = asyncio.Event(), asyncio.Event()

        async def held_dispose(reason):
            disposing.set()
            await disposed.wait()

        old.dispose = held_dispose
        reset = asyncio.ensure_future(sessions.reset(guild))
        await disposing.wait()
        during = list(factory.built)
        disposed.set()
        return old, during, await reset

    old, during, new = run(scenario())

    assert during == [old]
    assert factory.built == [old, new]


def test_a_reset_whose_factory_fails_leaves_the_guild_settings_only(
    sessions, factory
):
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        factory.fail = True
        with pytest.raises(RuntimeError):
            await sessions.reset(guild)
        return old

    old = run(scenario())

    assert old.disposed
    assert sessions.controller(guild) is None
    assert sessions.settings(guild) is not None


def test_a_reset_whose_dispose_fails_still_builds_a_fresh_controller(
    sessions, capsys
):
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        old.dispose = _failing_dispose
        settings = sessions.settings(guild)
        new = await sessions.reset(guild)
        return old, settings, new

    old, settings, new = run(scenario())

    assert new is not old
    assert sessions.controller(guild) is new
    assert sessions.settings(guild) is settings
    assert "dispose failed" in capsys.readouterr().err


def test_a_reset_whose_dispose_and_build_fail_leaves_settings_only(
    sessions, factory, capsys
):
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        old.dispose = _failing_dispose
        factory.fail = True
        with pytest.raises(RuntimeError, match="factory failed"):
            await sessions.reset(guild)

    run(scenario())

    assert "dispose failed" in capsys.readouterr().err
    assert sessions.controller(guild) is None
    assert sessions.settings(guild) is not None


def test_on_guild_remove_discards_the_guilds_session(sessions):
    """Leaving a guild (kicked, banned, or a guild.leave() of our own)
    must not leak its session: MusicBot.on_guild_remove discards it."""
    import types

    from musicbot.bot import MusicBot

    guild = FakeGuild(1)
    bot = types.SimpleNamespace(sessions=sessions)

    async def scenario():
        controller = await sessions.get_or_create(guild)
        await MusicBot.on_guild_remove(bot, guild)
        return controller

    controller = run(scenario())

    assert controller.disposed
    assert sessions.controller(guild) is None
    assert sessions.settings(guild) is None


class ResettableController(FakeController):
    """Enough of a controller for d!reset: dispose() disconnects."""

    def __init__(self, guild, panel=None):
        super().__init__(guild, panel)
        self.disconnects = []

    async def udisconnect(self, reason):
        self.disconnects.append(reason)
        return False

    async def dispose(self, reason="left guild"):
        # as AudioController.dispose(): disconnecting is part of it
        await self.udisconnect(reason)
        await super().dispose(reason)


class CountingVoiceChannel:
    """The user's voice channel: connect() joins it, or raises `fail`."""

    def __init__(self, guild, name="General", fail=None):
        self.guild = guild
        self.name = name
        self.fail = fail
        self.connects = 0

    def permissions_for(self, member):
        import types

        return types.SimpleNamespace(connect=True, speak=True)

    async def connect(self, **kwargs):
        self.connects += 1
        if self.fail is not None:
            raise self.fail
        self.guild.voice_client = object()


def run_reset(guild, channel):
    """Runs d!reset in `guild` for a user in `channel`; returns the
    old controller, its settings, the replies, and the CheckError
    message reset raised (None if it raised nothing)."""
    import types

    from musicbot.commands.general import General
    from musicbot.utils import CheckError

    sessions = GuildSessions(
        lambda guild: FakePanel(), ResettableController, load_settings
    )
    sent = []

    async def defer():
        pass

    async def send(message):
        sent.append(message)

    async def scenario():
        old = await sessions.get_or_create(guild)
        settings = sessions.settings(guild)
        bot = types.SimpleNamespace(sessions=sessions)
        ctx = types.SimpleNamespace(
            bot=bot,
            guild=guild,
            defer=defer,
            send=send,
            # the text channel d!reset is typed in
            channel=types.SimpleNamespace(id=2),
            author=types.SimpleNamespace(
                voice=types.SimpleNamespace(channel=channel)
            ),
        )
        try:
            await General._reset.callback(General(bot), ctx)
        except CheckError as e:
            return old, settings, str(e)
        return old, settings, None

    old, settings, refusal = run(scenario())
    return sessions, old, settings, sent, refusal


def test_reset_command_replaces_the_controller_and_keeps_settings():
    """d!reset goes through the registry: the old controller is
    disposed of, the bot joins the user's channel, the settings stay."""
    guild = FakeGuild(1)
    channel = CountingVoiceChannel(guild)

    sessions, old, settings, sent, refusal = run_reset(guild, channel)

    assert refusal is None
    assert old.disposed
    # once, through dispose(): a second udisconnect() would back the
    # already-cleared queue up over the one d!restore reloads
    assert old.disconnects == ["reset command"]
    assert sessions.controller(guild) is not old
    assert sessions.settings(guild) is settings
    assert channel.connects == 1
    assert guild.voice_client is not None
    assert sent == [":white_check_mark: Connected to General"]


@pytest.mark.parametrize(
    "error",
    [asyncio.TimeoutError(), discord.ClientException("x")],
)
def test_reset_tells_the_user_when_the_voice_connect_fails(error, capsys):
    from config import config

    guild = FakeGuild(1)
    channel = CountingVoiceChannel(guild, fail=error)

    _, _, _, sent, refusal = run_reset(guild, channel)

    assert refusal == config.VOICE_CONNECT_FAILED
    assert channel.connects == 1
    assert sent == []


def test_reset_refuses_when_the_bot_is_still_in_voice(no_sleep):
    """A voice client the reset did not clear: reset refuses rather
    than claim it connected, and connects nothing."""
    from config import config

    guild = FakeGuild(1)
    channel = CountingVoiceChannel(guild)
    # the bot sits in the user's own channel
    guild.voice_client = SimpleNamespace(channel=channel)

    _, _, _, sent, refusal = run_reset(guild, channel)

    assert refusal == config.ALREADY_CONNECTED_MESSAGE
    assert channel.connects == 0
    assert sent == []


def test_button_plugin_ignores_a_message_from_an_unregistered_guild():
    """A message can land before on_ready has loaded the guild's
    settings; the reaction button then has nothing to read."""
    import types

    from musicbot.plugins.button import Button

    guild = FakeGuild(1)
    reactions = []

    async def add_reaction(emoji):
        reactions.append(emoji)

    async def scenario():
        absolutely_ready = asyncio.get_running_loop().create_future()
        absolutely_ready.set_result(True)
        bot = types.SimpleNamespace(
            sessions=GuildSessions(
                lambda guild: FakePanel(), FakeController, load_settings
            ),
            user=object(),
            absolutely_ready=absolutely_ready,
        )
        message = types.SimpleNamespace(
            guild=guild,
            author=object(),
            content="https://youtu.be/dQw4w9WgXcQ",
            add_reaction=add_reaction,
        )
        await Button(bot).on_message(message)

    run(scenario())

    assert reactions == []


def test_the_panel_is_built_before_the_controller_and_passed_to_it(
    sessions, factory
):
    guild = FakeGuild(1)

    controller = run(sessions.get_or_create(guild))

    assert controller.panel is sessions.panel(guild)
    assert isinstance(controller.panel, FakePanel)


def test_a_guild_without_a_session_has_no_panel(sessions):
    assert sessions.panel(FakeGuild(1)) is None
    assert list(sessions.panels()) == []


def test_panels_iterates_every_registered_panel(sessions):
    guilds = [FakeGuild(1), FakeGuild(2)]

    async def scenario():
        for guild in guilds:
            await sessions.get_or_create(guild)

    run(scenario())

    assert list(sessions.panels()) == [sessions.panel(g) for g in guilds]


def test_direct_panel_directs_the_registered_panel(sessions):
    guild = FakeGuild(1)
    run(sessions.get_or_create(guild))

    sessions.direct_panel(guild, "chan")
    sessions.direct_panel(guild, "other", replace=False)

    assert sessions.panel(guild).directed == [
        ("chan", True),
        ("other", False),
    ]


def test_direct_panel_without_a_registered_panel_does_nothing(sessions):
    sessions.direct_panel(FakeGuild(1), "chan")


def test_discard_drops_the_panel(sessions):
    guild = FakeGuild(1)

    async def scenario():
        await sessions.get_or_create(guild)
        await sessions.discard(guild)

    run(scenario())

    assert sessions.panel(guild) is None


def test_reset_replaces_the_panel_with_the_controller(sessions):
    guild = FakeGuild(1)

    async def scenario():
        await sessions.get_or_create(guild)
        old_panel = sessions.panel(guild)
        new = await sessions.reset(guild)
        return old_panel, new

    old_panel, new = run(scenario())

    assert sessions.panel(guild) is not old_panel
    assert new.panel is sessions.panel(guild)


def test_a_failing_controller_factory_registers_no_panel(sessions, factory):
    guild = FakeGuild(1)
    factory.fail = True

    with pytest.raises(RuntimeError):
        run(sessions.get_or_create(guild))

    assert sessions.panel(guild) is None


class CountingLoader:
    """A settings loader that waits for `release`, counts its calls and
    raises on the first `failures` calls."""

    def __init__(self, failures=0):
        self.calls = 0
        self.failures = failures
        self.release = None
        self.entered = asyncio.Event()

    async def __call__(self, guilds):
        self.calls += 1
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.calls <= self.failures:
            raise RuntimeError("load failed")
        return {guild: FakeSettings(guild) for guild in guilds}


def _counting_sessions(loader):
    return GuildSessions(
        lambda guild: FakePanel(), lambda g, panel: FakeController(g), loader
    )


def test_concurrent_ensures_share_one_load():
    loader = CountingLoader()
    sessions = _counting_sessions(loader)
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        calls = [
            asyncio.ensure_future(sessions._ensure_settings(guild)),
            asyncio.ensure_future(sessions.get_or_create(guild)),
            asyncio.ensure_future(sessions._ensure_settings(guild)),
        ]
        await loader.entered.wait()
        loader.release.set()
        await asyncio.gather(*calls)
        return calls[0].result(), calls[2].result()

    first, third = run(scenario())

    assert loader.calls == 1
    assert first is third is sessions.settings(guild)


def test_load_settings_keeps_registered_settings():
    loader = CountingLoader()
    sessions = _counting_sessions(loader)
    guild, other = FakeGuild(1), FakeGuild(2)

    async def scenario():
        await sessions.load_settings([guild])
        registered = sessions.settings(guild)
        await sessions.load_settings([guild, other])
        return registered

    registered = run(scenario())

    assert sessions.settings(guild) is registered
    assert sessions.settings(other) is not None


def test_a_failed_shared_load_reaches_every_waiter_and_is_retried():
    loader = CountingLoader(failures=1)
    sessions = _counting_sessions(loader)
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        calls = [
            asyncio.ensure_future(sessions._ensure_settings(guild))
            for _ in range(2)
        ]
        await loader.entered.wait()
        loader.release.set()
        results = await asyncio.gather(*calls, return_exceptions=True)
        unregistered = sessions.settings(guild) is None
        retried = await sessions._ensure_settings(guild)
        return results, unregistered, retried

    results, unregistered, retried = run(scenario())

    assert all(isinstance(r, RuntimeError) for r in results)
    assert unregistered
    assert retried is sessions.settings(guild)
    assert loader.calls == 2


def test_a_guild_discarded_during_its_load_is_not_registered():
    loader = CountingLoader()
    sessions = _counting_sessions(loader)
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        load = asyncio.ensure_future(sessions.load_settings([guild]))
        await loader.entered.wait()
        await sessions.discard(guild)
        loader.release.set()
        await load

    run(scenario())

    assert sessions.settings(guild) is None


# Overlapping operations on one guild: each waits for the one before it.


class PanelFactory:
    """Builds FakePanels, recording them in `built`."""

    def __init__(self):
        self.built = []

    def __call__(self, guild):
        panel = FakePanel()
        self.built.append(panel)
        return panel


@pytest.fixture
def panel_factory():
    return PanelFactory()


@pytest.fixture
def loader():
    return CountingLoader()


@pytest.fixture
def overlapped(panel_factory, factory, loader):
    """A registry over the recording factories and the counting loader"""
    return GuildSessions(panel_factory, factory, loader)


async def _started(operation):
    """The operation as a task, run until it finishes or has to wait"""
    task = asyncio.ensure_future(operation)
    await _settle()
    return task


def _assert_registered(sessions, guild, controller):
    assert sessions.controller(guild) is controller
    assert sessions.panel(guild) is controller.panel
    assert not controller.disposed


def test_overlapping_registrations_build_one_session(
    overlapped, panel_factory, factory, loader
):
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        first = await _started(overlapped.get_or_create(guild))
        second = await _started(overlapped.get_or_create(guild))
        loader.release.set()
        return await asyncio.gather(first, second)

    first, second = run(scenario())

    assert first is second
    assert factory.built == [first]
    assert panel_factory.built == [first.panel]
    _assert_registered(overlapped, guild, first)


class HeldDisposal:
    """Replaces a controller's dispose() with one that waits for
    `release`, then raises `fail` if set, else disposes of it."""

    def __init__(self, controller, fail=None):
        self.controller = controller
        self.fail = fail
        self.calls = 0
        self.release = asyncio.Event()
        controller.dispose = self

    async def __call__(self, reason="left guild"):
        self.calls += 1
        await self.release.wait()
        if self.fail is not None:
            raise self.fail
        self.controller.disposed = True


def test_overlapping_resets_run_in_turn(overlapped, factory):
    guild = FakeGuild(1)

    async def scenario():
        disposal = HeldDisposal(await overlapped.get_or_create(guild))
        first = await _started(overlapped.reset(guild))
        second = await _started(overlapped.reset(guild))
        disposal.release.set()
        await asyncio.gather(first, second)

    run(scenario())

    *replaced, last = factory.built
    _assert_registered(overlapped, guild, last)
    assert [c.disposed for c in replaced] == [True, True]


def test_a_registration_during_a_reset_returns_the_resets_controller(
    overlapped, factory
):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        disposal = HeldDisposal(old)
        reset = await _started(overlapped.reset(guild))
        registration = await _started(overlapped.get_or_create(guild))
        disposal.release.set()
        return old, await reset, await registration

    old, rebuilt, returned = run(scenario())

    assert returned is rebuilt
    assert factory.built == [old, rebuilt]
    _assert_registered(overlapped, guild, rebuilt)


def test_a_held_reset_does_not_delay_another_guilds_registration(overlapped):
    guild, other = FakeGuild(1), FakeGuild(2)

    async def scenario():
        disposal = HeldDisposal(await overlapped.get_or_create(guild))
        reset = await _started(overlapped.reset(guild))
        controller = await overlapped.get_or_create(other)
        assert not reset.done()
        disposal.release.set()
        await reset
        return controller

    controller = run(scenario())

    _assert_registered(overlapped, other, controller)


def _assert_nothing_left(sessions, guild, factory):
    assert sessions.controller(guild) is None
    assert sessions.panel(guild) is None
    assert sessions.settings(guild) is None
    assert all(controller.disposed for controller in factory.built)


def test_a_discard_during_a_reset_leaves_nothing(overlapped, factory):
    guild = FakeGuild(1)

    async def scenario():
        disposal = HeldDisposal(await overlapped.get_or_create(guild))
        reset = await _started(overlapped.reset(guild))
        discard = await _started(overlapped.discard(guild))
        disposal.release.set()
        await asyncio.gather(reset, discard)

    run(scenario())

    _assert_nothing_left(overlapped, guild, factory)


def test_a_discard_during_a_first_registration_leaves_nothing(
    overlapped, factory, loader
):
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        registration = await _started(overlapped.get_or_create(guild))
        discard = await _started(overlapped.discard(guild))
        loader.release.set()
        await asyncio.gather(registration, discard)

    run(scenario())

    _assert_nothing_left(overlapped, guild, factory)


@pytest.mark.parametrize("operation", ["get_or_create", "reset"])
def test_an_operation_during_a_discard_starts_afresh(
    overlapped, factory, loader, operation
):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        old_settings = overlapped.settings(guild)
        disposal = HeldDisposal(old)
        discard = await _started(overlapped.discard(guild))
        rebuild = await _started(getattr(overlapped, operation)(guild))
        disposal.release.set()
        await discard
        return old, old_settings, disposal, await rebuild

    old, old_settings, disposal, rebuilt = run(scenario())

    assert factory.built == [old, rebuilt]
    _assert_registered(overlapped, guild, rebuilt)
    assert disposal.calls == 1
    assert old.disposed
    assert loader.calls == 2
    assert overlapped.settings(guild) is not None
    assert overlapped.settings(guild) is not old_settings


# An operation that fails or is cancelled lets the one waiting behind it
# run. The waiter is queued before the first ends: a later call would get
# a new lock.


async def _waiting(operation):
    """The operation as a task that is waiting for another one"""
    task = await _started(operation)
    assert not task.done()
    return task


async def _cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class FailingOnceFactory(Factory):
    """A Factory whose `fail` lasts for one build."""

    def __call__(self, guild, panel):
        try:
            return super().__call__(guild, panel)
        finally:
            self.fail = False


def test_a_waiter_runs_after_a_reset_whose_build_fails(loader):
    factory = FailingOnceFactory()
    sessions = GuildSessions(PanelFactory(), factory, loader)
    guild = FakeGuild(1)

    async def scenario():
        old = await sessions.get_or_create(guild)
        settings = sessions.settings(guild)
        disposal = HeldDisposal(old)
        reset = await _started(sessions.reset(guild))
        waiter = await _waiting(sessions.get_or_create(guild))
        factory.fail = True
        disposal.release.set()
        with pytest.raises(RuntimeError, match="factory failed"):
            await reset
        return old, settings, await waiter

    old, settings, controller = run(scenario())

    assert old.disposed
    _assert_registered(sessions, guild, controller)
    assert sessions.settings(guild) is settings


def test_a_waiter_runs_after_a_registration_whose_build_fails(loader):
    factory = FailingOnceFactory()
    sessions = GuildSessions(PanelFactory(), factory, loader)
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        first = await _started(sessions.get_or_create(guild))
        waiter = await _waiting(sessions.get_or_create(guild))
        factory.fail = True
        loader.release.set()
        with pytest.raises(RuntimeError, match="factory failed"):
            await first
        return await waiter

    controller = run(scenario())

    _assert_registered(sessions, guild, controller)
    # the failed build left the guild its settings
    assert loader.calls == 1


def test_a_waiter_runs_after_a_registration_whose_load_fails(factory):
    loader = CountingLoader(failures=1)
    sessions = GuildSessions(PanelFactory(), factory, loader)
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        first = await _started(sessions.get_or_create(guild))
        waiter = await _waiting(sessions.get_or_create(guild))
        loader.release.set()
        with pytest.raises(RuntimeError, match="load failed"):
            await first
        return await waiter

    controller = run(scenario())

    assert factory.built == [controller]
    _assert_registered(sessions, guild, controller)


def test_a_waiter_runs_after_a_discard_whose_disposal_raises(overlapped):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        settings = overlapped.settings(guild)
        disposal = HeldDisposal(old, fail=RuntimeError("dispose failed"))
        discard = await _started(overlapped.discard(guild))
        waiter = await _waiting(overlapped.get_or_create(guild))
        disposal.release.set()
        with pytest.raises(RuntimeError, match="dispose failed"):
            await discard
        return old, settings, await waiter

    old, settings, controller = run(scenario())

    assert controller is not old
    _assert_registered(overlapped, guild, controller)
    assert overlapped.settings(guild) is not settings


def test_a_waiter_runs_after_a_discard_cancelled_in_its_disposal(overlapped):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        settings = overlapped.settings(guild)
        HeldDisposal(old)
        discard = await _started(overlapped.discard(guild))
        waiter = await _waiting(overlapped.get_or_create(guild))
        await _cancel(discard)
        return old, settings, await waiter

    old, settings, controller = run(scenario())

    assert controller is not old
    _assert_registered(overlapped, guild, controller)
    assert overlapped.settings(guild) is not settings


def test_a_waiter_runs_after_a_reset_cancelled_in_its_disposal(
    overlapped, factory
):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        settings = overlapped.settings(guild)
        HeldDisposal(old)
        reset = await _started(overlapped.reset(guild))
        waiter = await _waiting(overlapped.get_or_create(guild))
        await _cancel(reset)
        return old, settings, await waiter

    old, settings, controller = run(scenario())

    assert factory.built == [old, controller]
    _assert_registered(overlapped, guild, controller)
    assert overlapped.settings(guild) is settings


def test_a_waiter_runs_after_a_registration_cancelled_in_its_load(
    overlapped, factory, loader
):
    guild = FakeGuild(1)

    async def scenario():
        loader.release = asyncio.Event()
        first = await _started(overlapped.get_or_create(guild))
        waiter = await _waiting(overlapped.get_or_create(guild))
        await _cancel(first)
        loader.release.set()
        return await waiter

    controller = run(scenario())

    assert factory.built == [controller]
    _assert_registered(overlapped, guild, controller)


def test_a_discard_cancelled_while_it_waits_changes_nothing(
    overlapped, factory
):
    guild = FakeGuild(1)

    async def scenario():
        old = await overlapped.get_or_create(guild)
        settings = overlapped.settings(guild)
        disposal = HeldDisposal(old)
        reset = await _started(overlapped.reset(guild))
        discard = await _waiting(overlapped.discard(guild))
        waiter = await _waiting(overlapped.get_or_create(guild))
        await _cancel(discard)
        disposal.release.set()
        return old, settings, await reset, await waiter

    old, settings, rebuilt, returned = run(scenario())

    assert returned is rebuilt
    assert factory.built == [old, rebuilt]
    _assert_registered(overlapped, guild, rebuilt)
    assert overlapped.settings(guild) is settings


FIRST_CHANNEL = SimpleNamespace(id=10)
SECOND_CHANNEL = SimpleNamespace(id=20)


class TwoChannelGuild(FakeGuild):
    """A guild the bot can auto-join: it has two voice channels."""

    def __init__(self, guild_id=1):
        super().__init__(guild_id)
        self.voice_channels = [FIRST_CHANNEL, SECOND_CHANNEL]

    def get_channel(self, channel_id):
        for channel in self.voice_channels:
            if channel.id == channel_id:
                return channel
        return None


async def load_auto_join_settings(guilds):
    """Settings with the voice timeout off, so an auto-join is allowed."""
    loaded = await load_settings(guilds)
    for settings in loaded.values():
        settings.vc_timeout = False
    return loaded


@pytest.fixture
def joining_sessions(factory, monkeypatch):
    """A registry whose guilds are allowed an auto-join."""
    monkeypatch.setattr(config, "GLOBAL_DISABLE_AUTOJOIN_VC", False)
    return GuildSessions(
        lambda guild: FakePanel(), factory, load_auto_join_settings
    )


def test_a_registration_returns_its_controller_without_joining(
    joining_sessions, factory
):
    controller = run(joining_sessions.get_or_create(TwoChannelGuild()))

    assert factory.built == [controller]
    assert controller.joins == []


@pytest.mark.parametrize(
    "start_channel, joined",
    [(None, FIRST_CHANNEL), ("20", SECOND_CHANNEL), ("99", FIRST_CHANNEL)],
    ids=["not set", "set", "no longer exists"],
)
def test_the_owed_auto_join_goes_into_the_start_channel_once(
    joining_sessions, start_channel, joined
):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        settings = joining_sessions.settings(guild)
        settings.start_voice_channel = start_channel
        await joining_sessions.auto_join(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == [joined]


def test_a_registration_that_finds_a_controller_owes_no_auto_join(
    joining_sessions,
):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        await joining_sessions.auto_join(guild)
        await joining_sessions.get_or_create(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == [FIRST_CHANNEL]


def test_an_auto_join_in_flight_is_not_made_again(joining_sessions):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        controller.on_join = hold = Hold()
        joining = asyncio.ensure_future(joining_sessions.auto_join(guild))
        await hold.entered.wait()
        await joining_sessions.auto_join(guild)
        hold.release.set()
        await joining
        return controller

    assert run(scenario()).joins == [FIRST_CHANNEL]


def test_no_auto_join_with_the_voice_timeout_on(sessions):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await sessions.get_or_create(guild)
        await sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []


def test_no_auto_join_when_disabled_for_the_whole_bot(
    joining_sessions, monkeypatch
):
    monkeypatch.setattr(config, "GLOBAL_DISABLE_AUTOJOIN_VC", True)
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []


def test_no_auto_join_for_a_guild_never_registered(joining_sessions, factory):
    guild = TwoChannelGuild()

    run(joining_sessions.auto_join(guild))

    assert factory.built == []
    assert joining_sessions.controller(guild) is None


def test_no_auto_join_for_a_guild_already_in_voice(joining_sessions):
    """It never moves a bot in voice, and is used up all the same: the
    voice client going away brings no later join."""
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        guild.voice_client = object()
        await joining_sessions.auto_join(guild)
        guild.voice_client = None
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []


def test_no_auto_join_for_a_discarded_guild(joining_sessions):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        await joining_sessions.discard(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []


def test_no_auto_join_while_a_discard_disposes_of_the_controller(
    joining_sessions,
):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        controller.dispose = hold = Hold()
        discarding = asyncio.ensure_future(joining_sessions.discard(guild))
        await hold.entered.wait()
        await joining_sessions.auto_join(guild)
        hold.release.set()
        await discarding
        return controller

    assert run(scenario()).joins == []


def test_a_discard_whose_dispose_raises_drops_the_owed_auto_join(
    joining_sessions,
):
    guild = TwoChannelGuild()

    async def scenario():
        old = await joining_sessions.get_or_create(guild)
        old.dispose = _failing_dispose
        with pytest.raises(RuntimeError, match="dispose failed"):
            await joining_sessions.discard(guild)
        new = await joining_sessions.reset(guild)
        await joining_sessions.auto_join(guild)
        return old, new

    old, new = run(scenario())

    assert old.joins == []
    assert new.joins == []


def test_an_auto_join_during_a_reset_is_used_up_without_a_join(
    joining_sessions,
):
    guild = TwoChannelGuild()

    async def scenario():
        old = await joining_sessions.get_or_create(guild)
        old.dispose = hold = Hold()
        resetting = asyncio.ensure_future(joining_sessions.reset(guild))
        await hold.entered.wait()
        await joining_sessions.auto_join(guild)
        hold.release.set()
        new = await resetting
        await joining_sessions.auto_join(guild)
        return old, new

    old, new = run(scenario())

    assert old.joins == []
    assert new.joins == []


def test_a_failed_auto_join_is_printed_and_not_retried(
    joining_sessions, capsys
):
    guild = TwoChannelGuild()

    async def refuse():
        raise RuntimeError("no route to voice")

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        controller.on_join = refuse
        await joining_sessions.auto_join(guild)
        await joining_sessions.auto_join(guild)
        return controller

    controller = run(scenario())

    assert controller.joins == [FIRST_CHANNEL]
    _assert_registered(joining_sessions, guild, controller)
    assert (
        "Couldn't autojoin VC at guild 1: no route to voice"
        in capsys.readouterr().err
    )


def test_an_auto_join_without_a_voice_channel_is_printed(
    joining_sessions, capsys
):
    guild = FakeGuild(1)

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []
    assert "Couldn't autojoin VC at guild 1:" in capsys.readouterr().err


def test_a_reset_after_the_auto_join_owes_none(joining_sessions):
    guild = TwoChannelGuild()

    async def scenario():
        old = await joining_sessions.get_or_create(guild)
        await joining_sessions.auto_join(guild)
        new = await joining_sessions.reset(guild)
        await joining_sessions.auto_join(guild)
        return old, new

    old, new = run(scenario())

    assert old.joins == [FIRST_CHANNEL]
    assert new.joins == []


def test_a_reset_leaves_the_owed_auto_join_to_its_controller(
    joining_sessions,
):
    guild = TwoChannelGuild()

    async def scenario():
        old = await joining_sessions.get_or_create(guild)
        new = await joining_sessions.reset(guild)
        await joining_sessions.auto_join(guild)
        return old, new

    old, new = run(scenario())

    assert old.joins == []
    assert new.joins == [FIRST_CHANNEL]


def test_a_registration_whose_build_fails_owes_no_auto_join(
    joining_sessions, factory
):
    guild = TwoChannelGuild()

    async def scenario():
        factory.fail = True
        with pytest.raises(RuntimeError, match="factory failed"):
            await joining_sessions.get_or_create(guild)
        factory.fail = False
        controller = await joining_sessions.reset(guild)
        await joining_sessions.auto_join(guild)
        return controller

    assert run(scenario()).joins == []


@pytest.fixture
def held_joining_sessions(factory, monkeypatch):
    """Such a registry, and the Hold its settings loads wait on."""
    monkeypatch.setattr(config, "GLOBAL_DISABLE_AUTOJOIN_VC", False)
    loading = Hold()

    async def held_loader(guilds):
        await loading()
        return await load_auto_join_settings(guilds)

    return GuildSessions(PanelFactory(), factory, held_loader), loading


def test_overlapping_registrations_auto_join_once(held_joining_sessions):
    sessions, loading = held_joining_sessions
    guild = TwoChannelGuild()

    async def register_and_join():
        controller = await sessions.get_or_create(guild)
        await sessions.auto_join(guild)
        return controller

    async def scenario():
        first = await _started(register_and_join())
        second = await _waiting(register_and_join())
        loading.release.set()
        return await asyncio.gather(first, second)

    first, second = run(scenario())

    assert first is second
    assert first.joins == [FIRST_CHANNEL]


@pytest.mark.parametrize("operation", ["reset", "discard"])
def test_a_pending_auto_join_holds_nothing_up(joining_sessions, operation):
    guild = TwoChannelGuild()

    async def scenario():
        controller = await joining_sessions.get_or_create(guild)
        controller.on_join = hold = Hold()
        joining = asyncio.ensure_future(joining_sessions.auto_join(guild))
        await hold.entered.wait()

        await getattr(joining_sessions, operation)(guild)

        assert not joining.done()
        hold.release.set()
        await joining
        return controller

    joined = run(scenario())

    assert joined.disposed
    assert joining_sessions.controller(guild) is not joined


def test_a_discard_during_a_first_registration_drops_its_auto_join(
    held_joining_sessions,
):
    """The registration the discard waited for owes an auto-join only
    once it has built: the discard drops that one too."""
    sessions, loading = held_joining_sessions
    guild = TwoChannelGuild()

    async def scenario():
        registration = await _started(sessions.get_or_create(guild))
        discard = await _waiting(sessions.discard(guild))
        loading.release.set()
        await asyncio.gather(registration, discard)
        rebuilt = await sessions.reset(guild)
        await sessions.auto_join(guild)
        return rebuilt

    assert run(scenario()).joins == []
