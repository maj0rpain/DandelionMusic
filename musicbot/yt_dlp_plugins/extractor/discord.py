import asyncio
import atexit

from discord.http import HTTPClient
from yt_dlp.extractor.common import InfoExtractor

from config import config
from musicbot import worker_context
from musicbot.message_link import (
    MESSAGE_LINK_PATTERN,
    named_attachment,
    named_message,
)

# The extractor's own discord.py client, created lazily on the
# worker's loop and logged in once; None until a login has succeeded.
_client = None


async def _new_client():
    return HTTPClient(asyncio.get_running_loop())


def _get_client():
    global _client
    if _client is not None:
        return _client
    from musicbot import linkutils

    client = worker_context.run(_new_client())
    try:
        worker_context.run(
            client.static_login(config.BOT_TOKEN),
            timeout=linkutils.HTTP_TIMEOUT,
        )
    except Exception as e:
        try:
            worker_context.run(client.close())
        except Exception:
            pass
        raise linkutils.download_error(e) from e
    _client = client
    atexit.register(lambda: worker_context.run(client.close()))
    return client


class DiscordAttachmentsIE(InfoExtractor):
    """A message link yields a playlist of references, one attachment
    link per playable attachment. An attachment link yields that one
    attachment as a track whose stream is its signed URL, or an empty
    playlist when it is missing or not playable."""

    _VALID_URL = MESSAGE_LINK_PATTERN

    def _real_extract(self, url):
        from musicbot import linkutils
        from musicbot.loader import admits_link

        if not admits_link(url):
            raise linkutils.download_error(
                ValueError("message link not admitted for this load")
            )
        client = _get_client()

        message = named_message(url)
        try:
            resp = worker_context.run(
                client.get_message(
                    int(message.channel_id),
                    int(message.message_id),
                ),
                timeout=linkutils.HTTP_TIMEOUT,
            )
        except Exception as e:
            raise linkutils.download_error(e) from e
        uploader = resp["author"]["username"]
        playable = [
            a
            for a in resp["attachments"]
            if linkutils.has_supported_extension(a["filename"])
        ]

        wanted = named_attachment(url)
        if wanted is None:
            return self.playlist_result(
                [
                    self.url_result(
                        message.attachment_link(a["id"]),
                        video_id=a["id"],
                        video_title=a["filename"],
                        uploader=uploader,
                    )
                    for a in playable
                ]
            )
        for a in playable:
            if a["id"] == wanted:
                return {
                    "id": a["id"],
                    "url": a["url"],
                    "webpage_url": message.attachment_link(a["id"]),
                    "title": a["filename"],
                    "uploader": uploader,
                }
        return self.playlist_result([])
