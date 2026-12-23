"""Collect the licenses of the bundled Python libraries: licenses.py VENDOR OUT"""
import re
import shutil
import sys
from importlib.metadata import distributions
from pathlib import Path

vendor, out = Path(sys.argv[1]), Path(sys.argv[2])
LICENSE = re.compile(r"(licen[cs]e|copying|notice|authors)", re.I)
missing = []
listing = []
for dist in sorted(distributions(path=[str(vendor)]), key=lambda d: d.metadata["Name"].lower()):
    name, meta = dist.metadata["Name"], dist.metadata
    stated = (meta.get("License") or "").strip()        # some put the whole license text here
    kind = meta.get("License-Expression") or (stated if 0 < len(stated) < 60 else "") or "; ".join(
        c.split(" :: ")[-1] for c in meta.get_all("Classifier", []) if c.startswith("License ::")) or "see its text"
    texts = [f for f in dist.files or [] if ".dist-info" in str(f) and LICENSE.search(f.name)]
    for text in texts:
        target = out / name / re.sub(r"^.*?\.dist-info/(licenses/)?", "", str(text)).replace("/", "_")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dist.locate_file(text), target)
    if not texts:
        missing.append(name)
    listing.append(f"{name} {dist.version}: {kind}" + ("" if texts else " (its package has no license text)"))
out.mkdir(parents=True, exist_ok=True)
(out / "LIST.txt").write_text("\n".join(listing) + "\n")
print("\n".join(listing))
if missing:
    print("No license text in:", ", ".join(missing))
