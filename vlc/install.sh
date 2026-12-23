#!/bin/bash
# Installs (or removes) the "Play on Apple TV (AerPlay)" VLC extension for
# the current user.
#
#   ./install.sh               install or update
#   ./install.sh --uninstall   remove it
#
# The extension runs AerPlay's `aerplay` command, so install AerPlay first.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
SOURCE="$HERE/aerplay.lua"
DEST_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/vlc/lua/extensions"
DEST="$DEST_DIR/aerplay.lua"

say() { printf '%s\n' "$*"; }
warn() { printf 'Warning: %s\n' "$*" >&2; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
    "") ;;
    --uninstall)
        rm -f "$DEST"
        say "Removed the AerPlay VLC extension. Restart VLC if it is open."
        exit 0 ;;
    -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
esac

[ -f "$SOURCE" ] || die "aerplay.lua not found next to this script."
[ -x "$HOME/.local/bin/aerplay" ] || [ -x /usr/bin/aerplay ] ||
    die "AerPlay is not installed (no aerplay in ~/.local/bin or /usr/bin). Install AerPlay first, then run this again."

if ! command -v vlc >/dev/null; then
    if command -v flatpak >/dev/null && flatpak info org.videolan.VLC >/dev/null 2>&1; then
        die "only the Flatpak VLC is installed. Its sandbox cannot run AerPlay; install VLC from your distribution (Fedora: sudo dnf install vlc)."
    fi
    warn "VLC is not installed; the extension will be ready when it is."
elif command -v rpm >/dev/null && { rpm -q vlc >/dev/null 2>&1 || rpm -q vlc-core >/dev/null 2>&1; } &&
     ! rpm -q vlc-plugin-lua >/dev/null 2>&1; then
    warn "VLC's Lua plugin (vlc-plugin-lua) is not installed; VLC will not load extensions without it."
fi

if command -v luac >/dev/null; then
    luac -p "$SOURCE" || die "aerplay.lua has a syntax error; not installing."
fi

mkdir -p "$DEST_DIR"
cp "$SOURCE" "$DEST.tmp"
mv -f "$DEST.tmp" "$DEST"
say "Installed $DEST"
if pgrep -x vlc >/dev/null 2>&1; then
    say "Restart VLC, then use View > Play on Apple TV (AerPlay)."
else
    say "In VLC: View > Play on Apple TV (AerPlay)."
fi
