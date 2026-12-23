#!/bin/bash
# The part of package.sh that runs inside the container: /src is the repository, /dist gets the package.
set -euo pipefail

APP=aerplay
ID=io.github.crgklr.aerplay
VERSION=$(cat /src/VERSION)
ROOT=/build/root                    # the files as they will be installed
LIB=$ROOT/usr/lib/$APP
SUMMARY="Play web video and video files on an Apple TV"
URL=https://github.com/crgklr/aerplay

say() { printf '\n== %s\n' "$*"; }

say "Build tools"
if [ "$TARGET" = fedora44 ]; then
    dnf -y -q install --setopt=install_weak_deps=False python3-pip python3-devel gcc rpm-build findutils \
        desktop-file-utils appstream
else
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends python3-pip python3-dev gcc libc6-dev \
        desktop-file-utils appstream >/dev/null
fi
PY=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
NEXT=$(python3 -c 'import sys; print("%d.%d" % (sys.version_info[0], sys.version_info[1] + 1))')

say "Files"
mkdir -p "$LIB" "$ROOT/usr/bin" "$ROOT/usr/share/$APP" "$ROOT/usr/share/applications" \
    "$ROOT/usr/share/metainfo" "$ROOT/usr/share/icons/hicolor/scalable/apps"
cp -r /src/aerplay "$LIB/"
cp -r /src/vlc "$ROOT/usr/share/$APP/"
find "$ROOT" -name __pycache__ -prune -exec rm -rf {} +
cp "/src/data/$ID.desktop" "$ROOT/usr/share/applications/"
cp "/src/data/$ID.metainfo.xml" "$ROOT/usr/share/metainfo/"
cp "/src/data/$ID.svg" "$ROOT/usr/share/icons/hicolor/scalable/apps/"
# -I: nothing from the caller's folder, home or environment is imported.
cat > "$ROOT/usr/bin/$APP" <<PYTHON
#!/usr/bin/python3 -I
import sys

sys.path[:0] = ["/usr/lib/$APP", "/usr/lib/$APP/vendor"]
from aerplay.__main__ import main  # noqa: E402

sys.exit(main())
PYTHON
chmod 755 "$ROOT/usr/bin/$APP"

say "Python libraries"
python3 -m pip install --quiet --disable-pip-version-check --root-user-action=ignore --no-compile \
    --ignore-installed --target "$LIB/vendor" -r /src/requirements.txt -c /src/constraints.txt
rm -rf "$LIB/vendor/bin" "$LIB/vendor/share"
python3 -m pip list --path "$LIB/vendor" --disable-pip-version-check
if [ "$TARGET" = fedora44 ]; then LICENSES=$ROOT/usr/share/licenses/$APP; else LICENSES=$ROOT/usr/share/doc/$APP; fi
mkdir -p "$LICENSES"
python3 /src/scripts/licenses.py "$LIB/vendor" "$LICENSES/vendor"
# Every compiled library has to find what it links to.
if find "$LIB/vendor" -name "*.so*" -exec ldd {} + 2>&1 | tee /build/ldd | grep "not found"; then exit 1; fi
awk "/=>/ {print \$1} /not a dynamic/" /build/ldd | sort | uniq -c
python3 -m compileall -q -s "$ROOT" --invalidation-mode unchecked-hash "$LIB"

say "Checks"
desktop-file-validate "$ROOT/usr/share/applications/$ID.desktop"
appstreamcli validate --no-net "$ROOT/usr/share/metainfo/$ID.metainfo.xml"
grep -q "release version=\"$VERSION\"" "$ROOT/usr/share/metainfo/$ID.metainfo.xml" ||
    { echo "metainfo has no release $VERSION"; exit 1; }
(cd /tmp && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$LIB:$LIB/vendor" python3 -m unittest discover -s /src/tests)
find "$ROOT" -type d -exec chmod 755 {} +
chmod -R u+rwX,go+rX,go-w "$ROOT"

if [ "$TARGET" = fedora44 ]; then
    say "rpm"
    cp /src/LICENSE "$LICENSES/"
    mkdir -p "$ROOT/usr/share/doc/$APP"
    cp /src/README.md "$ROOT/usr/share/doc/$APP/"
    cat > /build/$APP.spec <<SPEC
Name:           $APP
Version:        $VERSION
Release:        1.fc44
Summary:        $SUMMARY
License:        GPL-3.0-or-later AND MIT AND MIT-0 AND Apache-2.0 AND BSD-2-Clause AND BSD-3-Clause AND ISC AND LGPL-2.1-or-later AND GPL-2.0-or-later AND MPL-2.0 AND PSF-2.0 AND Unlicense
URL:            $URL
# The bundled libraries are private: they are not offered to, or looked for in, other packages.
AutoReqProv:    no
Requires:       python(abi) = $PY
Requires:       python3-gobject
# The cairo typelib, which GTK needs and python3-gobject does not bring.
Requires:       gobject-introspection
Requires:       gtk4 >= 4.12
Requires:       libadwaita >= 1.5
Requires:       webkitgtk6.0
# Fedora's ffmpeg-free or RPM Fusion's ffmpeg.
Requires:       /usr/bin/ffmpeg
Requires:       /usr/bin/ffprobe
Requires:       hicolor-icon-theme
Requires:       glibc
Requires:       libgcc
Requires:       libstdc++
# yt-dlp reads some sites (YouTube) with a JavaScript engine.
Recommends:     /usr/bin/node
Recommends:     gstreamer1-plugin-libav

%global debug_package %{nil}
%global __strip /bin/true
%global __brp_python_bytecompile %{nil}
%global __brp_mangle_shebangs %{nil}

%description
Paste a link and AerPlay opens the page with ads, popups and redirects blocked,
lists the videos it finds, and plays the one you pick on an Apple TV. It plays
video files from this computer too.

%install
cp -a $ROOT/. %{buildroot}/

%files
/usr/bin/$APP
/usr/lib/$APP
/usr/share/$APP
/usr/share/applications/$ID.desktop
/usr/share/metainfo/$ID.metainfo.xml
/usr/share/icons/hicolor/scalable/apps/$ID.svg
%doc /usr/share/doc/$APP
%license /usr/share/licenses/$APP
SPEC
    rpmbuild -bb --quiet --target x86_64 --define "_rpmdir /build/out" --define "_build_id_links none" /build/$APP.spec
    cp /build/out/x86_64/$APP-$VERSION-1.fc44.x86_64.rpm /dist/
elif [ "$TARGET" = portable ]; then
    # shellcheck source=scripts/portable.sh
    . /src/scripts/portable.sh
else
    say "deb"
    PACKAGE=${APP}_$VERSION-1~${TARGET}_amd64.deb
    cp /src/README.md "$LICENSES/"
    {
        printf 'AerPlay (%s)\nLicense: GPL-3.0-or-later; see /usr/share/common-licenses/GPL-3\n\n' "$URL"
        printf 'The Python libraries in /usr/lib/%s/vendor keep their own licenses,\nwhich are in /usr/share/doc/%s/vendor.\n' "$APP" "$APP"
    } > "$LICENSES/copyright"
    mkdir -p "$ROOT/DEBIAN"
    cat > "$ROOT/DEBIAN/control" <<CONTROL
Package: $APP
Version: $VERSION-1~$TARGET
Architecture: amd64
Maintainer: AerSuite <crgklr@users.noreply.github.com>
Section: video
Priority: optional
Homepage: $URL
Installed-Size: $(du -sk --exclude=DEBIAN "$ROOT" | cut -f1)
Depends: python3 (>= $PY), python3 (<< $NEXT), python3-gi, gir1.2-gtk-4.0 (>= 4.12), gir1.2-adw-1 (>= 1.5), gir1.2-webkit-6.0, ffmpeg, hicolor-icon-theme, libc6, libgcc-s1, libstdc++6
Recommends: nodejs, gstreamer1.0-libav
Description: $SUMMARY
 Paste a link and AerPlay opens the page with ads, popups and redirects blocked,
 lists the videos it finds, and plays the one you pick on an Apple TV. It plays
 video files from this computer too.
CONTROL
    dpkg-deb --root-owner-group --build "$ROOT" "/dist/$PACKAGE"
fi
say "Done"
ls -l /dist
