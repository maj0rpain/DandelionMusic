"""Config loading.

Config is read-only now: the .env write-back that used to live here
(and produced five separate bugs) went away with the guild
whitelist, which the database owns instead.
"""

import os
import re
import shlex
from functools import cache
from pathlib import Path

import jsonc
import pytest

from config import config
from config.config import ENV_ALIASES, Config, parse_env_file
from config.utils import (
    CONFIG_DIRS,
    Formatter,
    alchemize_url,
    ensure_sqlite_parent,
    get_env_var,
)

from discord_fakes import real_music_bot
from helpers import COOKIES_HEADING, REPO_ROOT, dockerfile_commands

SECRETS_ENV = (
    "BOT_TOKEN=real-token-abc123\n"
    "SPOTIFY_SECRET=real-spotify-secret\n"
    "LASTFM_API_KEY=real-lastfm-key\n"
    "GUILD_WHITELIST=[111]\n"
)
# The Spotipy alias test needs the Spotify secret unset.
SECRETS_ENV_WITHOUT_SPOTIFY = (
    "BOT_TOKEN=t\nLASTFM_API_KEY=k\nGUILD_WHITELIST=[111]\n"
)


class TestGetEnvVar:
    def test_returns_default_when_unset(self):
        assert get_env_var("DEFINITELY_UNSET_XYZ", 42) == 42

    def test_literal_evals_against_a_non_str_default(self, monkeypatch):
        monkeypatch.setenv("SOME_INT", "7")
        assert get_env_var("SOME_INT", 0) == 7

    def test_leaves_a_str_default_alone(self, monkeypatch):
        # no literal_eval, so "7" stays the string "7"
        monkeypatch.setenv("SOME_STR", "7")
        assert get_env_var("SOME_STR", "x") == "7"

    def test_rejects_a_value_of_the_wrong_type(self, monkeypatch):
        monkeypatch.setenv("SOME_TUPLE", "['a']")
        with pytest.raises(TypeError):
            get_env_var("SOME_TUPLE", ("a",))

    def test_empty_string_fails_a_non_str_default(self, monkeypatch):
        """What made the old docker-compose file unbootable: Compose
        interpolates an unset ${VAR} to "" and then sets it, which is
        not the same as leaving it unset."""
        monkeypatch.setenv("ENABLE_LOCAL_LIBRARY", "")
        with pytest.raises(TypeError):
            get_env_var("ENABLE_LOCAL_LIBRARY", False)


@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "sqlite:///settings.db",
            ("sqlite+aiosqlite:///settings.db", "aiosqlite"),
        ),
        ("postgres://h/d", ("postgresql+asyncpg://h/d", "asyncpg")),
        ("mysql://h/d", ("mysql+aiomysql://h/d", "aiomysql")),
        ("weird+driver://h/d", ("weird+driver://h/d", "driver")),
        ("postgresql://h/d", ("postgresql+asyncpg://h/d", "asyncpg")),
        ("postgres+asyncpg://h/d", ("postgresql+asyncpg://h/d", "asyncpg")),
        (
            "postgres+asyncpg://asyncpg:asyncpg@h/db",
            ("postgresql+asyncpg://asyncpg:asyncpg@h/db", "asyncpg"),
        ),
        ("mysql+aiomysql://h/d", ("mysql+aiomysql://h/d", "aiomysql")),
    ],
)
def test_alchemize_url(url, expected):
    assert alchemize_url(url) == expected


@pytest.mark.parametrize(
    "url, scheme",
    [
        ("mariadb://u:secret@h/d", "mariadb"),
        ("postgresql+://u:secret@h/d", "postgresql+"),
        ("postgres", None),
        ("postgres:/u:secret@h", None),
    ],
)
def test_alchemize_url_rejects_unmappable_urls(url, scheme):
    with pytest.raises(ValueError) as exc:
        alchemize_url(url)
    msg = str(exc.value)
    assert "DATABASE_URL" in msg
    for form in ("sqlite://", "postgresql://", "mysql://"):
        assert form in msg
    assert "dialect+asyncdriver://" in msg
    if scheme:
        assert scheme in msg
    assert "secret" not in msg
    assert "postgres:/" not in msg


def test_config_normalises_a_postgresql_url(config_factory):
    config = config_factory(
        SECRETS_ENV + "DATABASE_URL=postgresql://u:p@h/db\n"
    )
    assert config.DATABASE == "postgresql+asyncpg://u:p@h/db"
    assert config.DATABASE_LIBRARY_NAME == "asyncpg"


def test_config_rejects_a_driver_that_is_not_a_valid_requirement(
    config_factory,
):
    with pytest.raises(ValueError):
        config_factory(
            SECRETS_ENV + "DATABASE_URL=postgresql+bad name://h/d\n"
        )


def test_config_rejects_a_non_bare_driver_naming_only_the_driver(
    config_factory,
):
    with pytest.raises(ValueError) as exc:
        config_factory(
            SECRETS_ENV + "DATABASE_URL=postgresql+asyncpg>=1://u:secret@h/d\n"
        )
    msg = str(exc.value)
    assert "asyncpg>=1" in msg
    assert "secret" not in msg


def _uv_sync_index(commands):
    (index,) = _indices_where(
        commands, lambda c: c.startswith("RUN ") and "uv sync" in c
    )
    return index


def test_dockerfile_installs_db_drivers_without_dev():
    commands = dockerfile_commands()
    run = commands[_uv_sync_index(commands)]
    for flag in (
        "--no-cache",
        "--no-dev",
        "--extra postgres",
        "--extra mysql",
    ):
        assert flag in run


def _indices_where(commands, predicate):
    return [i for i, c in enumerate(commands) if predicate(c)]


def test_dockerfile_runs_as_a_non_root_user():
    users = [
        c.split()[1] for c in dockerfile_commands() if c.startswith("USER ")
    ]
    assert users and users[-1].split(":")[0] not in ("root", "0")


def test_dockerfile_copies_source_only_after_dependencies():
    commands = dockerfile_commands()
    sync = _uv_sync_index(commands)
    (copy_all,) = _indices_where(commands, lambda c: c.startswith("COPY . ."))
    assert copy_all > sync
    early_copies = [
        c.split()[1:-1]
        for c in commands[:sync]
        if c.startswith("COPY ") and "--from=" not in c
    ]
    assert early_copies == [["pyproject.toml", "uv.lock"]]


def test_dockerfile_stops_the_container_with_sigint():
    stop_signals = [
        c for c in dockerfile_commands() if c.split()[0] == "STOPSIGNAL"
    ]
    assert stop_signals == ["STOPSIGNAL SIGINT"]


def _image_tag(image):
    """The tag of an image reference; a digest counts as pinned."""
    if "@" in image:
        return image.split("@", 1)[1]
    last = image.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else None


def test_dockerfile_images_are_pinned_and_not_piped_to_a_shell():
    commands = dockerfile_commands()
    images = [c.split()[1] for c in commands if c.startswith("FROM ")]
    copied = []
    for c in commands:
        m = re.match(r"COPY .*--from=(\S+)", c)
        if m:
            copied.append(m.group(1))
    for image in images + copied:
        tag = _image_tag(image)
        assert tag and tag != "latest", f"{image!r} is not pinned"
    for image in copied:
        assert re.search(r":(?:\w+-)?v?\d+\.\d+\.\d+$", image)
    assert not any(re.search(r"curl.*\|\s*(ba)?sh", c) for c in commands)


def test_dockerfile_apt_installs_are_minimal_and_clean():
    commands = dockerfile_commands()
    sync = _uv_sync_index(commands)
    for i in _indices_where(commands, lambda c: "apt-get" in c):
        assert commands[i].startswith("RUN ") and i < sync
    for c in commands:
        if "apt-get install" not in c:
            continue
        assert "curl" not in c.split() and "unzip" not in c.split()
        assert "rm -rf /var/lib/apt/lists/*" in c


def _declared_variable_names(command):
    keyword, _, rest = command.partition(" ")
    if keyword not in ("ARG", "ENV"):
        return []
    if keyword == "ARG" or "=" in rest.split()[0]:
        return [token.split("=")[0] for token in shlex.split(rest)]
    return [rest.split()[0]]


def test_declared_variable_names_reads_every_name():
    lines = [
        "ARG FOO BOT_TOKEN",
        "ARG A=1 BOT_TOKEN=x",
        "ENV A=1 B=2",
        "ENV OLD value",
        "RUN echo hi",
    ]
    assert [_declared_variable_names(c) for c in lines] == [
        ["FOO", "BOT_TOKEN"],
        ["A", "BOT_TOKEN"],
        ["A", "B"],
        ["OLD"],
        [],
    ]


def test_dockerfile_declares_no_bot_setting_as_arg_or_env():
    settings = {*Config.as_dict(), *ENV_ALIASES}
    for command in dockerfile_commands():
        for name in _declared_variable_names(command):
            assert name not in settings, (
                f"Dockerfile instruction bakes a bot setting into the "
                f"image: {command}"
            )


def test_dockerfile_dependency_install_compiles_bytecode():
    commands = dockerfile_commands()
    assert "--compile-bytecode" in commands[_uv_sync_index(commands)].split()


def _compileall_indices(commands):
    return _indices_where(commands, lambda c: "compileall" in c)


def test_dockerfile_compiles_the_application_packages():
    commands = dockerfile_commands()
    # Ending there, nothing after the compile can hide its failure.
    (compile_app,) = _indices_where(
        commands, lambda c: c.endswith("compileall -q musicbot config")
    )
    (copy_all,) = _indices_where(commands, lambda c: c.startswith("COPY . ."))
    (venv_path,) = _indices_where(
        commands, lambda c: c.startswith('ENV PATH="/app/.venv/bin:')
    )
    assert compile_app > copy_all
    assert compile_app > venv_path
    # compileall exits 0 on a missing directory.
    assert (REPO_ROOT / "musicbot").is_dir()
    assert (REPO_ROOT / "config").is_dir()


def test_dockerfile_compiles_the_standard_library_before_any_copy():
    commands = dockerfile_commands()
    (compile_stdlib,) = [
        i for i in _compileall_indices(commands) if "sysconfig" in commands[i]
    ]
    assert re.search(r" -x \S*site-packages", commands[compile_stdlib])
    context_copies = _indices_where(
        commands, lambda c: c.startswith("COPY ") and "--from=" not in c
    )
    assert compile_stdlib < context_copies[0]


def test_dockerfile_compileall_names_no_python_minor_version():
    # compileall exits 0 on a missing directory, so a literal path would
    # silently stop compiling when the image's Python minor moves.
    commands = dockerfile_commands()
    for i in _compileall_indices(commands):
        assert not re.search(r"python3\.\d", commands[i])


def test_dockerfile_compiles_before_switching_user():
    commands = dockerfile_commands()
    first_user = _indices_where(commands, lambda c: c.startswith("USER "))[0]
    assert all(i < first_user for i in _compileall_indices(commands))


# The cached result is shared between tests: never mutate it.
@cache
def _compose_services():
    import yaml

    text = (REPO_ROOT / "docker-compose.yaml").read_text()
    return yaml.safe_load(text)["services"]


def test_compose_bgutil_provider_publishes_no_host_port():
    assert "ports" not in _compose_services()["bgutil-provider"]


def test_compose_keeps_the_stop_signal_of_the_image():
    doybot = _compose_services()["doybot"]
    assert doybot.get("stop_signal", "SIGINT") == "SIGINT"


def test_compose_library_mount_defaults_to_relative_music_dir():
    volumes = _compose_services()["doybot"]["volumes"]
    mounts = [v for v in volumes if ":/music" in v]
    assert len(mounts) == 1
    source, target, mode = mounts[0].rsplit(":", 2)
    assert (target, mode) == ("/music", "ro")
    match = re.fullmatch(r"\$\{MUSIC_LIBRARY_HOST_PATH:-(.*)\}", source)
    assert match and match.group(1) == "./music"


def _environment_values(environment):
    """{name: value} of a Compose `environment:`, in list or map form."""
    if isinstance(environment, dict):
        return {name: str(value) for name, value in environment.items()}
    values = {}
    for entry in environment:
        name, _, value = entry.partition("=")
        values[name] = value
    return values


def _fallback_chain(value):
    """The variables a nested `${A:-${B:-default}}` reads, in order.

    Only the unset-or-empty operator continues the chain: an entry that
    uses `-` ends it, without the variable it is used on."""
    names = []
    while match := re.fullmatch(r"\$\{(\w+)(?::-(.*))?\}", value):
        names.append(match.group(1))
        value = match.group(2) or ""
    return names


def _alias_fallback_problems(environment, aliases):
    """One message per aliased setting that `environment` sets without
    falling back to each of its aliases."""
    values = _environment_values(environment)
    problems = []
    for canonical in sorted(set(aliases.values()) & set(values)):
        expected = {a for a, key in aliases.items() if key == canonical}
        chain = _fallback_chain(values[canonical])
        fallbacks = set(chain[1 : 1 + len(expected)])
        if chain[:1] != [canonical] or fallbacks != expected:
            problems.append(
                f"{canonical}={values[canonical]} must read {canonical}, "
                f"then {sorted(expected)}, with `:-` at each fallback"
            )
    return problems


PLANTED_ALIASES = {"OLD_URL": "URL", "LEGACY_URL": "URL"}


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("${URL:-default}", id="no alias"),
        pytest.param("${URL-${OLD_URL:-default}}", id="unset-only first"),
        pytest.param("${URL:-${OLD_URL-default}}", id="unset-only second"),
        pytest.param("${OLD_URL:-${URL:-default}}", id="alias first"),
        pytest.param("default", id="no interpolation"),
    ],
)
def test_alias_check_reports_an_entry_that_loses_its_alias(value):
    problems = _alias_fallback_problems([f"URL={value}"], {"OLD_URL": "URL"})
    assert len(problems) == 1


def test_alias_check_reports_an_entry_that_names_one_of_two_aliases():
    entries = ["URL=${URL:-${OLD_URL:-default}}"]
    assert len(_alias_fallback_problems(entries, PLANTED_ALIASES)) == 1


@pytest.mark.parametrize(
    "value",
    [
        "${URL:-${OLD_URL:-${LEGACY_URL:-default}}}",
        "${URL:-${LEGACY_URL:-${OLD_URL:-default}}}",
        "${URL:-${OLD_URL:-${LEGACY_URL}}}",
    ],
)
def test_alias_check_accepts_an_entry_that_names_both_aliases(value):
    assert _alias_fallback_problems([f"URL={value}"], PLANTED_ALIASES) == []


def test_alias_check_accepts_a_canonical_variable_compose_does_not_set():
    assert _alias_fallback_problems(["OTHER=x"], PLANTED_ALIASES) == []


def test_alias_check_reads_the_map_form():
    aliases = {"OLD_URL": "URL"}
    kept = {"URL": "${URL:-${OLD_URL:-default}}"}
    lost = {"URL": "${URL:-default}"}
    assert _alias_fallback_problems(kept, aliases) == []
    assert len(_alias_fallback_problems(lost, aliases)) == 1


def test_compose_aliased_settings_fall_back_to_their_aliases():
    environment = _compose_services()["doybot"]["environment"]
    assert _alias_fallback_problems(environment, ENV_ALIASES) == []


def test_compose_database_defaults_to_the_alias_then_sqlite():
    environment = _compose_services()["doybot"]["environment"]
    assert _environment_values(environment)["DATABASE_URL"] == (
        "${DATABASE_URL:-${HEROKU_DB:-sqlite:///data/settings.db}}"
    )


def test_default_library_dir_is_tracked_and_kept_out_of_git_and_image():
    assert (REPO_ROOT / "music" / ".gitkeep").is_file()
    ignored = (REPO_ROOT / ".gitignore").read_text().splitlines()
    assert "/music/*" in ignored and "!/music/.gitkeep" in ignored
    assert "music/" in (REPO_ROOT / ".dockerignore").read_text().splitlines()


def test_env_sample_documents_compose_only_library_host_path():

    keys = parse_env_file(str(REPO_ROOT / ".env.sample"))
    text = (REPO_ROOT / ".env.sample").read_text("utf-8")
    assert "MUSIC_LIBRARY_HOST_PATH" in text
    assert "MUSIC_LIBRARY_HOST_PATH" not in keys


def test_compose_pulled_images_are_pinned():
    for name, service in _compose_services().items():
        if "image" not in service or "build" in service:
            continue
        tag = _image_tag(service["image"])
        assert (
            tag and tag != "latest"
        ), f"{name}: image {service['image']!r} is not pinned"


def test_compose_bgutil_provider_tag_matches_the_pinned_plugin():
    import tomllib

    meta = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    deps = meta["project"]["dependencies"]
    found = [
        d
        for d in deps
        if d.replace("_", "-").lower().startswith("bgutil-ytdlp-pot-provider")
    ]
    assert (
        len(found) == 1 and "==" in found[0]
    ), f"expected bgutil-ytdlp-pot-provider==X, found {found!r}"
    version = found[0].split("==", 1)[1].split(";")[0].strip()
    image = _compose_services()["bgutil-provider"]["image"]
    assert _image_tag(image) == version, (
        f"{image!r} does not match the plugin pin {version!r}: set the "
        f"bgutil-provider image tag in docker-compose.yaml to {version!r} "
        "in this same PR, because Dependabot bumps only the uv pin"
    )


def test_extra_owners_defaults_to_empty(config_factory):
    """An unconfigured deployment must trust only the application
    owner(s) Discord reports - this replaced a hardcoded user id."""
    assert config_factory(SECRETS_ENV).EXTRA_OWNERS == []


def _expected_text(raw, mapping):
    """raw with only `{name}` occurrences of names in mapping replaced."""
    return re.sub(
        r"\{(\w+)\}",
        lambda m: (
            str(mapping[m.group(1)]) if m.group(1) in mapping else m.group(0)
        ),
        raw,
    )


def _check_rendered(raw, rendered, mapping, path=""):
    if isinstance(raw, str):
        assert rendered == _expected_text(raw, mapping), path
    elif isinstance(raw, dict):
        assert rendered.keys() == raw.keys(), path
        for k, v in raw.items():
            _check_rendered(v, rendered[k], mapping, f"{path}/{k}")


def test_en_json_renders_only_braced_config_names(config_factory):
    """Every en.json string comes out as its raw text with only the
    braced config names filled: a bare word that equals a config key
    stays literal, runtime placeholders reach their .format() call."""

    shipped = [d for d in CONFIG_DIRS if (Path(d) / "en.json").is_file()]
    assert shipped == [str(REPO_ROOT / "config")]
    raw = jsonc.loads((REPO_ROOT / "config" / "en.json").read_text("utf-8"))

    # string settings Config parses at load (the database URL driver, the
    # cookie path lookup, the hex embed colour), so a sentinel would break
    # loading; a new parsed string setting joins the set
    parsed_at_load = {"DATABASE_URL", "COOKIE_PATH", "EMBED_COLOR"}
    sentinels = {
        k: f"SENTINEL<{k}>"
        for k, v in Config.as_dict().items()
        if isinstance(v, str) and k not in parsed_at_load
    }
    env = "".join(f"{k}={v}\n" for k, v in sentinels.items())
    config = config_factory(env)

    mapping = {**Config.as_dict(), **sentinels}
    mapping["prefix"] = sentinels["BOT_PREFIX"]
    rendered = {**config.messages, **config.dicts}
    _check_rendered(raw, rendered, mapping)


def test_double_braces_are_not_a_load_time_escape():

    text = Formatter("{{SEARCH_RESULTS}} {{}} {x:>3}").format(
        {"SEARCH_RESULTS": "5"}
    )
    assert text == "{5} {{}} {x:>3}"


def test_truncation_notice_does_not_leak_the_spotify_secret(config_factory):
    config = config_factory(
        "BOT_TOKEN=t\nSPOTIFY_ID=\nSPOTIFY_SECRET=s3cr3t-sentinel\n"
    )
    notice = config.SPOTIFY_TRUNCATED_NO_API
    assert "SPOTIFY_ID" in notice and "SPOTIFY_SECRET" in notice
    assert "s3cr3t-sentinel" not in notice


def test_library_messages_name_the_setting_not_its_value(config_factory):
    config = config_factory("BOT_TOKEN=t\nMUSIC_LIBRARY_PATH=/host/secret\n")
    for text in (
        config.LIBRARY_NOT_CONFIGURED,
        config.LIBRARY_EMPTY,
        config.HELP_LIBRARY_REFRESH_LONG,
    ):
        assert "MUSIC_LIBRARY_PATH" in text
        assert "/host/secret" not in text


@pytest.mark.parametrize("slash, shown", [("True", "/"), ("False", "@bot ")])
def test_library_hint_without_a_prefix(config_factory, slash, shown):
    cfg = config_factory(
        f"BOT_TOKEN=x\nBOT_PREFIX=\nENABLE_SLASH_COMMANDS={slash}\n"
    )
    assert f"`{shown}library refresh`" in cfg.LIBRARY_PICK_STALE_INDEX


@pytest.mark.parametrize(
    "key",
    ["LIBRARY_EMPTY", "LIBRARY_FILE_MISSING", "LIBRARY_PICK_STALE_INDEX"],
)
def test_library_hints_name_a_bang_prefix(config_factory, key):
    cfg = config_factory("BOT_TOKEN=x\nBOT_PREFIX=!\n")
    text = getattr(cfg, key)
    assert "`!library refresh`" in text
    assert "d!" not in text


def test_no_language_file_string_holds_a_literal_d_bang():
    def strings(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for v in node.values():
                yield from strings(v)
        elif isinstance(node, list):
            for v in node:
                yield from strings(v)

    path = REPO_ROOT / "config" / "en.json"
    with open(path, encoding="utf-8") as f:
        found = [s for s in strings(jsonc.load(f)) if "d!" in s]
    assert found == []


class TestEnsureSqliteParent:
    """sqlite will not create a missing parent directory, and the
    database that .env.sample and docker-compose.yaml configure lives in
    data/."""

    def test_creates_a_missing_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        ensure_sqlite_parent("sqlite+aiosqlite:///data/settings.db")
        assert (tmp_path / "data").is_dir()

    def test_existing_directory_is_fine(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        ensure_sqlite_parent("sqlite:///data/settings.db")
        assert (tmp_path / "data").is_dir()

    def test_bare_filename_needs_no_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        ensure_sqlite_parent("sqlite:///settings.db")
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql+asyncpg://host/db",
            "mysql+aiomysql://host/db",
            "sqlite:///:memory:",
            "sqlite://",
            "sqlite+aiosqlite:///?check_same_thread=False",
        ],
    )
    def test_leaves_non_file_databases_alone(self, url, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        ensure_sqlite_parent(url)
        assert list(tmp_path.iterdir()) == []

    def test_strips_a_query_string(self, tmp_path, monkeypatch):
        """The path is parsed with str.partition, so a query string
        would otherwise become part of the directory name."""
        monkeypatch.chdir(tmp_path)
        ensure_sqlite_parent(
            "sqlite+aiosqlite:///data/x.db?check_same_thread=False"
        )
        assert (tmp_path / "data").is_dir()

    def test_absolute_path(self, tmp_path):
        target = tmp_path / "abs" / "nested"
        ensure_sqlite_parent(f"sqlite+aiosqlite:///{target}/x.db")
        assert target.is_dir()

    def test_building_the_bot_creates_the_database_directory(
        self, tmp_path, monkeypatch
    ):
        """Nothing else asserts that the bot applies the directory rule,
        so a refactor could drop it and every other test would still
        pass."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            config, "DATABASE", "sqlite+aiosqlite:///data/settings.db"
        )
        real_music_bot()
        assert (tmp_path / "data").is_dir()


def test_heroku_db_is_used_as_the_database_url(config_factory):
    config = config_factory(SECRETS_ENV + "HEROKU_DB=postgresql://u:p@h/db\n")
    assert config.DATABASE == "postgresql+asyncpg://u:p@h/db"


def test_database_url_wins_over_heroku_db(config_factory):
    config = config_factory(
        SECRETS_ENV
        + "HEROKU_DB=postgresql://u:p@h/heroku\n"
        + "DATABASE_URL=postgresql://u:p@h/real\n"
    )
    assert config.DATABASE == "postgresql+asyncpg://u:p@h/real"


def test_heroku_db_is_not_reported_as_unknown(config_factory):
    config = config_factory(SECRETS_ENV + "HEROKU_DB=sqlite:///x.db\n")
    assert "HEROKU_DB" not in config.unknown_vars


def test_spotipy_aliases_are_not_reported_as_unknown(config_factory):
    config = config_factory(
        SECRETS_ENV
        + "SPOTIPY_CLIENT_ID=cid\nSPOTIPY_CLIENT_SECRET=csecret\n"
        + "MY_TYPO=1\n"
    )
    assert set(config.unknown_vars) == {"MY_TYPO"}


def test_heroku_db_applies_when_database_url_is_empty(config_factory):
    config = config_factory(
        SECRETS_ENV + "DATABASE_URL=\nHEROKU_DB=postgresql://u:p@h/db\n"
    )
    assert config.DATABASE == "postgresql+asyncpg://u:p@h/db"


def test_spotipy_alias_applies_when_canonical_is_unset_or_empty(
    config_factory,
):
    """`SPOTIFY_ID` is empty and `SPOTIFY_SECRET` is unset."""
    config = config_factory(
        SECRETS_ENV_WITHOUT_SPOTIFY
        + "SPOTIFY_ID=\nSPOTIPY_CLIENT_ID=cid\n"
        + "SPOTIPY_CLIENT_SECRET=csecret\n"
    )
    assert (config.SPOTIFY_ID, config.SPOTIFY_SECRET) == ("cid", "csecret")


def test_canonical_spotify_variable_wins_over_alias(config_factory):
    config = config_factory(
        SECRETS_ENV + "SPOTIFY_ID=real\nSPOTIPY_CLIENT_ID=alias\n"
    )
    assert config.SPOTIFY_ID == "real"


def test_empty_heroku_db_changes_nothing(config_factory):
    config = config_factory(SECRETS_ENV + "HEROKU_DB=\n")
    assert config.DATABASE.startswith("sqlite+aiosqlite:")
    with pytest.raises(ValueError):
        config_factory(SECRETS_ENV + "DATABASE_URL=\nHEROKU_DB=\n")


def test_aliases_do_not_write_the_environment(config_factory):
    config_factory(SECRETS_ENV + "HEROKU_DB=sqlite:///x.db\n")
    assert os.environ.get("DATABASE_URL", "") == ""


def test_unknown_var_warning_names_it_without_its_value(config_factory):
    config = config_factory(SECRETS_ENV + "MY_API_TOKEN=zq81xk-middle-v7mw\n")
    with pytest.warns(UserWarning) as record:
        config.warn_unknown_vars()
    text = " ".join(str(w.message) for w in record)
    assert "MY_API_TOKEN" in text
    assert "zq81" not in text
    assert "v7mw" not in text


@pytest.mark.parametrize("raw, expected", [(0, 1), (9, 9), (30, 9)])
def test_search_results_is_clamped_to_the_keycap_range(
    config_factory, raw, expected
):
    cfg = config_factory(f"SEARCH_RESULTS={raw}\n")
    assert cfg.SEARCH_RESULTS == expected


@pytest.mark.parametrize(
    "raw, expected", [(-1, 0), (0, 0), (15, 15), (25, 25), (30, 25)]
)
def test_max_song_preload_is_clamped_to_0_through_25(
    config_factory, raw, expected
):
    cfg = config_factory(f"MAX_SONG_PRELOAD={raw}\n")
    assert cfg.MAX_SONG_PRELOAD == expected


def test_config_no_longer_writes_anything():
    """Config is read-only now. save() and the .env writer are gone."""
    for gone in ("save", "_update_env_files", "_replace_env_var"):
        assert not hasattr(config, gone), f"{gone} is still there"


def test_env_sample_supported_extensions_match_the_default(config_factory):
    sample = (REPO_ROOT / ".env.sample").read_text()
    (line,) = re.findall(r"^SUPPORTED_EXTENSIONS=.*$", sample, re.M)
    config = config_factory(SECRETS_ENV + line + "\n")
    # python-dotenv skips a badly quoted line, and the option would then
    # load as its default anyway.
    assert "SUPPORTED_EXTENSIONS" in os.environ
    assert config.SUPPORTED_EXTENSIONS == Config.SUPPORTED_EXTENSIONS


def test_env_sample_has_an_entry_for_every_option():
    """The README says the sample describes every option."""
    sample = (REPO_ROOT / ".env.sample").read_text("utf-8")
    entries = set(re.findall(r"^(?:# *)?(\w+)=", sample, re.M))
    missing = sorted(Config.as_dict().keys() - entries)
    assert not missing, f"no .env.sample entry for {', '.join(missing)}"


@pytest.mark.parametrize(
    "name", ["LIBRARY_EXTENSIONS", "DISCONNECTING_MESSAGE"]
)
def test_env_sample_commented_example_shows_the_default(
    config_factory, tmp_path, name
):
    sample = (REPO_ROOT / ".env.sample").read_text("utf-8")
    examples = re.findall(rf"^# ({name}=.*)$", sample, re.M)
    assert len(examples) == 1, f"{name} examples: {examples}"

    config = config_factory(SECRETS_ENV + examples[0] + "\n")
    assert name in parse_env_file(str(tmp_path / ".env"))
    # parse_env_file ignores quoting, but python-dotenv skips a badly
    # quoted line, and the option would then load as its default anyway.
    assert name in os.environ
    assert getattr(config, name) == getattr(Config, name)


def test_env_sample_leaves_the_default_examples_commented_out():
    active = parse_env_file(str(REPO_ROOT / ".env.sample"))
    assert "LIBRARY_EXTENSIONS" not in active
    assert "DISCONNECTING_MESSAGE" not in active


def test_env_sample_does_not_point_cookie_path_at_the_placeholder():

    path = REPO_ROOT / ".env.sample"
    text = path.read_text(encoding="utf-8")
    assert "COOKIE_PATH" not in parse_env_file(str(path))
    assert "COOKIE_PATH" in text
    paths = set(re.findall(r"config/cookies/[\w.-]+", text))
    assert paths - {"config/cookies/cookies.txt"}
    assert COOKIES_HEADING in text


def test_songinfo_error_points_at_custom_cookies_not_a_wiki():
    strings = jsonc.loads((REPO_ROOT / "config/en.json").read_text("utf-8"))
    assert COOKIES_HEADING in strings["SONGINFO_ERROR"]
    assert [k for k, v in strings.items() if "wiki" in str(v)] == []
