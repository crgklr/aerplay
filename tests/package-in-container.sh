#!/bin/bash
# The part of scripts/test-package.sh that runs inside the container.
set -euo pipefail

say() { printf '\n== %s\n' "$*"; }

say "Install $PACKAGE"
if [ "$TARGET" = fedora44 ]; then
    dnf -y -q install "$PACKAGE" >/dev/null
    rpm -q aerplay
    dnf -y -q install xorg-x11-server-Xvfb ImageMagick dbus-daemon >/dev/null    # for the test only
else
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq "$PACKAGE" >/dev/null 2>&1
    dpkg -s aerplay | grep -E '^(Status|Version)'
    apt-get install -y -qq xvfb imagemagick dbus-daemon >/dev/null 2>&1          # for the test only
fi

say "aerplay help"
aerplay help
say "No TVs here"
aerplay devices

# A page with a stream its script asks for, a video file, and a popup to block.
site=/tmp/site; mkdir -p $site
for codec in libx264 libopenh264; do
    ffmpeg -v error -y -f lavfi -i testsrc2=s=1280x720:r=24 -f lavfi -i sine -t 70 -c:v $codec -pix_fmt yuv420p \
        -c:a aac -movflags +faststart $site/clip.mp4 && break
done
ffmpeg -v error -y -i $site/clip.mp4 -c copy -f hls -hls_playlist_type vod $site/show.m3u8
cat > $site/index.html <<'HTML'
<!doctype html><title>Test Page</title>
<body style="font:24px sans-serif;background:#dfe9f5;padding:2em"><h1>Test page</h1>
<video src="clip.mp4" controls muted width="480"></video>
<script>
  fetch('show.m3u8').then(r => r.text());
  window.open('http://127.0.0.1:8000/popup');
</script>
HTML
(cd $site && exec python3 -m http.server --bind 127.0.0.1 8000) >/dev/null 2>&1 &
export DISPLAY=:9 GSK_RENDERER=cairo LIBGL_ALWAYS_SOFTWARE=1
Xvfb :9 -screen 0 1280x900x24 >/dev/null 2>&1 &
sleep 2
eval "$(dbus-daemon --session --fork --print-address=1 | sed 's/^/export DBUS_SESSION_BUS_ADDRESS=/')"

say "Videos found on the test page"
found=$(aerplay find http://127.0.0.1:8000/ --wait 90 --json)
echo "$found"
for kind in hls file; do
    grep -q "\"kind\": \"$kind\"" <<<"$found" || { echo "the $kind video was not found"; exit 1; }
done

say "yt-dlp reads a page"
python3 -I - http://127.0.0.1:8000/ "$(cat /tests/yt-dlp-version)" <<'PY'
import sys
sys.path.insert(0, "/usr/lib/aerplay/vendor")
import yt_dlp
from yt_dlp.version import __version__
url, want = sys.argv[1:]
number = lambda v: [int(n) for n in v.split(".")]
assert number(__version__) == number(want), f"packaged yt-dlp is {__version__}, not {want}"
info = yt_dlp.YoutubeDL({"quiet": True, "skip_download": True}).extract_info(url, download=False)
found = [f["url"] for e in (info.get("entries") or [info]) for f in e.get("formats") or [e]]
assert any("clip.mp4" in u for u in found), found
print("yt-dlp", __version__, "found", *found)
PY

say "The window"
aerplay &
app=$!
sleep 8
import -window root "/shots/$TARGET-start.png"
aerplay http://127.0.0.1:8000/          # goes to the window that is open
sleep 20
import -window root "/shots/$TARGET-page.png"
kill -0 $app                            # still running
kill $app
say "Passed"
