"""A live stream survives the site's failures without anyone touching the computer."""
import asyncio
import os
import shutil
import tempfile
import time
import types
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

from aerplay import airplay, core

PIECE = b"\x47" + b"\x00" * 187


class Site:
    """A stand-in for a streaming site: two qualities of one live video, a new piece every second."""

    def __init__(self):
        self.began = time.monotonic()
        self.low = "ok"             # what happens to requests for the second quality
        self.dead = False           # nothing new is listed any more

    def newest(self):
        if not self.dead:
            self.last = 100 + int(time.monotonic() - self.began)
        return self.last

    async def handle(self, request):
        name = request.path.strip("/")
        if name == "master.m3u8":
            return web.Response(text="#EXTM3U\n"
                                "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\nhigh.m3u8\n"
                                "#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\nlow.m3u8\n")
        if name == "low.m3u8" and self.low != "ok":
            if self.low == "hangs":
                await asyncio.sleep(3)
            return web.Response(status=self.low) if isinstance(self.low, int) else web.Response(text="<html>no")
        if name.endswith(".m3u8"):
            newest, kind = self.newest(), name[:-5]
            return web.Response(text=f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:{newest - 4}\n" +
                                "".join(f"#EXTINF:1.0,\n{kind}{i}.ts\n" for i in range(newest - 4, newest + 1)))
        return web.Response(body=PIECE)


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name in ("CONFIG_DIR", "CACHE_DIR", "DATA_DIR", "OLD_CONFIG_DIR"):
            self.patch(core, name, os.path.join(folder.name, name))
        self.site = Site()
        app = web.Application()
        app.router.add_get("/{name}", self.site.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.address = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.core = core.Core(lambda fn, *args: fn(*args))
        self.core.loop = asyncio.get_running_loop()
        await self.core._setup()
        self.addAsyncCleanup(self.core.client.close)
        self.addAsyncCleanup(self.core.stop)
        self.tv = aiohttp.ClientSession()
        self.addAsyncCleanup(self.tv.close)
        self.session = core.Session(core.Media(url=f"{self.address}/master.m3u8", kind="hls", live=True),
                                    f"http://127.0.0.1:{self.core.port}")
        self.session.clients = {"127.0.0.1"}
        self.core.sessions[self.session.token] = self.session

    def patch(self, *args):
        patch = mock.patch.object(*args)
        patch.start()
        self.addCleanup(patch.stop)

    async def get(self, url):
        async with self.tv.get(url) as resp:
            return resp.status, await resp.text(errors="replace")

    async def tune_in(self):
        """What the TV does first. Returns the addresses of the two qualities."""
        _, master = await self.get(self.session.proxied(self.session.media.url, "master.m3u8"))
        high, low = [line for line in master.splitlines() if line.startswith("http")]
        status, _ = await self.get(high)
        self.assertEqual(status, 200)
        return high, low

    @staticmethod
    def pieces(text):
        return [line for line in text.splitlines() if line.startswith("http")]

    # ---- a refused change of quality

    async def refused(self, how):
        high, low = await self.tune_in()
        self.site.low = how
        status, instead = await self.get(low)
        self.assertEqual(status, 200)
        _, current = await self.get(high)
        self.assertTrue(self.pieces(instead))
        self.assertLessEqual(set(self.pieces(instead)) - set(self.pieces(current)), set())
        await asyncio.sleep(2.5)                    # and it goes on, with new video
        status, later = await self.get(low)
        self.assertEqual(status, 200)
        self.assertGreater(len(set(self.pieces(later)) - set(self.pieces(instead))), 0)
        self.assertEqual((await self.get(self.pieces(later)[-1]))[0], 200)

    async def test_refused(self):
        await self.refused(403)

    async def test_gone(self):
        await self.refused(404)

    async def test_error_page(self):
        await self.refused("page")

    async def test_no_answer(self):
        self.patch(core, "VARIANT_PATIENCE", 0.5)
        await self.refused("hangs")

    async def test_a_working_change_goes_through(self):
        high, low = await self.tune_in()
        _, other = await self.get(low)
        _, current = await self.get(high)
        self.assertFalse(set(self.pieces(other)) & set(self.pieces(current)))

    async def test_first_quality_refused_is_reported(self):
        """With nothing playing yet there is nothing to stay on: the TV must hear about it."""
        _, master = await self.get(self.session.proxied(self.session.media.url, "master.m3u8"))
        self.site.low = 403
        self.assertEqual((await self.get(self.pieces(master)[1]))[0], 403)

    async def test_separate_audio_never_becomes_video(self):
        await self.tune_in()
        self.site.low = 403
        url = f"{self.address}/low.m3u8"
        self.session.variants.discard(url)          # as an audio track would be
        self.assertEqual((await self.get(self.session.proxied(url, "media.m3u8")))[0], 403)

    # ---- the TV freezes

    async def cast(self, script, seconds=12):
        """Play with a stand-in TV. script(player, attempt) acts out each attempt."""
        plays, outcome = [], []

        class Player(airplay.QueuePlayer):
            def __init__(self, _conf):
                self.changed = asyncio.Event()
                self.started = self.finished = self.paused = False
                self.starved = self.error = None

            def _lost(self):
                return False

            async def play(self, url, position=0, watch=None):
                plays.append((url, position))
                acting = asyncio.ensure_future(script(self, len(plays)))
                try:
                    await self._until_over(watch)
                finally:
                    acting.cancel()

        link = types.SimpleNamespace(close=lambda: None)
        self.patch(core.airplay, "QueuePlayer", Player)
        self.patch(core.airplay, "needs_queue", lambda _c: True)
        self.patch(core.pyatv, "connect", mock.AsyncMock(return_value=link))
        self.patch(core, "STALLED", 1.5)
        self.core.confs["tv"] = object()
        await self.core.play("tv", "http://video", outcome.append)
        self.core.position = 950
        await asyncio.wait({self.core.play_task}, timeout=seconds)
        return plays, outcome

    @staticmethod
    def says(player, name, **more):
        kind = "playbackState" if name in ("playing", "paused", "loading", "stopped") else "notification"
        player._on_event({"type": kind, "name": name, **more})

    async def freeze(self, player):
        """The messages the real TV sent on December 23, 2026."""
        self.says(player, "playing")
        await asyncio.sleep(0.2)
        self.says(player, "playbackLikelyToKeepUp", value=False)
        self.says(player, "playbackBufferEmpty")
        self.says(player, "loading")

    async def test_frozen_tv_is_started_again(self):
        await self.tune_in()

        async def script(player, attempt):
            if attempt == 1:
                await self.freeze(player)
            else:
                self.says(player, "playing")
                await asyncio.sleep(0.2)
                self.says(player, "stopped", reason="ended")
        plays, outcome = await self.cast(script)
        self.assertEqual(plays, [("http://video", 0)] * 2)      # live: from now, not from minute 15
        self.assertEqual(outcome, [None])

    async def test_paused_tv_is_left_alone(self):
        await self.tune_in()

        async def script(player, _attempt):
            self.says(player, "playing")
            self.says(player, "playbackBufferEmpty")
            self.says(player, "paused")
        plays, outcome = await self.cast(script, 5)
        self.assertEqual((len(plays), outcome), (1, []))

    async def test_short_hiccup_is_left_alone(self):
        await self.tune_in()

        async def script(player, _attempt):
            await self.freeze(player)
            await asyncio.sleep(0.5)
            self.says(player, "playbackLikelyToKeepUp", value=True)
        plays, outcome = await self.cast(script, 5)
        self.assertEqual((len(plays), outcome), (1, []))

    async def test_dead_source_is_said_on_the_tv(self):
        self.patch(core, "SOURCE_PATIENCE", 4)
        await self.tune_in()
        self.site.newest()
        self.site.dead = True

        async def script(player, attempt):
            if attempt == 1:
                await self.freeze(player)
                return
            self.says(player, "playing")
            await asyncio.sleep(0.2)
            self.says(player, "stopped", reason="ended")
        plays, outcome = await self.cast(script)
        self.assertEqual(len(plays), 2)
        self.assertRegex(plays[1][0], r"/file/video\.mp4$")
        self.assertIsInstance(outcome[0], core.SourceStopped)

    async def test_source_that_comes_back_is_picked_up(self):
        self.patch(core, "SOURCE_PATIENCE", 8)
        await self.tune_in()
        self.site.newest()
        self.site.dead = True

        def back():
            self.site.dead = False
        asyncio.get_running_loop().call_later(4, back)

        async def script(player, attempt):
            if attempt == 1:
                await self.freeze(player)
            else:
                self.says(player, "playing")
                self.says(player, "stopped", reason="ended")
        plays, outcome = await self.cast(script)
        self.assertEqual((plays[1:], outcome), ([("http://video", 0)], [None]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "the build containers have no ffmpeg; the packages require it")
    async def test_notice_lasts_and_cleans_up(self):
        notice = core.Session(core.Media(url=core.NOTICE), "")
        path = await self.core._repeat_notice(notice)
        self.assertNotEqual(path, core.NOTICE)
        self.assertGreater(os.path.getsize(path), 9 * os.path.getsize(core.NOTICE))
        notice.close()
        self.assertFalse(os.path.exists(path))

    async def test_notice_without_ffmpeg_plays_once(self):
        self.patch(core.asyncio, "create_subprocess_exec", mock.AsyncMock(side_effect=FileNotFoundError))
        notice = core.Session(core.Media(url=core.NOTICE), "")
        self.addCleanup(notice.close)
        self.assertEqual(await self.core._repeat_notice(notice), core.NOTICE)

    async def test_notice_can_be_fetched(self):
        self.session.media = core.Media(url=core.NOTICE, source="local", kind="file")
        async with self.tv.get(f"{self.session.base}/{self.session.token}/file/video.mp4") as resp:
            self.assertEqual((resp.status, resp.content_type), (200, "video/mp4"))
            self.assertEqual((await resp.read())[4:8], b"ftyp")


if __name__ == "__main__":
    unittest.main()
