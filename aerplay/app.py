"""The AerPlay window."""
import json
import os
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, WebKit  # noqa: E402

try:
    gi.require_version("GioUnix", "2.0")
    from gi.repository.GioUnix import DesktopAppInfo  # noqa: E402
except (ImportError, ValueError):
    from gi.repository.Gio import DesktopAppInfo  # GLib before 2.80
from . import bundle, filters, vlc  # noqa: E402
from .core import (CACHE_DIR, CONFIG_DIR, DATA_DIR, USER_AGENT, Core, Media, Scrambled,  # noqa: E402
                   classify_mime, classify_url, site_of, url_ext)

APP_ID = "io.github.crgklr.aerplay"
CONFIG = os.path.join(CONFIG_DIR, "config.json")
HERE = os.path.dirname(os.path.abspath(__file__))

CSS = """
.found-panel { background: @window_bg_color; }
.unplayable .subtitle { color: @error_color; opacity: 1; }
.now-playing { background: @headerbar_bg_color; padding: 8px 14px; }
.now-playing .title { font-weight: 600; }
.vlc-offer { padding: 14px 16px; }
.shield { font-variant-numeric: tabular-nums; }
"""


def fmt_time(seconds):
    seconds = int(seconds or 0)
    h, m, s = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def load_config():
    try:
        with open(CONFIG) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(config):
    with open(CONFIG, "w") as fh:
        json.dump(config, fh)


REMOTE_APP = "io.github.crgklr.aeremote.desktop"


class AerPlayWindow(Adw.ApplicationWindow):
    def __init__(self, app, core):
        super().__init__(application=app, title="AerPlay", default_width=1180, default_height=820)
        self.core = core
        self.config = load_config()
        self.devices = []
        self.device = None            # the chosen device dict
        self.media = {}               # url -> Media shown in the list
        self.pending = set()          # urls being inspected or already rejected
        self.by_key = {}              # address without its query -> Media, to spot repeats
        self.hidden = set()           # variant playlists covered by a master
        self.frames = []              # addresses of the frames on this page, newest first
        self.inhibit_id = 0
        self.autocast = None          # {"device": name or None}: play the next video found, unasked
        self.popup_toast = 0.0        # when the last "blocked a new window" notice was shown
        self.rows = {}                # url -> row
        self.blocked = 0
        self.user_nav = False         # the next page load was asked for by the user
        self.site = ""
        self.extracted = ""
        self.generation = 0           # bumped on every new page; late results for old pages are dropped
        self.casting = None           # Media playing on the TV
        self.poll_id = 0
        self.seek_id = 0
        self.total = 0
        self.filters_ready = False
        self.building_filters = False
        self.waiting_url = None

        self._build_web()
        self._build_ui()
        self._load_filters()
        self.refresh_devices()

    # ---- web view ---------------------------------------------------------

    def _build_web(self):
        bundle.prepare_web()
        self.session = WebKit.NetworkSession.new(os.path.join(DATA_DIR, "web"), os.path.join(CACHE_DIR, "web"))
        self.session.get_cookie_manager().set_persistent_storage(
            os.path.join(DATA_DIR, "cookies.sqlite"), WebKit.CookiePersistentStorage.SQLITE)
        self.ucm = WebKit.UserContentManager()
        with open(os.path.join(HERE, "userscript.js")) as fh:
            self.ucm.add_script(WebKit.UserScript.new(
                fh.read(), WebKit.UserContentInjectedFrames.ALL_FRAMES,
                WebKit.UserScriptInjectionTime.START, None, None))
        self.ucm.register_script_message_handler("aerplay", None)
        self.ucm.connect("script-message-received::aerplay", self.on_script_message)

        self.session.set_itp_enabled(True)       # cross-site tracking protection
        self.session.connect("download-started", self.on_download)
        settings = WebKit.Settings(
            user_agent=USER_AGENT, javascript_can_open_windows_automatically=False,
            enable_developer_extras=False,
            # Players may start by themselves: that is what makes the stream show up to be found.
            # The page is kept silent; the picture and sound that matter are on the TV.
            media_playback_requires_user_gesture=False,
            # A page shown here only has to show a video. Everything else stays off.
            enable_webrtc=False, enable_media_stream=False, enable_dns_prefetching=False,
            javascript_can_access_clipboard=False,
            allow_modal_dialogs=False, allow_top_navigation_to_data_urls=False,
            enable_offline_web_application_cache=False, allow_file_access_from_file_urls=False,
            allow_universal_access_from_file_urls=False)
        self.web = WebKit.WebView(network_session=self.session, user_content_manager=self.ucm, settings=settings)
        self.web.set_vexpand(True)
        self.web.set_is_muted(True)
        self.web.connect("resource-load-started", self.on_resource)
        self.web.connect("decide-policy", self.on_decide_policy)
        self.web.connect("create", self.on_create)
        self.web.connect("permission-request", lambda _v, req: (req.deny(), True)[1])
        self.web.connect("script-dialog", self.on_script_dialog)
        self.web.connect("load-changed", self.on_load_changed)
        self.web.connect("notify::estimated-load-progress", self.on_progress)
        self.web.connect("notify::is-loading", self.on_progress)
        self.web.connect("notify::uri", self.on_uri_changed)
        self.web.connect("notify::title", lambda *_: self.refresh_titles())

    def _load_filters(self):
        self.store = WebKit.UserContentFilterStore.new(os.path.join(CACHE_DIR, "filters"))
        stamp = self.config.get("filters", {})
        fresh = (stamp.get("version") == filters.VERSION and stamp.get("count")
                 and time.time() - stamp.get("built", 0) < filters.MAX_AGE)
        if not stamp.get("count") or stamp.get("version") != filters.VERSION:
            self._build_filters()
            return
        self._add_stored(0, stamp["count"])
        if not fresh:   # block with last week's lists now, swap in new ones when they arrive
            self._build_filters()

    def _build_filters(self):
        if not self.building_filters:
            self.building_filters = True
            self.core.run(self.core.build_filters(), self.on_filters_built)

    def _add_stored(self, index, count):
        if index >= count:
            self._filters_done()
            return

        def loaded(store, result):
            try:
                self.ucm.add_filter(store.load_finish(result))
            except GLib.Error:      # the cache was emptied, or the settings came without it
                self._build_filters()
                return
            self._add_stored(index + 1, count)
        self.store.load(f"aerplay-{index}", None, loaded)

    def on_filters_built(self, chunks, error):
        self.building_filters = False
        if error or not chunks:
            if not self.filters_ready:
                self.toast("Ad-block lists could not be downloaded. Ads are not being blocked.")
                self._filters_done()
            return
        compiled = []

        def save(index):
            if index >= len(chunks):
                self.ucm.remove_all_filters()
                for f in compiled:
                    self.ucm.add_filter(f)
                self.config["filters"] = {"version": filters.VERSION, "count": len(compiled), "built": time.time()}
                save_config(self.config)
                self._filters_done()
                return

            def saved(store, result):
                try:
                    compiled.append(store.save_finish(result))
                except GLib.Error as err:
                    print(f"aerplay: filter {index} did not compile: {err.message}")
                save(index + 1)
            self.store.save(f"aerplay-{len(compiled)}", GLib.Bytes.new(chunks[index].encode()), None, saved)
        save(0)

    def _filters_done(self):
        self.filters_ready = True
        if self.waiting_url:
            url, self.waiting_url = self.waiting_url, None
            self.go(url)

    # ---- layout -----------------------------------------------------------

    @staticmethod
    def _remote_app():
        try:
            return DesktopAppInfo.new(REMOTE_APP)
        except TypeError:  # PyGObject's way of saying it is not installed
            return None

    def look_for_remote(self):
        self.remote_button.set_visible(self._remote_app() is not None)

    def open_remote(self):
        try:
            context = self.get_display().get_app_launch_context()
            bundle.restore_environment(context)
            self._remote_app().launch([], context)
        except (AttributeError, GLib.Error):  # removed or broken since the button was shown
            self.toast("The remote could not be opened.")

    def _build_ui(self):
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        header = Adw.HeaderBar()
        self.back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back", sensitive=False)
        self.back.connect("clicked", self.on_back)
        self.reload = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Reload", sensitive=False)
        self.reload.connect("clicked", lambda _b: self.web.reload())
        open_button = Gtk.Button(icon_name="document-open-symbolic", tooltip_text="Open a video on this computer")
        open_button.connect("clicked", lambda _b: self.choose_file())
        header.pack_start(self.back)
        header.pack_start(self.reload)
        header.pack_start(open_button)

        self.entry = Gtk.Entry(placeholder_text="Paste a link to a video page, or open a file", hexpand=True,
                               input_purpose=Gtk.InputPurpose.URL)
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, "edit-paste-symbolic")
        self.entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY, "Paste and go")
        self.entry.connect("icon-press", lambda *_: self.paste_and_go())
        self.entry.connect("activate", lambda e: self.go(e.get_text()))
        clamp = Adw.Clamp(maximum_size=760, child=self.entry, hexpand=True)
        header.set_title_widget(clamp)

        self.shield = Gtk.Box(spacing=4, tooltip_text="Popups and redirects blocked on this page", visible=False)
        self.shield.add_css_class("shield")
        self.shield.append(Gtk.Image(icon_name="security-high-symbolic"))
        self.shield_label = Gtk.Label(label="0")
        self.shield.append(self.shield_label)

        self.device_button = Gtk.MenuButton(tooltip_text="Choose where to play")
        self.device_label = Adw.ButtonContent(icon_name="video-display-symbolic", label="Choose TV")
        self.device_button.set_child(self.device_label)
        self.device_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.device_list.add_css_class("boxed-list")
        self.device_list.connect("row-activated", self.on_device_chosen)
        rescan = Gtk.Button(label="Look Again")
        rescan.connect("clicked", lambda _b: self.refresh_devices())
        pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=10, margin_bottom=10,
                          margin_start=10, margin_end=10, width_request=300)
        pop_box.append(self.device_list)
        pop_box.append(rescan)
        self.device_popover = Gtk.Popover(child=pop_box)
        self.device_button.set_popover(self.device_popover)
        # AeRemote, if it is installed. The button follows it being added or removed.
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tv-remote-symbolic.svg")
        self.remote_button = Gtk.Button(child=Gtk.Image.new_from_gicon(Gio.FileIcon.new(Gio.File.new_for_path(icon))),
                                        tooltip_text="Open the Apple TV remote", visible=False)
        self.remote_button.connect("clicked", lambda _b: self.open_remote())
        self._apps_monitor = Gio.AppInfoMonitor.get()
        self._apps_monitor.connect("changed", lambda *_: self.look_for_remote())
        self.look_for_remote()

        header.pack_end(self.device_button)
        header.pack_end(self.remote_button)
        header.pack_end(self.shield)

        self.progress = Gtk.ProgressBar(visible=False)
        self.progress.add_css_class("osd")

        status = Adw.StatusPage(
            icon_name="video-display-symbolic", title="Paste a Video Link",
            description="AerPlay opens the page with ads and popups blocked, finds the video, "
                        "and plays it on your Apple TV. Or drop a video file here.")
        paste = Gtk.Button(label="Paste from Clipboard", halign=Gtk.Align.CENTER)
        paste.add_css_class("pill")
        paste.add_css_class("suggested-action")
        paste.connect("clicked", lambda _b: self.paste_and_go())
        status.set_child(paste)
        self.stack = Gtk.Stack(vexpand=True)
        start = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        status.set_vexpand(True)
        start.append(status)
        start.append(self._build_vlc_offer())
        self.stack.add_named(start, "empty")
        overlay = Gtk.Overlay(child=self.web)
        self.progress.set_valign(Gtk.Align.START)
        overlay.add_overlay(self.progress)
        self.stack.add_named(overlay, "web")

        # Videos found on the page.
        self.found_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.found_list.add_css_class("boxed-list")
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                      max_content_height=210, child=self.found_list)
        found_clamp = Adw.Clamp(maximum_size=900, child=scroller, margin_top=10, margin_bottom=10,
                                margin_start=12, margin_end=12)
        found_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        found_box.add_css_class("found-panel")
        found_box.append(Gtk.Separator())
        found_box.append(found_clamp)
        self.found_revealer = Gtk.Revealer(child=found_box, transition_type=Gtk.RevealerTransitionType.SLIDE_UP)

        # What the TV is playing.
        bar = Gtk.Box(spacing=10)
        bar.add_css_class("now-playing")
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, width_request=220)
        self.np_title = Gtk.Label(xalign=0, ellipsize=3, max_width_chars=34)
        self.np_title.add_css_class("title")
        self.np_sub = Gtk.Label(xalign=0, ellipsize=3)
        self.np_sub.add_css_class("dim-label")
        self.np_sub.add_css_class("caption")
        labels.append(self.np_title)
        labels.append(self.np_sub)
        bar.append(labels)
        self.np_back = self._flat("media-seek-backward-symbolic", "Back 10 seconds", lambda _b: self.skip(-10))
        self.np_toggle = self._flat("media-playback-pause-symbolic", "Play or pause",
                                    lambda _b: self.core.run(self.core.play_pause()))
        self.np_fwd = self._flat("media-seek-forward-symbolic", "Forward 30 seconds", lambda _b: self.skip(30))
        for b in (self.np_back, self.np_toggle, self.np_fwd):
            bar.append(b)
        self.np_pos = Gtk.Label(label="0:00")
        self.np_pos.add_css_class("numeric")
        self.np_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, draw_value=False)
        self.np_scale.set_range(0, 1)
        self.np_scale.connect("change-value", self.on_scrub)
        self.np_total = Gtk.Label(label="0:00")
        self.np_total.add_css_class("numeric")
        bar.append(self.np_pos)
        bar.append(self.np_scale)
        bar.append(self.np_total)
        stop = Gtk.Button(label="Stop", valign=Gtk.Align.CENTER)
        stop.add_css_class("destructive-action")
        stop.connect("clicked", lambda _b: self.stop_casting())
        bar.append(stop)
        np_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        np_box.append(Gtk.Separator())
        np_box.append(bar)
        self.np_revealer = Gtk.Revealer(child=np_box, transition_type=Gtk.RevealerTransitionType.SLIDE_UP)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self.stack)
        body.append(self.found_revealer)
        body.append(self.np_revealer)
        self.toasts = Adw.ToastOverlay(child=body)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)

        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("<Control>l"),
                                           Gtk.CallbackAction.new(lambda *_: self.entry.grab_focus() or True)))
        self.add_controller(keys)
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self.on_drop)
        self.add_controller(drop)
        self.connect("close-request", self.on_close)

    # ---- VLC --------------------------------------------------------------

    def _build_vlc_offer(self):
        """A card on the start page that offers to add AerPlay to VLC. Nothing is added unasked."""
        try:
            vlc.refresh()
        except OSError as err:
            print(f"aerplay: the VLC extension could not be updated: {err}")
        themed = Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).has_icon("vlc")
        icon = Gtk.Image(icon_name="vlc" if themed else "video-x-generic-symbolic", pixel_size=40)
        self.vlc_title = Gtk.Label(label="AerPlay works in VLC, too!", xalign=0, wrap=True)
        self.vlc_title.add_css_class("heading")
        self.vlc_text = Gtk.Label(label="Add it with one click, and send videos from VLC straight to your Apple TV.",
                                  xalign=0, wrap=True)
        self.vlc_text.add_css_class("dim-label")
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        labels.append(self.vlc_title)
        labels.append(self.vlc_text)
        self.vlc_button = Gtk.Button(label="Add to VLC", valign=Gtk.Align.CENTER)
        self.vlc_button.connect("clicked", lambda _b: self.add_to_vlc())
        self.vlc_close = self._flat("window-close-symbolic", "No thanks", lambda _b: self.end_vlc_offer())
        self.vlc_close.add_css_class("circular")
        card = Gtk.Box(spacing=14)
        card.add_css_class("card")
        card.add_css_class("vlc-offer")
        for part in (icon, labels, self.vlc_button, self.vlc_close):
            card.append(part)
        self.vlc_offer = Adw.Clamp(maximum_size=640, child=card, margin_top=12, margin_bottom=24, margin_start=12,
                                   margin_end=12, visible=not self.config.get("vlc_offered") and vlc.can_add())
        return self.vlc_offer

    def add_to_vlc(self):
        if vlc.added():     # the button says Done by now
            self.end_vlc_offer()
            return
        try:
            vlc.add()
        except OSError as err:
            self.toast(f"AerPlay could not be added to VLC: {err.strerror}")
            return
        self.remember_vlc_offer()
        self.vlc_title.set_label("AerPlay is in VLC")
        self.vlc_text.set_label("In VLC, open the View menu and choose Play on Apple TV (AerPlay). "
                                "If VLC is open now, restart it first.")
        self.vlc_button.set_label("Done")
        self.vlc_close.set_visible(False)

    def end_vlc_offer(self):
        self.remember_vlc_offer()
        self.vlc_offer.set_visible(False)

    def remember_vlc_offer(self):
        """It is made once: whoever says no, or removes the extension later, is not asked again."""
        self.config["vlc_offered"] = True
        save_config(self.config)

    @staticmethod
    def _flat(icon, tip, handler):
        button = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
        button.add_css_class("flat")
        button.connect("clicked", handler)
        return button

    def toast(self, text, button=None, action=None):
        toast = Adw.Toast(title=text, timeout=6)
        if button:
            toast.set_button_label(button)
            toast.connect("button-clicked", lambda _t: action())
        self.toasts.add_toast(toast)

    # ---- navigation -------------------------------------------------------

    def paste_and_go(self):
        def got(clipboard, result):
            try:
                text = clipboard.read_text_finish(result)
            except GLib.Error:
                text = None
            if text and text.strip():
                self.go(text)
        self.get_clipboard().read_text_async(None, got)

    def send(self, target, device=None, start=0.0):
        """Another program (VLC) handed over a video: open it and play it on the named TV."""
        self.autocast = {"device": device}
        self.go(target, start)

    def try_autocast(self):
        """Play the handed-over video once both it and the list of TVs are known."""
        media = next((m for m in self.media.values() if not m.scrambled), None)
        if not self.autocast or not media or not self.devices:
            return
        wanted, self.autocast = self.autocast["device"], None
        if wanted:
            dev = next((d for d in self.devices if d["name"].lower() == wanted.lower()), None)
            if not dev:
                self.toast(f"No TV called {wanted} was found")
                return
            self.choose(dev)
        if not self.device:
            self.device_button.popup()
            return
        self.cast(media)

    def go(self, text, start=0.0):
        text = text.strip()
        path = os.path.expanduser(GLib.filename_from_uri(text)[0] if text.startswith("file://") else text)
        if path.startswith("/") and os.path.isfile(path):
            self.open_file(path, start)
            return
        url = text.split()[0] if text else ""
        if not url:
            return
        if "://" not in url:
            url = "https://" + url
        self.entry.set_text(url)
        # A link straight to a stream (.m3u8, .ts, .mp4 ...) has no page to open: list it right away.
        kind = classify_url(url) or ("file" if url_ext(url) == ".ts" else None)
        if kind:
            self.clear_found()
            name = GLib.uri_unescape_string(url.split("?")[0].rstrip("/").rsplit("/", 1)[-1], None)
            self.candidate(url, kind, title=name or "", start=start)
            return
        self.stack.set_visible_child_name("web")
        if not self.filters_ready:      # first run: wait for the ad blocker rather than load unprotected
            self.waiting_url = url
            self.progress.set_visible(True)
            self.progress.set_text("Preparing the ad blocker")
            self.progress.set_show_text(True)
            self.progress.pulse()
            return
        self.progress.set_show_text(False)
        self.user_nav = True
        self.web.load_uri(url)
        self.web.grab_focus()

    def open_file(self, path, start=0.0):
        """A video on this computer: list it, ready to play."""
        self.entry.set_text(path)
        self.clear_found()
        generation = self.generation
        media = Media(url=path, kind="file", source="local", title=os.path.basename(path), start=start)

        def inspected(found, _error):
            if found:
                self.on_inspected(generation, found)
            else:
                self.toast(f"{os.path.basename(path)} is not a video AerPlay can play")
        self.core.run(self.core.inspect(media), inspected)

    def choose_file(self):
        videos = Gtk.FileFilter(name="Videos")
        videos.add_mime_type("video/*")
        filters_model = Gio.ListStore.new(Gtk.FileFilter)
        filters_model.append(videos)
        dialog = Gtk.FileDialog(title="Open a Video", filters=filters_model)
        start = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS)
        if start:
            dialog.set_initial_folder(Gio.File.new_for_path(start))

        def chosen(dlg, result):
            try:
                self.open_file(dlg.open_finish(result).get_path())
            except GLib.Error:
                pass                    # cancelled
        dialog.open(self, None, chosen)

    def on_drop(self, _target, value, _x, _y):
        files = value.get_files()
        if files and files[0].get_path():
            self.open_file(files[0].get_path())
            return True
        return False

    def on_back(self, _button):
        self.user_nav = True
        self.web.go_back()

    def on_progress(self, *_):
        value = self.web.get_estimated_load_progress()
        self.progress.set_fraction(value)
        self.progress.set_visible(self.web.is_loading() and 0 < value < 1)

    def on_load_changed(self, web, event):
        uri = web.get_uri() or ""
        if event == WebKit.LoadEvent.COMMITTED:
            self.user_nav = False       # from here on, the page moving somewhere else is a redirect
            self.entry.set_text(uri)
            previous_site, self.site = self.site, site_of(uri)
            self.clear_found()
            if site_of(uri) != previous_site:
                self.blocked = 0
                self.shield.set_visible(False)
            self.extract(uri)
        elif event == WebKit.LoadEvent.FINISHED:
            self.user_nav = False
            self.extract(uri)
            self.back.set_sensitive(web.can_go_back())
            self.reload.set_sensitive(True)

    # ---- blocking ---------------------------------------------------------

    def count_block(self):
        self.blocked += 1
        self.shield_label.set_label(str(self.blocked))
        self.shield.set_visible(True)

    def on_download(self, _session, download):
        download.cancel()               # nothing a video page offers to save is wanted
        self.count_block()
        self.toast("Blocked a download")

    def on_create(self, _web, _action):
        self.count_block()
        return None

    def on_script_dialog(self, _web, dialog):
        if dialog.get_dialog_type() == WebKit.ScriptDialogType.BEFORE_UNLOAD_CONFIRM:
            dialog.confirm_set_confirmed(True)   # never let a page trap the window
        return True

    def on_decide_policy(self, web, decision, kind):
        if kind == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION:
            action = decision.get_navigation_action()
            uri = action.get_request().get_uri()
            clicked = action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
            if action.is_user_gesture() and (clicked or site_of(uri) == self.site):
                self.user_nav = True
                web.load_uri(uri)       # a link the user clicked that wanted a new tab: open it here
            else:
                self.count_block()
            decision.ignore()
            return True
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            scheme = uri.split(":", 1)[0].lower()
            if scheme not in ("http", "https", "about", "blob", "data", "javascript"):
                self.count_block()      # links that launch other apps, file:, and the like
                decision.ignore()
                return True
            return False
        if kind == WebKit.PolicyDecisionType.RESPONSE and not decision.is_mime_type_supported():
            self.count_block()          # would become a download
            decision.ignore()
            return True
        if kind == WebKit.PolicyDecisionType.RESPONSE and decision.is_main_frame_main_resource():
            uri = decision.get_request().get_uri()
            target = site_of(uri)
            if not self.user_nav and self.site and target != self.site:
                self.count_block()
                decision.ignore()

                def allow():
                    self.user_nav = True
                    self.web.load_uri(uri)
                self.toast(f"Blocked a redirect to {target}", "Go There", allow)
                return True
        return False

    # ---- finding videos ---------------------------------------------------

    def on_resource(self, _web, resource, request):
        uri = request.get_uri() or ""
        if not uri.startswith("http"):
            return
        kind = classify_url(uri)
        if kind:
            self.candidate(uri, kind)
        else:
            resource.connect("notify::response", self.on_response)

    def on_response(self, resource, _pspec):
        response = resource.get_response()
        if response:
            kind = classify_mime(response.get_mime_type(), resource.get_uri())
            if kind:
                self.candidate(resource.get_uri(), kind)

    def on_script_message(self, _ucm, value):
        try:
            msg = json.loads(value.to_string())
        except ValueError:
            return
        if msg.get("blocked"):
            self.count_block()
            return
        if msg.get("popup"):
            target = msg["popup"]
            now = time.monotonic()
            if target.startswith("http") and now - self.popup_toast > 4:
                self.popup_toast = now

                def follow():
                    self.user_nav = True
                    self.web.load_uri(target)
                self.toast(f"Blocked a new window to {site_of(target)}", "Open Here", follow)
            return
        if msg.get("open"):
            if site_of(msg["open"]) == self.site:
                self.user_nav = True
                self.web.load_uri(msg["open"])
            return
        if "url" not in msg:
            frame = msg.get("frame", "")
            if frame.startswith("http") and frame not in self.frames:
                self.frames.insert(0, frame)
            return
        kind = msg.get("kind") if msg.get("kind") in ("hls", "dash") else None
        self.candidate(msg.get("url", ""), kind or classify_url(msg.get("url", "")) or "file", msg.get("frame", ""))

    def candidate(self, url, kind, frame="", title="", start=0.0):
        if not url.startswith("http") or url in self.hidden:
            return
        # The same stream is requested over and over with fresh tokens or byte ranges.
        key = url.split("?")[0]
        if key in self.pending:
            known = self.by_key.get(key)
            if known and known.url != url and known is not self.casting:
                self.rekey(known, url)   # keep the newest address: old tokens expire
            return
        self.pending.add(key)
        page, generation = self.web.get_uri() or "", self.generation
        media = Media(url=url, kind=kind, page=page, title=title, start=start,
                      frames=([frame] if frame else []) + [f for f in self.frames if f != frame])

        def with_cookies(manager, result):
            try:
                cookies = manager.get_cookies_finish(result)
            except GLib.Error:
                cookies = []
            media.cookie = "; ".join(f"{c.get_name()}={c.get_value()}" for c in cookies)
            self.core.run(self.core.inspect(media), lambda m, e: self.on_inspected(generation, m))
        self.session.get_cookie_manager().get_cookies(url, None, with_cookies)

    def on_inspected(self, generation, media):
        if media and generation == self.generation:
            self.add_media(media)

    def rekey(self, media, url):
        """The stream's address changed (a fresh token). Same row, new address."""
        row = self.rows.pop(media.url, None)
        self.media.pop(media.url, None)
        media.url = url
        self.media[url] = media
        if row:
            self.rows[url] = row

    def extract(self, uri):
        """Ask whether this is a site AerPlay knows how to read directly."""
        if uri == self.extracted or not uri.startswith("http"):
            return
        self.extracted = uri
        self.core.run(self.core.extract(uri), lambda m, e: self.on_extracted(uri, m))

    def on_uri_changed(self, *_):
        # Sites that swap videos without loading a new page (YouTube) still change the address.
        if not self.web.is_loading():
            self.extract(self.web.get_uri() or "")

    def on_extracted(self, uri, media):
        if not media or uri != self.extracted:
            return
        for url in [u for u, m in self.media.items() if m.source == "site"]:
            self.remove_media(url)
        generation = self.generation
        self.core.run(self.core.inspect(media), lambda m, e: self.on_inspected(generation, m))

    def add_media(self, media):
        if media.url in self.media or media.url in self.hidden:
            return
        for child in media.children:
            self.hidden.add(child)
            self.remove_media(child)
        self.media[media.url] = media
        self.by_key[media.url.split("?")[0]] = media
        row = Adw.ActionRow(title=GLib.markup_escape_text(self.title_for(media)),
                            subtitle=GLib.markup_escape_text(media.describe()), title_lines=1, subtitle_lines=1)
        row.add_prefix(Gtk.Image(icon_name="video-x-generic-symbolic"))
        button = Gtk.Button(valign=Gtk.Align.CENTER)
        if media.scrambled:
            row.set_subtitle("The site scrambles this stream, so the TV cannot play it. Try another one.")
            row.set_subtitle_lines(2)
            row.add_css_class("unplayable")
        else:
            button.add_css_class("suggested-action")
        button.connect("clicked", lambda _b: self.cast(media))
        row.add_suffix(button)
        row.button = button
        self.rows[media.url] = row
        # Playable first, then longest: the feature sits above trailers and clips.
        index = sum(1 for m in self.media.values() if m is not media and self._rank(m) >= self._rank(media))
        self.found_list.insert(row, index)
        self.refresh_buttons()
        self.found_revealer.set_reveal_child(True)
        self.try_autocast()

    @staticmethod
    def _rank(media):
        return (not media.scrambled, media.source == "site", media.live, media.duration, media.height)

    def title_for(self, media):
        return media.title or self.web.get_title() or media.host

    def refresh_titles(self):
        for url, row in self.rows.items():
            row.set_title(GLib.markup_escape_text(self.title_for(self.media[url])))

    def remove_media(self, url):
        row = self.rows.pop(url, None)
        if row:
            self.found_list.remove(row)
        self.media.pop(url, None)

    def clear_found(self):
        for url in list(self.rows):
            self.remove_media(url)
        self.pending.clear()
        self.by_key.clear()
        self.hidden.clear()
        self.frames.clear()
        self.generation += 1
        self.found_revealer.set_reveal_child(False)

    def refresh_buttons(self):
        label = f"Play on {self.device['name']}" if self.device else "Play on TV"
        for url, row in self.rows.items():
            scrambled = self.media[url].scrambled
            row.button.set_label("Can't Stream This" if scrambled else label)
            row.button.set_sensitive(not scrambled)

    # ---- devices ----------------------------------------------------------

    def refresh_devices(self):
        self.core.run(self.core.scan(), self.on_scanned)

    def on_scanned(self, devices, error):
        self.devices = devices or []
        self.device_list.remove_all()
        for dev in self.devices:
            row = Adw.ActionRow(title=GLib.markup_escape_text(dev["name"]), activatable=True,
                                subtitle=dev["model"] if dev["paired"] else f"{dev['model']} · needs pairing")
            row.device = dev
            if self.device and dev["id"] == self.device["id"]:
                row.add_suffix(Gtk.Image(icon_name="object-select-symbolic"))
            self.device_list.append(row)
        if not self.devices:
            self.device_list.append(Adw.ActionRow(title="No AirPlay devices found"))
        chosen = self.device["id"] if self.device else self.config.get("device")
        self.device = next((d for d in self.devices if d["id"] == chosen), None)
        self.device_label.set_label(self.device["name"] if self.device else "Choose TV")
        self.refresh_buttons()
        self.try_autocast()

    def on_device_chosen(self, _list, row):
        dev = getattr(row, "device", None)
        if not dev:
            return
        self.device_popover.popdown()
        self.choose(dev)
        if not dev["paired"]:
            self.pair(dev)

    def choose(self, dev):
        self.device = dev
        self.config["device"] = dev["id"]
        save_config(self.config)
        self.on_scanned(self.devices, None)

    def pair(self, dev, then=None):
        """Show the code prompt; call then() once the TV accepts it."""
        def begun(_r, error):
            if error:
                self.toast(f"Could not reach {dev['name']}: {error}")
                return
            dialog = Adw.AlertDialog(heading=f"Pair with {dev['name']}",
                                     body="Enter the code shown on the TV. You only do this once.")
            pin = Gtk.Entry(input_purpose=Gtk.InputPurpose.DIGITS, max_length=8, activates_default=True,
                            halign=Gtk.Align.CENTER, width_chars=8, xalign=0.5)
            dialog.set_extra_child(pin)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("pair", "Pair")
            dialog.set_response_appearance("pair", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("pair")
            dialog.set_close_response("cancel")

            def answered(_d, response):
                if response != "pair" or not pin.get_text().strip():
                    self.core.run(self.core.pair_cancel())
                    return

                def finished(_r, err):
                    if err:
                        self.toast(f"Pairing failed: {err}", "Try Again", lambda: self.pair(dev, then))
                        return
                    dev["paired"] = True
                    self.on_scanned(self.devices, None)
                    self.toast(f"Paired with {dev['name']}")
                    if then:
                        then()
                self.core.run(self.core.pair_finish(pin.get_text().strip()), finished)
            dialog.connect("response", answered)
            dialog.present(self)
            pin.grab_focus()
        self.core.run(self.core.pair_begin(dev["id"]), begun)

    # ---- playing on the TV ------------------------------------------------

    def cast(self, media):
        dev = self.device
        if not dev:
            self.device_button.popup()
            return
        if not dev["paired"]:
            self.pair(dev, lambda: self.cast(media))
            return
        row = self.rows.get(media.url)
        if row:
            row.button.set_sensitive(False)
            row.button.set_label("Converting…" if media.convert else "Starting…")
        media.title = self.title_for(media)

        def failed(error):
            self.refresh_buttons()
            self.toast(f"Could not play on {dev['name']}: {error}")

        def prepared(url, error):
            if error:
                failed(error)
                return
            # A converted video already begins at the handed-over point; a direct one is told to seek.
            position = 0 if media.convert or media.live else media.start
            self.core.run(self.core.play(dev["id"], url, self.on_cast_ended, position),
                          lambda _r, err: failed(err) if err else self.on_cast_started(media, dev))
        self.core.run(self.core.prepare(media, dev["id"]), prepared)

    def on_cast_started(self, media, dev):
        self.casting = media
        self.refresh_buttons()
        # Hand playback over: stop the copy in the page.
        self.web.evaluate_javascript("window.postMessage('__aerplay_pause__', '*')", -1, None, None, None, None)
        if not self.inhibit_id:         # the TV pulls the video through this laptop: stay awake
            self.inhibit_id = self.get_application().inhibit(
                self, Gtk.ApplicationInhibitFlags.SUSPEND | Gtk.ApplicationInhibitFlags.IDLE,
                "Playing video on the TV")
        self.np_title.set_label(media.title)
        self.np_sub.set_label(f"Starting on {dev['name']}…")
        self.casting_on = dev["name"]
        for part in (self.np_scale, self.np_total, self.np_back, self.np_fwd):
            part.set_visible(not media.live)
        self.total = 0
        self.np_scale.set_range(0, 1)
        self.np_scale.set_value(0)
        self.np_pos.set_label("Live" if media.live else "0:00")
        self.np_total.set_label(fmt_time(media.duration) if media.duration else "")
        self.np_revealer.set_reveal_child(True)
        if not self.poll_id:
            self.poll_id = GLib.timeout_add_seconds(1, self.poll)

    def poll(self):
        if not self.casting:
            self.poll_id = 0
            return False
        self.core.run(self.core.status(), self.on_status)
        return True

    def on_status(self, status, _error):
        if not status or not self.casting or self.seek_id:
            return
        if status["started"]:
            self.np_sub.set_label(f"Playing on {self.casting_on}")
        self.np_toggle.set_icon_name(
            "media-playback-start-symbolic" if status["paused"] else "media-playback-pause-symbolic")
        if self.casting.live:           # no beginning or end to show a place in
            return
        total = status["total"] or self.casting.duration
        if total and total != self.total:
            self.total = total
            self.np_scale.set_range(0, total)
            self.np_total.set_label(fmt_time(total))
        self.np_scale.set_value(status["position"])
        self.np_pos.set_label(fmt_time(status["position"]))

    def on_scrub(self, _scale, _scroll, value):
        value = max(0, min(value, self.total or 0))
        self.np_pos.set_label(fmt_time(value))
        if self.seek_id:
            GLib.source_remove(self.seek_id)

        def send():
            self.seek_id = 0
            self.core.run(self.core.seek(value))
            return False
        self.seek_id = GLib.timeout_add(350, send)
        return False

    def skip(self, delta):
        self.core.run(self.core.seek(self.np_scale.get_value() + delta))

    def on_cast_ended(self, error):
        if isinstance(error, Scrambled):
            self.say_scrambled()
        elif error:
            self.toast(f"Playback stopped: {error}")
        self.casting = None
        if self.inhibit_id:
            self.get_application().uninhibit(self.inhibit_id)
            self.inhibit_id = 0
        self.np_revealer.set_reveal_child(False)

    def say_scrambled(self):
        dialog = Adw.AlertDialog(
            heading="This Video Cannot Play on the TV",
            body="The site scrambles this video, so only its own page can play it.\n\n"
                 "If the page offers another stream, try that one.")
        dialog.add_response("ok", "OK")
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        dialog.present(self)

    def stop_casting(self):
        self.core.run(self.core.stop())
        self.on_cast_ended(None)

    def on_close(self, _window):
        self.core.shutdown()
        return False


class NoSandboxWindow(Adw.ApplicationWindow):
    """Shown instead of AerPlay's window where web pages could not be kept in their sandbox."""

    def __init__(self, app, problem):
        super().__init__(application=app, title="AerPlay", default_width=620, default_height=460)
        page = Adw.StatusPage(icon_name="security-low-symbolic", title="AerPlay Cannot Open Web Pages Here",
                              description=GLib.markup_escape_text(problem))
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)


class AerPlayApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.core = None

    def window(self):
        win = self.get_active_window()
        if not win:
            bundle.add_icons(Gdk.Display.get_default())
            if problem := bundle.sandbox_problem():
                win = NoSandboxWindow(self, problem)
        if not win:
            self.core = Core(lambda fn, *args: GLib.idle_add(lambda: fn(*args) and False))
            self.core.start()
            win = AerPlayWindow(self, self.core)
        win.present()
        return win

    def do_activate(self):
        self.window()

    def do_command_line(self, command_line):
        """aerplay [--cast [--device NAME] [--at SECONDS]] [FILE or LINK]"""
        args = command_line.get_arguments()[1:]
        cast, device, start, target = False, None, 0.0, None
        while args:
            arg = args.pop(0)
            if arg == "--cast":
                cast = True
            elif arg == "--device" and args:
                device = args.pop(0)
            elif arg == "--at" and args:
                try:
                    start = max(0.0, float(args.pop(0)))
                except ValueError:
                    pass
            elif not arg.startswith("--"):
                target = arg
        win = self.window()
        if target and isinstance(win, AerPlayWindow):
            if "://" not in target and not target.startswith(("/", "~")):
                local = os.path.join(command_line.get_cwd() or "", target)
                if os.path.isfile(local):
                    target = local
            if cast:
                win.send(target, device, start)
            else:
                win.go(target, start)
        return 0
