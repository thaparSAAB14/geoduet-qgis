"""Geoduet QGIS plugin entry point."""

from __future__ import annotations

from pathlib import Path

ICON = str(Path(__file__).resolve().with_name("icon.svg"))


def _read_version() -> str:
    """Read the plugin version from metadata.txt so it is defined in one place."""
    meta = Path(__file__).resolve().with_name("metadata.txt")
    try:
        for line in meta.read_text(encoding="utf-8").splitlines():
            if line.startswith("version="):
                return line.split("=", 1)[1].strip()
    except OSError:
        return "0.5.0"
    return "0.5.0"


__version__ = _read_version()


def classFactory(iface):  # noqa: N802 (QGIS requires this exact name)
    from .plugin import GeoduetPlugin

    return GeoduetPlugin(iface)
