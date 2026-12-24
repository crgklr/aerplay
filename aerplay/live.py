"""A reserve for live streams, so that a site's hiccups do not reach the TV.

Live sites list a few seconds of new video at a time, often late, and now and then refuse a piece.
The TV begins close to the end of the list and freezes when it catches up or meets a gap. Here AerPlay
follows the list itself, fetches every piece as soon as it appears, asks again for refused ones, and
gives the TV a list of only the pieces already in hand, to be started well behind the newest.
"""
import asyncio
import logging
import re
import time
from urllib.parse import urljoin

LOG = logging.getLogger(__name__)
BEHIND = 40             # seconds behind the newest piece where the TV begins, if there is that much
KEEP = 120              # seconds of video kept for the TV
KEEP_BYTES = 400_000_000
FIRST_WAIT = 6          # seconds the TV's first request may wait for the reserve to fill
PIECE_PATIENCE = 20     # seconds to keep asking for a refused piece before leaving it out
IDLE = 45               # seconds without the TV asking before a list is no longer followed
URI = re.compile(r'URI="([^"]+)"')


def is_live(text):
    """Whether a playlist is a plain sliding window of live video, the kind that can be held back."""
    return ("#EXTINF" in text and "#EXT-X-ENDLIST" not in text and "#EXT-X-PLAYLIST-TYPE" not in text
            and "#EXT-X-BYTERANGE" not in text and "BYTERANGE=" not in text)


class Piece:
    def __init__(self, url, length, tags, key, init):
        self.url, self.length, self.tags, self.key, self.init = url, length, tags, key, init
        self.task = None
        self.found = time.monotonic()

    @property
    def data(self):
        done = self.task and self.task.done() and not self.task.cancelled() and not self.task.exception()
        return self.task.result() if done else None


def parse(text, base):
    """(first sequence number, target duration, pieces) of a live playlist."""
    first, target, pieces, length, tags, key, init = 0, 6, [], 0.0, [], "", ""
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            first = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = int(float(line.split(":", 1)[1]))
        elif line.startswith("#EXTINF:"):
            length = float(line[8:].split(",", 1)[0])
        elif line.startswith("#EXT-X-KEY:"):
            key = URI.sub(lambda m: f'URI="{urljoin(base, m.group(1))}"', line)
        elif line.startswith("#EXT-X-MAP:"):
            init = URI.sub(lambda m: f'URI="{urljoin(base, m.group(1))}"', line)
        elif line.startswith(("#EXT-X-DISCONTINUITY-SEQUENCE", "#EXT-X-PROGRAM-DATE-TIME:")):
            continue            # both would be wrong once pieces are held back or left out
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            tags.append(line)
        elif line and not line.startswith("#"):
            pieces.append(Piece(urljoin(base, line), length, tags, key, init))
            tags = []
    return first, target, pieces


class LiveList:
    """One live playlist, followed on the TV's behalf."""

    def __init__(self, get_text, get_piece, link):
        self.get_text = get_text        # async () -> (playlist text, its address) or None
        self.get_piece = get_piece      # async (url) -> bytes, or the HTTP status that came instead
        self.link = link                # (url, kind) -> the address the TV is given
        self.waiting = []               # pieces listed by the site, not yet offered to the TV
        self.ready = []                 # pieces the TV may ask for, all in hand
        self.by_url = {}
        self.newest = None              # the site's number for the last piece seen
        self.sequence = None            # our number for ready[0]
        self.breaks = 0                 # discontinuities that have left the list
        self.target = 6
        self.gap = False                # the piece before the next one was left out
        self.ended = False
        self.offered = False            # the TV has been given a list
        self.changed = asyncio.Event()
        self.asked = self.latest = time.monotonic()     # the TV's last request, the site's last piece
        self.task = None

    def start(self, text, base):
        self._merge(text, base)
        self.task = asyncio.ensure_future(self._follow())

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    def close(self):
        if self.task:
            self.task.cancel()
        for piece in self.waiting + self.ready:
            piece.task.cancel()

    def _merge(self, text, base):
        first, self.target, pieces = parse(text, base)
        last = first + len(pieces) - 1
        restarted = self.newest is not None and last < self.newest - len(pieces)
        skipped = self.newest is not None and first > self.newest + 1
        fresh = pieces if self.newest is None or restarted else pieces[max(0, self.newest + 1 - first):]
        if self.sequence is None:
            self.sequence = first
        if fresh and (restarted or skipped):
            LOG.debug("live: the site's list jumped from %s to %d", self.newest, first)
            fresh[0].tags = ["#EXT-X-DISCONTINUITY"]
        if fresh or restarted:
            self.newest = last
        for piece in fresh:
            piece.task = asyncio.ensure_future(self._fetch(piece))
            self.waiting.append(piece)
            self.by_url[piece.url] = piece

    async def _fetch(self, piece):
        """The piece's bytes, or None when the site will not hand it over."""
        tries, status = 0, None
        try:
            while time.monotonic() - piece.found < PIECE_PATIENCE:
                tries += 1
                status = await self.get_piece(piece.url)
                if isinstance(status, bytes):
                    if tries > 1:
                        LOG.debug("live: a refused piece came on try %d", tries)
                    return status
                await asyncio.sleep(min(0.5 * tries, 2))
            LOG.debug("live: gave up on a piece after %d tries (%s)", tries, status)
            return None
        finally:
            asyncio.get_running_loop().call_soon(self._offer)

    def _offer(self):
        """Move pieces to the TV's list, in order, up to the first that is still on its way."""
        while self.waiting and self.waiting[0].task.done():
            piece = self.waiting.pop(0)
            if piece.data is None:
                self.by_url.pop(piece.url, None)
                self.gap = True
                continue
            if self.gap and not piece.tags:
                piece.tags = ["#EXT-X-DISCONTINUITY"]
            self.gap = False
            self.ready.append(piece)
            self.latest = time.monotonic()
        total, size = sum(p.length for p in self.ready), sum(len(p.data) for p in self.ready)
        while len(self.ready) > 4 and (total - self.ready[0].length > KEEP or size > KEEP_BYTES):
            old = self.ready.pop(0)
            total, size = total - old.length, size - len(old.data)
            self.sequence += 1
            self.breaks += len(old.tags)
            if self.by_url.get(old.url) is old:
                del self.by_url[old.url]
        self.changed.set()

    async def _follow(self):
        while time.monotonic() - self.asked < IDLE:
            await asyncio.sleep(max(1, min(self.target, 6) / 3))
            try:
                found = await self.get_text()
                if found and found[0].lstrip("\ufeff \r\n\t").startswith("#EXTM3U"):
                    self._merge(*found)
                    if "#EXT-X-ENDLIST" in found[0]:
                        self.ended = True
                        return
            except Exception as err:  # noqa: BLE001 - the next round tries again
                LOG.debug("live: list not refreshed: %r", err)

    async def text(self):
        """The playlist for the TV."""
        self.asked = time.monotonic()
        deadline = self.asked + FIRST_WAIT
        while self.waiting and time.monotonic() < deadline and not self.offered:
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), max(0.05, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
        if not self.ready:
            return None
        self.offered = True
        out = ["#EXTM3U", "#EXT-X-VERSION:7",
               f"#EXT-X-TARGETDURATION:{max([self.target] + [round(p.length) for p in self.ready])}",
               f"#EXT-X-MEDIA-SEQUENCE:{self.sequence}", f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.breaks}"]
        held = sum(p.length for p in self.ready)
        out.append(f"#EXT-X-START:TIME-OFFSET=-{min(BEHIND, held):.3f}")
        key = init = ""
        for piece in self.ready:
            out += piece.tags
            if piece.key != key:
                key = piece.key
                out.append(URI.sub(lambda m: f'URI="{self.link(m.group(1), "key")}"', key) or
                           "#EXT-X-KEY:METHOD=NONE")
            if piece.init != init:
                init = piece.init
                if init:
                    out.append(URI.sub(lambda m: f'URI="{self.link(m.group(1), "init")}"', init))
            out += [f"#EXTINF:{piece.length:.3f},", self.link(piece.url, "piece")]
        if self.ended and not self.waiting:
            out.append("#EXT-X-ENDLIST")
        LOG.debug("live: %d pieces ready (%.0f s), %d on their way", len(self.ready), held, len(self.waiting))
        return "\n".join(out) + "\n"
