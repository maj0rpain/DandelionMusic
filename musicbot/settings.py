from typing import Optional

import sqlalchemy
from sqlalchemy import String
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from alembic.migration import MigrationContext
from alembic.autogenerate import produce_migrations, render_python_code
from alembic.operations import Operations, ops as alembic_ops
from typing_extensions import Annotated

# use String for ids to be sure we won't hit overflow
ID_LENGTH = 25  # more than enough to be sure :)
DiscordIdStr = Annotated[str, ID_LENGTH]


class Base(DeclarativeBase):
    type_annotation_map = {
        DiscordIdStr: String(ID_LENGTH),
    }


class GuildSettings(Base):
    __tablename__ = "settings"

    guild_id: Mapped[DiscordIdStr] = mapped_column(primary_key=True)
    command_channel: Mapped[Optional[DiscordIdStr]]
    start_voice_channel: Mapped[Optional[DiscordIdStr]]
    dj_role: Mapped[Optional[DiscordIdStr]]
    user_must_be_in_vc: Mapped[bool]
    button_emote: Mapped[Optional[DiscordIdStr]]
    default_volume: Mapped[int]
    vc_timeout: Mapped[bool]
    announce_songs: Mapped[bool] = mapped_column(
        server_default=sqlalchemy.false()
    )


# The longest saved-playlist name `playlists.save` accepts; also the length
# of the name column on MySQL. Defined here, not in `musicbot.playlists`,
# because that module imports this one and the column needs it.
PLAYLIST_NAME_MAX_LENGTH = 255


class SavedPlaylist(Base):
    __tablename__ = "playlists"

    # MySQL-only type variants, the base types stay length-less so
    # existing sqlite/Postgres schemas see no alter (run_migrations
    # refuses AlterColumnOp). utf8mb4_bin keeps name comparison
    # byte-exact, as on the other backends; MEDIUMTEXT because
    # playlists have no size cap (TEXT holds only 64 KB).
    guild_id: Mapped[DiscordIdStr] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(
        String().with_variant(
            String(PLAYLIST_NAME_MAX_LENGTH, collation="utf8mb4_bin"),
            "mysql",
        ),
        primary_key=True,
    )
    songs_json: Mapped[str] = mapped_column(
        String().with_variant(mysql.MEDIUMTEXT(), "mysql")
    )


class WhitelistedGuild(Base):
    """One row per guild the bot is allowed to stay in.

    This used to be config.GUILD_WHITELIST, a list in .env that
    d!guild_whitelist rewrote through Config.save(). Writing a config
    file back out at runtime turned out to be the single buggiest
    thing in the project - a leaked BOT_TOKEN, a colour that changed on
    every save, a tuple setting that made the next startup fail, writes
    landing in the wrong directory, and a removal that silently did not
    persist - so the whitelist lives here instead and the config file
    is read-only again.
    """

    __tablename__ = "guild_whitelist"

    guild_id: Mapped[DiscordIdStr] = mapped_column(primary_key=True)


class BotState(Base):
    """Small key/value store for bot-wide state that is not a setting.

    Currently just the marker recording that the deprecated
    GUILD_WHITELIST environment variable has been imported.
    """

    __tablename__ = "bot_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    # explicit length: MySQL rejects VARCHAR without one
    value: Mapped[str] = mapped_column(String(255))


# marker key for guild_whitelist.import_env_whitelist()
ENV_WHITELIST_IMPORTED = "env_guild_whitelist_imported"


# Operation types that only ever add to the schema (new table,
# new column) and can never lose existing data. Anything else
# (dropped/renamed/altered tables or columns) is refused below -
# allow-listed rather than deny-listed, so an unrecognized or
# future Alembic op type is treated as unsafe by default.
SAFE_MIGRATION_OPS = (
    alembic_ops.CreateTableOp,
    alembic_ops.AddColumnOp,
)


def _leaf_ops(op):
    """Yields the leaf operations of a (possibly nested) op container."""
    if isinstance(op, alembic_ops.OpContainer):
        for child in op.ops:
            yield from _leaf_ops(child)
    else:
        yield op


def _find_unsafe_ops(op):
    """Yields any migration operation that isn't a known-additive
    schema change."""
    for leaf in _leaf_ops(op):
        if not isinstance(leaf, SAFE_MIGRATION_OPS):
            yield leaf


def _include_name(name, type_, parent_names):
    """Alembic hook: compare only the tables the bot defines, so a
    database shared with another application is left alone (their
    tables would otherwise show up as drop-table operations)."""
    if type_ == "table":
        return name in Base.metadata.tables
    return True


def _find_required_column_adds(op):
    """Yields 'table.column' for each added column that is NOT NULL
    with no server default."""
    for leaf in _leaf_ops(op):
        if isinstance(leaf, alembic_ops.AddColumnOp):
            column = leaf.column
            if not column.nullable and column.server_default is None:
                yield f"{leaf.table_name}.{column.name}"


def run_migrations(connection):
    """Automatically creates tables and adds columns to reflect
    additive code changes. Refuses to start if the generated diff
    contains anything destructive (a dropped/renamed/altered table
    or column) instead of silently applying it - that needs a
    manual, reviewed migration."""
    ctx = MigrationContext.configure(
        connection, opts={"include_name": _include_name}
    )
    upgrade_ops = produce_migrations(ctx, Base.metadata).upgrade_ops

    unsafe_ops = [type(op).__name__ for op in _find_unsafe_ops(upgrade_ops)]
    if unsafe_ops:
        raise RuntimeError(
            "Refusing to start: the database schema differs from the "
            "code in a way that isn't a plain additive change "
            f"({', '.join(unsafe_ops)}). This usually means a column "
            "or table was renamed or removed. Back up the database "
            "and apply the schema change manually, then restart."
        )

    required = list(_find_required_column_adds(upgrade_ops))
    if required:
        raise RuntimeError(
            "Refusing to start: the code adds a NOT NULL column with no "
            f"server default ({', '.join(required)}), which existing "
            "rows cannot satisfy. Such a column needs a server default "
            "or a manual migration."
        )

    code = render_python_code(upgrade_ops, migration_context=ctx)
    if connection.engine.echo:
        # debug mode
        print(code)
    with Operations.context(ctx) as op:
        variables = {"op": op, "sa": sqlalchemy, "mysql": mysql}
        exec("def run():\n" + code, variables)
        variables["run"]()
    connection.commit()
