"""The bot's help lists every command that is not hidden, whatever the
member's voice state, the bot's playback state, the channel or the DJ
role, and never runs admission. Every command's slash description fits
Discord's limit."""

import pytest

from musicbot.admission import RequestKind, owner_check
from discord_fakes import real_music_bot, situation
from helpers import run

EXTENSIONS = [
    "musicbot.commands.music",
    "musicbot.commands.general",
    "musicbot.commands.developer",
    "musicbot.commands.library",
]

DJ_ROLE = 12345

# Discord refuses a longer one when the command tree is synced
SLASH_DESCRIPTION_LIMIT = 100

ADMISSION_REFUSED_COMMANDS = {
    "play",
    "playnext",
    "search",
    "loop",
    "shuffle",
    "queue",
    "move",
    "remove",
    "skip",
    "restore",
    "prev",
    "songinfo",
    "playlist load",
}

PLAY_USAGE = (
    "d!p [link/video title/keywords/playlist/soundcloud link/spotify link"
    "/bandcamp link/twitter link]"
)
PLAY_HELP = "Play a supported link or search on youtube"
PLAYNEXT_USAGE = "d!pn [link/video title/keywords]"
PLAYNEXT_HELP = (
    "Play a supported link or search result right after the current song"
)
PLAYNEXT_PLAYLIST_HELP = (
    "A playlist of more than one track is added to the end of the queue"
    " instead."
)


@pytest.fixture(scope="module")
def bot():
    built = real_music_bot()

    async def load():
        for extension in EXTENSIONS:
            await built.load_extension(extension)

    run(load())
    return built


def refusing_context(bot):
    """A context admission refuses: author not in voice, bot idle with no
    voice client, another channel than the command channel, and a DJ role
    the author does not hold."""
    guild, ctx = situation(
        RequestKind.JOINING_COMMAND,
        bot=None,
        author=None,
        wrong_channel=True,
        dj_role=DJ_ROLE,
    )
    ctx.bot.can_run = bot.can_run
    ctx.bot.get_command = bot.get_command
    return ctx


def help_for(bot, ctx):
    "The bot's help command as it runs: a copy with the context set"
    help_command = bot.help_command.copy()
    help_command.context = ctx
    return help_command


def rendered_help(bot, command=None):
    "The text `d!help <command>` sends, or `d!help` with no command"
    ctx = refusing_context(bot)
    ctx.bot = bot
    ctx.command = None
    ctx.clean_prefix = "d!"
    sent = []

    async def send(content=None, **kwargs):
        sent.append(content)

    ctx.send = send
    help_command = help_for(bot, ctx)
    if command is None:
        run(help_command.send_bot_help(help_command.get_bot_mapping()))
    else:
        run(help_command.send_command_help(command))
    return "\n".join(sent)


def short_line(command_list, name):
    "The help line the `d!help` command list shows next to a command"
    lines = [line.split(maxsplit=1) for line in command_list.splitlines()]
    [text] = [line[1] for line in lines if len(line) == 2 and line[0] == name]
    return text


def listed(bot, ctx, candidates):
    help_command = help_for(bot, ctx)
    return {
        c.qualified_name
        for c in run(help_command.filter_commands(candidates, sort=True))
    }


def non_hidden(group):
    return {c.qualified_name for c in group.commands if not c.hidden}


def test_help_lists_commands_admission_would_refuse(bot):
    ctx = refusing_context(bot)
    music = bot.get_cog("Music")
    playlist = bot.get_command("playlist")
    shown = listed(bot, ctx, music.get_commands())
    shown |= listed(bot, ctx, playlist.commands)
    assert ADMISSION_REFUSED_COMMANDS <= shown


@pytest.mark.parametrize("name", ["playlist", "setting"])
def test_group_help_lists_every_non_hidden_subcommand(bot, name):
    group = bot.get_command(name)
    shown = listed(bot, refusing_context(bot), group.commands)
    assert shown == non_hidden(group) != set()


def test_help_leaves_no_admission_state_on_the_context(bot):
    ctx = refusing_context(bot)
    listed(bot, ctx, bot.get_cog("Music").get_commands())
    assert not hasattr(ctx, "admitted")
    assert not hasattr(ctx, "audiocontroller")


def test_help_for_a_hidden_owner_command_still_renders(bot):
    command = bot.get_command("guild_whitelist add")
    assert command.hidden
    text = rendered_help(bot, command)
    assert "d!add" in text
    assert "Arguments" in text


def test_command_list_tells_playnext_from_play(bot):
    command_list = rendered_help(bot)
    assert short_line(command_list, "playnext") == PLAYNEXT_HELP
    assert short_line(command_list, "play") == PLAY_HELP
    assert PLAYNEXT_PLAYLIST_HELP not in command_list


def test_playnext_help_describes_playnext(bot):
    lines = rendered_help(bot, bot.get_command("playnext")).splitlines()
    assert PLAYNEXT_USAGE in lines
    assert PLAYNEXT_HELP in lines
    assert PLAYNEXT_PLAYLIST_HELP in lines
    assert PLAY_USAGE not in lines


def test_playnext_slash_description_is_its_usage_line(bot):
    description = bot.get_command("playnext").app_command.description
    assert description == PLAYNEXT_USAGE
    assert len(description) <= SLASH_DESCRIPTION_LIMIT


def test_play_help_is_unchanged(bot):
    play = bot.get_command("play")
    assert play.description == PLAY_USAGE
    assert play.help == PLAY_HELP


def test_every_owner_only_command_is_hidden(bot):
    unhidden = [
        c.qualified_name
        for c in bot.walk_commands()
        if owner_check in c.checks and not c.hidden
    ]
    assert unhidden == []


def test_every_slash_description_fits_discords_limit(bot):
    commands = list(bot.tree.walk_commands())
    assert "move" in {c.qualified_name for c in commands}
    assert any(c.parent is not None for c in commands)
    too_long = {
        c.qualified_name: len(c.description)
        for c in commands
        if len(c.description) > SLASH_DESCRIPTION_LIMIT
    }
    assert not too_long, f"over {SLASH_DESCRIPTION_LIMIT}: {too_long}"
