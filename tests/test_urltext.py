"""The URL text rules' module: a url's bare form, and who imports what."""

import sys
from types import SimpleNamespace

import pytest

from musicbot import linkutils, urltext, utils
from helpers import (
    REPO_ROOT,
    attribute_names,
    imported_names,
    imported_roots,
)

# the moved names linkutils uses itself, so imports back
USED_BY_LINKUTILS = {
    "SiteTypes",
    "url_regex",
    "ALLOWED_REMOTE_SCHEMES",
    "is_single_url",
    "spotify_regex",
}
# the other moved names; _is_single_url is is_single_url's old name
GONE_FROM_LINKUTILS = {
    "bare_url",
    "_SPOTIFY_TYPES",
    "_spotify_uri_regex",
    "_TRAILING_PUNCTUATION",
    "_is_single_url",
    "_unwrapped_url",
    "normalize_track",
    "get_urls",
}
PACKAGE_FILES = [
    path.relative_to(REPO_ROOT).as_posix()
    for path in sorted((REPO_ROOT / "musicbot").rglob("*.py"))
]


def test_bare_url_of_a_matching_url_is_its_bare_form():
    assert urltext.bare_url("https://example.com/a?b=1") == (
        "example.com/a?b=1"
    )


def test_bare_url_of_a_non_url_is_unchanged():
    assert urltext.bare_url("not a url") == "not a url"


def test_utils_takes_bare_url_from_urltext():
    assert utils.bare_url.__module__ == "musicbot.urltext"
    assert "musicbot.urltext.bare_url" in imported_names(utils)


def test_urltext_imports_only_the_standard_library_and_file_scheme():
    roots = imported_roots(urltext)
    project = {
        name for name in imported_names(urltext) if name.startswith("musicbot")
    }

    assert roots <= sys.stdlib_module_names | {"musicbot"}
    assert project == {"musicbot.library", "musicbot.library.FILE_SCHEME"}


@pytest.mark.parametrize("path", PACKAGE_FILES)
def test_no_module_takes_a_moved_name_from_linkutils(path):
    # read by path: the plugin modules are not imported with the package
    source = SimpleNamespace(__file__=REPO_ROOT / path)
    taken = {
        name.removeprefix("musicbot.")
        for name in imported_names(source) | attribute_names(source)
    }
    # "*": a wildcard import takes every one of them
    moved = USED_BY_LINKUTILS | GONE_FROM_LINKUTILS | {"*"}
    taken_moved = taken & {f"linkutils.{name}" for name in moved}

    assert taken_moved == set()


def test_linkutils_imports_from_urltext_only_what_it_uses():
    prefix = "musicbot.urltext."
    imported = {
        name.removeprefix(prefix)
        for name in imported_names(linkutils)
        if name.startswith(prefix)
    }

    assert imported == USED_BY_LINKUTILS


@pytest.mark.parametrize("name", sorted(GONE_FROM_LINKUTILS))
def test_linkutils_keeps_no_copy_of_a_moved_name(name):
    assert not hasattr(linkutils, name)
