# AerPlay

Paste a link (or open a video file), and AerPlay opens the page with ads, popups, and redirects blocked, lists the
videos it finds, and plays the one you pick on an Apple TV over AirPlay.

Run it with `aerplay`, or from the app grid.

## Install

    git clone https://github.com/aersuite/aerplay.git
    cd aerplay
    ./install.sh

The installer puts the app in `~/.local/share/aerplay` with its own Python environment
(pyatv and yt-dlp from `requirements.txt`; it sees the system's GTK, libadwaita and
WebKitGTK), the `aerplay` command in `~/.local/bin`, and an app-grid entry that also opens
video files. On Fedora it installs any missing system packages (`python3-gobject`, `gtk4`,
`libadwaita`, `webkitgtk6.0`, and `ffmpeg-free` if no ffmpeg is present; RPM Fusion's ffmpeg
plays more formats). Run it again to update; that also updates yt-dlp, which sites break often.

| Command | Does |
|---------|------|
| `./install.sh` | install or update |
| `./install.sh --dev` | the `aerplay` command runs the code in this folder, so edits apply at once |
| `./install.sh --no-deps` | skip system packages |
| `./install.sh --uninstall` | remove AerPlay, keep TV pairings and settings (`~/.config/aerplay`) |
| `./install.sh --purge` | remove AerPlay, its pairings, settings and cache |

If [AeRemote](https://github.com/aersuite/aeremote) is installed, a remote button beside the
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

The VLC extension (View > Play on Apple TV) lives in its own repository,
[aerplay-vlc](https://github.com/aersuite/aerplay-vlc). It drives the `aerplay` command:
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

DRM-protected services (Netflix and similar) do not work.

`tools/drive.py URL OUT.png [SECONDS] [--serve] [--net] [--dump JS] [--js JS]` loads a page
and prints what was found; it is how the app is tested off-screen (under `mutter --headless`).
