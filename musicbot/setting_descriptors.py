import re
from dataclasses import dataclass
from enum import StrEnum
from inspect import isawaitable
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Union,
)

import discord
from discord import (
    Emoji,
    TextChannel,
    VoiceChannel,
    Thread,
    Role,
    Forbidden,
    HTTPException,
    utils,
)
import sqlalchemy
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from config import config
from musicbot.keyed_locks import KeyedLocks
from musicbot.settings import GuildSettings

# avoiding circular import
if TYPE_CHECKING:
    from musicbot.bot import MusicBot, Context


ConversionErrorText = StrEnum(
    "ConversionErrorText", config.get_dict("ConversionError")
)
SettingsEmbed = StrEnum("SettingsEmbed", config.get_dict("SettingsEmbed"))


class ConversionError(Exception):
    pass


async def convert_emoji(ctx: "Context", value: str) -> str:
    if not config.ENABLE_BUTTON_PLUGIN:
        raise ConversionError(ConversionErrorText.BUTTON_DISABLED)

    ids = re.findall(r"\d{15,20}", value)
    emoji = (
        (utils.get(ctx.bot.emojis, id=int(ids[-1])) if ids else None)
        or utils.get(ctx.guild.emojis, name=value)
        or value
    )

    msg = await ctx.send(config.SETTINGS_EMOJI_CHECK_MSG)
    if isinstance(msg, discord.Interaction):
        msg = await msg.original_response()
    try:
        await msg.add_reaction(emoji)
    except Forbidden as e:
        raise ConversionError(ConversionErrorText.NO_REACTION_PERMS) from e
    except HTTPException as e:
        if e.code == 10014:  # Unknown Emoji
            raise ConversionError(ConversionErrorText.INVALID_EMOJI) from e
        raise

    if isinstance(emoji, discord.Emoji):
        emoji = str(emoji.id)
    return emoji


def convert_object(ctx: "Context", value: discord.Object) -> str:
    return str(value.id)


def convert_bool(ctx: "Context", value: bool) -> bool:
    return value


def convert_volume(ctx: "Context", value: int) -> int:
    if value > 100 or value < 0:
        raise ConversionError(ConversionErrorText.INVALID_VOLUME)
    return value


def get_emoji(bot: "MusicBot", string: str) -> Optional[Union[str, Emoji]]:
    if string.isdecimal():
        return utils.get(bot.emojis, id=int(string))
    return string


def _name_or_none(found) -> Optional[str]:
    return found.name if found else None


def _resolve_channel_or_thread(ctx: "Context", stored: str) -> Optional[str]:
    return _name_or_none(ctx.guild.get_channel_or_thread(int(stored)))


def _resolve_channel(ctx: "Context", stored: str) -> Optional[str]:
    return _name_or_none(ctx.guild.get_channel(int(stored)))


def _resolve_role(ctx: "Context", stored: str) -> Optional[str]:
    return _name_or_none(ctx.guild.get_role(int(stored)))


def _resolve_emoji(ctx: "Context", stored: str):
    return get_emoji(ctx.bot, stored)


def _resolve_raw(ctx: "Context", stored: Any):
    return stored


def _confirm_mention(value: Any) -> str:
    return value.mention


def _confirm_name(value: Any) -> str:
    return value.name


def _confirm_raw(value: Any) -> Any:
    return value


def _vc_timeout_gate() -> Optional[str]:
    if config.ALLOW_VC_TIMEOUT_EDIT:
        return None
    return config.VC_TIMEOUT_EDIT_DISABLED


@dataclass(frozen=True)
class SettingDescriptor:
    """Everything about one guild setting except its database column.

    The column stays hand-written on GuildSettings: Alembic
    autogeneration diffs against it, so it must not be generated.
    """

    name: str
    # the value a new guild starts with
    default: Any
    # the Discord type of the subcommand's parameter
    param_type: Any
    # the subcommand's parameter name
    param_name: str
    # Discord value -> stored value; may be async and may raise
    # ConversionError
    converter: Callable[["Context", Any], Any]
    # (ctx, stored value) -> what the stored value refers to now,
    # or None when it no longer resolves
    resolve: Callable[["Context", Any], Any] = _resolve_raw
    # shown instead when resolve returns None
    invalid: Optional[str] = None
    # Discord value -> how the success confirmation shows it
    confirm: Callable[[Any], Any] = _confirm_raw
    # returns the refusal message while the setting may not be
    # edited, None otherwise
    edit_gate: Optional[Callable[[], Optional[str]]] = None

    def show(self, ctx: "Context", stored: Any) -> Any:
        "The settings embed's value for this setting"
        if stored is None:
            return SettingsEmbed.FIELD_EMPTY
        shown = self.resolve(ctx, stored)
        return self.invalid if shown is None else shown


SETTINGS: Dict[str, SettingDescriptor] = {
    d.name: d
    for d in (
        SettingDescriptor(
            name="command_channel",
            default=None,
            param_type=Union[Thread, VoiceChannel, TextChannel],
            param_name="channel",
            converter=convert_object,
            resolve=_resolve_channel_or_thread,
            invalid=SettingsEmbed.INVALID_CHANNEL,
            confirm=_confirm_mention,
        ),
        SettingDescriptor(
            name="start_voice_channel",
            default=None,
            param_type=VoiceChannel,
            param_name="channel",
            converter=convert_object,
            resolve=_resolve_channel,
            invalid=SettingsEmbed.INVALID_VOICE_CHANNEL,
            confirm=_confirm_mention,
        ),
        SettingDescriptor(
            name="dj_role",
            default=None,
            param_type=Role,
            param_name="role",
            converter=convert_object,
            resolve=_resolve_role,
            invalid=SettingsEmbed.INVALID_ROLE,
            confirm=_confirm_name,
        ),
        SettingDescriptor(
            name="user_must_be_in_vc",
            default=True,
            param_type=bool,
            param_name="value",
            converter=convert_bool,
        ),
        SettingDescriptor(
            name="button_emote",
            default=None,
            param_type=str,
            param_name="emoji",
            converter=convert_emoji,
            resolve=_resolve_emoji,
            invalid=SettingsEmbed.INVALID_EMOJI,
        ),
        SettingDescriptor(
            name="default_volume",
            default=100,
            param_type=int,
            param_name="value",
            converter=convert_volume,
        ),
        SettingDescriptor(
            name="vc_timeout",
            default=config.VC_TIMEOUT_DEFAULT,
            param_type=bool,
            param_name="value",
            converter=convert_bool,
            edit_gate=_vc_timeout_gate,
        ),
        SettingDescriptor(
            name="announce_songs",
            default=False,
            param_type=bool,
            param_name="value",
            converter=convert_bool,
        ),
    )
}


def default_settings() -> Dict[str, Any]:
    "A fresh copy of every setting's default, keyed by setting name"
    return {name: d.default for name, d in SETTINGS.items()}


_setting_locks = KeyedLocks()


async def load_many(
    bot: "MusicBot", guilds: List[discord.Guild]
) -> Dict[discord.Guild, GuildSettings]:
    """Load list of objects from database
    Creates new ones when not found
    Returns dict with guilds as keys and their settings as values"""
    ids = [str(g.id) for g in guilds]

    async def select_all(session):
        return (
            (
                await session.execute(
                    select(GuildSettings).where(
                        GuildSettings.guild_id.in_(ids)
                    )
                )
            )
            .scalars()
            .fetchall()
        )

    async with bot.DbSession() as session:
        found = {s.guild_id for s in await select_all(session)}
        missing = [i for i in dict.fromkeys(ids) if i not in found]
        for attempt in (1, 2):
            if not missing:
                break
            for new_id in missing:
                session.add(
                    GuildSettings(guild_id=new_id, **default_settings())
                )
            try:
                await session.commit()
                break
            except IntegrityError:
                # Another loader created some of these rows between
                # our select and insert.
                await session.rollback()
                if attempt == 2:
                    raise
                found = {s.guild_id for s in await select_all(session)}
                missing = [i for i in missing if i not in found]
        by_id = {s.guild_id: s for s in await select_all(session)}
    return {g: by_id[str(g.id)] for g in guilds}


def format_settings(sett: GuildSettings, ctx: "Context"):
    embed = discord.Embed(
        title=SettingsEmbed.TITLE,
        description=ctx.guild.name,
        color=config.EMBED_COLOR,
    )

    if ctx.guild.icon:
        embed.set_thumbnail(url=ctx.guild.icon.url)
    embed.set_footer(text=SettingsEmbed.FOOTER)

    for name, descriptor in SETTINGS.items():
        embed.add_field(
            name=name,
            value=descriptor.show(ctx, getattr(sett, name)),
            inline=False,
        )

    return embed


async def _store_setting(
    sett: GuildSettings,
    descriptor: SettingDescriptor,
    ctx: "Context",
    value: Any,
) -> bool:
    "Stores the resolved value; False for a failed database write"
    setting = descriptor.name
    async with _setting_locks(sett.guild_id):
        try:
            async with ctx.bot.DbSession() as session:
                result = await session.execute(
                    sqlalchemy.update(GuildSettings)
                    .where(GuildSettings.guild_id == sett.guild_id)
                    .values({setting: value})
                )
                if result.rowcount != 1:
                    return False
                await session.commit()
        except SQLAlchemyError:
            return False
        setattr(sett, setting, value)
    return True


async def update_setting(
    sett: GuildSettings,
    descriptor: SettingDescriptor,
    value: Any,
    ctx: "Context",
) -> bool:
    value = descriptor.converter(ctx, value)
    if isawaitable(value):
        value = await value
    return await _store_setting(sett, descriptor, ctx, value)


async def reset_setting(
    sett: GuildSettings, descriptor: SettingDescriptor, ctx: "Context"
) -> bool:
    "Stores the setting's descriptor default, bypassing its converter"
    return await _store_setting(sett, descriptor, ctx, descriptor.default)
