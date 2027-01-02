"""d!search offers the loader's songs as its picks."""

from musicbot.commands import music
from musicbot.commands.music import Music
from discord_fakes import RecordingCtx, shared_cog
from helpers import plain_song, run


def test_search_offers_the_loaders_songs_as_its_picks(monkeypatch):
    songs = [plain_song("T1"), plain_song("T2")]

    async def search_youtube(query, count):
        return songs

    monkeypatch.setattr(music, "search_youtube", search_youtube)

    class KwargCtx(RecordingCtx):
        async def send(self, message=None, **kwargs):
            self.sent.append(kwargs)
            return "message"

    ctx = KwargCtx()
    run(Music._search.callback(shared_cog(Music), ctx, query="q"))
    sent = ctx.sent[-1]
    assert len(sent["view"].children) == 2
    values = " ".join(f.value for f in sent["embed"].fields)
    assert "T1" in values and "T2" in values
