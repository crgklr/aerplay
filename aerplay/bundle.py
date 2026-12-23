"""The self-contained AerPlay (AppImage and tar.gz), which brings its own GTK, WebKit, GStreamer and ffmpeg.

scripts/gather.py puts those in usr/bundle. start() tells them where their files are; it is only
called by that build. In every other install ROOT stays None and nothing here does anything.
"""
import os
import subprocess

ROOT = None
SYSTEM_BWRAP = "/usr/bin/bwrap"
# Where distributions keep the certificates that web sites are checked against.
CERTIFICATES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem")
_before = {}                # the environment as it was, for programs of the system


def start(root):
    global ROOT
    ROOT = root
    files = f"{root}/usr/bundle"
    # GStreamer's list of plugins gets a folder of its own, because web pages' processes can write there.
    plugin_list = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                               "aerplay", "gstreamer", "registry.bin")
    os.makedirs(os.path.dirname(plugin_list), exist_ok=True)
    ours = {
        "PATH": f"{root}/usr/bin:{os.environ.get('PATH') or os.defpath}",
        "GI_TYPELIB_PATH": f"{files}/girepository-1.0",
        "GIO_MODULE_DIR": f"{files}/gio-modules",
        "GDK_PIXBUF_MODULE_FILE": f"{files}/pixbuf-loaders.cache",
        "GSETTINGS_SCHEMA_DIR": f"{root}/usr/share/glib-2.0/schemas",
        "GST_PLUGIN_SYSTEM_PATH": f"{files}/gstreamer-1.0",
        "GST_PLUGIN_SCANNER": f"{files}/gst-plugin-scanner",
        "GST_REGISTRY": plugin_list,
    }
    certificates = next(filter(os.path.exists, CERTIFICATES), None)
    if certificates:
        ours["SSL_CERT_FILE"] = os.environ.get("SSL_CERT_FILE") or certificates
    # A terminal inside a Snap app passes these on, and WebKit turns its sandbox off when it sees them.
    for name in ("SNAP", "SNAP_NAME", "SNAP_REVISION"):
        _before[name] = os.environ.pop(name, None)
    for name, value in ours.items():
        _before[name] = os.environ.get(name)
        os.environ[name] = value


def add_icons(display):
    """After the system's own icons, for those it does not have."""
    if ROOT:
        from gi.repository import Gtk
        Gtk.IconTheme.get_for_display(display).add_search_path(f"{ROOT}/usr/share/icons")


def restore_environment(context):
    """Have a Gio.AppLaunchContext start a program of the system without our settings."""
    for name, value in _before.items():
        if value is None:
            context.unsetenv(name)
        else:
            context.setenv(name, value)


def prepare_web():
    """Before the first web view: WebKit's helper programs are found from usr/, and may see their files."""
    if not ROOT:
        return
    from gi.repository import WebKit
    os.chdir(f"{ROOT}/usr")
    WebKit.WebContext.get_default().add_path_to_sandbox(f"{ROOT}/usr/bundle", True)


def sandbox_problem():
    """Why web pages cannot be shown safely on this system, or None.

    WebKit runs each page in a sandbox made by bwrap. If that does not work, WebKit crashes, or
    in a container goes on without one. AerPlay asks first, and shows no pages then.
    """
    if not ROOT:
        return None
    reason = "AerPlay shows web pages only inside a sandbox, which keeps them away from your files. "
    if os.path.exists("/.flatpak-info"):
        return reason + "That sandbox cannot be set up from inside a Flatpak app. Start AerPlay outside of it."
    try:
        done = subprocess.run([f"{ROOT}/usr/bundle/bwrap", "--unshare-all", "--ro-bind", "/", "/", "--proc", "/proc",
                               "--dev", "/dev", "true"], capture_output=True, text=True, timeout=20)
        if done.returncode == 0:
            return None
        detail = (done.stderr.strip().splitlines() or ["no reason given"])[-1]
    except (OSError, subprocess.TimeoutExpired) as err:
        detail = str(err)
    if os.path.exists(SYSTEM_BWRAP):
        fix = "This system does not allow it, because user namespaces are turned off or this is a container."
    else:
        fix = "This system does not allow it yet. Installing the package “bubblewrap” usually fixes that."
    return f"{reason}{fix} ({detail})"
