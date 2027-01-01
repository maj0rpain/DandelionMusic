from __future__ import annotations
import asyncio
import discord
from typing import TYPE_CHECKING

from discord.ext.commands import CommandError, NotOwner

from config import config

# avoiding circular import
if TYPE_CHECKING:
    from musicbot.bot import Context
    from musicbot.settings import GuildSettings
    from musicbot.audiocontroller import AudioController


VC_CONNECT_TIMEOUT = 10


class CheckError(CommandError):
    pass


def get_audiocontroller(ctx: Context) -> "AudioController":
    """This guild's AudioController, or a CheckError explaining that
    the bot is still starting.

    on_ready registers a controller for every guild, but that loop
    awaits a network call per guild, and only prefix commands wait for
    it to finish (process_commands awaits absolutely_ready).
    Application commands and component interactions are dispatched
    straight to the command, so they can land in that gap. Indexing
    the controllers directly turned that into a bare KeyError
    traceback with nothing sent back to the user."""
    controller = ctx.bot.sessions.controller(ctx.guild)
    if controller is None:
        raise CheckError(config.BOT_NOT_READY)
    return controller


def get_settings(ctx: Context) -> "GuildSettings":
    """This guild's GuildSettings, or a CheckError explaining that the
    bot is still starting.

    The twin of get_audiocontroller(), and needed for the same reason:
    until on_ready has loaded a guild's settings, every path that
    could find its controller missing finds its settings missing
    too. Guarding only the controller just moved the
    KeyError one line down - admission.check reads settings immediately
    after resolving the controller."""
    sett = ctx.bot.sessions.settings(ctx.guild)
    if sett is None:
        raise CheckError(config.BOT_NOT_READY)
    return sett


async def admin_or_owner(ctx: Context) -> bool:
    if ctx.channel.permissions_for(ctx.author).administrator:
        return True
    return bool(await ctx.bot.is_owner(ctx.author))


def holds_role(ctx: Context, role_id) -> bool:
    """True when the author holds the role with this id. A missing id
    (no role set) is held by nobody."""
    if not role_id:
        return False
    return int(role_id) in [r.id for r in ctx.author.roles]


async def dj_check(ctx: Context):
    """Check if the user has DJ permissions"""
    if await admin_or_owner(ctx):
        return True

    sett = get_settings(ctx)
    if sett.dj_role and not holds_role(ctx, sett.dj_role):
        raise CheckError(config.NOT_A_DJ)
    return True


async def settings_admin_check(ctx: Context):
    """Check if the user may change a guild setting: a server
    administrator or the application owner, DJs and EXTRA_OWNERS
    excluded, whether or not a DJ role is set"""
    if await admin_or_owner(ctx):
        return True
    raise CheckError(config.USER_MISSING_PERMISSIONS)


async def is_bot_owner(bot, user) -> bool:
    """Whether `user` is a bot owner: listed in EXTRA_OWNERS, or the
    application owner. EXTRA_OWNERS is checked first, so an extra owner
    costs no application-info lookup."""
    if user.id in config.EXTRA_OWNERS:
        return True
    return bool(await bot.is_owner(user))


async def owner_check(ctx: Context):
    """Check if the user is the owner of the bot"""
    if await is_bot_owner(ctx.bot, ctx.author):
        return True
    raise NotOwner("You do not own this bot.")


def joining_command(func):
    """Marks a command as a joining command (GLOSSARY.md): one that
    may bring the bot into the invoker's voice channel, or move it
    there, once its own checks on its input have passed, or later,
    when a pick from a message it sent acts in its name. A marked
    Music command joins in its body, after its input checks, through
    Music._join_voice; the hooks never join. A command that opens a view
    whose picks may later join voice must carry the marker too: a
    pick joins through
    that command's context (a library search or browse pick) or
    is admitted as RequestKind.PICK (a search pick). Opt-in: a
    command without it never joins. Place it below the command
    decorator, like a check."""
    func._joining_command = True
    return func


def check_voice_permissions(
    guild: discord.Guild, channel: discord.VoiceChannel
):
    perms = channel.permissions_for(guild.me)
    if not perms.connect or not perms.speak:
        raise CheckError(config.VOICE_PERMISSIONS_MISSING)


async def connect_to(guild: discord.Guild, channel: discord.VoiceChannel):
    """Connects the bot to `channel`, or moves it there when it is
    already in voice."""
    check_voice_permissions(guild, channel)
    bot_vc = guild.voice_client
    if bot_vc:
        await bot_vc.move_to(channel)
        # to avoid ClientException: Not connected to voice
        await asyncio.sleep(1)
    else:
        await channel.connect(reconnect=True, timeout=VC_CONNECT_TIMEOUT)
