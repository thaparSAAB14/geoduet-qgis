"""What the ask bar and the suggestions need to know about the open project. Quick looks only: this runs in
the QGIS window, so big layers are looked at in part and remembered until they change."""

from __future__ import annotations

import math
import time
from collections import Counter
from pathlib import Path

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsMapLayer,
    QgsProject,
    QgsProviderRegistry,
    QgsRasterLayer,
    QgsRectangle,
    QgsUnitTypes,
    QgsVectorLayer,
)

LOOK_AT = 2000          # features per layer
SHAPES = 150            # shapes per layer that are checked for mistakes
LAYER_S, ALL_S = 0.25, 1.2
MAX_VALUES = 40
MAX_FIELDS = 120
_WEB = ("wms", "xyzvectortiles", "mbtilesvectortiles", "arcgismapserver", "vectortile")

_seen: dict[str, tuple] = {}


def forget(layer_id: str = "") -> None:
    """The layer changed, or with no id: another project was opened."""
    if layer_id:
        _seen.pop(layer_id, None)
    else:
        _seen.clear()


def _plain(value):
    if value is None or (hasattr(value, "isNull") and value.isNull()):
        return None
    if hasattr(value, "toString") and not isinstance(value, str):
        try:
            return value.toString("yyyy-MM-dd" if type(value).__name__ == "QDate" else "yyyy-MM-ddTHH:mm:ss")
        except TypeError:
            return value.toString()
    return value


def _kind(field, whole: bool) -> str:
    name = field.typeName().lower()
    code = int(getattr(field.type(), "value", field.type()))
    if code == 1 or name.startswith("bool"):
        return "bool"
    if field.isNumeric():
        return "whole" if whole or code in (2, 3, 4, 5) else "number"
    return {10: "text", 14: "date", 16: "date"}.get(code, "other")


def _text(value) -> str:
    return f"{value:.15g}" if isinstance(value, float) else str(value)


def _fields(layer: QgsVectorLayer, until: float) -> dict:
    """A first look at the values: how many different ones, how many empty, from and to, the most common."""
    fields = list(layer.fields())[:MAX_FIELDS]
    columns: list[Counter] = [Counter() for _ in fields]
    empty, rows, broken, shapes = [0] * len(fields), 0, 0, 0
    request = QgsFeatureRequest().setLimit(LOOK_AT)
    polygons = int(layer.geometryType()) == 2
    if not polygons:
        request.setFlags(QgsFeatureRequest.Flag.NoGeometry)
    for feature in layer.getFeatures(request):
        rows += 1
        for i, value in enumerate(feature.attributes()[:len(fields)]):
            value = _plain(value)
            if value is None or value == "" or isinstance(value, float) and not math.isfinite(value):
                empty[i] += 1
            elif isinstance(value, (str, int, float, bool)):
                columns[i][value[:120] if isinstance(value, str) else value] += 1
        if polygons and shapes < SHAPES and feature.hasGeometry():
            shapes += 1
            broken += not feature.geometry().isGeosValid()
        if rows % 50 == 0 and time.monotonic() > until:
            break
    out = []
    for i, (field, seen) in enumerate(zip(fields, columns)):
        numbers = [v for v in seen if isinstance(v, (int, float)) and not isinstance(v, bool)]
        kind = _kind(field, bool(numbers) and all(float(v).is_integer() for v in numbers))
        entry = {"name": field.name(), "alias": layer.attributeAlias(i), "type": kind, "distinct": len(seen), "empty": empty[i],
                 "values": [_text(v) for v, _ in seen.most_common(MAX_VALUES)]}
        if numbers and kind in ("whole", "number"):
            entry |= {"min": min(numbers), "max": max(numbers)}
        elif kind == "date" and seen:
            entry |= {"min": min(map(str, seen)), "max": max(map(str, seen))}
        out.append(entry)
    return {"fields": out, "looked_at": rows, "broken_shapes": broken}


def _file(layer: QgsMapLayer) -> str:
    if layer.providerType() in ("memory", *_WEB, "postgres", "WFS", "oapif", "mssql", "oracle"):
        return ""
    parts = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
    return str(parts.get("path") or "")


def _index(layer: QgsVectorLayer) -> str:
    found = layer.hasSpatialIndex()
    return {1: "missing", 2: "present"}.get(int(getattr(found, "value", found)), "unknown")


def _layer(node, layer: QgsMapLayer, until: float) -> dict:
    crs = layer.crs()
    metres = QgsUnitTypes.fromUnitToUnitFactor(crs.mapUnits(), QgsUnitTypes.DistanceUnit.DistanceMeters) if crs.isValid() else 0
    raster = isinstance(layer, QgsRasterLayer)
    info = {
        "id": layer.id(), "name": layer.name(), "kind": "vector" if isinstance(layer, QgsVectorLayer) else "raster" if raster else "other",
        "geometry": "none", "visible": node.isVisible(), "valid": layer.isValid(), "features": -1, "crs": crs.authid(),
        "unit_m": metres if crs.isValid() and not crs.isGeographic() and 0 < metres < 1e5 else None,
        "provider": layer.providerType(), "file": _file(layer),
        "in_group": node.parent() is not None and node.parent().parent() is not None,
        "background": layer.providerType() in _WEB or type(layer).__name__ == "QgsVectorTileLayer",
    }
    if not isinstance(layer, QgsVectorLayer):
        return info
    renderer = layer.renderer()
    info |= {"geometry": {0: "point", 1: "line", 2: "polygon"}.get(int(layer.geometryType()), "none"), "filter": layer.subsetString(),
             "features": layer.featureCount(), "style": renderer.type() if renderer else "", "labels": layer.labelsEnabled(),
             "field": renderer.classAttribute() if hasattr(renderer, "classAttribute") else ""}
    if not layer.isValid():
        return info | {"fields": []}
    key = (layer.source(), layer.subsetString(), info["features"], len(layer.fields()))
    if _seen.get(layer.id(), (None,))[0] != key:
        if time.monotonic() > until:                       # no time left: names and types only, the rest on the next look
            return info | {"looked_at": 0, "index": "unknown", "fields": [
                {"name": f.name(), "alias": layer.attributeAlias(i), "type": _kind(f, False)} for i, f in enumerate(layer.fields())][:MAX_FIELDS]}
        _seen[layer.id()] = (key, _fields(layer, min(until, time.monotonic() + LAYER_S)))
    return info | {"index": _index(layer)} | _seen[layer.id()][1]


def _middle(project: QgsProject) -> tuple[float, float] | None:
    """Where on earth the project is, from the layers that have an extent."""
    world, box = QgsCoordinateReferenceSystem("EPSG:4326"), QgsRectangle()
    box.setNull()
    for layer in project.mapLayers().values():
        if not isinstance(layer, (QgsVectorLayer, QgsRasterLayer)) or not layer.isValid() or layer.providerType() in _WEB:
            continue
        extent = layer.extent()
        if extent.isNull() or not layer.crs().isValid():
            continue
        try:
            found = QgsCoordinateTransform(layer.crs(), world, project).transformBoundingBox(extent)
        except Exception:                         # a place this coordinate system doesn't reach
            found = QgsRectangle()
        if not found.isNull() and found.isFinite():
            box.combineExtentWith(found) if not box.isNull() else box.set(found.xMinimum(), found.yMinimum(), found.xMaximum(), found.yMaximum())
    return None if box.isNull() else (box.center().x(), box.center().y())


def _metric_crs(project: QgsProject) -> str:
    crs = project.crs()
    if crs.isValid() and not crs.isGeographic() and crs.authid() not in ("", "EPSG:3857") \
            and crs.mapUnits() == QgsUnitTypes.DistanceUnit.DistanceMeters:
        return crs.authid()
    middle = _middle(project)
    if middle is None or not (-180 <= middle[0] <= 180 and -80 <= middle[1] <= 84):
        return ""
    return f"EPSG:{(32600 if middle[1] >= 0 else 32700) + min(60, int((middle[0] + 180) // 6) + 1)}"


def collect(iface=None) -> dict:
    project, until = QgsProject.instance(), time.monotonic() + ALL_S
    active = iface.activeLayer() if iface is not None else None
    layers = [_layer(node, node.layer(), until) for node in project.layerTreeRoot().findLayers() if node.layer() is not None]
    for gone in set(_seen) - set(project.mapLayers()):
        del _seen[gone]
    return {"title": project.title(), "file": Path(project.fileName()).stem if project.fileName() else "", "crs": project.crs().authid(),
            "geographic": project.crs().isGeographic(), "metric_crs": _metric_crs(project), "dirty": project.isDirty(),
            "active": active.id() if active is not None else "", "layouts": [v.name() for v in project.layoutManager().printLayouts()],
            "layers": layers}
