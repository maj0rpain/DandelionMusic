import random
from typing import TYPE_CHECKING, Optional
from collections import deque
from enum import StrEnum

from discord import Embed

from config import config
from musicbot.song import Song
from musicbot.utils import songs_embed

if TYPE_CHECKING:
    # type-only: queue_backup imports LoopMode and Playlist from here
    from musicbot.queue_backup import RestoredQueue

LoopMode = StrEnum("LoopMode", config.get_dict("LoopMode"))
LoopState = StrEnum("LoopState", config.get_dict("LoopState"))
PauseState = StrEnum("PauseState", config.get_dict("PauseState"))
PlaylistErrorText = StrEnum(
    "PlaylistErrorText", config.get_dict("PlaylistError")
)


class PlaylistError(Exception):
    pass


class Playlist:
    """Stores the youtube links of songs to be played and already played
    Offers basic operation on the queues"""

    def __init__(self):
        # Stores the links os the songs in queue and the ones already played
        self.playque: deque[Song] = deque()
        self.playhistory: deque[Song] = deque()

        # A seperate history that remembers
        # the names of the tracks that were played
        self.trackname_history: deque[str] = deque()

        self.loop = LoopMode.OFF

    def __len__(self):
        return len(self.playque)

    def __bool__(self) -> bool:
        return bool(self.playque)

    def __getitem__(self, key: int) -> Song:
        return self.playque[key]

    def add_name(self, trackname: str):
        self.trackname_history.append(trackname)
        if len(self.trackname_history) > config.MAX_TRACKNAME_HISTORY_LENGTH:
            self.trackname_history.popleft()

    def add(self, track: Song):
        self.playque.append(track)

    def insert_next(self, track: Song) -> int:
        """Puts `track` directly after the current track; on an empty
        queue it becomes the head. Returns the index it was placed at."""
        if self.playque:
            self.playque.insert(1, track)
            return 1
        self.playque.append(track)
        return 0

    def has_next(self) -> bool:
        return len(self.playque) >= (2 if self.loop != LoopMode.ALL else 1)

    def has_prev(self) -> bool:
        return (
            len(
                self.playhistory if self.loop != LoopMode.ALL else self.playque
            )
            != 0
        )

    def next(self, ignore_single_loop=False) -> Optional[Song]:
        if len(self.playque) == 0:
            return None

        if self.loop == LoopMode.OFF or (
            ignore_single_loop and self.loop == LoopMode.SINGLE
        ):
            self.playhistory.append(self.playque.popleft())
            if len(self.playhistory) > config.MAX_HISTORY_LENGTH:
                self.playhistory.popleft()
            if len(self.playque) != 0:
                return self.playque[0]
            else:
                return None

        if self.loop == LoopMode.ALL:
            self.playque.rotate(-1)

        return self.playque[0]

    def drop_head(self) -> Optional[Song]:
        """Removes the head of the queue without rotating or adding it
        to the play history, in every loop mode. Returns the new head,
        or None when the queue is now empty."""
        if self.playque:
            self.playque.popleft()
        return self.playque[0] if self.playque else None

    def prev(self) -> Optional[Song]:
        if self.loop != LoopMode.ALL:
            if len(self.playhistory) != 0:
                song = self.playhistory.pop()
                self.playque.appendleft(song)
                return song
            else:
                return None

        if len(self.playque) == 0:
            return None

        self.playque.rotate()

        return self.playque[0]

    def shuffle(self):
        # guarded like clear() below: the callers gate on is_active(),
        # which stays True for a moment after AudioController.stop()
        # has already emptied the queue, so `d!stop` followed straight away by
        # `d!shuffle` can reach this with nothing to shuffle
        if not self.playque:
            return
        first = self.playque.popleft()
        random.shuffle(self.playque)
        self.playque.appendleft(first)

    def clear(self):
        if self.playque:
            first = self.playque.popleft()
            self.playque.clear()
            self.playque.appendleft(first)

    def replace_with(self, restored: "RestoredQueue"):
        """Replaces the queue, the play history, the track names and
        the loop mode with the restored ones, keeping this object."""
        self.playque = deque(restored.queue)
        self.playhistory = deque(restored.history)
        self.trackname_history = deque(restored.names)
        self.loop = restored.loop

    def _check_and_get(self, index: int) -> Song:
        """Checks if song at `index` can be moved
        Returns the song or raises PlaylistError with description"""
        if index < 0:
            raise PlaylistError(PlaylistErrorText.NEGATIVE_INDEX)
        if index == 0:
            raise PlaylistError(PlaylistErrorText.ZERO_INDEX)
        try:
            return self.playque[index]
        except IndexError as e:
            raise PlaylistError(PlaylistErrorText.MISSING_INDEX) from e

    def remove(self, index: int) -> Song:
        song = self._check_and_get(index)
        del self.playque[index]
        return song

    def move(self, oldindex: int, newindex: int):
        song = self._check_and_get(oldindex)
        self._check_and_get(newindex)
        del self.playque[oldindex]
        self.playque.insert(newindex, song)

    def queue_embed(self) -> Embed:
        return songs_embed(
            config.QUEUE_TITLE.format(tracks_number=len(self.playque)),
            list(self.playque)[: config.MAX_SONG_PRELOAD],
        )
