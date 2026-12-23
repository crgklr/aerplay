"""Development aid: open a page in AerPlay, report what it finds, save a picture of the window.

    python tools/drive.py URL OUT.png [SECONDS]
"""
import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

sys.path.insert(0, __file__.rsplit("/", 2)[0])
from aerplay.app import AerPlayApp  # noqa: E402

url, out = sys.argv[1], sys.argv[2]
wait = int(sys.argv[3]) if len(sys.argv) > 3 else 10
app = AerPlayApp()


def shoot():
    win = app.get_active_window()
    for m in win.media.values():
        print("FOUND", m.kind, m.describe(), "| convert" if m.convert else "| direct", "|", m.headers.get("Referer"))
    print("BLOCKED", win.blocked, "PAGE", win.web.get_uri())
    print("TITLE", win.web.get_title())
    print("FRAMES", win.frames[:8])
    paintable = Gtk.WidgetPaintable.new(win)
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, win.get_width(), win.get_height())
    node = snap.to_node()
    print("WINDOW", win.get_width(), win.get_height(), "mapped" if win.get_mapped() else "not mapped",
          "page shown" if win.stack.get_visible_child_name() == "web" else "start page", flush=True)
    if node:
        win.get_native().get_renderer().render_texture(node, None).save_to_png(out)
    if "--dump" in sys.argv:    # --dump CODE: print what CODE evaluates to in the page, then quit
        def dumped(web, result):
            try:
                print("DUMP", web.evaluate_javascript_finish(result).to_string(), flush=True)
            except GLib.Error as err:
                print("DUMP failed:", err.message, flush=True)
            win.close()
        win.web.evaluate_javascript(sys.argv[sys.argv.index("--dump") + 1], -1, None, None, None, dumped)
        return False
    if win.media and win.devices and "--serve" in sys.argv:
        media = max(win.media.values(), key=win._rank) if "--pick" not in sys.argv else \
            next(m for m in win.media.values() if sys.argv[sys.argv.index("--pick") + 1] in m.url)
        win.core.run(win.core.prepare(media, win.devices[0]["id"]),
                     lambda u, e: print("SERVE", u, e, flush=True))
        return False
    win.close()
    return False


def run_js():
    js = sys.argv[sys.argv.index("--js") + 1]
    app.get_active_window().web.evaluate_javascript(js, -1, None, None, None, None)
    return False


def log_net(_web, resource, request):
    def done(res, _p):
        r = res.get_response()
        if r:
            print("NET", r.get_status_code(), r.get_mime_type(), r.get_content_length(), res.get_uri()[:150], flush=True)
    resource.connect("notify::response", done)
    resource.connect("failed", lambda res, err: print("NETFAIL", err.message[:80], res.get_uri()[:120], flush=True))


def started(_app):
    if "--net" in sys.argv:     # --net: print every request the page makes
        app.get_active_window().web.connect("resource-load-started", log_net)
    app.get_active_window().go(url)
    if "--js" in sys.argv:      # --js CODE: run CODE in the page halfway through the wait
        GLib.timeout_add_seconds(wait // 2, run_js)
    GLib.timeout_add_seconds(wait, shoot)


def when_ready():
    if not app.get_active_window():
        return True
    started(app)
    return False


GLib.timeout_add(300, when_ready)   # the window appears once the command line is handled
app.run([])
