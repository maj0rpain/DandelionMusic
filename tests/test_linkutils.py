import pytest

from musicbot import linkutils
from helpers import imported_names


def test_linkutils_does_not_import_the_loader():
    assert "musicbot.loader" not in imported_names(linkutils)


class CountingExtractor:
    """Claims the URLs starting with `prefix` and records each one it is
    asked about."""

    def __init__(self, name, prefix):
        self.IE_NAME = name
        self.prefix = prefix
        self.asked = []

    def suitable(self, url):
        self.asked.append(url)
        return url.startswith(self.prefix)


@pytest.fixture
def extractors(monkeypatch):
    """The extractor list patched to two named fakes and a generic one,
    with no remembered answer coming in or going out."""
    fakes = [
        CountingExtractor("a", "https://a.test/"),
        CountingExtractor("b", "https://b.test/"),
        CountingExtractor("generic", "https://"),
    ]
    monkeypatch.setattr(linkutils, "EXTRACTORS", fakes)
    linkutils.get_ie.cache_clear()
    yield fakes
    linkutils.get_ie.cache_clear()


def test_second_lookup_of_a_claimed_url_asks_no_extractor(extractors):
    a, b, generic = extractors
    url = "https://b.test/1"
    assert linkutils.get_ie(url) is b
    assert linkutils.get_ie(url) is b
    assert (a.asked, b.asked, generic.asked) == ([url], [url], [])


def test_second_lookup_of_an_unclaimed_url_asks_no_extractor(extractors):
    url = "ftp://nobody.test/1"
    assert linkutils.get_ie(url) is None
    assert linkutils.get_ie(url) is None
    assert [ie.asked for ie in extractors] == [[url], [url], [url]]


def test_different_urls_are_each_looked_up(extractors):
    a, b, _ = extractors
    assert linkutils.get_ie("https://a.test/1") is a
    assert linkutils.get_ie("https://a.test/2") is a
    assert linkutils.get_ie("https://b.test/1") is b
    assert a.asked == [
        "https://a.test/1",
        "https://a.test/2",
        "https://b.test/1",
    ]


def test_lookup_forgets_a_url_once_the_bound_is_passed(extractors):
    a = extractors[0]
    first = "https://a.test/first"
    linkutils.get_ie(first)
    for i in range(linkutils.EXTRACTOR_CACHE_SIZE):
        linkutils.get_ie(f"https://a.test/{i}")
    assert linkutils.get_ie(first) is a
    assert a.asked.count(first) == 2


def test_url_only_the_generic_extractor_claims_has_no_extractor(extractors):
    assert linkutils.get_ie("https://nobody.test/1") is None


@pytest.mark.parametrize(
    "text", ["some words", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
)
def test_search_string_resolves_to_the_youtube_search_extractor(text):
    assert linkutils.get_ie(f"ytsearch1:{text}") is linkutils.YT_SEARCH_IE


def test_watch_url_resolves_to_the_youtube_extractor():
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert linkutils.get_ie(url) is linkutils.YT_IE
