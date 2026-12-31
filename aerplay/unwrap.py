"""Getting the MPEG-TS video out of segments that sites disguise as pictures.

Seen so far: a picture's header stuck in front of the video, and a real PNG whose pixels are the
video, there gzipped behind a few bytes of the site's own.
"""
import logging
import struct
import zlib

LOG = logging.getLogger(__name__)
PNG = b"\x89PNG\r\n\x1a\n"
GZIP = b"\x1f\x8b\x08"
TS_RUN = 5                      # this many packets in a row means it really is MPEG-TS
TS_KINDS = {0x1b: "h264", 0x24: "hevc", 0x0f: "aac", 0x11: "aac-latm", 0x81: "ac3", 0x87: "eac3", 0x03: "mp3",
            0x04: "mp3", 0x15: "id3"}
NOISE_SIZE = 65536              # bytes it takes to tell encrypted video from compressed
MP4_BOXES = (b"ftyp", b"styp", b"moof", b"sidx")        # what a piece of MP4 video begins with, after its size
MAX_SIZE = 200_000_000          # no segment is this big; a picture claiming to be is not worth unpacking


def png_pixels(data):
    """The bytes of a PNG's pixels, row after row, or None if it is not a whole, plain PNG."""
    if data[:8] != PNG or data[12:16] != b"IHDR" or len(data) < 33:
        return None
    width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", data[16:29])
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if not channels or interlace or not width or not height:
        return None
    size = (width * channels * depth + 7) // 8
    back = max(1, channels * depth // 8)        # how far left a pixel's neighbor is
    if (size + 1) * height > MAX_SIZE:
        return None
    packed, at = [], 8
    while at + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        if kind == b"IDAT":
            packed.append(data[at + 8:at + 8 + length])
        elif kind == b"IEND":
            break
        at += 12 + length
    try:
        raw = zlib.decompressobj().decompress(b"".join(packed), (size + 1) * height)
    except zlib.error:
        return None
    if len(raw) != (size + 1) * height:
        return None
    rows, above = [], bytes(size)
    for start in range(0, len(raw), size + 1):
        kind, row = raw[start], raw[start + 1:start + 1 + size]
        if kind:
            row = _unfilter(kind, bytearray(row), above, back)
            if row is None:
                return None
        rows.append(row)
        above = row
    return b"".join(rows)


def _unfilter(kind, row, above, back):
    """Undo one row's PNG filter: its bytes are stored as differences from their neighbors."""
    if kind == 1:
        for i in range(back, len(row)):
            row[i] = (row[i] + row[i - back]) & 255
    elif kind == 2:
        row = bytearray([(a + b) & 255 for a, b in zip(row, above)])
    elif kind == 3:
        for i in range(len(row)):
            left = row[i - back] if i >= back else 0
            row[i] = (row[i] + ((left + above[i]) >> 1)) & 255
    elif kind == 4:
        for i in range(len(row)):
            a, c = (row[i - back], above[i - back]) if i >= back else (0, 0)
            b = above[i]
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - c - c)
            row[i] = (row[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
    else:
        return None
    return row


def _gunzip(data):
    """The contents of a gzip package beginning within the first bytes of data, or None."""
    at = data.find(GZIP, 0, 256)
    if at < 0:
        return None
    try:
        return zlib.decompressobj(31).decompress(data[at:], MAX_SIZE)
    except zlib.error:
        return None


def ts_offset(data, start=0):
    """Where MPEG-TS begins in data, or -1."""
    last = len(data) - 188 * (TS_RUN - 1)
    at = data.find(b"\x47", start, max(last, 0))
    while at >= 0:
        if data[at:at + 188 * TS_RUN:188] == b"\x47" * TS_RUN:
            return at
        at = data.find(b"\x47", at + 1, last)
    return -1


def _packets(data):
    """Only the whole MPEG-TS packets of data, whatever comes before, between or after them."""
    parts, at = [], ts_offset(data)
    while at >= 0:
        marks = data[at::188]
        end = min(at + (len(marks) - len(marks.lstrip(b"\x47"))) * 188, len(data))
        end -= (end - at) % 188
        parts.append(data[at:end])
        at = ts_offset(data, end)
    return b"".join(parts)


def unwrap(data):
    """The MPEG-TS inside a segment, or the segment as it came if there is none to be found."""
    if data[:1] == b"\x47" and ts_offset(data) == 0:
        return data
    pixels = png_pixels(data)
    for how, inner in (("pixels, gzipped", _gunzip(pixels) if pixels else None), ("pixels", pixels),
                       ("gzipped", _gunzip(data)), ("wrapped", data)):
        video = _packets(inner) if inner else b""
        if len(video) > len(data) // 2:
            LOG.debug("unwrapped (%s): kept %d of %d bytes", how, len(video), len(data))
            return video
    LOG.debug("not MPEG-TS: %d bytes, begins %s", len(data), data[:16].hex())
    return data


def scrambled(data):
    """Whether what unwrap() gave back is of no use to a TV: a picture still, or encrypted.

    Video keeps some structure however well it is compressed. Encrypted bytes have none: every value
    comes up equally often, which the chi-square test below measures (about 255 for perfect noise).
    """
    if data.startswith((PNG, b"\xff\xd8\xff", b"GIF8")) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return True
    if len(data) < NOISE_SIZE or data[4:8] in MP4_BOXES:
        return False
    even = len(data) / 256
    return sum((data.count(value) - even) ** 2 for value in range(256)) / even < 400


def ts_codecs(data):
    """The codecs an MPEG-TS segment announces, for the log."""
    tables = set()
    for at in range(0, min(len(data), 188 * 2000), 188):
        packet = data[at:at + 188]
        if len(packet) < 188 or not packet[1] & 0x40 or not packet[3] & 0x10:
            continue
        pid = (packet[1] & 0x1f) << 8 | packet[2]
        body = packet[5 + packet[4]:] if packet[3] & 0x20 else packet[4:]
        if pid and pid not in tables or not body:
            continue
        table = body[1 + body[0]:]
        if len(table) < 12:
            continue
        end = 3 + ((table[1] & 0x0f) << 8 | table[2]) - 4
        if pid == 0:
            tables |= {(table[i + 2] & 0x1f) << 8 | table[i + 3] for i in range(8, min(end, len(table) - 3), 4)}
            continue
        found, i = [], 12 + ((table[10] & 0x0f) << 8 | table[11])
        while i + 5 <= min(end, len(table)):
            found.append(TS_KINDS.get(table[i], hex(table[i])))
            i += 5 + ((table[i + 3] & 0x0f) << 8 | table[i + 4])
        return "+".join(found)
    return "?"
