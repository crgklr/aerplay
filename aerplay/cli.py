"""AerPlay from a terminal: everything the window does, without the window."""
import argparse
import json
import os
import select
import subprocess
import sys
import threading
import time

from . import bundle
from .core import CONFIG_DIR, Core, Media, Scrambled, classify_url, url_ext

COMMANDS = ("devices", "pair", "find", "play")
CONFIG = os.path.join(CONFIG_DIR, "config.json")

HELP = """\
AerPlay: play web video and local files on an Apple TV.

  aerplay                         open the window
  aerplay FILE-or-LINK            open the window on that video or page
  aerplay devices                 list the TVs on the network
  aerplay pair TV                 pair with a TV (one time; it shows a code)
  aerplay find LINK               list the videos on a web page, ads and popups blocked
  aerplay play FILE-or-LINK       play on a TV and stay in the terminal with the controls

Options for play:
  --device TV     which TV (default: the one used last)
  --at SECONDS    start part-way in (also accepts 1:23:45)
  --pick N        which video, when a page has several (numbers as "find" lists them)
  --wait SECONDS  how long to watch a page for videos (default 30)

Keys while playing:  space pause/resume   left/right back 10 s / forward 30 s   q stop

Options for devices and find:
  --json          machine-readable output
"""


def fail(message):
    print(f"aerplay: {message}", file=sys.stderr)
    sys.exit(1)


def load_config():
    try:
        with open(CONFIG) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(config):
    with open(CONFIG, "w") as fh:
        json.dump(config, fh)


def clock(seconds):
    seconds = int(seconds or 0)
    h, m, s = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text):
    """'90', '1:30' or '1:02:03' -> seconds."""
    try:
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
        return max(0.0, total)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a time") from None


def start_core():
    core = Core(lambda fn, *args: fn(*args))    # no window: callbacks run where they happen
    core.start()
    return core


def find_device(core, name):
    """The TV called name, or the one used last when no name is given."""
    devices = core.run(core.scan()).result(timeout=20)
    if not devices:
        fail("no TVs found on the network")
    if name:
        match = [d for d in devices if d["name"].lower() == name.lower()] or \
                [d for d in devices if name.lower() in d["name"].lower()]
        if len(match) != 1:
            names = ", ".join(d["name"] for d in devices)
            fail(f"no single TV matches {name!r}. Found: {names}")
        return match[0]
    last = load_config().get("device")
    device = next((d for d in devices if d["id"] == last), None)
    if not device:
        names = ", ".join(d["name"] for d in devices)
        fail(f"say which TV with --device. Found: {names}")
    return device


# ---- devices, pair ------------------------------------------------------------

def cmd_devices(args):
    core = start_core()
    devices = core.run(core.scan()).result(timeout=20)
    last = load_config().get("device")
    if args.json:
        print(json.dumps([{"name": d["name"], "model": d["model"], "paired": d["paired"],
                           "last_used": d["id"] == last} for d in devices], indent=2))
    elif getattr(args, "tabs", False):          # the form the VLC extension reads
        for d in devices:
            print("\t".join([d["name"], "paired" if d["paired"] else "unpaired", "last" if d["id"] == last else "-"]))
    else:
        if not devices:
            print("No TVs found.")
        width = max((len(d["name"]) for d in devices), default=0)
        for d in devices:
            notes = [d["model"], "paired" if d["paired"] else "needs pairing"] + (["used last"] if d["id"] == last else [])
            print(f"{d['name']:<{width}}  {' · '.join(notes)}")
    return 0


def cmd_pair(args):
    core = start_core()
    device = find_device(core, args.tv)
    try:
        core.run(core.pair_begin(device["id"])).result(timeout=30)
    except Exception as err:  # noqa: BLE001
        fail(f"could not reach {device['name']}: {err}")
    try:
        code = input(f"Code shown on {device['name']}: ").strip()
    except (EOFError, KeyboardInterrupt):
        code = ""
    if not code:
        core.run(core.pair_cancel()).result(timeout=10)
        fail("pairing cancelled")
    try:
        core.run(core.pair_finish(code)).result(timeout=30)
    except Exception as err:  # noqa: BLE001
        fail(f"pairing failed: {err}")
    print(f"Paired with {device['name']}.")
    return 0


# ---- finding videos -------------------------------------------------------------

def find_on_page(core, url, wait):
    """Load the page in AerPlay's browser, unseen, and return the videos it finds, best first."""
    if problem := bundle.sandbox_problem():
        fail(problem)
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib
    from .app import AerPlayWindow

    found = []
    app = Adw.Application(application_id="io.github.crgklr.aerplay.Finder", flags=Gio.ApplicationFlags.NON_UNIQUE)
    plain_notify = core.notify
    core.notify = lambda fn, *a: GLib.idle_add(lambda: fn(*a) and False)

    def activate(_app):
        win = AerPlayWindow(app, core)          # built but never shown
        app.hold()
        win.go(url)
        state = {"count": 0, "since": time.monotonic(), "started": time.monotonic()}

        def check():
            now = time.monotonic()
            if len(win.media) != state["count"]:
                state["count"], state["since"] = len(win.media), now
            settled = win.media and now - state["since"] > 5      # nothing new for a while
            if settled or now - state["started"] > wait:
                found.extend(sorted(win.media.values(), key=win._rank, reverse=True))
                for media in found:
                    media.title = win.title_for(media)
                app.quit()
                return False
            return True
        GLib.timeout_add(500, check)

    app.connect("activate", activate)
    app.run([])
    core.notify = plain_notify
    return found


def resolve(core, target, wait):
    """Turn a file, a stream link or a page link into a list of playable videos."""
    path = os.path.abspath(os.path.expanduser(target[7:] if target.startswith("file://") else target))
    if "://" not in target or target.startswith("file://"):
        if target.startswith("file://"):
            from urllib.parse import unquote
            path = unquote(target[7:])
        if not os.path.isfile(path):
            fail(f"no such file: {target}")
        media = core.run(core.inspect(Media(url=path, source="local", title=os.path.basename(path)))).result(60)
        if not media:
            fail(f"{os.path.basename(path)} is not a video AerPlay can play")
        return [media]
    kind = classify_url(target) or ("file" if url_ext(target) == ".ts" else None)
    if kind:                                    # a link straight to a stream
        name = target.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        media = core.run(core.inspect(Media(url=target, kind=kind, title=name))).result(60)
        if not media:
            fail("that link did not answer with a playable video")
        return [media]
    print("Looking for videos on the page…", file=sys.stderr)
    known = core.run(core.extract(target)).result(90)
    if known:
        known = core.run(core.inspect(known)).result(60)
        if known:
            return [known]
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        fail("reading a web page needs a desktop session (the page is loaded in AerPlay's browser)")
    return find_on_page(core, target, wait)


def cmd_find(args):
    core = start_core()
    videos = resolve(core, args.target, args.wait)
    if args.json:
        print(json.dumps([{"n": i, "title": m.title, "kind": m.kind, "height": m.height, "live": m.live,
                           "duration": m.duration, "url": m.url, "needs_conversion": m.convert, "scrambled": m.scrambled,
                           "referer": m.headers.get("Referer", "")} for i, m in enumerate(videos, 1)], indent=2))
    elif not videos:
        print("No videos found.")
    else:
        for i, m in enumerate(videos, 1):
            print(f"{i}. {m.title or m.host}\n   {m.describe()}" + (" · Scrambled" if m.scrambled else ""))
    core.shutdown()
    return 0 if videos else 1


# ---- play -------------------------------------------------------------------------

class Keys:
    """Single key presses from the terminal, without waiting for Enter."""

    def __init__(self):
        self.fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        self.saved = None

    def __enter__(self):
        if self.fd is not None:
            import termios
            import tty
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *_):
        if self.saved:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def read(self, timeout):
        if self.fd is None:
            time.sleep(timeout)
            return ""
        if not select.select([self.fd], [], [], timeout)[0]:
            return ""
        key = os.read(self.fd, 8).decode(errors="ignore")
        return {"\x1b[D": "left", "\x1b[C": "right", " ": "space"}.get(key, key)


def cmd_play(args):
    core = start_core()
    device = find_device(core, args.device)
    if not device["paired"]:
        fail(f"{device['name']} is not paired yet. Run: aerplay pair {device['name']!r}")
    videos = resolve(core, args.target, args.wait)
    if not videos:
        fail("no videos found on that page")
    if args.pick and not 1 <= args.pick <= len(videos):
        fail(f"--pick {args.pick}: the page has {len(videos)} video(s)")
    media = videos[(args.pick or 1) - 1]
    if media.scrambled:
        fail(str(Scrambled()))
    media.start = args.at
    title = media.title or media.host
    if media.convert:
        print("Converting for the TV…", file=sys.stderr)
    try:
        url = core.run(core.prepare(media, device["id"])).result(timeout=120)
    except Exception as err:  # noqa: BLE001
        fail(f"could not prepare the video: {err}")

    ended = threading.Event()
    outcome = {}

    def on_end(error):
        outcome["error"] = error
        ended.set()
    position = 0 if media.convert or media.live else media.start
    try:
        core.run(core.play(device["id"], url, on_end, position)).result(timeout=40)
    except Exception as err:  # noqa: BLE001
        core.shutdown()
        fail(f"could not play on {device['name']}: {err}")
    config = load_config()
    config["device"] = device["id"]
    save_config(config)

    awake = None
    try:                                        # the TV pulls the video through this computer
        awake = subprocess.Popen(["systemd-inhibit", "--what=sleep:idle", "--who=AerPlay",
                                  "--why=Playing video on the TV", "sleep", "infinity"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    print(f"Playing {title} on {device['name']}")
    interactive = sys.stdin.isatty()
    if interactive:
        print("space pause · left/right skip · q stop")
    offset = media.start if media.convert and not media.live else 0     # converted video begins at --at
    last = 0.0
    try:
        with Keys() as keys:
            while not ended.is_set():
                key = keys.read(1.0)
                if key in ("q", "\x03"):
                    break
                if key == "space":
                    core.run(core.play_pause())
                elif key in ("left", "right"):
                    core.run(core.seek(last + (-10 if key == "left" else 30)))
                status = core.run(core.status()).result(timeout=10)
                if status and interactive:
                    last = status["position"]
                    total = status["total"] or media.duration
                    state = "paused " if status["paused"] else "playing"
                    tail = f" / {clock(total + offset)}" if total and not media.live else ""
                    print(f"\r{state}  {clock(last + offset)}{tail}   ", end="", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        if interactive:
            print()
        core.shutdown()
        if awake:
            awake.terminate()
    if outcome.get("error"):
        fail(f"playback stopped: {outcome['error']}")
    return 0


def main(argv):
    if argv and argv[0] in ("-h", "--help", "help"):
        print(HELP, end="")
        return 0
    parser = argparse.ArgumentParser(prog="aerplay", add_help=False)
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("devices", add_help=False)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("pair", add_help=False)
    p.add_argument("tv")
    p = sub.add_parser("find", add_help=False)
    p.add_argument("target")
    p.add_argument("--wait", type=float, default=30)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("play", add_help=False)
    p.add_argument("target")
    p.add_argument("--device")
    p.add_argument("--at", type=parse_time, default=0.0)
    p.add_argument("--pick", type=int)
    p.add_argument("--wait", type=float, default=30)
    args = parser.parse_args(argv)
    return {"devices": cmd_devices, "pair": cmd_pair, "find": cmd_find, "play": cmd_play}[args.command](args)
