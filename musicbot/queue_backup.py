"""The queue backup: a guild's queue as last saved to disk, which
`d!restore` brings back."""

from dataclasses import dataclass
from typing import Sequence

from musicbot.playlist import LoopMode
from musicbot.song import Song


@dataclass(frozen=True)
class RestoredQueue:
    """What a queue backup holds: the queued songs, the play-history
    songs, the names of the tracks played and the loop mode."""

    queue: Sequence[Song]
    history: Sequence[Song]
    names: Sequence[str]
    loop: LoopMode
