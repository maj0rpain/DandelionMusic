# CLAUDE.md

DandelionMusic (package `doybot-music`): a Discord music bot (discord.py, `yt-dlp`, ffmpeg). Requires Python >= 3.13.

## Commands

Dependencies are managed only with [`uv`](https://docs.astral.sh/uv/); `uv.lock` is the single source of truth (no `requirements.txt`).

```bash
uv sync                          # install deps
uv run python -m musicbot        # run the bot (run.py forwards here)
uv run --group dev pytest        # tests (see tests/CLAUDE.md)
docker compose up --build        # run in Docker
uv run --group dev pre-commit install  # once per clone: run the hooks on every commit
uv run --group dev pre-commit run --all  # black -l 79, flake8 --ignore E203,W503
# Dependabot keeps `uv.lock`, the pre-commit hooks, the Docker images and the GitHub Actions current: minor and patch updates come as one weekly grouped PR per ecosystem, majors as one PR each; it never moves the Docker image's Python minor or major version, which changes by hand alongside CI and `.python-version`; it does not move `davey` to 0.2 or later, which waits for a discord.py release supporting it. It does not bump the `bgutil-provider` image tag: the uv PR that bumps `bgutil-ytdlp-pot-provider` fails the compose tag-equality test until the compose image tag is set to the same version in that PR.
```

Setup: copy `.env.sample` to `.env`; `BOT_TOKEN` is required.

## Module map

- `musicbot/__main__.py` / `run.py` - entrypoint; `run.py` is a thin forwarder.
- `musicbot/bot.py` - `MusicBot`, custom `Context`; user-facing replies go through `ctx.send(...)`, not raw channel sends.
- `musicbot/admission.py` - request admission: per request kind, the checks, the join and the current controller; every Music command, General's voice commands, player button, pick and reaction goes through it. It also holds what a decision is made of: the refusal error (`CheckError`), the session lookups (`get_audiocontroller`, `get_settings`), the permission checks (`dj_check`, `owner_check`, `is_bot_owner`, and `settings_admin_check`: administrator or application owner only, for `d!setting`), the joining-command marker (`joining_command`), the voice connect port (`connect_to`, `VC_CONNECT_TIMEOUT`), and the command-channel rule (`command_channel_allows`), which the button plugin reads to decide where to offer its reaction button.
- `musicbot/stdio.py` - the stdio fallback: `wrap_stdio` wraps `sys.stdout`/`sys.stderr` in `OutputWrapper`, which writes to `log.txt` once the real stream fails; called by the entrypoint and by each loader worker's start-up; imports only the standard library.
- `musicbot/dependencies.py` - `check_dependencies` alone: the start-up probe that raises `RuntimeError` when ffmpeg or opus is missing; called by the entrypoint.
- `musicbot/sessions.py` - `GuildSessions` (`bot.sessions`): each guild's settings, controller and player panel, their creation, lookup (`None` when not registered) and disposal; it does one build, replacement or disposal per guild at a time; the auto-join (`auto_join`) is a step of its own, apart from creating a session (`get_or_create`, which never joins voice and leaves the guild owed one auto-join when it builds a controller).
- `musicbot/audiocontroller.py` - per-guild controller over the queue: volume, loop, inactivity timer (`Timer`), preload sweep, and the asset path (`ASSETS_PATH`, `asset`) of the disconnect sound; its public methods delegate the start/advance/stop state machine to `Playback`, and it holds the guild's `QueueBackup` as `backup`, which it gives `Playback` to write and restores from; `udisconnect()` (so `dispose()`, `d!reset` and the bot's shutdown too) returns only once its `flush()` has.
- `musicbot/audio_source.py` - how a song becomes an audio source: `open_source(song, volume, log_label)` (`volume` in percent), which picks ffmpeg's options and protocol whitelist per kind of song and pipes a piped song's yt-dlp download into ffmpeg, killed and reaped on cleanup; and `ForwardingSource`, the one attribute-forwarding proxy, which the piped-download wrapper and Playback's audio probe subclass.
- `musicbot/player_panel.py` - `PlayerPanel` (one per guild, built by `GuildSessions`): the destination channel, announcements, the player message, its refresh and its stale-message/expired-token recovery; implements the controller's panel port. `PanelSnapshot` (defined in `musicbot/panel_snapshot.py` so the controller can build one without importing the panel) is the controller's read-only state it draws from.
- `musicbot/playback.py` - `Playback` (one per controller) and `PlaybackState`: the start token, pending start, picked-next song, playing flag, the ending state (a track that ended on its own and whose end is still awaited), disconnect guard, the wait for the voice connection before a start hands its track over (bounded by the voice connect timeout the controller passes in), the `after=` hop, the one failed-track path (a track whose start fails - its stream cannot be loaded or it has no direct stream URL - or that ends on its own having played nothing, found by its audio probe), and when the queue backup is written; depends only on ports the controller injects (callables, the `timer`, the `log_label` and the `connect_timeout`) and on `ForwardingSource`, its audio probe's base (the one name it takes from `musicbot/audio_source.py`), never `bot`, `guild` or `Playlist`.
- `musicbot/playlist.py` / `musicbot/song.py` - queue/history and per-track metadata; a controller has one `Playlist` for its life, and a restore fills it in place (`Playlist.replace_with`), so `Playback` can hold its bound methods; the song also keeps its download info (what yt-dlp needs to download its stream) and, when a message link queued it, the checked track that queued it. Neither class allows for old backups: `queue_backup.py` migrates those. `song.py` also holds `songs_embed`, the song-list embed the queue and `d!search` show.
- `musicbot/queue_backup.py` - the queue backup (a guild's queue as last saved to disk): `QueueBackup` (one per controller) is the one owner of its path, its format (a versioned JSON record, `backup/playlist_<guild id>.json`), its atomic write and its reading, and migrates the legacy pickle, read only while there is no JSON file. `save()` only takes a snapshot on the event loop and never raises: one writer task per `QueueBackup` serialises and writes the newest snapshot in a thread (in the calling thread when no loop is running), one write at a time, under a lock per file that is never taken on a running loop. `async flush()` returns once nothing is being written or waiting. `load()` answers from the newest snapshot while its write has not finished, else from the file; it returns a `RestoredQueue` or `None` and raises only `BackupUnreadable`, its cause the underlying error. A new `Song` or `Playlist` field the backup must keep is added to the record there; a version 1 file written before songs kept their checked track has no `checked_track` key, which reads as none.
- `musicbot/playlists.py` - saved playlists: the only reader/writer of `SavedPlaylist.songs_json`, which it also reads in the legacy bare-string format; callers use `PlaylistEntry`/`PlaylistRef`/`PlaylistContents`/`SavedEntry`.
- `musicbot/truncation.py` - `Truncation` (a cut-short Spotify playlist's reported total and its `TruncationReason`) with the one cut-short rule (`Truncation.of`) and the user notice; imports only `config`, `enum` and `dataclasses`.
- `musicbot/outcome.py` - `EnqueueOutcome` (what adding a request's songs did) and `render`, the one function that turns it into a `Reply` or nothing; imports neither the controller nor voice machinery.
- `musicbot/loader.py` - yt-dlp extraction in two worker processes, the load lane and the preload lane; a song queued from a message link is re-extracted at preload under its checked track, and one with no checked track is never fetched; the worker's downloader (`_new_downloader`) excludes the generic extractor on every hop; calling it before `init()` raises `LoaderNotRunning`.
- `musicbot/worker_context.py` - the extraction worker's event loop and the admitted link of the load it is running (`start`, `run`, `close`, `admitting`, `admitted_link`); the loader and both yt-dlp extractor plugins run every worker coroutine through its `run`, and a time limit is that call's `timeout`; the loop is never handed out; imports only the standard library.
- `musicbot/message_link.py` - the message-link gate (`check_message_link`, `gate_or_refuse` - the shared gate-and-reply step, `check_saved_link` - the gate for a saved playlist's entry, silent when it refuses, `is_message_link`, `MESSAGE_LINK_PATTERN`): refuses a Discord message link the requesting member cannot read and makes the checked track for a track it lets through; also reads the message (`named_message`) and the attachment (`named_attachment`) a link names and writes attachment links (`NamedMessage.attachment_link`), and rebuilds the checked track a queue backup saved (`restored_track`); `is_message_link` is the one "is this a message link" rule; imports nothing from `musicbot.loader` or `musicbot.linkutils` at module level.
- `musicbot/keyed_locks.py` - `KeyedLocks`: one `asyncio.Lock` per key with weak values (an entry goes once nothing references its lock), used by guild setting writes, saved-playlist changes and the session registry; imports only the standard library.
- `musicbot/urltext.py` - the URL text rules: the URL pattern (`url_regex`) and a url's bare form (`bare_url`), the Spotify link and URI patterns, `is_single_url`, the clean-up of user-typed track text (`normalize_track`), the URLs in a message (`get_urls`), `SiteTypes` and `ALLOWED_REMOTE_SCHEMES`; imports only the standard library and `FILE_SCHEME` from `musicbot.library`.
- `musicbot/linkutils.py` - URL classification against the yt-dlp extractors (`identify_url`, `get_site_type`: a URL reaches an extractor only when its scheme and host pass `_is_fetchable`, word:word text only when a search extractor claims it, else it is a search query), the extractor restriction both yt-dlp instances read (`ALLOWED_EXTRACTORS`: all but the generic one), the extractor lookup it uses (`get_ie`, memoised per process with a bounded cache, `EXTRACTOR_CACHE_SIZE`), the two YouTube extractors the loader's search calls pass (`YT_IE`, `YT_SEARCH_IE`), short-link hosts (`SHORT_LINK_HOSTS`), the hop-checked redirect follower (`_follow`), which carries short and custom links (`resolve_redirects`) and every page fetch (`get_soup`: Spotify scrapes, the Suno extractor) and Spotify resolution.
- `musicbot/library_metadata.py` - library enrichment (Last.fm/Spotify stats and art, embedded covers): `Enricher(clock, spotify, lastfm_session)` holds the six `CachedLookup` lookups (Last.fm and Spotify artist and album, the tag read and the artwork read, the latter with a `ByteBoundedStore`), and the public `get_enrichment(index, artist, album)` delegates to `default_enricher`; an index rebuild clears them by itself (the generation check).
- `musicbot/cached_lookup.py` - `CachedLookup`: a remote lookup's cache, in-flight dedup (shielded), timeout and failure cooldown, around a backend passed in and an optional passed-in store (a `dict` by default; `ByteBoundedStore` keeps the art cache's byte-budget and entry-cap eviction); imports only the standard library.
- `musicbot/library_browse.py` - the library browse cursor.
- `musicbot/library_session.py` - `BrowseSession`, `Move` and `Frame`: the browse cursor (private to the session) plus what the browse message shows (drawn enrichment, attachment key, one synchronous frame per draw, each from one screen); each of the session's three moves (`descend`, `back`, `page_by`) returns a `Move` carrying its undo and, on a level change, its enrichment token; Discord-free. `LibraryBrowseView` is its Discord adapter.
- `musicbot/duration.py` - `whole_seconds`, the one whole-seconds duration rule (`None` for a missing or exactly-zero length, else `round`), shared by `Song` and `audiotags`; `Song` also reads a length that rounds to zero as unknown (`None`); imports nothing from the project.
- `musicbot/library_display.py` - the library display helpers: `KIND_EMOJI` and `trim()` (UTF-16 code units), which the browser and the search results share, and `NAME_TITLE_LIMIT`, the browse title's trim limit; Discord-free, imports nothing from the project.
- `musicbot/reply_size.py` - Discord's size limits, named once (message, embed field value, whole embed, fields per embed, embed title), and the rules that keep a list reply within them, counted in UTF-16 code units: `split_lines` packs lines into message texts (`d!playlist list`, `d!history`), `link_value` makes an entry's link field value and `split_fields` groups fields into embed pages (both `d!playlist show`), and `cut` is the cut-with-an-ellipsis they share; Discord-free, imports only `musicbot.library_display` from the project.
- `musicbot/views.py` - `OwnedView`: a single-owner view's owner check, silent refusal, message and message edit; `SearchView`, `LibraryView` and `SimplePaginator` (`d!playlist show`'s Prev/Next listing) subclass it. `MusicButton`: the admission-checked button the player panel and search picks use. `admit_click`: turns a click into an admitted context and controller, shared by `MusicButton` and the library picks.
- `musicbot/settings.py` - the database schema (SQLAlchemy models) and the auto-migrations (`run_migrations`); imports nothing from `discord` or `musicbot`.
- `musicbot/setting_descriptors.py` - everything about guild settings but their table: the `SETTINGS` table of `SettingDescriptor`s is the single place a guild setting is described (its column aside): it drives defaults, conversion, the `d!setting show` embed (`format_settings`) and the generated `d!setting` subcommands. Also loads guilds' settings, creating the missing rows (`load_many`), and writes them (`update_setting`, `reset_setting`), and holds `get_emoji`, the stored-emoji lookup, which the button plugin uses too.
- `musicbot/guild_whitelist.py` - the guild whitelist: admission (`load` -> `Whitelist.admits`), `add`/`remove` returning a `WhitelistChange` (outcome and guilds to leave), and the one-time `GUILD_WHITELIST` env import; the `WhitelistedGuild` table stays in `settings.py`.
- `musicbot/commands/` - the `music`, `general`, `developer` cogs.
- `musicbot/plugins/button.py` - optional reaction-button plugin (`ENABLE_BUTTON_PLUGIN`).
- `config/config.py` - `Config`: class attributes are the settings schema and defaults, overridden from `.env`.

## Rules

- `Config` is read-only; runtime state goes in the DB - see ADR-0001 (`docs/adr/0001-config-is-read-only.md`).
- A new setting is a `Config` class attribute with a comment directly above it describing it.
- Don't move `_help`/`_help_autocomplete` into `MusicBot`; they stay module-level (`musicbot/bot.py`).
- discord.py's `after=` callback runs on its audio thread; it only hops to the loop (`call_soon_threadsafe`). `Playback`'s track-ended handling and everything it calls are loop-only (`musicbot/playback.py`).
- `musicbot/audiocontroller.py` imports nothing from `discord.ui`, and sends no user-facing message; the player panel does (a test asserts the import).
- `musicbot/audio_source.py` imports nothing from `musicbot.audiocontroller`, `musicbot.playback`, `musicbot.bot` or `musicbot.loader`, and `Song` only inside `if TYPE_CHECKING:` (`tests/test_audio_source.py` asserts it) - don't add those imports; `musicbot/playback.py` imports this module, so one back would be a cycle.
- `musicbot/library_browse.py` imports only `musicbot.library` and `typing` (`tests/test_library_browse.py` asserts it) - don't add imports.
- `musicbot/library_session.py` imports only `musicbot.library`, `musicbot.library_browse`, `musicbot.library_display` and `typing`, plus `musicbot.library_metadata` inside `if TYPE_CHECKING:` only (`tests/test_library_session.py` asserts it) - don't add imports.
- `musicbot/library_display.py` imports nothing from the project (`tests/test_library_display.py` asserts it) - don't add imports.
- `musicbot/reply_size.py` imports nothing from `discord` and, from the project, only `trim` from `musicbot.library_display` (`tests/test_reply_size.py` asserts it) - don't add imports.
- `musicbot/urltext.py` imports only the standard library and `FILE_SCHEME` from `musicbot.library` (`tests/test_urltext.py` asserts it) - don't add imports from the project or third parties.
- `musicbot/linkutils.py` imports nothing from `musicbot.loader` (`tests/test_linkutils.py` asserts it) - don't add that import.
- `musicbot/message_link.py` imports nothing from `musicbot.loader` or `musicbot.linkutils` at module level (`tests/test_message_link.py` asserts it) - don't add those imports.
- `musicbot/worker_context.py` imports nothing from the project (`tests/test_worker_context.py` asserts it) - don't add imports.
- `musicbot/admission.py` imports nothing from the project (the `musicbot` package) at runtime: only the standard library, `discord` and `config`, with the project's types inside `if TYPE_CHECKING:` (`tests/test_admission.py` asserts it) - don't add imports.
- `musicbot/stdio.py` imports only the standard library (`tests/test_stdio.py` asserts it) - don't add other imports.
- `musicbot/settings.py` imports nothing from `discord` or `musicbot` (`tests/test_migrations.py` asserts it) - don't add those imports.

## Agent skills

### Issue tracker

GitHub Issues on `maj0rpain/DandelionMusic`, via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical roles, unchanged (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root (`GLOSSARY.md` is created lazily by `/domain-modeling`). See `docs/agents/domain.md`.
