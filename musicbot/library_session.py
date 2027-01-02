"""The browse session: the cursor plus what the browse message shows.

Split out of LibraryBrowseView (musicbot/commands/library.py), which
kept the draw protocol - undo, which enrichment is drawn, which file
is attached, whether a resolved enrichment still belongs to the level -
next to the Discord calls. Here it is synchronous and Discord-free: the
session builds one `Frame` per draw and the view turns it into
Discord objects.

Imports only `musicbot.library`, `musicbot.library_browse`,
`musicbot.library_display` and `typing`. The enrichment type is named
under TYPE_CHECKING alone and read by duck-typing (`.art`, `.stats`),
because importing `musicbot.library_metadata` would pull in linkutils,
the loader and yt_dlp. The session does no I/O.

Each of the three moves (`descend`, `back`, `page_by`) returns one
`Move`, which carries its own undo and, on a level change, the token
for the new level's enrichment. Moving, clearing the drawn enrichment
and issuing the token are one synchronous call, so no click can come
between them.

The no-await rule is "build the frame, then await the edit": a frame
is built from the state in one synchronous call, so it cannot describe
two levels.
"""

from typing import TYPE_CHECKING, Callable, List, NamedTuple, Optional, Tuple

from musicbot import library, library_browse, library_display

if TYPE_CHECKING:
    from musicbot import library_metadata


def _fmt_duration(seconds: Optional[int]) -> Optional[str]:
    """Renders as "42:39" under an hour and "11h 23m" above it - an
    album runtime and a whole discography's runtime want different
    units."""
    if not seconds:
        return None
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}:{secs:02d}"


def _fmt_count(value: Optional[int]) -> Optional[str]:
    """Compact form for the six- and ten-digit counters Last.fm and
    Spotify report - "1.2B" reads at a glance where "1204338291"
    doesn't."""
    if not value:
        return None
    units = ((1_000, "K"), (1_000_000, "M"), (1_000_000_000, "B"))
    chosen = None
    for index, (limit, suffix) in enumerate(units):
        if value >= limit:
            chosen = index
    if chosen is None:
        return str(value)
    # rounded to one decimal *before* the unit is settled, so 999,950
    # reads "1M" rather than "1000K"
    limit, suffix = units[chosen]
    if round(value / limit, 1) >= 1000 and chosen + 1 < len(units):
        limit, suffix = units[chosen + 1]
    text = f"{value / limit:.1f}".rstrip("0").rstrip(".")
    return text + suffix


def _fmt_years(stats: library.LevelStats) -> Optional[str]:
    if not stats.year_min:
        return None
    if stats.year_max and stats.year_max != stats.year_min:
        return f"{stats.year_min}–{stats.year_max}"
    return str(stats.year_min)


Field = Tuple[str, str]


def _root_fields(screen: library_browse.Screen, external) -> List[Field]:
    fields: List[Field] = []
    if screen.counts is None:
        return fields
    artists, albums, songs = screen.counts
    _add(fields, "Artists", f"{artists:,}")
    _add(fields, "Albums", f"{albums:,}")
    _add(fields, "Songs", f"{songs:,}")
    return fields


def _artist_fields(screen: library_browse.Screen, external) -> List[Field]:
    fields: List[Field] = []
    local = screen.stats
    if local is None:
        return fields
    _add(fields, "Albums", local.albums)
    _add(fields, "Tracks", local.tracks)
    _add(fields, "Runtime", _fmt_duration(local.runtime))
    _add(fields, "Years", _fmt_years(local))
    _add(fields, "Formats", ", ".join(local.formats))
    if external:
        _add(fields, "Listeners", _fmt_count(external.listeners))
    return fields


def _album_fields(screen: library_browse.Screen, external) -> List[Field]:
    fields: List[Field] = []
    local = screen.stats
    if local is None:
        return fields
    _add(fields, "Tracks", local.tracks)
    _add(fields, "Runtime", _fmt_duration(local.runtime))
    # the tag-derived year is the one that matches these files;
    # Spotify's release date is only a fallback, and only its year is
    # worth the width
    year = _fmt_years(local) or (
        external.release_date[:4]
        if external and external.release_date
        else None
    )
    _add(fields, "Year", year)
    _add(
        fields,
        "Format",
        " · ".join(
            part
            for part in (
                local.formats[0] if local.formats else None,
                local.quality,
            )
            if part
        ),
    )
    if external:
        _add(fields, "Listeners", _fmt_count(external.listeners))
        _add(
            fields,
            "Popularity",
            (
                f"{external.popularity}/100"
                if external.popularity is not None
                else None
            ),
        )
    return fields


def _add(fields: List[Field], name: str, value) -> None:
    if value:
        fields.append((name, str(value)))


class QueueAction(NamedTuple):
    """The Queue button: its label and the source text the queued
    tracks are recorded with."""

    label: str
    source: str


def _icon(kind: str) -> str:
    return library_display.KIND_EMOJI[kind]


def _named(kind: str, name: str) -> str:
    trimmed = library_display.trim(name, library_display.NAME_TITLE_LIMIT)
    return f"{_icon(kind)} {trimmed}"


# Titles show only the current scope, prefixed with the icon for what
# that scope is - the path to it lives in the footer. In the footer's
# breadcrumb the icons mark entities only - the leading "Artists" names
# the root screen rather than an artist.


def _root_title(screen: library_browse.Screen) -> str:
    return f"{_icon('artist')} Artists"


def _artist_title(screen: library_browse.Screen) -> str:
    return _named("artist", screen.scope[0])


def _album_title(screen: library_browse.Screen) -> str:
    return _named("album", screen.scope[1])


def _no_footer(screen: library_browse.Screen) -> Optional[str]:
    return None


def _artist_footer(screen: library_browse.Screen) -> Optional[str]:
    return f"Artists › {_icon('artist')} {screen.scope[0]}"


def _album_footer(screen: library_browse.Screen) -> Optional[str]:
    artist, album = screen.scope
    return f"{_icon('artist')} {artist} › {_icon('album')} {album}"


class _Level(NamedTuple):
    title: Callable[[library_browse.Screen], str]
    footer: Callable[[library_browse.Screen], Optional[str]]
    # None at the root, where neither Queue nor Back is drawn; below
    # it, the source is a template formatted with the (artist, album)
    # scope
    queue: Optional[QueueAction]
    stats: Callable[[library_browse.Screen, object], List[Field]]


# Keyed by `Screen.kind`, which names what the *entries* are, so
# "artist" = root, "album" = artist level, "song" = album level.
_LEVELS = {
    "artist": _Level(
        title=_root_title,
        footer=_no_footer,
        queue=None,
        stats=_root_fields,
    ),
    "album": _Level(
        title=_artist_title,
        footer=_artist_footer,
        queue=QueueAction(
            "Queue this Artist", "browse: entire discography of {0}"
        ),
        stats=_artist_fields,
    ),
    "song": _Level(
        title=_album_title,
        footer=_album_footer,
        queue=QueueAction(
            "Queue this Album", "browse: entire album {0} - {1}"
        ),
        stats=_album_fields,
    ),
}


def stat_fields(screen: library_browse.Screen, external) -> List[Field]:
    """The `(name, value)` stat fields of one screen, empty ones left
    out - a grid of dashes reads worse than a short grid.

    `external` is the drawn enrichment's stats, or None."""
    return _LEVELS[screen.kind].stats(screen, external)


def _description(screen: library_browse.Screen, external) -> Optional[str]:
    """Community tags where the online backends know any, the
    library's own genre tags otherwise. Nothing at the root."""
    if screen.stats is None:
        return None
    labels = (external.tags if external else ()) or screen.stats.genres
    if labels:
        return "*" + " · ".join(labels) + "*"
    return None


class Attachment(NamedTuple):
    key: str
    data: bytes
    extension: str

    @property
    def filename(self) -> str:
        return f"cover.{self.extension}"


class Frame(NamedTuple):
    """One message edit, described without Discord."""

    # the select
    entries: List[str]
    labels: List[str]
    kind: str
    # the buttons
    # None at the root, where neither Queue nor Back is drawn; below
    # it, the Queue button (and Back is drawn)
    queue: Optional[QueueAction]
    show_prev: bool
    show_next: bool
    # the embed
    title: str
    footer: Optional[str]
    description: Optional[str]
    fields: Tuple[Field, ...]
    empty: bool
    # an art URL, or the filename of `attachment`, or None
    thumbnail: Optional[str]
    attachment: Optional[Attachment]
    # the attachment key differs from the one the message last landed
    # with, so the edit must carry `attachments`
    attachments_change: bool

    @property
    def attachment_key(self) -> Optional[str]:
        return self.attachment.key if self.attachment else None


class Move(NamedTuple):
    """What one move of the session did, and how to take it back.

    Call `undo` at most once, and only when the move's own draw did
    not land. After a level change's `undo`, do not offer that move's
    own `token`: the session would accept it, for the level it is no
    longer on."""

    changed_level: bool
    # the (artist, album, filename) of a picked track, else None
    track: Optional[Tuple[str, str, str]]
    # what offer_enrichment() accepts for the level just entered; None
    # when the level did not change
    token: Optional[int]
    # a level change's puts back the position and the drawn enrichment,
    # a page turn's the position only, any other move's nothing
    undo: Callable[[], None]


def _nothing_to_undo() -> None:
    """The undo of a move that changed nothing."""


class BrowseSession:
    def __init__(self, index: library.LibraryIndex, page_size: int):
        self._cursor = library_browse.BrowseCursor(index, page_size)
        self._enrichment: Optional["library_metadata.Enrichment"] = None
        # the attachment key the message carries, written back only by
        # landed()
        self._attached: Optional[str] = None

    # -- moves -----------------------------------------------------

    def descend(self, entry: str) -> Move:
        """Picks `entry`: a level down, or at the song level a track,
        which changes neither the page nor the drawn enrichment."""
        undo = self._level_undo()
        descent = self._cursor.descend(entry)
        if not descent.changed_level:
            return Move(
                changed_level=False,
                track=descent.track,
                token=None,
                undo=_nothing_to_undo,
            )
        return self._entered_level(undo)

    def back(self) -> Move:
        """One level up; at the root, a move that changes nothing."""
        undo = self._level_undo()
        if not self._cursor.back():
            return Move(
                changed_level=False,
                track=None,
                token=None,
                undo=_nothing_to_undo,
            )
        return self._entered_level(undo)

    def page_by(self, delta: int) -> Move:
        """Turns the page, clamped to the pages that exist. Its undo
        leaves the drawn enrichment alone, so one taken since the turn
        stays drawn."""
        position = self._cursor.position()
        self._cursor.page_by(delta)
        return Move(
            changed_level=False,
            track=None,
            token=None,
            undo=lambda: self._cursor.restore(position),
        )

    def _level_undo(self) -> Callable[[], None]:
        """An undo back to the position and the drawn enrichment of
        now. The cursor's level_revision stays bumped, so a token from
        before the move is still refused after it."""
        position = self._cursor.position()
        enrichment = self._enrichment

        def undo() -> None:
            self._cursor.restore(position)
            self._enrichment = enrichment

        return undo

    def _entered_level(self, undo: Callable[[], None]) -> Move:
        """The move onto the level the cursor has just entered, where
        the old level's enrichment is no longer drawn."""
        self._enrichment = None
        return Move(
            changed_level=True,
            track=None,
            token=self._cursor.level_revision,
            undo=undo,
        )

    # -- the drawn enrichment --------------------------------------

    def offer_enrichment(self, token: int, enrichment) -> bool:
        """Takes `enrichment` only if `token` is still the current
        level's. A taken enrichment stays drawn even if its edit then
        fails, so the next draw carries it again."""
        if token != self._cursor.level_revision:
            return False
        self._enrichment = enrichment
        return True

    # -- narrow reads ----------------------------------------------

    def position(self) -> library_browse.Position:
        """Where the session is, page included."""
        return self._cursor.position()

    def scope(self) -> Tuple[Optional[str], Optional[str]]:
        """The (artist, album) of the screen shown now."""
        return self._cursor.screen().scope

    def tracks(self) -> List[Tuple[str, str, str]]:
        """The current level's tracks; empty at the root."""
        return self._cursor.tracks()

    # -- drawing ---------------------------------------------------

    def _art(self):
        return self._enrichment.art if self._enrichment else None

    @staticmethod
    def _queue(screen: library_browse.Screen) -> Optional[QueueAction]:
        queue = _LEVELS[screen.kind].queue
        if queue is None:
            return None
        return queue._replace(source=queue.source.format(*screen.scope))

    def frame(self) -> Frame:
        cursor = self._cursor
        screen = cursor.screen()
        art = self._art()
        attachment = None
        thumbnail = None
        if art and art.data:
            artist, album = screen.scope
            attachment = Attachment(
                f"{artist}/{album}.{art.extension}", art.data, art.extension
            )
        if art and art.url:
            thumbnail = art.url
        elif attachment:
            thumbnail = attachment.filename
        empty = not screen.entries
        external = self._enrichment.stats if self._enrichment else None
        frame = Frame(
            entries=cursor.page_entries(),
            labels=cursor.page_labels(),
            kind=screen.kind,
            queue=self._queue(screen),
            show_prev=cursor.has_prev(),
            show_next=cursor.has_next(),
            title=_LEVELS[screen.kind].title(screen),
            footer=_LEVELS[screen.kind].footer(screen),
            description=(None if empty else _description(screen, external)),
            fields=() if empty else tuple(stat_fields(screen, external)),
            empty=empty,
            thumbnail=thumbnail,
            attachment=attachment,
            attachments_change=False,
        )
        return frame._replace(
            attachments_change=frame.attachment_key != self._attached
        )

    def landed(self, frame: Frame) -> None:
        """Call only once the frame's edit has landed: a failed edit
        leaves the key as it was."""
        self._attached = frame.attachment_key
