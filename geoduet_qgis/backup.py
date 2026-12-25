"""Automatic project backups stored per project under ~/.geoduet/backups/."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime
from pathlib import Path

from qgis.core import QgsFeature, QgsProject, QgsVectorLayer

BACKUP_DIR = Path.home() / ".geoduet" / "backups"
MAX_BACKUPS = 20
MAX_SCRATCH = 20_000       # features of temporary layers remembered with one copy
_SEQ = 0
_SCRATCH: dict[Path, dict[str, list]] = {}       # copy -> what its temporary layers held, for this session


def _chmod_owner(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        return


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chmod_owner(path, 0o700)


def project_backup_dir(project: QgsProject, backup_dir: Path | None = None) -> Path:
    """Folder holding saved copies for the given project."""
    root = Path(backup_dir) if backup_dir is not None else BACKUP_DIR
    file_name = (project.fileName() or "").strip()
    if not file_name:
        return root / "unsaved"
    resolved = Path(file_name).resolve()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved.stem).strip("_") or "project"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:10]
    return root / f"{slug[:40]}-{digest}"


def _scratch_layers(project: QgsProject) -> dict[str, QgsVectorLayer]:
    return {i: v for i, v in project.mapLayers().items() if isinstance(v, QgsVectorLayer) and v.providerType() == "memory"}


def _scratch(project: QgsProject, most: int | None = None) -> dict[str, list]:
    """What the temporary layers hold. A project file keeps such a layer, but not what is in it."""
    held = {}
    for key, layer in _scratch_layers(project).items():
        n = layer.dataProvider().featureCount()
        if most is None or n <= most:
            held[key] = list(layer.dataProvider().getFeatures())
            most = None if most is None else most - n
    return held


def _refill(layer: QgsVectorLayer, features: list) -> None:
    names = layer.fields().names()
    if features and features[0].fields().names() != names:       # a field was added or dropped since
        fitted = []
        for old in features:
            new, has = QgsFeature(layer.fields()), old.fields().names()
            new.setGeometry(old.geometry())
            for name in names:
                if name in has:
                    new[name] = old[name]
            fitted.append(new)
        features = fitted
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()


def unsaved_edits(project: QgsProject) -> str:
    """Name of a layer with edits that are not saved yet. Going back to a copy would lose them."""
    return next((v.name() for v in project.mapLayers().values() if isinstance(v, QgsVectorLayer) and v.isEditable() and v.isModified()), "")


def create_backup(project: QgsProject, reason: str = "change", backup_dir: Path | None = None,
                  keep: Path | None = None) -> Path | None:
    """Save a .qgz copy of the current project without changing its path or dirty state; None when that failed."""
    global _SEQ
    root = Path(backup_dir) if backup_dir is not None else BACKUP_DIR
    if root.parent.name == ".geoduet":
        _ensure_dir(root.parent)
    _ensure_dir(root)
    folder = project_backup_dir(project, root)
    _ensure_dir(folder)

    _SEQ = (_SEQ + 1) % 100
    tag = re.sub(r"[^A-Za-z0-9_-]+", "_", reason or "change").strip("_")[:32] or "change"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest = folder / f"{stamp}_{_SEQ:02d}_{tag}.qgz"

    old_file = project.fileName()
    was_dirty = project.isDirty()
    was_blocked = project.blockSignals(True)
    try:
        # QgsProject.write(path) rewrites relative data paths for dest and changes fileName;
        # blocking signals and restoring fileName/dirty keeps the open project undisturbed.
        ok = project.write(str(dest))
        project.setFileName(old_file)
        project.setDirty(was_dirty)
    finally:
        project.blockSignals(was_blocked)

    if not ok or not dest.is_file():
        dest.unlink(missing_ok=True)
        return None
    _chmod_owner(dest, 0o600)
    _SCRATCH[dest] = _scratch(project, MAX_SCRATCH)
    _prune(folder, MAX_BACKUPS, keep)
    return dest


def _prune(folder: Path, limit: int, keep: Path | None = None) -> None:
    files = sorted(folder.glob("*.qgz"), key=lambda p: p.name, reverse=True)
    for old in files[limit:]:
        try:
            if old != keep:
                _SCRATCH.pop(old, None)
                old.unlink()
        except OSError:
            continue


def list_backups(project: QgsProject, backup_dir: Path | None = None) -> list[Path]:
    """Saved copies for the given project, newest first."""
    folder = project_backup_dir(project, backup_dir)
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.qgz"), key=lambda p: p.name, reverse=True)


def backup_label(path: Path) -> str:
    """Plain-English label for a backup file in the restore picker."""
    m = re.match(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_\d+_\d+_(.+)$", path.stem)
    if not m:
        return path.stem
    y, mo, d, hh, mm, ss, tag = m.groups()
    action = tag.replace("_", " ").strip()
    return f"{y}-{mo}-{d} {hh}:{mm}:{ss} — before {action}"


def restore_backup(backup_path: Path, project: QgsProject, emptied: list | None = None) -> bool:
    """Load a saved copy back into QGIS while keeping the current project path.

    Temporary layers get back what they held then, or else what they hold now; the names of those
    with neither are added to `emptied`.
    """
    path = Path(backup_path)
    if not path.is_file():
        return False
    old_file = project.fileName()
    held = {**_scratch(project), **_SCRATCH.get(path, {})}
    if not project.read(str(path)):
        return False
    for key, layer in _scratch_layers(project).items():
        if key in held:
            _refill(layer, held[key])
        elif emptied is not None:
            emptied.append(layer.name())
    project.setFileName(old_file)
    project.setDirty(True)
    return True
