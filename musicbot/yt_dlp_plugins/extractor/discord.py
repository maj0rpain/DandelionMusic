import asyncio
import re
import atexit

from discord.http import HTTPClient
from yt_dlp.extractor.common import InfoExtractor

from config import config
from musicbot import worker_context
from musicbot.message_link import MESSAGE_LINK_PATTERN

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
    _VALID_URL = MESSAGE_LINK_PATTERN

    def _real_extract(self, url):
        from musicbot import linkutils
        from musicbot.loader import admits_link

        if not admits_link(url):
            raise linkutils.download_error(
                ValueError("message link not admitted for this load")
            )
        client = _get_client()

        match = re.match(self._VALID_URL, url)
        try:
            resp = worker_context.run(
                client.get_message(
                    int(match.group("channel_id")),
                    int(match.group("message_id")),
                ),
                timeout=linkutils.HTTP_TIMEOUT,
            )
        except Exception as e:
            raise linkutils.download_error(e) from e
        uploader = resp["author"]["username"]
        entries = [
            {
                "id": a["id"],
                "url": a["url"],
                "title": a["filename"],
                "uploader": uploader,
            }
            for a in resp["attachments"]
        ]
        return {"_type": "playlist", "entries": entries}
