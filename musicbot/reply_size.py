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


def _cut(text: str, limit: int) -> str:
    """`text`, or its start and an ellipsis when it is over `limit`."""
    if _units(text) <= limit:
        return text
    # trim() adds its ellipsis after cutting
    return trim(text, limit - 1)


def split_lines(lines: Iterable[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """The message texts that carry `lines` in order, each holding as
    many whole lines as fit. A line over `limit` on its own is cut."""
    texts: list[str] = []
    for whole_line in lines:
        line = _cut(whole_line, limit)
        if texts and _units(f"{texts[-1]}\n{line}") <= limit:
            texts[-1] += f"\n{line}"
        else:
            texts.append(line)
    return texts
