"""Gathers the self-contained AerPlay (AppImage and tar.gz) in Debian 13: gather.py ROOT

ROOT already has AerPlay itself. This adds everything else it runs with, taken from the
installed Debian packages: GTK, WebKitGTK, GStreamer, Python, ffmpeg and all their
libraries, with the license of each. What every desktop has its own copy of (HOST) stays out:
the graphics driver only works with the C library and display libraries it came with, and the
font settings with the version of fontconfig they were written for.

The files go to
  usr/bundle    libraries, WebKit's helper programs, Python, GStreamer and GIO modules
  usr/bin       ffmpeg and ffprobe
  usr/lib       Python's own modules and PyGObject
Every program finds its libraries through a path relative to itself, so nothing has to be
set for them, and programs AerPlay starts from the system are not affected.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
USR = ROOT / "usr"
BUNDLE = USR / "bundle"
DOC = USR / "share/doc/aerplay"
LIB = "/usr/lib/x86_64-linux-gnu"
PYTHON = f"python{sys.version_info[0]}.{sys.version_info[1]}"
GLIBC = (2, 41)                 # what the README promises

HOST = re.compile(r"""(ld-linux-x86-64|libc|libm|libmvec|libdl|libpthread|librt|libresolv|libstdc\+\+|libgcc_s
    |libGL|libGLX|libEGL|libGLESv2|libOpenGL|libGLdispatch|libgbm|libdrm
    |libX11|libX11-xcb|libxcb|libxcb-dri3|libXau|libXdmcp|libwayland-client
    |libfontconfig|libfreetype|libexpat|libz)\.so\.\d+""", re.X)

GSTREAMER = """adaptivedemux2 app audioconvert audiofx audioparsers audioresample autodetect codecalpha coreelements
    flac gio hls icydemux id3demux interleave isomp4 libav matroska mpegtsdemux mpg123 ogg opengl opus opusparse
    playback pulseaudio soup subenc subparse theora typefindfunctions videoconvertscale videoparsersbad volume vorbis vpx
    wavparse""".split()

used = set()                    # the Debian files that went in


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, target)
    used.add(os.path.realpath(source))


def copy_tree(source, target, ignore=()):
    shutil.copytree(source, target, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", *ignore))
    used.update(os.path.realpath(p) for p in glob.glob(f"{source}/**", recursive=True)
                if os.path.isfile(p) and "__pycache__" not in p)


def needed(path):
    return re.findall(r"\(NEEDED\).*\[(.*)\]", run("readelf", "-d", str(path)))


def rpath(path, value):
    # The old kind (--force-rpath) also counts for what a program's libraries and plugins load.
    run("patchelf", "--force-rpath", "--set-rpath", value, str(path))


def gather():
    webkit = f"{LIB}/webkitgtk-6.0"
    programs = {f"/usr/bin/{PYTHON}": "bundle/python3",
                "/usr/bin/ffmpeg": "bin/ffmpeg", "/usr/bin/ffprobe": "bin/ffprobe",
                "/usr/bin/bwrap": "bundle/bwrap.bundled", "/usr/bin/xdg-dbus-proxy": "bundle/xdg-dbus-proxy",
                f"{LIB}/gstreamer1.0/gstreamer-1.0/gst-plugin-scanner": "bundle/gst-plugin-scanner",
                **{p: f"bundle/{Path(p).name}" for p in glob.glob(f"{webkit}/WebKit*Process")}}
    for source, target in programs.items():
        copy(source, USR / target)
        rpath(USR / target, "$ORIGIN" if target.startswith("bundle/") else "$ORIGIN/../bundle")

    copy(f"{webkit}/injected-bundle/libwebkitgtkinjectedbundle.so",
         BUNDLE / "injected-bundle/libwebkitgtkinjectedbundle.so")
    for name in GSTREAMER:
        copy(f"{LIB}/gstreamer-1.0/libgst{name}.so", BUNDLE / f"gstreamer-1.0/libgst{name}.so")
    copy_tree(f"{LIB}/gio/modules", BUNDLE / "gio-modules")
    # Loaders named without a folder are found like any other library.
    loaders = f"{LIB}/gdk-pixbuf-2.0/2.10.0"
    for path in glob.glob(f"{loaders}/loaders/*.so"):
        copy(path, BUNDLE / Path(path).name)
    listing = Path(f"{loaders}/loaders.cache").read_text()
    (BUNDLE / "pixbuf-loaders.cache").write_text(listing.replace(f"{loaders}/loaders/", ""))

    typelibs = run("python3", "-c", """if True:
        import gi
        for name, version in (("GIRepository", "2.0"), ("Gtk", "4.0"), ("Adw", "1"), ("WebKit", "6.0"), ("GioUnix", "2.0")):
            gi.require_version(name, version)
        from gi.repository import Adw, GIRepository, GioUnix, WebKit
        repository = GIRepository.Repository.get_default()
        for name in repository.get_loaded_namespaces():
            print(repository.get_typelib_path(name), repository.get_shared_library(name) or "")""")
    libraries = set()
    for line in typelibs.splitlines():
        path, _, names = line.partition(" ")
        copy(path, BUNDLE / "girepository-1.0" / Path(path).name)
        libraries.update(filter(None, names.split(",")))

    copy_tree(f"/usr/lib/{PYTHON}", USR / f"lib/{PYTHON}", ["sitecustomize.py"])
    copy_tree("/usr/lib/python3/dist-packages/gi", USR / "lib/python3/dist-packages/gi")
    copy("/usr/share/glib-2.0/schemas/gschemas.compiled", USR / "share/glib-2.0/schemas/gschemas.compiled")
    used.update(map(os.path.realpath, glob.glob("/usr/share/glib-2.0/schemas/*.xml")))
    copy_tree("/usr/share/icons/Adwaita", USR / "share/icons/Adwaita", ["cursors", "icon-theme.cache"])
    return libraries


def add_libraries(names):
    """These libraries, everything the gathered files link to, and what that links to in turn."""
    where = {}
    for line in run("ldconfig", "-p").splitlines():
        if "x86-64" in line:
            where.setdefault(line.split()[0], line.split()[-1])
    for path in glob.glob(f"{LIB}/pulseaudio/*.so") + glob.glob(f"{LIB}/libproxy/*.so"):    # these two keep some apart
        where[Path(path).name] = path
    todo = set(names)
    for path in USR.rglob("*"):
        if is_elf(path) and "aerplay/vendor" not in str(path):
            todo.update(needed(path))
    while todo:
        name = todo.pop()
        target = BUNDLE / name
        if HOST.fullmatch(name) or target.exists():
            continue
        copy(where[name], target)
        if "RUNPATH" in run("readelf", "-d", str(target)):
            rpath(target, "$ORIGIN")
        todo.update(needed(target))


def is_elf(path):
    if path.is_symlink() or not path.is_file():
        return False
    with open(path, "rb") as fh:
        return fh.read(4) == b"\x7fELF"


def point_webkit_here():
    """WebKitGTK has the places of its helper programs built in. They become places relative to
    usr/, where AerPlay stands while it runs, of the same length so nothing else moves."""
    moves = {f"{LIB}/webkitgtk-6.0/injected-bundle/": "bundle/injected-bundle/",
             f"{LIB}/webkitgtk-6.0": "bundle",
             "/usr/bin/xdg-dbus-proxy": "bundle/xdg-dbus-proxy",
             "/usr/bin/bwrap": "bundle/bwrap"}
    # bwrap is in both: JavaScriptCore's part of WebKit asks it whether a sandbox works in a container.
    for name, olds in (("libwebkitgtk-6.0.so.4", list(moves)), ("libjavascriptcoregtk-6.0.so.1", ["/usr/bin/bwrap"])):
        library = BUNDLE / name
        data = library.read_bytes()
        for old in olds:
            new = "." + moves[old].rjust(len(old) - 1, "/")
            before, after = (b"\0" + s.encode() + b"\0" for s in (old, new))
            if data.count(before) != 1 or len(before) != len(after):
                sys.exit(f"{name}: {old} is there {data.count(before)} times, not once")
            data = data.replace(before, after)
        for left in ("/usr/bin/bwrap", "/usr/bin/xdg-dbus-proxy", f"{LIB}/webkitgtk-6.0"):
            if left.encode() in data:
                sys.exit(f"{name} still names {left}")
        library.write_bytes(data)
    # The system's own bwrap goes first: Ubuntu lets only that one set up a sandbox. Inside the
    # sandbox the helpers are in /bundle, so that is where the relative places have to start from.
    script = BUNDLE / "bwrap"
    script.write_text("""#!/bin/sh
[ -x /usr/bin/bwrap ] && exec /usr/bin/bwrap --chdir / "$@"
exec "$0.bundled" --chdir / "$@"
""")
    script.chmod(0o755)


def licenses():
    """The license of every Debian package that something was taken from, and where its source is."""
    owner = {}
    for path in Path("/var/lib/dpkg/info").glob("*.list"):
        for line in path.read_text().splitlines():
            owner[os.path.realpath(line) if line.startswith(("/lib", "/usr")) else line] = path.stem.split(":")[0]
    made = {f"{LIB}/gio/modules/giomodule.cache", "/usr/share/glib-2.0/schemas/gschemas.compiled",
            "/usr/share/icons/Adwaita/icon-theme.cache"}        # written when the packages were installed
    strays = [p for p in used - made if p not in owner]
    if strays:
        sys.exit(f"no package owns {strays}")
    lines = ["The programs and libraries in usr/bundle, usr/bin and usr/lib/python3* are Debian 13's, unchanged",
             "except for where they look for each other (scripts/gather.py in AerPlay's source). Their licenses",
             "are in the folders here. The source of each, at exactly the version used:", ""]
    for package in sorted({owner[p] for p in used - made}):
        version, source, source_version = run(
            "dpkg-query", "-W", "-f", "${Version} ${source:Package} ${source:Version}\n", package).splitlines()[0].split()
        copyright_file = Path(f"/usr/share/doc/{package}/copyright")
        (DOC / "debian" / package).mkdir(parents=True)
        shutil.copyfile(copyright_file, DOC / "debian" / package / "copyright")
        lines.append(f"{package} {version}: https://snapshot.debian.org/package/{source}/{source_version}/")
    # The texts the copyright files refer to.
    shutil.copytree("/usr/share/common-licenses", DOC / "debian/common-licenses")
    (DOC / "debian/SOURCES.txt").write_text("\n".join(lines) + "\n")


def check():
    """Every library is here or on the HOST list, and nothing asks for a newer C library than promised."""
    problems = []
    newest = (0,)
    for path in filter(is_elf, USR.rglob("*")):
        for name in needed(path):
            if not (HOST.fullmatch(name) or (BUNDLE / name).exists() or "aerplay/vendor" in str(path)):
                problems.append(f"{path} needs {name}")
        for version in re.findall(r"GLIBC_(\d[\d.]*)", run("readelf", "-V", str(path))):
            newest = max(newest, tuple(map(int, version.split("."))))
    if newest > GLIBC:
        problems.append(f"glibc {newest} is needed, the README says {GLIBC}")
    if problems:
        sys.exit("\n".join(problems))
    print("needs glibc", ".".join(map(str, newest)))


add_libraries(gather())
point_webkit_here()
licenses()
check()
