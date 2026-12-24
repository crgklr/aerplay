#!/bin/bash
# Installs (or removes) AerPlay for the current user.
#
#   ./install.sh               install or update (also updates yt-dlp)
#   ./install.sh --dev         run from this folder, so edits apply at once
#   ./install.sh --no-deps     do not install system packages
#   ./install.sh --uninstall   remove AerPlay; keeps TV pairings and settings
#   ./install.sh --purge       remove AerPlay, its pairings, settings and cache
#
# What it sets up: the app in ~/.local/share/aerplay (with its own Python
# venv for pyatv and yt-dlp), the `aerplay` command in ~/.local/bin, and an
# app-grid entry that also opens video files. On Fedora, missing system
# packages are installed (GNOME asks for your password).
#
# In the self-contained download (aerplay-<version>-x86_64.tar.gz) everything
# the app needs is included, so nothing else is installed or downloaded.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
HOME_DIR="$DATA/aerplay"
APP_DIR="$HOME_DIR/app"
VENV="$HOME_DIR/venv"
BIN="$HOME/.local/bin/aerplay"
APP_ID=io.github.crgklr.aerplay
DESKTOP="$DATA/applications/$APP_ID.desktop"
ICONS="$DATA/icons/hicolor"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/aerplay"
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/aerplay"
SYSTEM_PKGS=(python3-gobject gobject-introspection gtk4 libadwaita webkitgtk6.0)

mode=install
dev=no
deps=yes
for arg in "$@"; do
    case "$arg" in
        --dev) dev=yes ;;
        --no-deps) deps=no ;;
        --uninstall) mode=uninstall ;;
        --purge) mode=purge ;;
        -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
warn() { printf 'Warning: %s\n' "$*" >&2; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

install_deps() {
    if ! command -v rpm >/dev/null || ! command -v dnf >/dev/null; then
        say "Not Fedora: make sure PyGObject, GTK 4, libadwaita, WebKitGTK 6.0 and ffmpeg are installed."
        return
    fi
    local missing=() pkg
    for pkg in "${SYSTEM_PKGS[@]}"; do rpm -q "$pkg" >/dev/null 2>&1 || missing+=("$pkg"); done
    # Any ffmpeg will do (RPM Fusion's handles more codecs); Fedora's own otherwise.
    command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || missing+=(ffmpeg-free)
    [ ${#missing[@]} -eq 0 ] && return
    say "Installing system packages: ${missing[*]}"
    say "(GNOME will ask for your password.)"
    pkexec dnf install -y "${missing[@]}" || die "could not install ${missing[*]}."
}

check_system() {
    command -v python3 >/dev/null || die "python3 is not installed."
    python3 - <<'PY' || die "PyGObject with GTK 4, libadwaita and WebKitGTK 6.0 is needed (see above)."
import gi
for name, version in (("Gtk", "4.0"), ("Adw", "1"), ("WebKit", "6.0")):
    gi.require_version(name, version)
from gi.repository import Adw, Gtk, WebKit  # noqa: F401
PY
    command -v ffmpeg >/dev/null || warn "ffmpeg is missing; .ts, MKV, WebM and DASH videos will not play."
    command -v systemd-inhibit >/dev/null || warn "systemd-inhibit is missing; the laptop may sleep during a video."
}

make_venv() {
    # --system-site-packages lets the venv use the system's PyGObject.
    local want have=""
    want=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    [ -x "$VENV/bin/python" ] && have=$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)
    if [ "$have" != "$want" ]; then
        rm -rf "$VENV"
        say "Creating Python environment in $VENV"
        python3 -m venv --system-site-packages "$VENV"
    fi
    say "Installing pyatv and yt-dlp (yt-dlp is updated each run; sites change often)"
    "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade -r "$HERE/requirements.txt"
}

copy_app() {
    local tmp="$HOME_DIR/app.new"
    rm -rf "$tmp"
    mkdir -p "$tmp"
    cp -r "$HERE/aerplay" "$HERE/vlc" "$tmp/"
    find "$tmp" -name __pycache__ -prune -exec rm -rf {} +
    rm -rf "$APP_DIR"
    mv "$tmp" "$APP_DIR"
}

write_launcher() {
    local src="$1"
    mkdir -p "$(dirname "$BIN")"
    cat > "$BIN.tmp" <<SH
#!/bin/sh
# AerPlay launcher, written by install.sh. Stays in the caller's folder so
# "aerplay movie.mkv" finds the file; -P keeps Python from importing code from there.
PYTHONPATH="$src\${PYTHONPATH:+:\$PYTHONPATH}" exec "$VENV/bin/python" -P -m aerplay "\$@"
SH
    chmod +x "$BIN.tmp"
    mv -f "$BIN.tmp" "$BIN"
}

refresh_icons() {     # an out-of-date icon index hides new icons
    [ -f "$ICONS/icon-theme.cache" ] || { touch "$ICONS"; return; }
    gtk4-update-icon-cache -qtf "$ICONS" 2>/dev/null || gtk-update-icon-cache -qtf "$ICONS" 2>/dev/null || touch "$ICONS"
}

write_desktop() {
    mkdir -p "$(dirname "$DESKTOP")" "$ICONS"
    sed "s|^Exec=aerplay|Exec=$BIN|" "$HERE/data/$APP_ID.desktop" > "$DESKTOP"
    rm -f "$ICONS/scalable/apps/$APP_ID.svg"     # the icon before 0.1.3
    cp -r "$HERE/data/icons/hicolor/." "$ICONS/"
    refresh_icons
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$(dirname "$DESKTOP")" || true
}

install_bundle() {     # the self-contained download: the app and all it runs with, as they are
    mkdir -p "$HOME_DIR" "$(dirname "$BIN")"
    rm -rf "$APP_DIR" "$VENV"
    mkdir "$APP_DIR"
    cp -r "$HERE/aerplay" "$HERE/usr" "$APP_DIR/"
    ln -sf "$APP_DIR/aerplay" "$BIN"
}

install_source() {
    [ -f "$HERE/aerplay/__main__.py" ] || die "run this from the AerPlay folder."
    if [ "$deps" = yes ]; then install_deps; fi
    check_system
    mkdir -p "$HOME_DIR"
    make_venv
    if [ "$dev" = yes ]; then
        rm -rf "$APP_DIR"
        write_launcher "$HERE"
        say "Developer install: the aerplay command runs the code in $HERE"
    else
        copy_app
        write_launcher "$APP_DIR"
    fi
    "$VENV/bin/python" -c 'import pyatv, yt_dlp' || die "pyatv or yt-dlp did not install."
}

do_install() {
    if [ -d "$HERE/usr/bundle" ]; then install_bundle; else install_source; fi
    write_desktop
    "$BIN" help >/dev/null 2>&1 || die "the installed aerplay command does not start; run 'aerplay help' to see why."
    say "Installed. Run 'aerplay' or open AerPlay from the app grid; 'aerplay help' lists the commands."
    case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) warn "$HOME/.local/bin is not on your PATH; log out and back in, or add it." ;; esac
}

do_uninstall() {
    rm -rf "$HOME_DIR"
    rm -f "$BIN" "$DESKTOP" "$ICONS"/*/apps/"$APP_ID".*
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$(dirname "$DESKTOP")" || true
    say "Removed AerPlay. TV pairings and settings are kept in $CONFIG_DIR (./install.sh --purge removes them)."
}

do_purge() {
    do_uninstall
    rm -rf "$CONFIG_DIR" "$CACHE_DIR"
    say "Removed pairings, settings and the filter cache too."
}

"do_$mode"
