"""Playing a video address on an Apple TV with tvOS 26 or later.

These versions answer pyatv 0.18's /play and /playback-info with 403, "not authenticated", however
well the TV is paired. They want the video put in a play queue with /command, and report what
happens over the event channel. The messages are those of pyatv pull request 2846; once a pyatv
release has them, this file can go and core.py can use atv.stream.play_url alone.
"""
import asyncio
import logging
import plistlib
import re
import time
from uuid import uuid4

from pyatv.auth.hap_channel import setup_channel
from pyatv.auth.hap_pairing import parse_credentials
from pyatv.const import OperatingSystem, Protocol
from pyatv.exceptions import PlaybackError
from pyatv.protocols.airplay.auth import verify_connection
from pyatv.protocols.airplay.channels import EventChannel
from pyatv.protocols.airplay.player import timing_server
from pyatv.support.http import http_connect
from pyatv.support.rtsp import RtspSession

LOG = logging.getLogger(__name__)
START_TIMEOUT = 40      # seconds for the TV to load the video and begin
FEEDBACK_EVERY = 2


def needs_queue(conf):
    """Whether this device is an Apple TV that no longer takes pyatv's own play_url."""
    info = conf.device_info
    major = (info.version or "").split(".")[0]
    return info.operating_system == OperatingSystem.TvOS and major.isdigit() and int(major) >= 26


def _plist(body):
    if isinstance(body, dict):
        return body
    try:
        found = plistlib.loads(body.encode() if isinstance(body, str) else body)
    except Exception:  # noqa: BLE001 - an empty or foreign message, nothing to learn from it
        return {}
    return found if isinstance(found, dict) else {}


class _Events(EventChannel):
    """The TV's side of the conversation; EventChannel answers each message, this one reads them."""
    on_event = on_lost = None

    def parse_request(self, data):
        request, used, rest = EventChannel.parse_request(data)
        if request:
            message = _plist(request.body)
            inner = (message.get("params") or {}).get("data")
            message = _plist(inner) if inner else message
            LOG.debug("event: %s", re.sub(r"http[^'\"]+/", ".../", str(message))[:1500])
            if self.on_event:
                self.on_event(message)
        return request, used, rest

    def connection_lost(self, exc):
        super().connection_lost(exc)
        if self.on_lost:
            self.on_lost()


class QueuePlayer:
    def __init__(self, conf):
        self.conf = conf
        self.service = conf.get_service(Protocol.AirPlay)
        self.session = str(uuid4()).upper()
        self.stream = "1"
        self.changed = asyncio.Event()
        self.started = self.finished = self.paused = False
        self.starved = None     # when the TV ran out of video, while it still has none
        self.error = None
        self.connection = self.events = None

    async def play(self, url, position=0, watch=None):
        """Play url and return when it ends or someone stops it on the TV.

        watch(self) is called about once a second and may raise to give up on this attempt.
        """
        feedback = None
        try:
            self.connection = await http_connect(str(self.conf.address), self.service.port)
            self.rtsp = RtspSession(self.connection)
            async with timing_server(self.rtsp) as timing:
                await self._open(timing.port)
                feedback = asyncio.ensure_future(self._feedback())
                await self._queue(url, position)
                await self._until_over(watch)
        finally:
            if feedback:
                feedback.cancel()
            if self.events:
                self.events.on_event = self.events.on_lost = None
                self.events.close()
            if self.connection:
                self.connection.close()

    async def _open(self, timing_port):
        verifier = await verify_connection(parse_credentials(self.service.credentials), self.connection)
        reply = _plist((await self.rtsp.setup(body={
            "deviceID": "AA:BB:CC:DD:EE:FF",
            "macAddress": "AA:BB:CC:DD:EE:FF",
            "sessionUUID": self.session,
            "sessionCorrelationUUID": str(uuid4()).upper(),
            "timingPort": timing_port,
            "timingProtocol": "NTP",
            "isMultiSelectAirPlay": True,
            "groupContainsGroupLeader": False,
            "model": "iPhone14,3",
            "name": "AerPlay",
            "osBuildVersion": "20F66",
            "osName": "iPhone OS",
            "osVersion": "16.5",
            "senderSupportsRelay": False,
            "sourceVersion": "690.7.1",
            "statsCollectionEnabled": False,
        })).body)
        for attempt in range(5):
            try:
                _, self.events = await setup_channel(
                    _Events, verifier, self.connection.remote_ip, reply.get("eventPort", 0),
                    "Events-Salt", "Events-Read-Encryption-Key", "Events-Write-Encryption-Key")
                break
            except OSError:             # the TV can take a moment to open the port it named
                if attempt == 4:
                    raise
                await asyncio.sleep(1)
        self.events.on_event = self._on_event
        self.events.on_lost = self.changed.set
        await self.rtsp.info()
        await self.rtsp.record()
        reply = _plist((await self.rtsp.setup(body={"streams": [{
            "type": 130,
            "controlType": 1,
            "channelID": f"{self.session}-RCS-1",
            "clientUUID": str(uuid4()).upper(),
            "clientTypeUUID": "A6B27562-B43A-4F2D-B75F-82391E250194",
        }]})).body)
        self.stream = str(reply["streams"][0]["streamID"])

    async def _command(self, **command):
        data = plistlib.dumps(command, fmt=plistlib.FMT_BINARY, sort_keys=False)
        reply = await self.connection.post(
            "/command", allow_error=True,
            headers={"User-Agent": "AirPlay/870.14.1", "Content-Type": "application/x-apple-binary-plist",
                     "X-Apple-ProtocolVersion": "1", "X-Apple-Session-ID": self.session,
                     "X-Apple-StreamID": self.stream, "CSeq": "1"},
            body=plistlib.dumps({"params": {"data": data}}, fmt=plistlib.FMT_BINARY))
        LOG.debug("%s: %s", command["type"], reply.code)
        return reply.code

    async def _queue(self, url, position):
        uuid = str(uuid4()).upper()
        item = {"uuid": uuid, "mediaType": "file", "Content-Location": url}
        if position > 0:
            item["Start-Position"] = {"value": int(position * 1000), "timescale": 1000, "flags": 1, "epoch": 0}
        code = await self._command(type="insertPlayQueueItem", item=item)
        if code >= 400:
            raise PlaybackError(f"the TV refused the video ({code})")
        await self._command(type="setProperty", property="isInterestedInDateRange", value=True,
                            item={"uuid": uuid})
        await self._command(type="setProperty", property="actionAtItemEnd", value=1)
        code = await self._command(type="setRate", rate=1.0)
        if code >= 400:
            raise PlaybackError(f"the TV would not start the video ({code})")

    def _on_event(self, message):
        if message.get("type") == "notification":
            if message.get("name") == "playbackBufferEmpty":
                self.starved = self.starved or time.monotonic()
            elif message.get("name") == "playbackLikelyToKeepUp" and message.get("value"):
                self.starved = None
            return
        if message.get("type") != "playbackState":
            return
        params = message.get("params") or message
        state = params.get("playbackState") or message.get("name")
        self.paused = state == "paused"
        if state == "playing":
            self.started = True
            self.starved = None
        elif state == "stopped":
            reason = params.get("reason") or message.get("reason")
            if self.started or reason == "ended":
                self.finished = True
            elif reason:
                self.error = f"the TV could not play this video ({reason})"
        self.changed.set()

    def _lost(self):
        """The TV closes the link without a word when the video is left with the remote."""
        return self.connection.transport is None or self.connection.transport.is_closing() \
            or self.events.transport is None or self.events.transport.is_closing()

    async def _until_over(self, watch):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_TIMEOUT
        while not self.finished:
            if self.error:
                raise PlaybackError(self.error)
            if self._lost():
                if self.started:
                    return
                raise PlaybackError("the TV closed the connection before the video started")
            if not self.started and loop.time() > deadline:
                raise PlaybackError("the TV did not start the video")
            if watch:
                watch(self)
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 1)
            except asyncio.TimeoutError:
                pass

    async def _feedback(self):
        while True:
            await asyncio.sleep(FEEDBACK_EVERY)
            try:
                await self.rtsp.feedback()
            except Exception as err:  # noqa: BLE001 - _until_over notices a lost link
                LOG.debug("feedback: %r", err)
