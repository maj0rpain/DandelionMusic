"""The README describes this fork: every command is documented, and
nothing points to upstream or lets a cookies file be committed."""

import re

import yaml

from musicbot.bot import _help as help_command
from musicbot.commands.developer import Developer
from musicbot.commands.general import General
from musicbot.commands.library import Library
from musicbot.commands.music import Music
from musicbot.setting_descriptors import SettingsEmbed

from discord_fakes import shared_cog
from helpers import COOKIES_HEADING, REPO_ROOT, run_process

README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
UPSTREAM = "solaluset/DandelionMusic"


def _commands():
    top = [help_command]
    shared = [shared_cog(cls) for cls in (Music, General, Library)]
    for cog in (*shared, Developer(None)):
        top += cog.get_commands()
    return top


def _mentioned(form):
    return re.search(re.escape(form) + r"(?![\w-])", README) is not None


def _group_subcommands():
    """Every registered group's name and each alias, mapped to the set
    of its subcommands' names and aliases."""
    groups = {}
    for command in _commands():
        if hasattr(command, "commands"):
            subs = {
                n for sub in command.commands for n in [sub.name, *sub.aliases]
            }
            for name in [command.name, *command.aliases]:
                groups[name] = subs
    return groups


def _stale_mentions(text):
    """Every `d!<group> <word>` in text whose group is a registered
    command group (name or alias) but whose word is not one of that
    group's subcommands or aliases."""
    groups = _group_subcommands()
    return [
        f"d!{group} {word}"
        for group, word in re.findall(r"d!([\w-]+) ([\w-]+)", text)
        if group in groups and word not in groups[group]
    ]


def _without_slash_variant():
    """The name of every registered top-level command that has no app
    command: a plain prefix command lacks the attribute altogether, and
    `with_app_command=False` leaves it None on a hybrid command and the
    falsy MISSING on a hybrid group."""
    return {
        command.name
        for command in _commands()
        if not getattr(command, "app_command", None)
    }


def _slash_note_errors(text):
    """How the one line of text about commands with no slash variant
    differs from the registered commands."""
    [note] = [x for x in text.splitlines() if "slash variant" in x]
    noted = set(re.findall(r"d!([\w-]+)", note))
    expected = _without_slash_variant()
    missing = [f"d!{n} is missing" for n in sorted(expected - noted)]
    wrong = [f"d!{n} is wrongly named" for n in sorted(noted - expected)]
    return missing + wrong


def _slash_note(names):
    listed = ", ".join(f"`d!{name}`" for name in names)
    return f"* Note that {listed} have no slash variant."


def _setting_section():
    start = README.index("d!settings / d!setting / d!set")
    return README[start : README.index("d!connect / d!c / d!cc", start)]


def _shutdown_entry():
    start = README.index("d!shutdown")
    return README[start : README.index("```\nd!", start)]


def _bot_restart_policy():
    """The bot service's compose `restart` value, None when it has none."""
    compose = (REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(compose)["services"]["doybot"].get("restart")


def _history_section():
    start = README.index("```\nd!history\n```")
    return README[start : README.index("\n#", start)]


def test_every_command_and_alias_is_documented():
    missing = []
    groups = _group_subcommands()
    for command in _commands():
        names = [command.name, *command.aliases]
        missing += [f"d!{n}" for n in names if not _mentioned(f"d!{n}")]
        for n in sorted(groups.get(command.name, ())):
            if not any(_mentioned(f"d!{p} {n}") for p in names):
                missing.append(f"d!{names[0]} {n}")
    assert missing == []


def test_stale_subcommand_mentions_are_reported():
    planted = (
        "d!setting no_such_setting d!pl no_such_sub d!gw no_such_sub "
        "d!loop single d!setting dj_role"
    )
    assert _stale_mentions(planted) == [
        "d!setting no_such_setting",
        "d!pl no_such_sub",
        "d!gw no_such_sub",
    ]


def test_readme_names_no_stale_subcommand():
    assert _stale_mentions(README) == []


def test_slash_note_leaving_out_a_command_is_reported():
    left_out, *named = sorted(_without_slash_variant())
    assert _slash_note_errors(_slash_note(named)) == [
        f"d!{left_out} is missing"
    ]


def test_slash_note_naming_a_hybrid_command_is_reported():
    named = [*sorted(_without_slash_variant()), "play"]
    assert _slash_note_errors(_slash_note(named)) == [
        "d!play is wrongly named"
    ]


def test_readme_names_exactly_the_commands_with_no_slash_variant():
    assert _slash_note_errors(README) == []


def test_setting_section_says_what_reset_means():
    section = _setting_section()
    assert SettingsEmbed.FIELD_EMPTY in section
    lines = section.splitlines()
    omit = next(i for i, x in enumerate(lines) if "Omit the value" in x)
    assert any(x.startswith("* Arguments") for x in lines[:omit])
    assert any(x.startswith("* Example") for x in lines[omit:])


def test_shutdown_entry_quotes_the_compose_restart_policy():
    entry = _shutdown_entry()
    policy = _bot_restart_policy()
    assert policy is not None and f"`restart: {policy}`" in entry, (
        "README's d!shutdown entry quotes the bot service's restart policy "
        f"(now {policy!r} in docker-compose.yaml): revisit the whole entry "
        "when the policy changes"
    )
    assert "`docker compose stop`" in entry


def test_history_section_names_the_setting_that_caps_the_list():
    section = _history_section()
    assert "MAX_TRACKNAME_HISTORY_LENGTH" in section
    assert "MAX_HISTORY_LENGTH" not in section


def test_readme_has_a_custom_cookies_heading():
    assert COOKIES_HEADING in README


def test_no_upstream_links():
    cookies = (REPO_ROOT / "config/cookies/cookies.txt").read_text(
        encoding="utf-8"
    )
    assert UPSTREAM not in README
    assert UPSTREAM not in cookies


def test_git_ignores_a_new_cookies_file_but_not_the_placeholder():
    new_file = "config/cookies/my-cookies.txt"
    placeholder = "config/cookies/cookies.txt"
    result = run_process(
        ["git", "check-ignore", "--no-index", new_file, placeholder],
        cwd=REPO_ROOT,
        timeout=60,
    )
    assert result.stdout.splitlines() == [new_file]


def test_dockerignore_excludes_the_cookies_directory():
    lines = (
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    )
    assert "config/cookies/*" in [line.strip() for line in lines]
