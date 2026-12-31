"""Everything that is not UI: finding out what a video is, serving it to the TV, AirPlay."""
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web

import pyatv
from pyatv.const import PairingRequirement, Protocol
from pyatv.exceptions import PlaybackError
from pyatv.storage.file_storage import FileStorage
from pyatv.support import net as atv_net

from . import airplay, filters
from .live import LiveList, is_live
from .unwrap import MP4_BOXES, NOISE_SIZE, scrambled, ts_codecs, ts_offset, unwrap

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "aerplay")
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "aerplay")
DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "aerplay")

# Sites hand Safari plain HLS and H.264, which is exactly what an Apple TV plays.
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/18.5 Safari/605.1.15")

STREAM_EXT = {".m3u8": "hls", ".mpd": "dash"}
FILE_EXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
SEGMENT_EXT = {".ts", ".m4s", ".aac", ".m4a", ".mp3", ".ac3", ".ec3", ".vtt", ".webvtt", ".cmfv", ".cmfa",
               ".m4v", ".mp4"}
STREAM_MIME = {
    "application/vnd.apple.mpegurl": "hls", "application/x-mpegurl": "hls",
    "audio/mpegurl": "hls", "audio/x-mpegurl": "hls", "application/dash+xml": "dash",
}
READ_AHEAD = 4                    # segments fetched ahead of the TV
READ_AHEAD_BYTES = 200_000_000    # ...unless that much is already waiting in memory
VIDEO_COPY = {"h264", "hevc"}
AUDIO_COPY = {"aac", "ac3", "eac3"}
AUDIO_DIRECT = AUDIO_COPY | {"mp3", "alac"}
STALLED = 12            # seconds a live stream may stand still, the TV asking for nothing, before a restart
SOURCE_PATIENCE = 90    # seconds without anything new from the site before a live stream is given up
LOOK_PATIENCE = 6       # seconds a stream may be looked at before it is offered anyway
VARIANT_PATIENCE = 5    # seconds the site gets to hand over another quality while one is playing
NOTICE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "source-stopped.mp4")     # a 30-second loop
NOTICE_TIMES = 10       # how often it goes round: 5 minutes


LOG = logging.getLogger(__name__)


class Stalled(Exception):
    """The TV ran out of a live stream and has stopped asking for more."""

    def __init__(self):
        super().__init__("the stream kept freezing on the TV")


class SourceStopped(Exception):
    def __init__(self):
        super().__init__("no more video is coming from the source")


class Scrambled(PlaybackError):
    def __init__(self):
        super().__init__("this site scrambles its video, so only its own page can play it")


def start_log():
    """Keep what passes between AerPlay and the TV during the latest cast in CACHE_DIR/tv.log."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    handler = logging.FileHandler(os.path.join(CACHE_DIR, "tv.log"), mode="w")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger = logging.getLogger("aerplay")
    for old in logger.handlers[:]:
        logger.removeHandler(old)
        old.close()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False


@web.middleware
async def log_requests(request, handler):
    """What the TV fetches, without the addresses: only the last part of each and how it went."""
    name, status = request.match_info.get("name", request.path), "dropped"
    began = time.monotonic()
    try:
        response = await handler(request)
        status = response.status
        return response
    except web.HTTPException as err:
        status = err.status
        raise
    finally:
        LOG.debug("%s %s %s range=%s -> %s %.1fs", request.remote, request.method, name,
                  request.headers.get("Range"), status, time.monotonic() - began)


def url_ext(url):
    path = urlsplit(url).path.lower()
    dot = path.rfind(".")
    return path[dot:] if dot > path.rfind("/") else ""


def classify_url(url):
    """'hls', 'dash', 'file' or None, from the address alone."""
    ext = url_ext(url)
    if ext in STREAM_EXT:
        return STREAM_EXT[ext]
    return "file" if ext in FILE_EXT else None


def classify_mime(mime, url):
    mime = (mime or "").lower()
    if mime in STREAM_MIME:
        return STREAM_MIME[mime]
    if mime.startswith("video/") and mime != "video/mp2t" and url_ext(url) not in (".ts", ".m4s"):
        return "file"
    return None


def site_of(url):
    """Registrable domain, near enough: example.com, example.co.uk."""
    host = (urlsplit(url).hostname or "").lower()
    parts = host.split(".")
    if len(parts) <= 2 or parts[-1].isdigit():
        return host
    if len(parts[-1]) == 2 and len(parts[-2]) <= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


@dataclass
class Media:
    url: str
    title: str = ""
    page: str = ""                 # address of the page the user is on
    frames: list = field(default_factory=list)   # frames seen requesting it (Referer candidates)
    cookie: str = ""
    source: str = "page"           # 'page', 'site' (known site, via yt-dlp) or 'local' (a file here)
    kind: str = ""                 # 'hls', 'dash', 'file'
    headers: dict = field(default_factory=dict)
    audio_url: str = ""            # separate audio track, if the site splits them
    width: int = 0
    height: int = 0
    duration: float = 0.0
    live: bool = False
    convert: bool = False          # needs ffmpeg before an Apple TV can play it
    vcopy: bool = True
    hevc: bool = False
    acodec: str = ""
    start: float = 0.0             # where to begin, in seconds (a video handed over mid-way)
    vmap: str = "0:v:0"            # which tracks ffmpeg takes when the source carries several
    amap: str = "0:a:0?"
    acopy: bool = True
    children: list = field(default_factory=list)  # variant playlists of an HLS master
    scrambled: bool = False        # nothing but the site's own page can play it

    @property
    def host(self):
        if self.source == "local":
            return os.path.basename(os.path.dirname(self.url))
        return urlsplit(self.url).hostname or ""

    def describe(self):
        bits = [{"hls": "HLS", "dash": "DASH", "file": url_ext(self.url).lstrip(".").upper() or "Video"}[self.kind]]
        if self.height:
            bits.append(f"{self.height}p")
        if self.live:
            bits.append("Live")
        elif 0 < self.duration < 60:
            bits.append(f"{int(self.duration)} s")
        elif self.duration:
            minutes = int(round(self.duration / 60))
            bits.append(f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{max(minutes, 1)} min")
        bits.append((urlsplit(self.page).hostname or self.host) if self.source == "site" else self.host)
        return " · ".join(bits)


class Session:
    """One video being served to the TV."""

    def __init__(self, media, base):
        self.token = secrets.token_urlsafe(8)
        self.media = media
        self.base = base
        self.dir = None
        self.proc = None
        self.clients = set()      # addresses allowed to fetch: the TV, and this machine
        self.playlists = {}       # playlist url -> last good rewritten text
        self.lists = {}           # playlist url -> its segment urls, in order (video and audio differ)
        self.index = {}           # segment url -> (playlist url, position)
        self.fetches = {}         # segment url -> task downloading it ahead of the TV
        self.live = {}            # playlist url -> LiveList holding a reserve of it
        self.variants = set()     # playlist urls that are qualities of the same video
        self.asked = time.monotonic()       # when the TV last fetched anything
        self.keyed = False        # a playlist says where the key is: the TV can read what looks like noise here
        self.readable = False     # a segment has turned out to be video
        self.unreadable = 0       # how many did not, before that

    @property
    def scrambled(self):
        return self.unreadable > 1 and not self.readable and not self.keyed

    def look_for_key(self, text):
        self.keyed = self.keyed or bool(KEY_TAG.search(text))

    def proxied(self, url, name):
        enc = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        return f"{self.base}/{self.token}/u/{enc}/{name}"

    def headers_for(self, url):
        headers = dict(self.media.headers)
        if self.media.cookie and site_of(url) == site_of(self.media.url):
            headers["Cookie"] = self.media.cookie
        return headers

    def close(self):
        for task in self.fetches.values():
            task.cancel()
        self.fetches.clear()
        for held in self.live.values():
            held.close()
        self.live.clear()
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


URI_ATTR = re.compile(r'URI="([^"]+)"')
KEY_TAG = re.compile(r"^#EXT-X-(?:SESSION-)?KEY:(?!METHOD=NONE)", re.M)


UNPLAYABLE = re.compile(r'CODECS="[^"]*(vp09|vp9|av01)', re.I)


def variant_rank(tag):
    res = re.search(r"RESOLUTION=\d+x(\d+)", tag)
    rate = re.search(r"[^-]BANDWIDTH=(\d+)", tag)
    fps = re.search(r"FRAME-RATE=([\d.]+)", tag)
    return (int(res.group(1)) if res else 0, float(fps.group(1)) if fps else 0, int(rate.group(1)) if rate else 0)


def rewrite_playlist(text, base_url, session):
    """Point every address in an HLS playlist back through AerPlay.

    In a master playlist the variants are put best first. The TV starts on the first one
    and only steps down if the connection cannot keep up, so it gets the top quality the
    line can carry instead of creeping up from the bottom.
    """
    master = "#EXT-X-STREAM-INF" in text
    LOG.debug("playlist: %d segments, ended=%s, tags: %s", text.count("#EXTINF"), "#EXT-X-ENDLIST" in text,
              " | ".join(sorted({re.sub(r'URI="[^"]*"', "URI", tag) for tag in text.splitlines()
                                 if tag.startswith("#EXT") and not tag.startswith("#EXTINF")})[:12]))
    ranged = "#EXT-X-BYTERANGE" in text
    head, variants, segments, pending = [], [], [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if 'URI="' in line:
                tag = line.split(":", 1)[0]
                name = {"#EXT-X-KEY": "key.bin", "#EXT-X-SESSION-KEY": "key.bin",
                        "#EXT-X-MAP": "init.mp4"}.get(tag, "media.m3u8")

                def sub(match, name=name):
                    target = urljoin(base_url, match.group(1))
                    if not target.startswith("http"):
                        return match.group(0)
                    return f'URI="{session.proxied(target, name)}"'
                line = URI_ATTR.sub(sub, line)
            if line.startswith("#EXT-X-STREAM-INF"):
                pending = line
            else:
                head.append(line)
            continue
        target = urljoin(base_url, line)
        if master:
            if pending:
                variants.append((pending, session.proxied(target, "variant.m3u8")))
                session.variants.add(target)
                pending = None
            continue
        ext = url_ext(target)
        head.append(session.proxied(target, "seg" + (ext if ext in SEGMENT_EXT else ".ts")))
        segments.append(target)
    if master:
        playable = [v for v in variants if not UNPLAYABLE.search(v[0])] or variants
        playable.sort(key=lambda v: variant_rank(v[0]), reverse=True)
        for tag, target in playable:
            head += [tag, target]
    elif segments and not ranged:
        for url in session.lists.get(base_url, ()):
            session.index.pop(url, None)
        session.lists[base_url] = segments
        session.index.update({url: (base_url, i) for i, url in enumerate(segments)})
    return "\n".join(head) + "\n"


def ffmpeg_input(url, headers):
    if url.startswith("/"):
        return ["-i", url]              # a file on this computer
    args = []
    extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
    if extra:
        args += ["-headers", extra]
    args += ["-user_agent", headers.get("User-Agent", USER_AGENT), "-rw_timeout", "20000000"]
    if classify_url(url) not in ("hls", "dash"):     # a single long download: resume it if it drops
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                 "-reconnect_delay_max", "8"]
    args += ["-i", url]
    return args


class Core:
    """Runs an asyncio loop on its own thread; the UI calls in with run()."""

    def __init__(self, notify):
        self.notify = notify      # notify(fn, *args): run fn on the UI thread
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._main, daemon=True)
        self.client = None
        self.port = 0
        self.sessions = {}
        self.storage = None
        self.confs = {}
        self.atv = None
        self.play_task = None
        self.pairing = None
        self.position = 0         # last position the TV reported, for picking up after a drop
        self.probe_gate = None
        self.ready = threading.Event()
        for d in (CONFIG_DIR, CACHE_DIR, DATA_DIR):
            os.makedirs(d, exist_ok=True)
        shutil.rmtree(os.path.join(CACHE_DIR, "sessions"), ignore_errors=True)

    # ---- plumbing -------------------------------------------------------

    def start(self):
        self.thread.start()
        self.ready.wait()

    def _main(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._setup())
        self.ready.set()
        self.loop.run_forever()

    async def _setup(self):
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)
        self.client = aiohttp.ClientSession(timeout=timeout, auto_decompress=True)
        self.probe_gate = asyncio.Semaphore(3)
        app = web.Application(middlewares=[log_requests])
        app.router.add_route("*", "/{token}/u/{enc}/{name}", self._serve_proxied)
        app.router.add_route("*", "/{token}/hls/{name}", self._serve_converted)
        app.router.add_route("*", "/{token}/file/{name}", self._serve_file)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.storage = FileStorage(os.path.join(CONFIG_DIR, "pyatv.json"), self.loop)
        await self.storage.load()

    def run(self, coro, done=None):
        """Schedule coro; call done(result, error) on the UI thread."""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        if done:
            def finished(f):
                try:
                    self.notify(done, f.result(), None)
                except BaseException as err:  # noqa: BLE001 - passed to the UI
                    self.notify(done, None, err)
            future.add_done_callback(finished)
        return future

    def shutdown(self):
        async def close():
            await self.stop()
            await self.client.close()
        try:
            asyncio.run_coroutine_threadsafe(close(), self.loop).result(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(os.path.join(CACHE_DIR, "sessions"), ignore_errors=True)

    # ---- ad-block lists -------------------------------------------------

    async def build_filters(self):
        """Download the filter lists and return them as content-blocker JSON strings."""
        texts = []
        for url in filters.LISTS:
            try:
                async with self.client.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    if resp.status == 200:
                        texts.append(await resp.text(errors="replace"))
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
        if not texts:
            raise RuntimeError("Could not download the ad-block lists")
        return await self.loop.run_in_executor(None, filters.convert, texts)

    # ---- working out what a video is ------------------------------------

    def _candidates(self, media):
        """Header sets to try, most likely first."""
        referers = []
        for ref in media.frames + [media.page, media.url, ""]:
            if ref not in referers:
                referers.append(ref)
        for ref in referers[:4] + referers[4:][-3:]:    # a page full of ad frames: do not try them all
            headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
            if ref:
                parts = urlsplit(ref)
                headers["Referer"] = ref
                headers["Origin"] = f"{parts.scheme}://{parts.netloc}"
            yield headers

    async def _head(self, media, headers, limit):
        """First bytes of the video with these headers, or None if the host refuses."""
        send = dict(headers)
        if media.cookie:
            send["Cookie"] = media.cookie
        if limit:
            send["Range"] = f"bytes=0-{limit - 1}"
        try:
            async with self.client.get(media.url, headers=send, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status not in (200, 206):
                    return None
                data, limit = b"", limit or 2_000_000
                while len(data) < limit and not resp.content.at_eof():
                    data += await resp.content.read(limit - len(data))
                return data, str(resp.url)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    async def inspect(self, media):
        """Fill in what the video is. Returns the media, or None if it is not a playable video."""
        async with self.probe_gate:
            if media.source == "local":
                media.kind = "file"
                return media if await self._probe_file(media) else None
            if media.headers:           # known site: headers came with it
                if media.audio_url or media.kind == "hls":
                    return media
                return media if await self._probe_file(media) else None
            hint = media.kind
            found = None
            for headers in self._candidates(media):
                found = await self._head(media, headers, 0 if hint in ("hls", "dash") else 4096)
                if found:
                    media.headers = headers
                    break
            if not found:
                return None
            data, final_url = found
            text = data[:4096].lstrip(b"\xef\xbb\xbf \r\n\t")
            if text.startswith(b"#EXTM3U"):
                if hint != "hls":       # only the first bytes were read
                    found = await self._head(media, media.headers, 0)
                    if not found:
                        return None
                    data, final_url = found
                media.kind = "hls"
                await self._read_playlist(media, data.decode("utf-8", "replace"), final_url)
                return media
            if b"<MPD" in text:
                media.kind = "dash"
                media.convert = True
                await self._probe_file(media)
                return media
            if text[:1] == b"<" or text[:1] == b"{":
                return None             # a web page or JSON, not a video
            media.kind = "file"
            if not await self._probe_file(media):
                return None
            # No length and not a .ts stream: a loose piece of a DASH or HLS stream, not a video.
            return media if media.duration or url_ext(media.url) == ".ts" else None

    async def _read_playlist(self, media, text, base_url):
        if "#EXT-X-STREAM-INF" in text:
            best, lines = None, text.splitlines()
            for i, line in enumerate(lines):
                if not line.startswith("#EXT-X-STREAM-INF"):
                    continue
                res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
                target = next((x.strip() for x in lines[i + 1:] if x.strip() and not x.startswith("#")), None)
                if not target:
                    continue
                child = urljoin(base_url, target)
                media.children.append(child)
                height = int(res.group(2)) if res else 0
                if best is None or height > best[0]:
                    best = (height, int(res.group(1)) if res else 0, child)
            if best:
                media.height, media.width = best[0], best[1]
                variant = Media(url=best[2], headers=media.headers, cookie=media.cookie)
                found = await self._head(variant, media.headers, 0)
                if found:
                    text, base_url = found[0].decode("utf-8", "replace"), found[1]
                else:
                    return
        media.duration = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))
        media.live = "#EXT-X-ENDLIST" not in text
        try:
            media.scrambled = await asyncio.wait_for(self._is_scrambled(media, text, base_url), LOOK_PATIENCE)
        except asyncio.TimeoutError:
            pass

    async def _is_scrambled(self, media, text, base_url):
        """Look at the newest pieces of an HLS video. The first bytes of one settle it for ordinary video."""
        session = Session(media, "")
        session.look_for_key(text)
        if session.keyed or "BYTERANGE" in text:
            return False
        pieces = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
        for url in [urljoin(base_url, piece) for piece in pieces[-3:]]:
            begins = await self._head(Media(url=url), session.headers_for(url), NOISE_SIZE)
            if not begins:
                continue
            if not scrambled(begins[0]):
                return False
            await self._download(session, url)
            if session.readable or session.scrambled:
                break
        return session.scrambled

    async def _probe_file(self, media):
        """ffprobe the video; decide whether the TV can take it as is."""
        headers = dict(media.headers)
        if media.cookie:
            headers["Cookie"] = media.cookie
        args = ["ffprobe", "-v", "error", "-show_format", "-show_streams",
                "-of", "json", *ffmpeg_input(media.url, headers)]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            return False
        try:
            info = json.loads(out or b"{}")
        except ValueError:
            return False
        streams = info.get("streams") or []
        def rate(stream):
            tags = stream.get("tags") or {}
            try:
                return int(stream.get("bit_rate") or tags.get("variant_bitrate") or 0)
            except ValueError:
                return 0
        videos = [s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")]
        audios = [s for s in streams if s.get("codec_type") == "audio"]
        # DASH and multi-variant sources list every quality as its own track: take the best.
        video = max(videos, key=lambda s: (s.get("codec_name") in VIDEO_COPY, s.get("height") or 0, rate(s)),
                    default=None)
        audio = max(audios, key=lambda s: (s.get("codec_name") in AUDIO_COPY, s.get("channels") or 0, rate(s)),
                    default=None)
        if not video:
            return False
        media.vmap = f"0:{video['index']}"
        if audio:
            media.amap = f"0:{audio['index']}"
        fmt = info.get("format", {})
        media.width, media.height = video.get("width", 0), video.get("height", 0)
        try:
            media.duration = float(fmt.get("duration") or 0)
        except ValueError:
            media.duration = 0
        vcodec, acodec = video.get("codec_name"), audio.get("codec_name") if audio else None
        eight_bit = video.get("pix_fmt") in ("yuv420p", "yuvj420p")
        media.hevc = vcodec == "hevc"
        media.acodec = acodec or ""
        media.vcopy = vcodec in VIDEO_COPY and (eight_bit or vcodec == "hevc")
        media.acopy = acodec is None or acodec in AUDIO_COPY
        container_ok = "mp4" in fmt.get("format_name", "")
        direct = container_ok and media.vcopy and (acodec is None or acodec in AUDIO_DIRECT)
        media.convert = media.kind == "dash" or not direct
        return True

    # ---- known sites (yt-dlp) -------------------------------------------

    async def extract(self, page_url):
        """Ask yt-dlp about the page. Returns a Media or None."""
        return await self.loop.run_in_executor(None, self._extract, page_url)

    def _extract(self, page_url):
        import yt_dlp
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True,
                "allowed_extractors": ["default", "-generic"], "js_runtimes": {"node": {}, "deno": {}},
                "socket_timeout": 20, "logger": _Quiet()}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(page_url, download=False)
        except Exception:  # noqa: BLE001 - unsupported site, private video, ...
            return None
        if not info or info.get("_type") == "playlist":
            return None
        formats = info.get("formats") or []
        web_protocols = ("https", "http", "m3u8_native", "m3u8")

        def bad_codec(f):
            return (f.get("vcodec") or "").startswith(("vp", "av01"))

        def rank(f):
            return (f.get("height") or 0, f.get("tbr") or 0)

        def split_rank(f):   # segmented (HLS) tracks download much faster than one long request
            return (f.get("height") or 0, f.get("language_preference") or 0,
                    f["protocol"].startswith("m3u8"), f.get("tbr") or 0)

        whole = [f for f in formats if f.get("vcodec") != "none" and f.get("acodec") != "none"
                 and f.get("protocol") in web_protocols and not bad_codec(f) and f.get("url")]
        videos = [f for f in formats if (f.get("vcodec") or "").startswith(("avc", "hev", "hvc"))
                  and f.get("acodec") == "none" and f.get("protocol") in ("https", "m3u8_native")
                  and (f.get("dynamic_range") or "SDR") == "SDR"]
        audios = [f for f in formats if (f.get("acodec") or "").startswith("mp4a") and f.get("vcodec") == "none"
                  and f.get("protocol") in ("https", "m3u8_native")]
        best = max(whole, key=rank, default=None)
        video = max(videos, key=split_rank, default=None)
        audio = max(audios, key=split_rank, default=None)
        media = Media(url="", title=info.get("title") or "", page=page_url, source="site",
                      duration=float(info.get("duration") or 0), live=bool(info.get("is_live")))
        if video and audio and (not best or (video.get("height") or 0) > (best.get("height") or 0)):
            media.url, media.audio_url = video["url"], audio["url"]
            media.headers = dict(video.get("http_headers") or {})
            media.kind, media.convert = "file", True
            media.hevc = (video.get("vcodec") or "").startswith(("hev", "hvc"))
            media.width, media.height = video.get("width") or 0, video.get("height") or 0
        elif best:
            media.url = best["url"]
            media.headers = dict(best.get("http_headers") or {})
            media.kind = "hls" if best["protocol"].startswith("m3u8") else "file"
            media.width, media.height = best.get("width") or 0, best.get("height") or 0
        else:
            return None
        media.headers.setdefault("User-Agent", USER_AGENT)
        return media

    # ---- serving to the TV ----------------------------------------------

    async def prepare(self, media, device_id):
        """Make the video reachable by the TV. Returns the address to hand to AirPlay."""
        start_log()
        LOG.debug("%s %s video=%sx%s hevc=%s audio=%s live=%s convert=%s start=%s", media.source, media.kind,
                  media.width, media.height, media.hevc, media.acodec, media.live, media.convert, media.start)
        conf = self.confs[device_id]
        local = atv_net.get_local_address_reaching(IPv4Address(str(conf.address)))
        for old in self.sessions.values():
            old.close()
        self.sessions.clear()
        session = Session(media, f"http://{local}:{self.port}")
        session.clients = {str(conf.address), str(local), "127.0.0.1"}
        self.sessions[session.token] = session
        if media.source == "local" and not media.convert:
            return f"{session.base}/{session.token}/file/video{url_ext(media.url) or '.mp4'}"
        if media.kind == "hls" and not media.convert:
            return session.proxied(media.url, "master.m3u8")
        if not media.convert:
            return session.proxied(media.url, "video.mp4")
        await self._start_convert(session)
        return f"{session.base}/{session.token}/hls/index.m3u8"

    async def _start_convert(self, session):
        media = session.media
        session.dir = os.path.join(CACHE_DIR, "sessions", session.token)
        os.makedirs(session.dir)
        headers = session.headers_for(media.url)
        # Starting part-way: begin the conversion there, so the TV has nothing to skip over.
        seek = ["-ss", f"{media.start:.2f}"] if media.start > 1 and not media.live else []
        args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *seek,
                *ffmpeg_input(media.url, headers)]
        if media.audio_url:
            args += seek + ffmpeg_input(media.audio_url, headers) + ["-map", "0:v:0", "-map", "1:a:0"]
        else:
            args += ["-map", media.vmap, "-map", media.amap]
        if media.vcopy:
            args += ["-c:v", "copy"] + (["-tag:v", "hvc1"] if media.hevc else [])
        else:
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                     "-vf", "scale='min(1920,iw)':-2", "-g", "120"]
        if media.acopy and (media.acodec == "aac" or media.audio_url):
            args += ["-bsf:a", "aac_adtstoasc"]     # AAC from a .ts stream needs repackaging for MP4
        args += ["-c:a", "copy"] if media.acopy else ["-c:a", "aac", "-b:a", "256k"]
        args += ["-sn", "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "event",
                 "-hls_segment_type", "fmp4", "-hls_flags", "independent_segments",
                 "-hls_segment_filename", os.path.join(session.dir, "seg%05d.m4s"),
                 os.path.join(session.dir, "index.m3u8")]
        session.proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        playlist = os.path.join(session.dir, "index.m3u8")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if session.proc.returncode:
                err = (await session.proc.stderr.read()).decode("utf-8", "replace").strip().splitlines()
                raise RuntimeError(err[0] if err else "The video could not be converted")
            if os.path.exists(playlist):
                with open(playlist) as fh:
                    text = fh.read()
                if text.count("#EXTINF") >= 3 or "#EXT-X-ENDLIST" in text:
                    return                # three segments in hand before the TV starts
            await asyncio.sleep(0.3)
        raise RuntimeError("The video took too long to start converting")

    async def _serve_converted(self, request):
        session = self.sessions.get(request.match_info["token"])
        name = request.match_info["name"]
        if session and request.remote not in session.clients:
            raise web.HTTPForbidden()
        if not session or not session.dir or "/" in name or name.startswith("."):
            raise web.HTTPNotFound()
        path = os.path.join(session.dir, name)
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        if name.endswith(".m3u8"):
            with open(path) as fh:
                text = fh.read()
            # Start from the beginning even while the end is still being written.
            text = text.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0\n", 1)
            return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                                headers={"Cache-Control": "no-cache"})
        return web.FileResponse(path, headers={"Content-Type": "video/mp4"})

    async def _serve_file(self, request):
        session = self.sessions.get(request.match_info["token"])
        if not session or session.media.source != "local":
            raise web.HTTPNotFound()
        if request.remote not in session.clients:
            raise web.HTTPForbidden()
        return web.FileResponse(session.media.url, headers={"Content-Type": "video/mp4"})

    async def _open(self, session, url, extra=None, tries=4):
        """GET url as the page would, retrying through timeouts and dropped connections."""
        headers = session.headers_for(url)
        headers["Accept-Encoding"] = "identity"
        headers.update(extra or {})
        delay = 0.4
        for attempt in range(tries):
            try:
                resp = await self.client.get(url, headers=headers)
                if resp.status < 500 and resp.status != 429:
                    return resp
                resp.close()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
            if attempt < tries - 1:
                await asyncio.sleep(delay)
                delay *= 2
        return None

    async def _download(self, session, url):
        """A whole segment, as bytes. Unwraps segments disguised as images."""
        for _ in range(3):
            resp = await self._open(session, url)
            if resp is None:
                break
            try:
                if resp.status >= 400:
                    return resp.status
                data = await resp.read()
                ext = url_ext(url)      # only .ts, or a made-up extension, can be a wrapped .ts
                if ext == ".ts" or ext not in SEGMENT_EXT:
                    data = await asyncio.to_thread(unwrap, data)
                    if not session.readable:
                        if await asyncio.to_thread(scrambled, data):
                            session.unreadable += 1
                        else:
                            session.readable = True
                return data
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(0.5)
            finally:
                resp.close()
        return 502

    def _segment(self, session, url):
        task = session.fetches.get(url)
        if task is None:
            task = session.fetches[url] = asyncio.ensure_future(self._download(session, url))
        return task

    def _read_ahead(self, session, url):
        """The TV asked for one segment: start pulling the next ones before it asks."""
        if url not in session.index:
            return
        owner, here = session.index[url]
        order = session.lists[owner]
        held = sum(len(t.result()) for t in session.fetches.values()
                   if t.done() and not t.cancelled() and isinstance(t.result(), bytes))
        ahead = READ_AHEAD if held < READ_AHEAD_BYTES else 1
        for nxt in order[here + 1:here + 1 + ahead]:
            self._segment(session, nxt)
        keep = set(order[max(0, here - 2):here + 1 + READ_AHEAD])
        for old in [u for u in session.fetches
                    if u not in keep and session.index.get(u, (owner,))[0] == owner]:
            session.fetches.pop(old).cancel()

    def _segment_response(self, data, url):
        if data[:1] == b"\x47":
            ctype = "video/mp2t"
        elif data[4:8] in MP4_BOXES:
            ctype = "video/mp4"
        else:
            ctype = {".aac": "audio/aac", ".ac3": "audio/ac3", ".ec3": "audio/eac3", ".mp3": "audio/mpeg",
                     ".vtt": "text/vtt", ".webvtt": "text/vtt"}.get(url_ext(url), "application/octet-stream")
        LOG.debug("segment: %d bytes, %s, begins %s, %s", len(data), ctype, data[:12].hex(),
                  ts_codecs(data) if ctype == "video/mp2t" else "")
        return web.Response(body=data, content_type=ctype)

    def _hold_live(self, session, url, text, base):
        """Begin keeping a reserve of a live playlist."""
        async def get_text():
            resp = await self._open(session, url, tries=2)
            if resp is None:
                return None
            try:
                if resp.status >= 400:
                    return None
                text = await resp.text("utf-8", "replace")
                session.look_for_key(text)
                return text, str(resp.url)
            finally:
                resp.close()

        def link(target, kind):
            if kind == "key":
                return session.proxied(target, "key.bin")
            if kind == "init":
                return session.proxied(target, "init.mp4")
            ext = url_ext(target)
            return session.proxied(target, "seg" + (ext if ext in SEGMENT_EXT else ".ts"))

        held = session.live[url] = LiveList(get_text, lambda piece: self._download(session, piece), link)
        held.start(text, base)
        return held

    def _playing_variant(self, session, url):
        """The live quality the TV is on, if url is another quality of the same video."""
        if url not in session.variants:
            return None
        others = [held for other, held in session.live.items()
                  if other != url and other in session.variants and held.ready and (held.running or held.ended)]
        return max(others, key=lambda held: held.asked, default=None)

    async def _stay(self, session, url, held):
        """The site will not hand over this quality. The TV gives up for good when told so, and gets
        the quality it was on instead, now and whenever it asks for this one again."""
        LOG.debug("live: another quality was refused, the TV stays on the one it has")
        session.live[url] = held
        return web.Response(text=await held.text(), content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache"})

    async def _serve_proxied(self, request):
        session = self.sessions.get(request.match_info["token"])
        if not session:
            raise web.HTTPNotFound()
        if request.remote not in session.clients:
            raise web.HTTPForbidden()
        session.asked = time.monotonic()
        enc, name = request.match_info["enc"], request.match_info["name"]
        try:
            url = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4)).decode()
        except ValueError:
            raise web.HTTPBadRequest() from None
        ranged = request.headers.get("Range")
        if ranged == "bytes=0-" and name.startswith("seg"):
            ranged = None               # the whole segment, by another name
        if name.endswith(".m3u8"):
            ranged = None               # players test with the first two bytes; ours differ from the site's

        for held in session.live.values():
            if url in held.by_url and not ranged:
                data = await asyncio.shield(held.by_url[url].task)
                return self._segment_response(data, url) if data else web.Response(status=404)
        held = session.live.get(url)
        if held and (held.running or held.ended):
            text = await held.text()
            if text:
                return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                                    headers={"Cache-Control": "no-cache"})
        elif held:                      # the TV came back to a list it had left
            held.close()
            del session.live[url]

        if name.startswith("seg") and not ranged and url in session.index:
            task = self._segment(session, url)
            self._read_ahead(session, url)
            data = await asyncio.shield(task)
            if not isinstance(data, bytes):
                session.fetches.pop(url, None)      # let the TV's retry try again
                return web.Response(status=data)
            return self._segment_response(data, url)

        playing = self._playing_variant(session, url)
        opening = self._open(session, url, {"Range": ranged} if ranged else None)
        try:
            upstream = await (asyncio.wait_for(opening, VARIANT_PATIENCE) if playing else opening)
        except asyncio.TimeoutError:
            upstream = None
        if upstream is None or upstream.status >= 400:
            status = upstream.status if upstream is not None else 502
            if upstream is not None:
                upstream.close()
            if playing:
                return await self._stay(session, url, playing)
            if url in session.playlists:            # a playlist refresh failed: the last one keeps the TV going
                return web.Response(text=session.playlists[url], content_type="application/vnd.apple.mpegurl",
                                    headers={"Cache-Control": "no-cache"})
            return web.Response(status=status)
        try:
            try:
                first = await upstream.content.readany()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if playing:
                    return await self._stay(session, url, playing)
                return web.Response(status=502)
            if playing and not first.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U"):
                return await self._stay(session, url, playing)      # an error page, politely marked 200
            if first.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U"):
                try:
                    body = first + await upstream.content.read()
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if url in session.playlists:
                        body = None
                    else:
                        return web.Response(status=502)
                text = body.decode("utf-8", "replace") if body is not None else ""
                session.look_for_key(text)
                if is_live(text):
                    held = session.live.get(url) or self._hold_live(session, url, text, str(upstream.url))
                    text = await held.text()
                    if not text and playing:        # it lists video, but every piece is refused
                        held.close()
                        return await self._stay(session, url, playing)
                    return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                                        headers={"Cache-Control": "no-cache"}) if text else web.Response(status=502)
                if body is not None:
                    session.playlists[url] = rewrite_playlist(body.decode("utf-8", "replace"), str(upstream.url),
                                                              session)
                return web.Response(text=session.playlists[url], content_type="application/vnd.apple.mpegurl",
                                    headers={"Cache-Control": "no-cache"})
            out_headers = {"Accept-Ranges": "bytes"}
            ctype = upstream.headers.get("Content-Type", "application/octet-stream")
            trimmed = 0
            if name.endswith(".ts"):
                ctype = "video/mp2t"
                if not ranged:
                    while len(first) < 2_000_000 and ts_offset(first) < 0 and not upstream.content.at_eof():
                        more = await upstream.content.readany()
                        if not more:
                            break
                        first += more
                    trimmed = max(ts_offset(first), 0)
                    first = first[trimmed:]
            elif name.endswith((".m4s", ".mp4")):
                ctype = "video/mp4"
            out_headers["Content-Type"] = ctype
            if "Content-Range" in upstream.headers:
                out_headers["Content-Range"] = upstream.headers["Content-Range"]
            length = upstream.headers.get("Content-Length")
            if length and not trimmed and "Content-Encoding" not in upstream.headers:
                out_headers["Content-Length"] = length
            response = web.StreamResponse(status=upstream.status, headers=out_headers)
            await response.prepare(request)
            if request.method == "HEAD":
                return response
            # Where this response starts in the file, so a dropped download can pick up mid-stream.
            start, end = 0, ""
            match = re.match(r"bytes=(\d+)-(\d*)", ranged or "")
            if match:
                start, end = int(match.group(1)), match.group(2)
            sent, chunk, resumes = 0, first, 0
            try:
                while True:
                    try:
                        while chunk:
                            await response.write(chunk)
                            sent += len(chunk)
                            chunk = await upstream.content.read(65536)
                        break
                    except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, asyncio.TimeoutError):
                        resumes += 1
                        if resumes > 5 or trimmed or not length:
                            break
                        upstream.close()
                        upstream = await self._open(session, url, {"Range": f"bytes={start + sent}-{end}"})
                        if upstream is None or upstream.status not in (200, 206):
                            break
                        if upstream.status == 200:      # host ignores ranges: skip what the TV already has
                            skip = start + sent
                            while skip > 0:
                                gone = await upstream.content.read(min(skip, 65536))
                                if not gone:
                                    break
                                skip -= len(gone)
                        chunk = await upstream.content.read(65536)
                await response.write_eof()
            except (ConnectionError, aiohttp.ClientError):
                pass                    # the TV seeks by dropping connections
            return response
        finally:
            if upstream is not None:
                upstream.close()

    # ---- AirPlay --------------------------------------------------------

    async def scan(self):
        """AirPlay receivers on the network: [{id, name, model, paired}]."""
        found = await pyatv.scan(self.loop, timeout=4, storage=self.storage)
        devices = []
        for conf in found:
            service = conf.get_service(Protocol.AirPlay)
            if not service or service.pairing in (PairingRequirement.Unsupported, PairingRequirement.Disabled):
                continue
            self.confs[conf.identifier] = conf
            devices.append({
                "address": str(conf.address),
                "id": conf.identifier, "name": conf.name, "model": conf.device_info.model_str,
                "paired": bool(service.credentials) or service.pairing == PairingRequirement.NotNeeded,
            })
        devices.sort(key=lambda d: d["name"].lower())
        return devices

    async def pair_begin(self, device_id):
        await self.pair_cancel()
        self.pairing = await pyatv.pair(self.confs[device_id], Protocol.AirPlay, self.loop, storage=self.storage)
        await self.pairing.begin()

    async def pair_finish(self, pin):
        pairing, self.pairing = self.pairing, None
        try:
            pairing.pin(pin)
            await pairing.finish()
            if not pairing.has_paired:
                raise RuntimeError("That code was not accepted")
            await self.storage.save()
        finally:
            await pairing.close()

    async def pair_cancel(self):
        if self.pairing:
            pairing, self.pairing = self.pairing, None
            await pairing.close()

    async def play(self, device_id, url, ended, position=0):
        """Start url on the device; ended(error) is called on the UI thread when it stops."""
        await self.stop(keep_sessions=True)
        conf = self.confs[device_id]
        self.position = int(position)
        self.player = None
        session = next(iter(self.sessions.values()), None)
        live = bool(session and session.media.live)

        def watch(player):
            """Notice video that will never play, or play again, while the TV just shows a spinner."""
            if session and session.scrambled:
                raise Scrambled()
            if not live or not player.started or player.paused or not player.starved:
                return
            now = time.monotonic()
            if session.live and now - max(h.latest for h in session.live.values()) > SOURCE_PATIENCE:
                raise SourceStopped()
            if now - max(player.starved, session.asked) > STALLED:
                raise Stalled()

        atv = await pyatv.connect(conf, self.loop, protocol=Protocol.AirPlay, storage=self.storage)
        self.atv = atv

        async def runner():
            nonlocal atv
            error, resumes = None, 0
            while True:
                started = time.monotonic()
                try:
                    if airplay.needs_queue(conf):
                        self.player = airplay.QueuePlayer(conf)
                        await self.player.play(url, 0 if live else self.position, watch)
                    else:
                        await atv.stream.play_url(url, position=0 if live else self.position)
                    error = None
                    break
                except asyncio.CancelledError:
                    return
                except PlaybackError as err:    # the TV said no: asking again changes nothing
                    error = err
                    break
                except SourceStopped as err:
                    error = err
                    break
                except Stalled as err:
                    LOG.debug("live: the TV stopped asking for video, starting it again")
                    error = err
                    if not await self._source_alive(session):
                        error = SourceStopped()
                        break
                except Exception as err:  # noqa: BLE001 - shown to the user
                    error = err
                if self.atv is not atv:
                    return
                # The link to the TV broke mid-video: reconnect and carry on from where it was.
                if time.monotonic() - started > 60:
                    resumes = 0
                resumes += 1
                if resumes > 3:
                    break
                atv.close()
                await asyncio.sleep(2)
                try:
                    atv = self.atv = await pyatv.connect(conf, self.loop, protocol=Protocol.AirPlay,
                                                         storage=self.storage)
                except Exception as err:  # noqa: BLE001
                    error = err
                    break
            if session and session.scrambled:       # older TVs are not watched, only asked afterwards
                error = Scrambled()
            if self.atv is atv:
                atv.close()
                if isinstance(error, SourceStopped):
                    await self._show_notice(conf, session)
                self.atv = None
                self.notify(ended, error)
        self.play_task = asyncio.ensure_future(runner())

    async def _source_alive(self, session):
        """Wait for the site to send something new; False if it does not within SOURCE_PATIENCE."""
        while session.live:
            held = max(session.live.values(), key=lambda h: h.latest)
            quiet = time.monotonic() - held.latest
            if quiet < STALLED:
                break
            if quiet > SOURCE_PATIENCE:
                return False
            held.asked = time.monotonic()       # keep following the list on the TV's behalf
            await asyncio.sleep(1)
        return True

    async def _show_notice(self, conf, session):
        """Say on the TV that no more video is coming, so nobody has to go to the computer to find out."""
        notice = Session(Media(url=NOTICE, source="local", kind="file"), session.base)
        notice.clients = session.clients
        self.sessions[notice.token] = notice
        try:
            notice.media.url = await self._repeat_notice(notice)
            await asyncio.wait_for(airplay.QueuePlayer(conf).play(
                f"{notice.base}/{notice.token}/file/video.mp4"), 30 * NOTICE_TIMES + 60)
        except Exception as err:  # noqa: BLE001 - a courtesy, nothing depends on it
            LOG.debug("notice: %r", err)
        finally:
            self.sessions.pop(notice.token, None)
            notice.close()

    async def _repeat_notice(self, notice):
        """The loop as one long video, so that the TV has no seam to stumble over. Copied, not converted."""
        notice.dir = os.path.join(CACHE_DIR, "sessions", notice.token)
        os.makedirs(notice.dir)
        path = os.path.join(notice.dir, "notice.mp4")
        try:
            notice.proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-loglevel", "error", "-nostdin", "-stream_loop", str(NOTICE_TIMES - 1), "-i", NOTICE,
                "-c", "copy", "-movflags", "+faststart", path)
            if await asyncio.wait_for(notice.proc.wait(), 20) == 0:
                return path
        except (OSError, asyncio.TimeoutError) as err:
            LOG.debug("notice: not repeated: %r", err)
        return NOTICE                           # once is better than not at all

    async def stop(self, keep_sessions=False):
        atv, task = self.atv, self.play_task
        self.atv = self.play_task = None
        if task:
            task.cancel()
        if atv:
            atv.close()
        if keep_sessions:
            return
        for session in self.sessions.values():
            session.close()
        self.sessions.clear()

    async def status(self):
        """{position, total, paused} from the TV, or None while it has nothing to say."""
        if not self.atv:
            return None
        try:
            playing = await self.atv.metadata.playing()
        except Exception:  # noqa: BLE001
            return None
        self.position = playing.position or self.position
        return {"position": playing.position or 0, "total": playing.total_time or 0,
                "paused": playing.device_state.name == "Paused",
                "started": self.player.started if self.player else True}

    async def play_pause(self):
        if self.atv:
            await self.atv.remote_control.play_pause()

    async def seek(self, seconds):
        if self.atv:
            await self.atv.remote_control.set_position(int(max(0, seconds)))


class _Quiet:
    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass
