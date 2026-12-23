#!/bin/bash
# The part of scripts/test-package.sh that runs inside the container: installs as root,
# then tries AerPlay as an ordinary user, which is how the sandbox for web pages is used.
set -euo pipefail

say() { printf '\n== %s\n' "$*"; }

if [ $# = 0 ]; then
    say "Install $PACKAGE"
    case "$TARGET" in
        fedora44) install() { dnf -y -q install "$@" >/dev/null; } ;;
        arch)     install() { pacman -Sy --noconfirm --needed "$@" >/dev/null 2>&1; } ;;
        *)        export DEBIAN_FRONTEND=noninteractive
                  apt-get update -qq
                  install() { apt-get install -y -qq --no-install-recommends "$@" >/dev/null 2>&1; } ;;
    esac
    if [ "$FORMAT" = package ]; then
        if [ "$TARGET" = fedora44 ]; then
            install "$PACKAGE"
            rpm -q aerplay
        else
            apt-get install -y -qq "$PACKAGE" >/dev/null 2>&1
            dpkg -s aerplay | grep -E '^(Status|Version)'
        fi
    else    # what every desktop has: a graphics driver, a font and the list of file types
        case "$TARGET" in
            fedora44) install mesa-dri-drivers mesa-libEGL mesa-libGL libglvnd-gles fontconfig dejavu-sans-fonts shared-mime-info \
                              fuse3 ;;
            arch)     install mesa fontconfig ttf-dejavu shared-mime-info fuse3 ;;
            *)        install libgl1-mesa-dri libegl1 libgl1 libgles2 libglx-mesa0 fontconfig fonts-dejavu-core shared-mime-info \
                              fuse3 ca-certificates ;;
        esac
    fi
    # $TREE is where the files are: / for a package, otherwise the download unpacked.
    export TREE= PYTHON=python3
    if [ "$FORMAT" != package ]; then
        cd /tmp
        if [ "$FORMAT" = appimage ]; then
            cp "$PACKAGE" aerplay && chmod +x aerplay
            ./aerplay --appimage-extract >/dev/null
            mv squashfs-root tree
        else
            mkdir tree && tar xzf "$PACKAGE" -C tree --strip-components=1
        fi
        export TREE=/tmp/tree PYTHON=/tmp/tree/usr/bundle/python3
        if ldconfig -p | grep -E 'libgtk-4|libadwaita|libwebkitgtk|libgstreamer'; then
            echo "the system has some of what the download should bring"; exit 1
        fi
    fi
    # Before the test's own tools are installed, because those can bring what was forgotten.
    say "The window's code loads"
    "$PYTHON" -I - "$TREE" <<'PY'
import sys
tree = sys.argv[1]
sys.path[:0] = [f"{tree}/usr/lib/aerplay", f"{tree}/usr/lib/aerplay/vendor"]
if tree:
    from aerplay import bundle
    bundle.start(tree)
import aerplay.app
print("yes")
PY

    # For the test only.
    case "$TARGET" in
        fedora44) install python3 xorg-x11-server-Xvfb ImageMagick dbus-daemon ;;
        arch)     install python xorg-server-xvfb imagemagick dbus ;;
        *)        install python3 xvfb imagemagick dbus-daemon ;;
    esac
    useradd -m tester
    status=0
    runuser -u tester -- bash "$0" as-user || status=$?
    if [ $status = 0 ] && [ "$FORMAT" != package ]; then
        # Now no sandbox can be made. Podman's other containers share this limit, so it is put back.
        limit=/proc/sys/user/max_user_namespaces
        before=$(cat $limit)
        trap 'echo $before > $limit' EXIT
        echo 0 > $limit
        runuser -u tester -- bash "$0" no-sandbox || status=$?
    fi
    cp /tmp/shots/*.png /shots/ || true
    exit $status
fi

cd
mkdir -p /tmp/shots
shot() { import -window root "/tmp/shots/$TARGET-$FORMAT-$1.png"; }
export PATH=$HOME/.local/bin:$PATH
export DISPLAY=:9 GSK_RENDERER=cairo LIBGL_ALWAYS_SOFTWARE=1

if [ "$1" = no-sandbox ]; then
    say "Without a sandbox, no web pages"
    (Xvfb :9 -screen 0 1280x900x24 >/dev/null 2>&1 &)
    sleep 2
    if aerplay find http://127.0.0.1:8000/ 2>/tmp/refusal; then echo "it went on without one"; exit 1; fi
    cat /tmp/refusal
    grep -q "only inside a sandbox" /tmp/refusal
    dbus-run-session -- aerplay http://127.0.0.1:8000/ &
    sleep 8
    shot no-sandbox
    kill $!
    exit
fi

case "$FORMAT" in
    appimage) mkdir -p .local/bin && cp /tmp/aerplay .local/bin/ ;;
    tar.gz)   /tmp/tree/install.sh ;;
esac

say "aerplay help"
aerplay help
say "No TVs here"
aerplay devices

# A page with a stream its script asks for, a video file, and a popup to block.
site=/tmp/site; mkdir -p $site
for codec in libx264 libopenh264; do
    "$TREE/usr/bin/ffmpeg" -v error -y -f lavfi -i testsrc2=s=1280x720:r=24 -f lavfi -i sine -t 70 -c:v $codec \
        -pix_fmt yuv420p -c:a aac -movflags +faststart $site/clip.mp4 && break
done
"$TREE/usr/bin/ffmpeg" -v error -y -i $site/clip.mp4 -c copy -f hls -hls_playlist_type vod $site/show.m3u8
cat > $site/index.html <<'HTML'
<!doctype html><title>Test Page</title>
<body style="font:24px sans-serif;background:#dfe9f5;padding:2em"><h1>Test page</h1>
<video src="clip.mp4" controls muted autoplay width="480"></video>
<script>
  fetch('show.m3u8').then(r => r.text());
  window.open('http://127.0.0.1:8000/popup');
</script>
HTML
(cd $site && exec python3 -m http.server --bind 127.0.0.1 8000) >/dev/null 2>&1 &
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
"$PYTHON" -I - http://127.0.0.1:8000/ "$(cat /tests/yt-dlp-version)" "$TREE/usr/lib/aerplay/vendor" <<'PY'
import sys
url, want, vendor = sys.argv[1:]
sys.path.insert(0, vendor)
import yt_dlp
from yt_dlp.version import __version__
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
shot start
aerplay http://127.0.0.1:8000/          # goes to the window that is open
sleep 20
shot page
kill -0 $app                            # still running

say "Web pages are in their sandbox"
pages=0
for process in /proc/[0-9]*; do
    [ "$(cat "$process/comm" 2>/dev/null)" = WebKitWebProces ] || continue      # names are cut to 15 letters
    pages=$((pages + 1))
    grep "^Seccomp:.*2" "$process/status"
    for kind in mnt pid net; do
        [ "$(readlink "$process/ns/$kind")" != "$(readlink "/proc/self/ns/$kind")" ] ||
            { echo "a page shares the system's $kind namespace"; exit 1; }
    done
done
echo "$pages checked"
[ $pages -gt 0 ]
kill $app
say "Passed"
