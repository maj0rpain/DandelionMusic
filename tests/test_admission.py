"""Request admission: one table of request kind x situation.

Each row's outcome is a refusal with a message, an admission with no
join, or an admission with a connect or a move. The voice fakes are the
connect/move port.
"""

import asyncio
import sys

import discord
import pytest

from config import config
from musicbot import admission
from musicbot.admission import CheckError, RequestKind as K
from discord_fakes import (
    BOTS_ONLY,
    ADMISSION_DJ_ROLE,
    HERE,
    PEOPLE,
    command_of,
    fake_controller,
    invoke_music_hooks,
    situation,
)
from helpers import imported_roots, run

NOT_IN_VC = config.USER_NOT_IN_VC_MESSAGE
NO_PERMS = config.VOICE_PERMISSIONS_MISSING
WRONG_CH = config.WRONG_CHANNEL_MESSAGE
NOT_CONNECTED = config.NOT_CONNECTED_MESSAGE
NOT_DJ = config.NOT_A_DJ


async def check_request(ctx, kind, allow_disconnecting=False):
    return await admission.check(
        ctx,
        None if kind in admission.COMMAND_KINDS else kind,
        allow_disconnecting=allow_disconnecting,
    )


def run_admitted(ctx, kind, allow_disconnecting=False):
    """Run a request through admission: (admitted, controller)."""

    async def go():
        admitted = await check_request(ctx, kind, allow_disconnecting)
        return admitted, await admitted.enter()

    return run(go())


def run_request(ctx, kind, allow_disconnecting=False):
    return run_admitted(ctx, kind, allow_disconnecting)[1]


JOINING = [K.JOINING_COMMAND, K.PICK, K.REACTION]
EVERY = [
    K.COMMAND,
    K.JOINING_COMMAND,
    K.PLAYER_BUTTON,
    K.DJ_PLAYER_BUTTON,
    K.PICK,
    K.REACTION,
]


def rows():
    out = []
    for kind in JOINING:
        n = kind.name.lower()
        out += [
            (f"{n}: idle, author in voice connects", kind, {}, "connect"),
            (
                f"{n}: idle, author not in voice",
                kind,
                {"author": None},
                NOT_IN_VC,
            ),
            (
                f"{n}: idle, wrong channel",
                kind,
                {"wrong_channel": True},
                WRONG_CH,
            ),
            (
                f"{n}: idle, no connect permission",
                kind,
                {"perms": {"connect": False}},
                NO_PERMS,
            ),
            (
                f"{n}: idle, no speak permission",
                kind,
                {"perms": {"speak": False}},
                NO_PERMS,
            ),
            (
                f"{n}: with the author, no join",
                kind,
                {"bot": HERE, "author": "a", "perms": {"connect": False}},
                "admitted",
            ),
            (
                f"{n}: alone in a bots-only channel moves",
                kind,
                {"bot": BOTS_ONLY},
                "move",
            ),
            (
                f"{n}: bots-only channel, rule off, moves",
                kind,
                {"bot": BOTS_ONLY, "rule": False},
                "move",
            ),
            (
                f"{n}: bots-only channel, rule off, author not in voice",
                kind,
                {"bot": BOTS_ONLY, "rule": False, "author": None},
                "admitted",
            ),
            (
                f"{n}: bots-only channel, no permission on target",
                kind,
                {"bot": BOTS_ONLY, "perms": {"speak": False}},
                NO_PERMS,
            ),
            (
                f"{n}: bots-only channel, author not in voice",
                kind,
                {"bot": BOTS_ONLY, "author": None},
                NOT_IN_VC,
            ),
            (
                f"{n}: bot with others, plain member",
                kind,
                {"bot": PEOPLE},
                NOT_IN_VC,
            ),
            (
                f"{n}: bot with others, rule off",
                kind,
                {"bot": PEOPLE, "rule": False},
                "admitted",
            ),
        ]
    for kind in EVERY:
        n = kind.name.lower()
        if kind in (K.PLAYER_BUTTON, K.DJ_PLAYER_BUTTON):
            continue
        out += [
            (
                f"{n}: bot with others, author not in voice",
                kind,
                {"bot": PEOPLE, "author": None},
                NOT_IN_VC,
            )
        ]
    for kind in EVERY:
        n = kind.name.lower()
        base = {"bot": PEOPLE}
        out += [
            (
                f"{n}: bot with others, admin",
                kind,
                {**base, "role": "admin"},
                "admitted",
            ),
            (
                f"{n}: bot with others, owner",
                kind,
                {**base, "role": "owner"},
                "admitted",
            ),
            (
                f"{n}: bot with others, DJ-role holder",
                kind,
                {**base, "role": "dj", "dj_role": ADMISSION_DJ_ROLE},
                "admitted",
            ),
            (
                f"{n}: with the author, wrong channel",
                kind,
                {"bot": HERE, "author": "a", "wrong_channel": True},
                WRONG_CH,
            ),
        ]
    # a command that is not a joining one never joins
    out += [
        ("command: idle, no join", K.COMMAND, {}, "admitted"),
        (
            "command: idle, author not in voice",
            K.COMMAND,
            {"author": None},
            "admitted",
        ),
        (
            "command: idle, no permission, no join",
            K.COMMAND,
            {"perms": {"connect": False}},
            "admitted",
        ),
        (
            "command: bots-only channel, no move",
            K.COMMAND,
            {"bot": BOTS_ONLY},
            "admitted",
        ),
        (
            "command: idle, wrong channel",
            K.COMMAND,
            {"wrong_channel": True},
            WRONG_CH,
        ),
    ]
    # player buttons never join
    out += [
        (
            "player_button: bot out of voice",
            K.PLAYER_BUTTON,
            {},
            NOT_CONNECTED,
        ),
        (
            "player_button: bot with others, plain member under a DJ role",
            K.PLAYER_BUTTON,
            {"bot": PEOPLE, "dj_role": ADMISSION_DJ_ROLE},
            NOT_IN_VC,
        ),
        (
            "player_button: with the author",
            K.PLAYER_BUTTON,
            {"bot": HERE, "author": "a"},
            "admitted",
        ),
        (
            "player_button: bots-only channel, no move",
            K.PLAYER_BUTTON,
            {"bot": BOTS_ONLY},
            "admitted",
        ),
        (
            "player_button: bot with others, rule off, author outside",
            K.PLAYER_BUTTON,
            {"bot": PEOPLE, "rule": False},
            "admitted",
        ),
        (
            "player_button: wrong channel",
            K.PLAYER_BUTTON,
            {"bot": HERE, "author": "a", "wrong_channel": True},
            WRONG_CH,
        ),
    ]
    out += [
        (
            "player_button: bot out of voice, admin",
            K.PLAYER_BUTTON,
            {"role": "admin"},
            NOT_CONNECTED,
        ),
        (
            "dj_player_button: bot out of voice, admin",
            K.DJ_PLAYER_BUTTON,
            {"role": "admin"},
            NOT_CONNECTED,
        ),
        (
            "dj_player_button: DJ-role holder",
            K.DJ_PLAYER_BUTTON,
            {
                "bot": HERE,
                "author": "a",
                "dj_role": ADMISSION_DJ_ROLE,
                "role": "dj",
            },
            "admitted",
        ),
        # the kind decides, whatever the custom_id says
        (
            "dj_player_button queue: plain member under a DJ role",
            K.DJ_PLAYER_BUTTON,
            {
                "bot": HERE,
                "author": "a",
                "custom_id": "queue",
                "dj_role": ADMISSION_DJ_ROLE,
            },
            NOT_DJ,
        ),
        (
            "player_button next: plain member under a DJ role",
            K.PLAYER_BUTTON,
            {
                "bot": HERE,
                "author": "a",
                "custom_id": "next",
                "dj_role": ADMISSION_DJ_ROLE,
            },
            "admitted",
        ),
    ]
    # a non-DJ under a set DJ role who also fails an earlier check gets
    # the earlier refusal
    dj = {"dj_role": ADMISSION_DJ_ROLE}
    out += [
        (
            "dj_player_button: bot out of voice",
            K.DJ_PLAYER_BUTTON,
            {},
            NOT_CONNECTED,
        ),
        (
            "dj_player_button: wrong channel",
            K.DJ_PLAYER_BUTTON,
            {"bot": HERE, "author": "a", "wrong_channel": True},
            WRONG_CH,
        ),
        (
            "dj_player_button: rule on, author outside",
            K.DJ_PLAYER_BUTTON,
            {"bot": PEOPLE},
            NOT_IN_VC,
        ),
        (
            "dj_player_button: out of voice, non-DJ under a DJ role",
            K.DJ_PLAYER_BUTTON,
            dj,
            NOT_CONNECTED,
        ),
        (
            "dj_player_button: wrong channel, non-DJ under a DJ role",
            K.DJ_PLAYER_BUTTON,
            {"bot": HERE, "author": "a", "wrong_channel": True, **dj},
            WRONG_CH,
        ),
        (
            "dj_player_button: rule on, author outside, non-DJ under a "
            "DJ role",
            K.DJ_PLAYER_BUTTON,
            {"bot": PEOPLE, **dj},
            NOT_IN_VC,
        ),
    ]
    # a controller that is disconnecting refuses a joining request
    gone = {"disconnecting": True}
    for kind in JOINING:
        out.append(
            (
                f"{kind.name.lower()}: disconnecting, refused, no join",
                kind,
                gone,
                config.DISCONNECTING_MESSAGE,
            )
        )
    for kind in (K.COMMAND, K.PLAYER_BUTTON, K.DJ_PLAYER_BUTTON):
        out.append(
            (
                f"{kind.name.lower()}: disconnecting, admitted",
                kind,
                {**gone, "bot": HERE, "author": "a", "role": "admin"},
                "admitted",
            )
        )
    out += [
        (
            "joining_command: disconnecting, wrong channel first",
            K.JOINING_COMMAND,
            {**gone, "wrong_channel": True},
            WRONG_CH,
        ),
        (
            "joining_command: disconnecting, allowed, connects as today",
            K.JOINING_COMMAND,
            {**gone, "allow_disconnecting": True},
            "connect",
        ),
        (
            "joining_command: disconnecting, allowed, bots-only moves",
            K.JOINING_COMMAND,
            {**gone, "allow_disconnecting": True, "bot": BOTS_ONLY},
            "move",
        ),
    ]
    return out


ROWS = rows()


@pytest.mark.parametrize(
    "kind, spec, outcome",
    [r[1:] for r in ROWS],
    ids=[r[0] for r in ROWS],
)
def test_admission_table(kind, spec, outcome, no_sleep):
    spec = dict(spec)
    allow = spec.pop("allow_disconnecting", False)
    guild, ctx = situation(kind, **spec)
    if outcome in ("connect", "move", "admitted"):
        expected_join = {
            "connect": admission.Join.CONNECT,
            "move": admission.Join.MOVE,
            "admitted": admission.Join.NONE,
        }[outcome]

        admitted, controller = run_admitted(ctx, kind, allow)
        assert admitted.join is expected_join
        assert admitted.join_needed is (
            expected_join is not admission.Join.NONE
        )
        assert controller is ctx.bot.sessions.controller(guild)
        expected = {
            "connect": [("connect", "b")],
            "move": [("move", "b")],
            "admitted": [],
        }[outcome]
        assert guild.events == expected
    else:
        with pytest.raises(CheckError) as exc:
            run_request(ctx, kind, allow)
        assert str(exc.value) == outcome
        assert guild.events == []


@pytest.mark.parametrize("kind", JOINING, ids=lambda k: k.name)
def test_a_failed_connect_is_refused_and_logged(kind, capsys):
    guild, ctx = situation(kind)
    guild.fail = asyncio.TimeoutError()
    with pytest.raises(CheckError) as exc:
        run_request(ctx, kind)
    assert str(exc.value) == config.VOICE_CONNECT_FAILED
    assert "TimeoutError" in capsys.readouterr().err


@pytest.mark.parametrize("rule", [True, False])
@pytest.mark.parametrize("kind", JOINING, ids=lambda k: k.name)
def test_a_failed_move_is_refused_and_logged(kind, rule, capsys, no_sleep):
    guild, ctx = situation(kind, bot=BOTS_ONLY, rule=rule)
    guild.fail = discord.ClientException("Not connected to voice")
    with pytest.raises(CheckError) as exc:
        run_request(ctx, kind)
    assert str(exc.value) == config.VOICE_CONNECT_FAILED
    assert guild.events == [("move", "b")]
    assert "Not connected to voice" in capsys.readouterr().err
    assert guild.voice_client.channel.name == "a"


@pytest.mark.parametrize("bot", [None, BOTS_ONLY], ids=["connect", "move"])
@pytest.mark.parametrize("lost", ["connect", "speak"])
def test_a_permission_lost_after_the_check_is_refused_by_enter(lost, bot):
    guild, ctx = situation(K.JOINING_COMMAND, bot=bot)
    admitted = run(admission.check(ctx))
    assert admitted.join_needed
    setattr(ctx.author.voice.channel.perms, lost, False)

    with pytest.raises(CheckError) as exc:
        run(admitted.enter())

    assert str(exc.value) == NO_PERMS
    assert guild.events == []


def test_a_move_waits_its_settle_exactly_once(no_sleep):
    guild, ctx = situation(K.JOINING_COMMAND, bot=BOTS_ONLY)
    run_request(ctx, K.JOINING_COMMAND)
    assert guild.events == [("move", "b")]
    assert no_sleep.count == 1


@pytest.mark.parametrize("kind", EVERY, ids=lambda k: k.name)
def test_no_controller_is_refused_as_not_ready_before_other_checks(kind):
    # a wrong channel and a missing author would refuse otherwise
    guild, ctx = situation(
        kind, registered=False, wrong_channel=True, author=None
    )
    with pytest.raises(CheckError) as exc:
        run_request(ctx, kind)
    assert str(exc.value) == config.BOT_NOT_READY


@pytest.mark.parametrize("kind", [K.COMMAND, K.JOINING_COMMAND])
def test_a_passed_command_kind_is_a_programming_error(kind):
    _, ctx = situation(kind)
    with pytest.raises(ValueError):
        run(admission.check(ctx, kind))


def test_enter_returns_the_controller_current_when_it_acts():
    guild, ctx = situation(K.JOINING_COMMAND)
    admitted = run(admission.check(ctx))
    assert admitted.audiocontroller is ctx.bot.sessions.controller(guild)
    ctx.controllers[guild] = fake_controller()
    run(ctx.bot.sessions.reset(guild))
    assert run(admitted.enter()) is ctx.bot.sessions.controller(guild)
    assert run(admitted.enter()) is not admitted.audiocontroller


# --- the Music cog's hooks ------------------------------------------
#
# discord.py runs the cog check, then the command's own checks, then
# the before-invoke hook, and only then the command.


def music_ctx(name, **spec):
    from musicbot.commands.music import Music

    guild, ctx = situation(K.COMMAND, **spec)
    cog = Music(None)
    ctx.command = command_of(cog, name)

    async def defer(**kwargs):
        guild.events.append(("defer",))

    ctx.defer = defer
    return guild, ctx, cog


def test_a_joining_command_refused_by_its_dj_check_never_joins():
    guild, ctx, cog = music_ctx("prev", dj_role=ADMISSION_DJ_ROLE)
    with pytest.raises(CheckError) as exc:
        run(invoke_music_hooks(cog, ctx))
    assert str(exc.value) == NOT_DJ
    assert guild.events == []


def test_the_hooks_never_join_a_joining_command_that_passed_its_checks():
    guild, ctx, cog = music_ctx("prev", dj_role=ADMISSION_DJ_ROLE, role="dj")
    run(invoke_music_hooks(cog, ctx))
    assert guild.events == []


def test_command_level_checks_read_the_controller_off_the_context():
    from musicbot.commands.music import active_only

    guild, ctx, cog = music_ctx("history")
    ctx.controllers[guild].is_active = lambda: True
    run(cog.cog_check(ctx))
    assert run(active_only.predicate(ctx)) is True


def test_the_module_imports_nothing_from_the_project_at_runtime():
    # `config` is allowed; "the project" is the musicbot package
    allowed = sys.stdlib_module_names | {"discord", "config"}
    assert imported_roots(admission, skip_type_checking=True) <= allowed
