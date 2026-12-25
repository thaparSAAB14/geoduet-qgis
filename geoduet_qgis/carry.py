"""Layers that ArcGIS Pro can't read are copied into a file geodatabase, so the whole map arrives there."""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET  # nosec B405
import zipfile
from pathlib import Path

from qgis.core import QgsProject, QgsVectorFileWriter, QgsVectorLayer, QgsWkbTypes

READS = {".shp", ".gdb", ".gpkg"}        # files that ArcGIS Pro opens as they are
MOST = 500_000                           # features of one layer; more would keep QGIS busy for minutes
ORIGIN = {"memory": "temporary layer", "virtual": "virtual layer", "ogr": "file", "delimitedtext": "text file"}
RESERVED = {"OBJECTID", "SHAPE", "SHAPE_LENGTH", "SHAPE_AREA"}
KEYWORDS = set("ADD ALTER AND BETWEEN BY COLUMN CREATE DELETE DROP EXISTS FOR FROM GROUP IN INSERT INTO IS LIKE NOT NULL OR ORDER "
               "SELECT SET TABLE UPDATE VALUES WHERE".split())
NAMES_IN = {"attr", "fieldName", "filter", "expression", "value"}       # XML attributes that hold a field name or a formula


def _foreign(layer) -> bool:
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        return False
    kind = QgsWkbTypes.geometryType(layer.wkbType())
    if kind not in (QgsWkbTypes.GeometryType.PointGeometry, QgsWkbTypes.GeometryType.LineGeometry,
                    QgsWkbTypes.GeometryType.PolygonGeometry):
        return False
    if layer.providerType() == "ogr":
        path = layer.source().split("|")[0]
        return Path(path).suffix.lower() not in READS or path.startswith("/vsi")
    return layer.providerType() != "arcgisfeatureserver"


def _safe(name: str, taken: set[str], most: int = 60) -> str:
    """A name a file geodatabase accepts and nobody has yet."""
    base = re.sub(r"\W", "_", name.strip())[:most] or "layer"
    if not base[0].isalpha():
        base = "T" + base if base[0] == "_" else "T_" + base
    if base.upper() in KEYWORDS | RESERVED:
        base += "_"
    out, n = base, 2
    while out.lower() in taken:
        out, n = f"{base}_{n}", n + 1
    taken.add(out.lower())
    return out


def _write(layer: QgsVectorLayer, gdb: Path, table: str, names: list[str]) -> str:
    """-> what went wrong, "" when all is well."""
    opt = QgsVectorFileWriter.SaveVectorOptions()
    opt.driverName, opt.layerName, opt.fileEncoding = "OpenFileGDB", table, "UTF-8"
    opt.layerOptions = ["TARGET_ARCGIS_VERSION=ARCGIS_PRO_3_2_OR_LATER"]
    opt.attributes, opt.attributesExportNames = list(range(len(names))), names
    opt.forceMulti = QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.GeometryType.PointGeometry
    if gdb.exists():
        opt.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
    done = QgsVectorFileWriter.writeAsVectorFormatV3(layer, str(gdb), QgsProject.instance().transformContext(), opt)
    ok = done[0] == QgsVectorFileWriter.WriterError.NoError
    return "" if ok else str(done[1])


def _renamed(text: str, new: dict[str, str]) -> str:
    """In one go, or a field that gets the old name of another field would be renamed twice."""
    return re.sub(r'"([^"]+)"', lambda m: f'"{new.get(m.group(1), m.group(1))}"', text)


def _rename(node: ET.Element, new: dict[str, str]) -> None:
    """Styles, labels and formulas of this layer ask for the new field names."""
    for el in node.iter():
        for key in NAMES_IN & el.attrib.keys():
            text = el.get(key)
            if key in ("attr", "fieldName") and text in new:
                el.set(key, new[text])
                continue
            el.set(key, _renamed(text, new))


def data_for_arcgis(copy: Path, gdb: Path) -> int:
    """Put the data of such layers of the open project into `gdb` and point `copy`, a saved .qgz of it, there. -> how many."""
    layers = {i: v for i, v in QgsProject.instance().mapLayers().items() if _foreign(v)}
    if not layers:
        return 0
    with zipfile.ZipFile(copy) as z:
        parts = {i.filename: z.read(i) for i in z.infolist()}
    main = next(n for n in parts if n.lower().endswith(".qgs"))
    # the copy that QGIS itself has just written
    root = ET.fromstring(parts[main])  # nosec B314
    nodes, taken, moved = {n.findtext("id"): n for n in root.iter("maplayer")}, set(), 0
    for key, layer in layers.items():
        node = nodes.get(key)
        if node is None or node.find("datasource") is None or node.find("provider") is None:
            continue
        table, used = _safe(layer.name(), taken), set()
        old = layer.fields().names()
        names = [_safe(n, used) for n in old]
        problem = f"it has more than {MOST:,} features" if layer.featureCount() > MOST else _write(layer, gdb, table, names)
        origin = ORIGIN.get(layer.providerType(), "database or web layer")
        if problem:
            node.set("geoduetNote", f"This is a {origin} that ArcGIS Pro can't open, and its data was not copied: {problem}. "
                                    "Export the layer to a file geodatabase in QGIS, then add it in ArcGIS Pro.")
            continue
        node.find("datasource").text = f"{gdb}|layername={table}"
        node.find("provider").text = "ogr"
        for extra in ("vectorjoins", "expressionfields"):       # their values are in the copy now
            for el in node.findall(extra):
                node.remove(el)
        changed = {a: b for a, b in zip(old, names) if a != b}
        _rename(node, changed)
        for atlas in root.iter("Atlas"):                       # a page for every feature of this layer
            if atlas.get("coverageLayer") == key:
                for name in {"pageNameExpression", "sortKey", "featureFilter"} & atlas.attrib.keys():
                    text = atlas.get(name)
                    atlas.set(name, changed.get(text) or _renamed(text, changed))
        note = f'This was a {origin} that ArcGIS Pro can\'t open. Its data was copied to "{gdb.name}".'
        if changed:
            some = ", ".join(f"{a} is now {b}" for a, b in list(changed.items())[:5])
            note += f" ArcGIS Pro doesn't allow some field names: {some}{' and more' if len(changed) > 5 else ''}."
        node.set("geoduetNote", note)
        moved += 1
    if any(n.get("geoduetNote") for n in nodes.values()):
        parts[main] = b"<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>\n" + ET.tostring(root, encoding="utf-8")
        part = copy.with_suffix(".part")
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in parts.items():
                z.writestr(name, data)
        os.replace(part, copy)
    return moved
