"""python3 -I .github/pack.py [tag] : geoduet_qgis-<version>.zip and notes.md (what is new in it), made from this folder.
With a tag, such as v1.0.6, that has to be the version in metadata.txt."""

import re
import sys
import zipfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
meta = (root / "geoduet_qgis/metadata.txt").read_text("utf-8")
version = re.search(r"(?m)^version=(\S+)$", meta)[1]
if sys.argv[1:] not in ([], [f"v{version}"]):
    sys.exit(f"The tag says {sys.argv[1]}, metadata.txt says {version}")
news = re.search(rf"(?ms)^(?:changelog=|\s+){re.escape(version)} - (.+?)(?=^\s+\d+\.\d+\.\d+ - |^\w+=|\Z)", meta)
if not news:
    sys.exit(f"The changelog in metadata.txt says nothing about {version}")
(root / "notes.md").write_text(" ".join(news[1].split()) + "\n", "utf-8")
out = root / f"geoduet_qgis-{version}.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for p in sorted((root / "geoduet_qgis").rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            z.writestr(zipfile.ZipInfo(p.relative_to(root).as_posix(), (2026, 1, 1, 0, 0, 0)), p.read_bytes(), zipfile.ZIP_DEFLATED)
print(out.name)
