# The last part of build-in-container.sh for the self-contained downloads. $ROOT has AerPlay; this
# adds everything it runs with (gather.py) and packs the result twice:
#
#   AerPlay-<version>-x86_64.AppImage    one file, run as it is (and its .zsync, for AppImage updaters)
#   aerplay-<version>-x86_64.tar.gz      the same files in a folder, with install.sh

# Tools that are downloaded: the exact version, and the checksum it has to have.
APPIMAGETOOL=https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
RUNTIME_VERSION=20251108
RUNTIME=https://github.com/AppImage/type2-runtime/releases/download/$RUNTIME_VERSION/runtime-x86_64
RUNTIME_SHA256=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d

download() {  # URL SHA256 FILE
    curl -fsSL --retry 3 -o "$3" "$1"
    echo "$2  $3" | sha256sum --check --quiet
}

say "What AerPlay runs with"
apt-get install -y -qq --no-install-recommends python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 \
    adwaita-icon-theme glib-networking librsvg2-common ffmpeg bubblewrap xdg-dbus-proxy \
    gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-gl gstreamer1.0-libav gstreamer1.0-pulseaudio \
    patchelf binutils file curl ca-certificates >/dev/null
rm -r "$ROOT/usr/bin"                       # the package's launcher; AppRun takes its place
python3 /src/scripts/gather.py "$ROOT"
python3 -m compileall -q -s "$ROOT" --invalidation-mode unchecked-hash "$ROOT/usr/lib"
cp /src/README.md /src/LICENSE "$LICENSES/"
# -I -S: Python imports nothing from the caller's folder, home, environment or system.
cat > "$ROOT/usr/lib/$APP/start.py" <<PYTHON
import os
import sys

root = os.path.realpath(__file__ + "/../../../..")
sys.path[:0] = [f"{root}/usr/lib/$APP", f"{root}/usr/lib/$APP/vendor", f"{root}/usr/lib/python3/dist-packages"]
from aerplay import bundle  # noqa: E402

bundle.start(root)
from aerplay.__main__ import main  # noqa: E402

sys.exit(main())
PYTHON
cat > "$ROOT/AppRun" <<'SH'
#!/bin/sh
root=$(dirname "$(readlink -f "$0")")
exec "$root/usr/bundle/python3" -I -S "$root/usr/lib/aerplay/start.py" "$@"
SH
chmod 755 "$ROOT/AppRun"
chmod -R u+rwX,go+rX,go-w "$ROOT"
"$ROOT/AppRun" help >/dev/null

say "tar.gz"
FOLDER=$APP-$VERSION-x86_64
mkdir "/build/$FOLDER"
cp -a "$ROOT/usr" /src/data /src/install.sh /src/README.md /src/LICENSE "/build/$FOLDER/"
cp -a "$ROOT/AppRun" "/build/$FOLDER/$APP"
tar -C /build --owner=0 --group=0 --numeric-owner -czf "/dist/$FOLDER.tar.gz" "$FOLDER"

say "AppImage"
download "$APPIMAGETOOL" "$APPIMAGETOOL_SHA256" /build/appimagetool
download "$RUNTIME" "$RUNTIME_SHA256" /build/runtime
chmod 755 /build/appimagetool
# The runtime is the small program at the front of every AppImage; these are the licenses of its parts.
mkdir "$LICENSES/appimage-runtime"
curl -fsSL --retry 3 -o "$LICENSES/appimage-runtime/LICENSE" \
    "https://raw.githubusercontent.com/AppImage/type2-runtime/$RUNTIME_VERSION/LICENSE"
for part in musl libfuse3-4 squashfuse libzstd1 zlib1g libmimalloc3; do
    (cd /build && apt-get download -qq "$part" && dpkg-deb --fsys-tarfile "${part}"_*.deb |
        tar -xO --wildcards "./usr/share/doc/*/copyright" > "$LICENSES/appimage-runtime/$part")
done
echo "Source: https://github.com/AppImage/type2-runtime/tree/$RUNTIME_VERSION" > "$LICENSES/appimage-runtime/SOURCE.txt"
cp "$ROOT/usr/share/applications/$ID.desktop" "$ROOT/usr/share/icons/hicolor/scalable/apps/$ID.svg" "$ROOT/"
# Where AppImage updaters (AppImageUpdate, Gear Lever and the like) look for the next version.
(cd /dist && ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 /build/appimagetool --no-appstream --runtime-file /build/runtime \
    -u "gh-releases-zsync|crgklr|aerplay|latest|AerPlay-*-x86_64.AppImage.zsync" "$ROOT" "AerPlay-$VERSION-x86_64.AppImage")
