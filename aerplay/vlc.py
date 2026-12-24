"""The VLC extension: whether it can be offered, and putting it where VLC looks."""
import filecmp
import glob
import os
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = (os.path.join(HERE, "..", "..", "..", "share", "aerplay", "vlc", "aerplay.lua"),   # a package
           os.path.join(HERE, "..", "vlc", "aerplay.lua"))                                   # the source folder
DEST = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
                    "vlc", "lua", "extensions", "aerplay.lua")
COMMANDS = os.path.expanduser("~/.local/bin/aerplay"), "/usr/bin/aerplay"    # where the extension looks for AerPlay
LUA = "/usr/lib*/vlc/plugins/lua/liblua_plugin.so", "/usr/lib/*/vlc/plugins/lua/liblua_plugin.so"


def source():
    return next((path for path in SOURCES if os.path.isfile(path)), None)


def added():
    return os.path.lexists(DEST)


def can_add():
    """Whether VLC is here, can run extensions, and does not have this one. Says no to VLC as a
    Flatpak or Snap, which cannot start AerPlay, and to the AppImage, which VLC would not find."""
    return bool(source() and not added() and shutil.which("vlc")
                and any(glob.glob(pattern) for pattern in LUA)
                and any(os.access(command, os.X_OK) for command in COMMANDS))


def add():
    os.makedirs(os.path.dirname(DEST), exist_ok=True)
    partial = f"{DEST}.{os.getpid()}.tmp"
    try:
        shutil.copyfile(source(), partial)
        os.replace(partial, DEST)
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def refresh():
    """Bring an extension that was added earlier up to this version. Never adds one."""
    path = source()
    if path and os.path.isfile(DEST) and not os.path.islink(DEST) and not filecmp.cmp(path, DEST, shallow=False):
        add()
