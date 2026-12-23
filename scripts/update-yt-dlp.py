#!/usr/bin/python3
"""Moves AerPlay to a new yt-dlp: the version in constraints.txt, plus AerPlay's own
version (VERSION and the metainfo), so that the result can be released.

  scripts/update-yt-dlp.py --check          print the version to move to, or nothing
  scripts/update-yt-dlp.py --apply VERSION  move to it

--check only offers a version that has been out for a day and was not withdrawn,
so a broken or tampered release has time to be caught before AerPlay ships it.
"""
import datetime
import json
import pathlib
import re
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONSTRAINTS = ROOT / "constraints.txt"
VERSION = ROOT / "VERSION"
METAINFO = ROOT / "data/io.github.aersuite.aerplay.metainfo.xml"
PIN = re.compile(r"^yt-dlp==(\S+)$", re.M)
MIN_AGE = datetime.timedelta(hours=24)


def order(version):
    return tuple(int(n) for n in version.split("."))


def newest(releases, now):
    """The newest stable version that is old enough and not withdrawn."""
    good = []
    for version, files in releases.items():
        if not re.fullmatch(r"\d+(\.\d+)+", version) or not files or any(f["yanked"] for f in files):
            continue
        out = max(datetime.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in files)
        if now - out >= MIN_AGE:
            good.append(version)
    return max(good, key=order, default=None)


def check():
    with urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=30) as reply:
        releases = json.load(reply)["releases"]
    have = PIN.search(CONSTRAINTS.read_text()).group(1)
    new = newest(releases, datetime.datetime.now(datetime.timezone.utc))
    if new and order(new) > order(have):
        print(new)


def apply(new):
    if not re.fullmatch(r"\d+(\.\d+)+", new):
        sys.exit(f"not a yt-dlp version: {new}")
    major, minor, patch = VERSION.read_text().strip().split(".")
    ours = f"{major}.{minor}.{int(patch) + 1}"
    today = datetime.datetime.now(datetime.timezone.utc).date()
    entry = (f'    <release version="{ours}" date="{today}">\n'
             f"      <description><p>Updates yt-dlp, which reads video sites, to {new}.</p></description>\n"
             f"    </release>\n")
    constraints, pins = PIN.subn(f"yt-dlp=={new}", CONSTRAINTS.read_text())
    metainfo, lists = re.subn(r"(<releases>\n)", lambda m: m.group(1) + entry, METAINFO.read_text())
    if pins != 1 or lists != 1:
        sys.exit("constraints.txt or the metainfo does not look as expected; nothing changed")
    CONSTRAINTS.write_text(constraints)
    METAINFO.write_text(metainfo)
    VERSION.write_text(ours + "\n")
    print(f"AerPlay {ours} with yt-dlp {new}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        check()
    elif len(sys.argv) == 3 and sys.argv[1] == "--apply":
        apply(sys.argv[2])
    else:
        sys.exit(__doc__)
