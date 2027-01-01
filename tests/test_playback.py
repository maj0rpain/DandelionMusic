"""What `musicbot/playback.py` may import, and the base its audio probe
forwards through."""

import musicbot.playback as playback_module
from musicbot.audio_source import ForwardingSource

from helpers import imported_names


def test_playback_imports_no_song_bot_or_playlist_class_at_runtime():
    imported = imported_names(playback_module, skip_type_checking=True)

    # PauseState, a value Playback returns, is the one thing it takes
    # from musicbot.playlist; the Playlist class itself stays out
    forbidden = {"musicbot.song", "musicbot.bot", "musicbot.playlist.Playlist"}
    assert not forbidden & imported


def test_playback_takes_only_the_forwarding_base_from_audio_source():
    imported = imported_names(playback_module)

    assert {n for n in imported if n.startswith("musicbot.audio_source")} == {
        "musicbot.audio_source",
        "musicbot.audio_source.ForwardingSource",
    }


def test_the_audio_probe_leaves_the_forwarding_to_its_base():
    probe = playback_module._AudioProbe

    assert issubclass(probe, ForwardingSource)
    assert not {"__getattr__", "__setattr__"} & vars(probe).keys()
