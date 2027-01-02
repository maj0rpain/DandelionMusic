# Glossary

**Admission**: the decision whether a request - a command, a player button click, a pick, or a reaction - may act now, and, for one that may bring the bot into voice, the join that follows it. A refused request does nothing; a join happens only after every check has admitted it.

**Auto-join**: the voice join the bot makes by itself when it starts serving a guild, at startup or on joining the guild, into the guild's start voice channel, or its first voice channel when that is not set or no longer exists. It is made only for a guild whose voice timeout is off, and never when auto-joining is disabled for the whole bot. No member requests it, so admission plays no part in it. It connects a bot that is out of voice and never moves one that is in voice.

**Library index**: the bot's picture of the local music library as of one scan of the library folder: its artists, each artist's albums and each album's songs. A refresh makes a new one and never changes an old one, so a browse or search message keeps the one it was opened with.
_Avoid_: library snapshot, index snapshot

**Enrichment**: what is known about an artist or album beyond the library index itself: online listener counts, popularity and community tags, and cover art from the web or the files' embedded artwork. A browse screen draws without it and fills it in when it arrives.

**Extraction lane** - one of the loader's dedicated extraction workers: the *preload lane* serves only preloads, so playback never waits behind a user-requested load in the *load lane*.

**Joining command**: a command that may bring the bot into the invoker's voice channel, or move it there: when it runs, once its own checks on its input have passed, or later, when a pick from a message it sent acts in its name. Every other command never brings the bot into voice or moves it there.

**Truncated playlist**: a Spotify playlist or album that loaded fewer tracks than Spotify reports it has, because the bot has no Spotify API credentials, the API refused it and only its public page could be read, or the API failed partway through. The user is told how many of how many were queued, and why.

**Guild whitelist** - The guilds the bot may stay in. When it is empty the whitelist is *disabled* and every guild is *admitted*; otherwise a guild is admitted only if it is listed. A change that leaves a present guild unadmitted makes the bot leave it.

**Enqueue outcome**: what adding a request's songs to the queue did: started playing it, placed it at a numbered queue position, failed to start it, added a batch of songs as one request (a playlist, possibly truncated, a saved playlist, or a library pick with files skipped), or refused it, because the bot was disconnecting or because it had left voice before the songs arrived. A refused request places nothing and starts nothing. The reply to a play request that reached the adding of its songs, even if it was refused there, is drawn from it. Whatever stops a request before that (no track given, a refusal by admission or by the message-link gate, a saved playlist that could not be loaded, or a track that could not be loaded, a library pick's skipped files apart) has no enqueue outcome, and any reply it gets is its own error.

**Playback**: one guild's start/advance/stop state machine over its voice connection: which track is starting or playing, which comes next, and when the queue backup is written. Distinct from a guild session (the guild's settings, controller and player panel, `GuildSessions`). Its states are idle, starting (a track is claimed but not yet handed to the voice connection: its preload has not finished, or the connection is not up yet), active (playing or paused), ending (the playing track has ended on its own and the queue has not moved past it yet; nothing is started while it holds, and a request made then is queued behind that track) and disconnecting (teardown of the voice session under way; it takes precedence over the other four, and nothing is placed or started while it holds).

**Queue backup**: A guild's queue as last saved to disk: its queued tracks, its play history, the names of the tracks it played and its loop mode. It is saved as the queue changes, and saved empty when the queue plays to its end; but, a dropped failed track aside, an empty queue is never saved while the bot is idle, so the last real queue survives a stop or a disconnect, and `d!restore` brings it back.
_Avoid_: playlist backup

**Player panel**: A guild's playback-facing side in Discord: the channel the bot posts playback news to (now playing, skipped tracks), and the one message whose buttons follow the playback state. _Avoid_: view, now-playing message.

**Message link**: a `discord.com/channels/<guild>/<channel>/<message>` URL used as a track; playing it plays that message's playable attachments (those whose file name has a supported extension), and only a member who can read that message in the same guild may play it. A message is fetched only under a message link the gate has checked: one the request itself names (typed, picked or reacted to), a saved playlist's entry checked for the member loading the playlist, or, when a queued song is re-extracted, the link of the checked track that queued it. One reached through a short link or a redirect is refused, and so is the re-extraction of a song that keeps no checked track.

**Attachment link**: a message link that also names one attachment of its message, by the attachment's id. It is the page URL of a song queued from a message link, and what a saved playlist and the queue backup keep for it; playing it plays that one attachment, under the message link's rule. The attachment's signed download URL is only the song's stream URL, and is read again from the message when it has expired or is about to.

**Checked track**: the value the message-link gate returns for a track it let through: the track, plus the message link it admitted (the admitted link) when the track is one. Only the gate gives a track an admitted link; the controller takes only a checked track, and the loader fetches a Discord message only for a checked track's admitted link, which admits that one message: the message link itself and each of its attachment links. A song queued from a message link keeps the checked track that queued it.

**Failed track**: A track that could not be played: its start failed (its stream could not be loaded, or it has no stream URL), or it ended on its own without producing any audio. A failed track is reported on the player panel and removed from the queue, whatever the loop mode. A user's skip or stop is never a failure. _Avoid_: dead song, broken track.
