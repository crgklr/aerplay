# AerPlay

Paste a link (or open a video file), and AerPlay opens the page with ads, popups, and redirects blocked, lists the
videos it finds, and plays the one you pick on an Apple TV over AirPlay.

![AerPlay with a video it found, ready to play on the TV](docs/screenshot.png)

Run it with `aerplay`, or from the app grid.

## Install

**A package** (Fedora 44, Debian 13, Ubuntu 26.04; 64-bit Intel or AMD): download it from the
[newest release](https://github.com/crgklr/aerplay/releases/latest), then in that folder

    sudo dnf install ./aerplay-*.fc44.x86_64.rpm            # Fedora
    sudo apt install ./aerplay_*debian13_amd64.deb          # Debian
    sudo apt install ./aerplay_*ubuntu26.04_amd64.deb       # Ubuntu

The Python libraries AerPlay needs (pyatv, yt-dlp and what they use) are inside the package, in
`/usr/lib/aerplay/vendor`; everything else comes from your system.

**The AppImage** runs on other 64-bit Intel or AMD systems too, and installs nothing. Download it from
the [newest release](https://github.com/crgklr/aerplay/releases/latest), then

    chmod +x AerPlay-*-x86_64.AppImage
    ./AerPlay-*-x86_64.AppImage

It takes the same commands as `aerplay` below. AppImage updaters (Gear Lever, AppImageUpdate) find
new versions by themselves and download only what changed.

**The tar.gz** has the same files in a folder. Run `aerplay` in it as it is, or `./install.sh` to put
AerPlay in `~/.local/share/aerplay`, the `aerplay` command in `~/.local/bin` and AerPlay in the app
grid. `./install.sh --uninstall` removes it.

These two bring their own GTK, WebKitGTK, GStreamer, Python and ffmpeg, all from Debian 13. From
your system they need:

- glibc 2.41 or newer (2025), and a desktop with a graphics driver and fonts. They are tried on
  Fedora 44, Debian 13, Ubuntu 26.04 and Arch.
- Permission to put web pages in a sandbox, which keeps a hostile page away from your files. AerPlay
  opens no pages without it, and says so. On Ubuntu this takes the `bubblewrap` package, which its
  desktop comes with. It does not work inside Docker, Flatpak or most other containers.
- For the AppImage, FUSE (`fusermount3`, in the package `fuse3`). Without it, start the AppImage with
  `--appimage-extract-and-run`, or use the tar.gz.

They do not get your system's security updates. Each AerPlay release has the newest from Debian, so
keep them up to date, or use a package where there is one.

**yt-dlp goes stale quickly**, because sites change. In a download it is as new as the download, and
does not update itself. Instead, a new AerPlay release is made automatically about a day after each
yt-dlp release. If a site that used to work stops working, update AerPlay first.

**From the source**, on any system with Python 3.11 or newer, GTK 4, libadwaita 1.5 or newer,
WebKitGTK 6.0, PyGObject and ffmpeg:

    git clone https://github.com/crgklr/aerplay.git
    cd aerplay
    ./install.sh

This puts the app in `~/.local/share/aerplay` with its own Python environment (pyatv and
yt-dlp from `requirements.txt`; it sees the system's GTK, libadwaita and WebKitGTK), the
`aerplay` command in `~/.local/bin`, and an app-grid entry that also opens video files. On
Fedora it installs any missing system packages (`python3-gobject`, `gobject-introspection`, `gtk4`, `libadwaita`,
`webkitgtk6.0`, and `ffmpeg-free` if no ffmpeg is present). Run it again to update; that also
updates yt-dlp.

On Fedora, RPM Fusion's ffmpeg plays more formats than `ffmpeg-free`. Reading YouTube also takes
Node.js, which the packages recommend; with the AppImage or tar.gz, install it yourself.

| Command | Does |
|---------|------|
| `./install.sh` | install or update |
| `./install.sh --dev` | the `aerplay` command runs the code in this folder, so edits apply at once |
| `./install.sh --no-deps` | skip system packages |
| `./install.sh --uninstall` | remove AerPlay, keep TV pairings and settings (`~/.config/aerplay`) |
| `./install.sh --purge` | remove AerPlay, its pairings, settings and cache |

If [AeRemote](https://github.com/crgklr/aeremote) is installed, a remote button beside the
TV picker opens it.

## Command line

`aerplay help` lists everything. In short:

    aerplay devices                          the TVs on the network
    aerplay pair "Living Room"               one-time pairing (the TV shows a code)
    aerplay find LINK                        the videos on a page, ads and popups blocked
    aerplay play FILE-or-LINK --device TV    play, with pause/skip/stop keys in the terminal

`play` takes a file, a direct stream link, or a page link, plus `--at`, `--pick` and `--wait`.
Reading a page loads it in AerPlay's browser without showing a window (`aerplay/cli.py`).

## VLC

The extension in [`vlc/`](vlc) adds **View > Play on Apple TV (AerPlay)** to VLC. Pick a TV and
the video VLC has open carries on there from the same moment. A TV that has never been paired
shows a code, which is typed into the same dialog.

AerPlay offers it on its start page when VLC is installed: press **Add to VLC**, and restart VLC if
it was open. Nothing is added unasked, the offer is made once, and AerPlay keeps an extension that
was added up to date. The same by hand, or to remove it with `--uninstall`:

    vlc/install.sh                          from this folder
    /usr/share/aerplay/vlc/install.sh       if AerPlay came as a package
    ~/.local/share/aerplay/app/usr/share/aerplay/vlc/install.sh     if it came as the tar.gz

(It does not find the AppImage.)

Either way, `aerplay.lua` goes to `~/.local/share/vlc/lua/extensions/`.

It needs VLC 3 from your distribution with its Lua plugin (Fedora: `vlc` and `vlc-plugin-lua`).
The Flatpak VLC cannot run AerPlay from inside its sandbox. VLC 3 extensions have no sliders or
timers, so the dialog is a picker and a pairing box; playback is controlled on the TV or in
AerPlay's window.

The extension drives the `aerplay` command, from `~/.local/bin` or `/usr/bin`:
`aerplay --list-devices`, `aerplay pair TV`, and `aerplay --cast --device TV --at SECONDS URI`,
which opens the window and plays unasked.

## How it works

- **Page**: an embedded WebKit view with everything a video page does not need switched off
  (WebRTC, camera/mic, clipboard, modal dialogs, downloads, links that launch other apps).
- **Blocking**: EasyList, AdGuard Base, uBlock filters, Peter Lowe, HaGeZi pop-up ads,
  URLhaus malware, the phishing filter, uBlock badware and resource-abuse lists, converted
  to WebKit content-blocker rules (`aerplay/filters.py`) and refreshed daily. New windows
  are refused, except a link the user really clicked, which opens in place. Cross-site
  redirects are stopped with a "Go There" override. `aerplay/userscript.js` locks
  `window.open`, service workers and notification prompts, ignores scripted link clicks,
  and removes the invisible sheet sites lay over a player to turn clicks into ads.
- **Finding video**: every network request and every `<video>` element in every frame is
  checked for HLS (`.m3u8`), DASH, and video files. Each frame reports its address, which
  is the Referer an embedded player's video host expects. Sites yt-dlp knows are read
  directly. A pasted link straight to an `.m3u8`, `.ts`, or `.mp4` skips the page. Playlists
  are also recognized by content, inside shadow-DOM players and blob workers. Players may
  autoplay (the page is muted) so streams show up without a click.
- **Local files**: the Open button, drag-and-drop, or `aerplay FILE`.
- **Playing** (`aerplay/core.py`): the Apple TV fetches the video from AerPlay, which
  fetches it from the site with the page's Referer and cookies. For HLS, the best variant
  is listed first so the TV starts at top quality; segments are downloaded ahead of the TV
  and retried, a failed playlist refresh is answered with the last good one, and segments
  disguised as images are unwrapped. MP4 downloads resume where they dropped. Anything the
  TV cannot play as is (`.ts` files, WebM, MKV, DASH, split audio/video) is repackaged to
  HLS by ffmpeg, re-encoding only when the codec demands it. Only the TV may fetch.
- **AirPlay**: pyatv hands the TV a URL and the TV's own player plays it, so nothing is
  re-encoded or mirrored. If the link to the TV drops, playback is restarted from the last
  position. The laptop is kept awake while a video plays. Each Apple TV asks for a
  one-time code the first time.

Services with copy protection (DRM), such as Netflix, do not work. Neither do sites that encrypt
their video for their own player alone; AerPlay says so next to a grayed-out Play button.

`tools/drive.py URL OUT.png [SECONDS] [--serve] [--net] [--dump JS] [--js JS]` loads a page
and prints what was found; it is how the app is tested off-screen (under `mutter --headless`).

## Building the packages

    scripts/package.sh fedora44             or debian13, ubuntu26.04; the package lands in dist/
    scripts/test-package.sh fedora44        installs it in a fresh container and tries it off-screen
    scripts/package.sh portable             the AppImage and the tar.gz
    scripts/test-package.sh arch appimage   tries one of them (or tar.gz) on a system, also arch

Both need podman. Pushing a tag that matches `VERSION` (`v0.1.0`) builds, tries and releases
everything. Add the release to `data/io.github.crgklr.aerplay.metainfo.xml` first.

## License

GPL-3.0-or-later; see [LICENSE](LICENSE). The libraries inside the packages keep their own
licenses, which are included. In the AppImage and the tar.gz, so do GTK, WebKitGTK, ffmpeg and the
rest: `usr/share/doc/aerplay/debian` has the license of each and, in `SOURCES.txt`, where to get its
exact source.

The message on the TV is made from works in the public domain (CC0), with thanks: Venus by the Musée
Saint-Raymond, Toulouse; Olympus Mytikas from Skala by Melkov and Hike395; Cumulus congestus over
Gåseberg 4 by W.carter; and a sky by Poly Haven.

AerPlay is not affiliated with or endorsed by Apple. Apple TV and AirPlay are trademarks of Apple
Inc., named here only to say what AerPlay works with.
