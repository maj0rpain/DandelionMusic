"""The URL text rules: the URL pattern, a url's bare form, the clean-up of
user-typed track text, the URLs in a message, the site types and the
allowed remote schemes. Pure functions and constants: imports only the
standard library and the local library's `FILE_SCHEME`.
"""

import re
from enum import Enum, auto
from typing import List, Optional

from musicbot.library import FILE_SCHEME

# Modified version of
# https://gist.github.com/gruber/249502#gistcomment-1328838
url_regex = re.compile(
    r"(?i)\b((?:[a-z][\w.+-]+:(?:/{1,3}|[?+]?[a-z0-9%]))"
    r"(?P<bare>(?:[^\s()<>]|\((?:[^\s()<>]|(?:\([^\s()<>]+\)))*\))+"
    r"(?:\((?:[^\s()<>]|(?:\([^\s()<>]+\)))*\)|[^\s`!()\[\]{};:'"
    r'"'
    r".,<>?«»“”‘’])))"
)


def bare_url(url: str) -> str:
    """A url's bare form when ``url_regex`` matches it, else the url."""
    match = url_regex.fullmatch(url)
    return match.group("bare") if match else url


# the Spotify types the link and URI patterns accept, case-sensitive
_SPOTIFY_TYPES = "track|playlist|album"
spotify_regex = re.compile(
    r"^(?i:https?://open\.spotify\.com)/([^/]+/)?"
    rf"(?P<type>{_SPOTIFY_TYPES})/(?P<code>\w+)"
)

# The only schemes of remote media the bot fetches; read by identify_url's
# single-URL check (extractor and custom links), the redirect check in
# _follow (short links, custom links and page fetches) and the ffmpeg
# remote protocol whitelist.
ALLOWED_REMOTE_SCHEMES = ("http", "https")


class SiteTypes(Enum):
    SPOTIFY = auto()
    YT_DLP = auto()
    CUSTOM = auto()
    LOCAL_LIBRARY = auto()
    SHORT_LINK = auto()
    UNKNOWN = auto()
    NOT_URL = auto()


_spotify_uri_regex = re.compile(rf"(?i:spotify):({_SPOTIFY_TYPES}):(\w+)")
_TRAILING_PUNCTUATION = ".,!?;:"


def is_single_url(s: str) -> bool:
    """True for one URL (with a scheme://) or a spotify: URI, not for
    plain text that merely looks like word:word."""
    return bool(url_regex.fullmatch(s)) and (
        "://" in s or bool(_spotify_uri_regex.fullmatch(s))
    )


def _unwrapped_url(s: str) -> Optional[str]:
    """The single URL inside a <...> wrapper, or None."""
    if len(s) > 2 and s[0] == "<" and s[-1] == ">":
        inner = s[1:-1]
        if is_single_url(inner.rstrip(_TRAILING_PUNCTUATION)):
            return inner
    return None


def normalize_track(text: str) -> str:
    """Cleans up user-typed track text before it is classified: strips
    whitespace, unwraps one <...> around a single URL (trailing
    punctuation may follow the wrapper or sit inside it), drops trailing
    sentence punctuation after a single URL, rewrites spotify: URIs and
    lower-cases a file: scheme written in any case.
    Anything else is returned unchanged apart from the strip."""
    text = text.strip()
    for candidate in (text, text.rstrip(_TRAILING_PUNCTUATION)):
        if (inner := _unwrapped_url(candidate)) is not None:
            text = inner
            break
    bare = text.rstrip(_TRAILING_PUNCTUATION)
    if bare != text and is_single_url(bare):
        text = bare
    if m := _spotify_uri_regex.fullmatch(text):
        return f"https://open.spotify.com/{m.group(1)}/{m.group(2)}"
    scheme_len = len(FILE_SCHEME)
    if text[:scheme_len].lower() == FILE_SCHEME and is_single_url(text):
        return FILE_SCHEME + text[scheme_len:]
    return text


def get_urls(content: str) -> List[str]:
    return [m[0] for m in url_regex.findall(content)]
