"""Discord's size limits, and the rules that keep a reply within them.

Discord-free: the rules return text, never Discord objects. Every size
is in UTF-16 code units, the unit trim() counts in.
"""

from collections.abc import Iterable

from musicbot.library_display import trim

MESSAGE_LIMIT = 2000
FIELD_VALUE_LIMIT = 1024
EMBED_LIMIT = 6000
FIELDS_PER_EMBED = 25
EMBED_TITLE_LIMIT = 256


def _units(text: str) -> int:
    return len(text) + sum(ord(char) > 0xFFFF for char in text)


def cut(text: str, limit: int) -> str:
    """`text`, or its start and an ellipsis when it is over `limit`."""
    if _units(text) <= limit:
        return text
    # trim() adds its ellipsis after cutting
    return trim(text, limit - 1)


def split_lines(lines: Iterable[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """The message texts that carry `lines` in order, each holding as
    many whole lines as fit. A line over `limit` on its own is cut, and
    a blank text is left out, since Discord refuses a blank message."""
    texts: list[str] = []
    for whole_line in lines:
        line = cut(whole_line, limit)
        if texts and _units(f"{texts[-1]}\n{line}") <= limit:
            texts[-1] += f"\n{line}"
        else:
            texts.append(line)
    return [text for text in texts if text.strip()]


def link_value(name: str, url: str) -> str:
    """The embed field value linking `name` to `url`. Over the limit,
    the name is cut and the URL kept whole; when the URL leaves no room
    for any of the name, the value is the name alone."""
    link = f"[{name}]({url})"
    if _units(link) <= FIELD_VALUE_LIMIT:
        return link
    room = FIELD_VALUE_LIMIT - _units(f"[]({url})")
    shown_name = cut(name, room)
    if shown_name == "…":
        return cut(name, FIELD_VALUE_LIMIT)
    return f"[{shown_name}]({url})"


def split_fields(
    title: str, fields: Iterable[tuple[str, str]]
) -> list[list[tuple[str, str]]]:
    """The pages that carry `fields`, each a name and a value, in order
    under an embed titled `title`. A page holds as many as fit."""
    pages: list[list[tuple[str, str]]] = []
    page_units = 0
    for name, value in fields:
        field_units = _units(name) + _units(value)
        if (
            not pages
            or len(pages[-1]) == FIELDS_PER_EMBED
            or page_units + field_units > EMBED_LIMIT
        ):
            pages.append([])
            page_units = _units(title)
        pages[-1].append((name, value))
        page_units += field_units
    return pages
