"""An in-memory database with the real schema, for tests.

Shared by the saved-playlists, guild whitelist, guild settings and
AudioController tests, so the StaticPool detail lives in one place. It
also holds the real-`MusicBot` harness (`run_musicbot`, `MusicBotRun`)
that the `on_ready` and whitelist-admission tests share.
"""

import asyncio
import contextlib
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@contextlib.asynccontextmanager
async def in_memory_db(settings) -> AsyncIterator[sessionmaker]:
    """Yields an AsyncSession sessionmaker over a fresh in-memory sqlite
    database migrated by `settings.run_migrations`; disposes it on
    exit. StaticPool keeps the single connection the in-memory database
    lives in alive across sessions."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(settings.run_migrations)
        yield sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    finally:
        await engine.dispose()


async def seed_whitelist(factory, *ids):
    """Commit a `WhitelistedGuild` row for each id."""
    from musicbot.settings import WhitelistedGuild

    async with factory() as session:
        for guild_id in ids:
            session.add(WhitelistedGuild(guild_id=str(guild_id)))
        await session.commit()


async def seed_settings(factory, *ids):
    """Commit a default `GuildSettings` row for each id."""
    from musicbot.settings import GuildSettings, default_settings

    async with factory() as session:
        for guild_id in ids:
            session.add(
                GuildSettings(guild_id=str(guild_id), **default_settings())
            )
        await session.commit()


def with_db(test):
    """Run `test(factory)` in one event loop against a fresh in-memory
    database and return its result."""
    from helpers import run
    from musicbot import settings

    async def main():
        async with in_memory_db(settings) as factory:
            return await test(factory)

    return run(main())


class FailingSessionFactory:
    """Wraps a real sessionmaker; the named session method (`"commit"`
    or `"flush"`) of every session it makes raises `error` (an exception
    instance, or a zero-argument callable making one) while `failing` is
    true, otherwise runs for real. Counts the attempts in `attempts`."""

    def __init__(self, inner, method, error):
        self._inner = inner
        self._method = method
        self._error = error
        self.failing = True
        self.attempts = 0

    def __call__(self):
        session = self._inner()
        real = getattr(session, self._method)

        async def fail_or_run(*args, **kwargs):
            self.attempts += 1
            if self.failing:
                raise self._error() if callable(self._error) else self._error
            return await real(*args, **kwargs)

        setattr(session, self._method, fail_or_run)
        return session


class MusicBotRun:
    """What `run_musicbot` saw: the ids `register` was called with, the
    ids the join step was asked for, the panel-refresh starts, and
    whether `absolutely_ready` is done."""

    def __init__(self):
        self.registered = []
        self.auto_joined = []
        self.started = []
        self.ready = False


def run_musicbot(
    monkeypatch,
    listed=(),
    guilds=None,
    scenario=None,
    fail_register=(),
    fail_settings=False,
    on_auto_join=None,
    real_registration=False,
):
    """Build a real `MusicBot` over an in-memory database whitelisting the
    ids in `listed`, and run `await scenario(bot)` (default
    `bot.on_ready()`). `guilds`, when given, is patched onto
    `MusicBot.guilds`. `register` is recorded and raises for an id in
    `fail_register`; `sessions.load_settings` raises when `fail_settings`.
    With `real_registration` both are left real, and neither switch applies.
    The join step, `sessions.auto_join`, is recorded and then awaits
    `on_auto_join(guild)`, when given, which may wait or raise.
    The panel-refresh loop reads as not running and its `start` is
    recorded. Returns a `MusicBotRun`."""
    from discord_fakes import real_music_bot
    from musicbot.bot import MusicBot

    if guilds is not None:
        monkeypatch.setattr(MusicBot, "guilds", property(lambda self: guilds))
    out = MusicBotRun()

    async def go(factory):
        await seed_whitelist(factory, *listed)
        bot = real_music_bot()
        bot.DbSession = factory
        bot.absolutely_ready = asyncio.get_running_loop().create_future()

        async def register(guild):
            if guild.id in fail_register:
                raise RuntimeError("db down")
            out.registered.append(guild.id)

        async def load_settings(guilds):
            if fail_settings:
                raise RuntimeError("settings down")

        async def auto_join(guild):
            out.auto_joined.append(guild.id)
            if on_auto_join is not None:
                await on_auto_join(guild)

        if not real_registration:
            monkeypatch.setattr(bot, "register", register)
            monkeypatch.setattr(bot.sessions, "load_settings", load_settings)
        monkeypatch.setattr(bot.sessions, "auto_join", auto_join)
        panels = type(bot.refresh_panels)
        monkeypatch.setattr(panels, "is_running", lambda self: False)
        monkeypatch.setattr(
            panels, "start", lambda self: out.started.append(True)
        )
        await (scenario or (lambda b: b.on_ready()))(bot)
        out.ready = bot.absolutely_ready.done()

    with_db(go)
    return out
