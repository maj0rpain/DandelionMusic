import sys

import pytest
from yt_dlp.utils import DownloadError

from musicbot.yt_dlp_plugins.extractor import discord as extractor
from message_link_fakes import (
    FakeHTTPClient,
    discord_attachments,
    install_fake_discord_client,
)

URL = "https://discord.com/channels/1/22/333"


@pytest.fixture
def exit_handlers(monkeypatch, worker_loop):
    handlers = []
    install_fake_discord_client(
        monkeypatch, lambda f, *a, **k: handlers.append(f)
    )
    monkeypatch.delitem(sys.modules, "musicbot.__main__", raising=False)
    yield handlers


def extract(admitted=URL, url=URL):
    from musicbot import loader

    loader._admitted_link = admitted
    try:
        return extractor.DiscordAttachmentsIE()._real_extract(url)
    finally:
        loader._admitted_link = None


def test_two_extractions_log_in_once_and_fetch_by_ids(exit_handlers):
    extract()
    extract()
    (client,) = FakeHTTPClient.instances
    assert client.logins == ["tok"]
    assert client.fetches == [(22, 333), (22, 333)]


def _reference(attachment_id, filename):
    return {
        "_type": "url",
        "url": f"{URL}#attachment={attachment_id}",
        "id": attachment_id,
        "title": filename,
        "uploader": "alice",
    }


@pytest.mark.parametrize("url", [URL, URL.replace("//", "//canary.")])
def test_a_message_link_yields_a_reference_to_each_attachment_link(
    exit_handlers, url
):
    assert extract(url=url) == {
        "_type": "playlist",
        "entries": [_reference("9", "a.mp3"), _reference("10", "b.mp3")],
    }


@pytest.mark.parametrize("host", ["//", "//canary."])
def test_an_attachment_link_yields_its_one_attachment_as_a_track(
    exit_handlers, host
):
    link = f"{URL}#attachment=10"
    assert extract(url=link.replace("//", host)) == {
        "id": "10",
        "url": "https://cdn/b.mp3",
        "webpage_url": link,
        "title": "b.mp3",
        "uploader": "alice",
    }


@pytest.mark.parametrize(
    "attachment_id",
    ["9", "11", "1", ""],
    ids=["unplayable", "missing", "id-prefix", "no-id"],
)
def test_a_named_attachment_that_cannot_play_is_an_empty_playlist(
    exit_handlers, attachment_id
):
    FakeHTTPClient.attachments = discord_attachments("cover.png", "b.mp3")
    assert extract(url=f"{URL}#attachment={attachment_id}") == {
        "_type": "playlist",
        "entries": [],
    }


@pytest.mark.parametrize(
    "filenames, playable",
    [
        (["cover.png", "song.mp3"], ["song.mp3"]),
        (["SONG.MP3"], ["SONG.MP3"]),
        (["mix.m4b", "song.mp3"], ["song.mp3"]),
        (
            ["b.flac", "notes.txt", "a.mp3", "c.ogg"],
            ["b.flac", "a.mp3", "c.ogg"],
        ),
        (["cover.png", "notes.txt"], []),
        ([], []),
    ],
    ids=["mixed", "letter-case", "m4b", "order", "none-playable", "empty"],
)
def test_only_playable_attachments_are_yielded_in_order(
    exit_handlers, filenames, playable
):
    FakeHTTPClient.attachments = discord_attachments(*filenames)
    result = extract()
    assert result["_type"] == "playlist"
    assert [e["title"] for e in result["entries"]] == playable


def test_one_exit_handler_closes_the_client(exit_handlers):
    extract()
    extract()
    assert len(exit_handlers) == 1
    exit_handlers[0]()
    assert FakeHTTPClient.instances[0].closed


def test_fetch_failure_is_download_error(exit_handlers):
    FakeHTTPClient.fetch_error = RuntimeError("boom")
    with pytest.raises(DownloadError):
        extract()


def test_extraction_does_not_import_the_bot_entrypoint(exit_handlers):
    extract()
    assert "musicbot.__main__" not in sys.modules


def test_failed_login_is_download_error_and_retried(exit_handlers):
    FakeHTTPClient.login_error = RuntimeError("bad token")
    with pytest.raises(DownloadError):
        extract()
    assert FakeHTTPClient.instances[0].closed
    assert exit_handlers == []
    FakeHTTPClient.login_error = None
    extract()
    assert len(FakeHTTPClient.instances) == 2
    assert FakeHTTPClient.instances[1].logins == ["tok"]
    assert len(exit_handlers) == 1


def test_the_admitted_link_is_fetched(exit_handlers):
    extract()
    (client,) = FakeHTTPClient.instances
    assert client.fetches == [(22, 333)]


def test_another_message_link_is_refused_without_a_fetch(exit_handlers):
    with pytest.raises(DownloadError):
        extract(url="https://discord.com/channels/1/22/334")
    assert [c.fetches for c in FakeHTTPClient.instances] == []


def test_with_no_admitted_link_nothing_is_fetched(exit_handlers):
    with pytest.raises(DownloadError):
        extract(admitted=None)
    assert [c.fetches for c in FakeHTTPClient.instances] == []
