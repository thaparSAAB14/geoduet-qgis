"""Core project, layer, rendering, styling, and labelling tools plus the unified tool registry."""

from __future__ import annotations

import base64
import math
import re
import statistics
import time
from pathlib import Path
from typing import Callable

from qgis.core import (
    QgsCsException,
    NULL,
    Qgis,
    QgsCategorizedSymbolRenderer,
    QgsClassificationEqualInterval,
    QgsClassificationJenks,
    QgsClassificationPrettyBreaks,
    QgsClassificationQuantile,
    QgsClassificationStandardDeviation,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsFeatureRequest,
    QgsGraduatedSymbolRenderer,
    QgsGradientColorRamp,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsMapLayer,
    QgsPalLayerSettings,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsStyle,
    QgsSymbol,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QByteArray, QDate, QDateTime, QSize, Qt, QTime, QTimer
from qgis.PyQt.QtGui import QColor

from . import carry, compose, layout_tools, processing_tools
from .layout_tools import _enum


class ToolError(ValueError):
    """Expected user-facing tool error turned into an ok=false response."""


_ISO_DATE = _enum(Qt, "DateFormat", "ISODate")

_GEOM_NAMES = {
    Qgis.GeometryType.Point: "Point",
    Qgis.GeometryType.Line: "Line",
    Qgis.GeometryType.Polygon: "Polygon",
    Qgis.GeometryType.Null: "No geometry",
    Qgis.GeometryType.Unknown: "Unknown",
}

_FALLBACK_RAMPS = {
    "blues": ("#f7fbff", "#08306b"),
    "reds": ("#fff5f0", "#67000d"),
    "greens": ("#f7fcf5", "#00441b"),
    "oranges": ("#fff5eb", "#7f2704"),
    "purples": ("#fcfbfd", "#3f007d"),
    "greys": ("#ffffff", "#252525"),
    "viridis": ("#440154", "#fde725"),
    "ylorrd": ("#ffffb2", "#bd0026"),
    "spectral": ("#d7191c", "#2b83ba"),
}

_CLASS_METHODS = {
    "equal_interval": QgsClassificationEqualInterval,
    "quantile": QgsClassificationQuantile,
    "jenks": QgsClassificationJenks,
    "pretty": QgsClassificationPrettyBreaks,
    "stddev": QgsClassificationStandardDeviation,
}


def _py_value(val):
    if val is None or val == NULL:
        return None
    if hasattr(val, "isNull") and callable(val.isNull) and val.isNull():
        return None
    if isinstance(val, (QDate, QDateTime, QTime)):
        return val.toString(_ISO_DATE)
    if isinstance(val, QByteArray):
        return f"<{len(val)} bytes>"
    if isinstance(val, (bool, int, float, str)):
        return val
    return str(val)


def _named_layers(proj) -> list:
    """The layers people know about: not the small world map that our own pages use."""
    return [v for v in proj.mapLayers().values() if not v.flags() & QgsMapLayer.LayerFlag.Private]


def resolve_layer(ref: str):
    """Find a layer by id or name, or raise ToolError listing the real names. Capitals only matter when names differ in nothing else."""
    key = (ref or "").strip()
    proj = QgsProject.instance()
    if key:
        by_id = proj.mapLayer(key)
        if by_id is not None:
            return by_id
        matches = proj.mapLayersByName(key) or [v for v in _named_layers(proj) if v.name().strip().lower() == key.lower()]
        if len(matches) > 1:
            ids = ", ".join(lyr.id() for lyr in matches)
            raise ToolError(f"{len(matches)} layers are named '{key}'. Use one of these ids instead: {ids}.")
        if matches:
            return matches[0]
    names = ", ".join(lyr.name() for lyr in _named_layers(proj)) or "(none)"
    raise ToolError(f"No layer matches '{ref}'. Available layers: {names}.")


def _require_vector(ref: str, need_geometry: bool = False) -> QgsVectorLayer:
    lyr = resolve_layer(ref)
    if not isinstance(lyr, QgsVectorLayer):
        raise ToolError(f"Layer '{lyr.name()}' is not a vector layer.")
    if need_geometry and lyr.geometryType() == Qgis.GeometryType.Null:
        raise ToolError(f"Layer '{lyr.name()}' has no geometry and cannot be styled on the map.")
    return lyr


def _formula(text: str) -> QgsExpression:
    """An expression from an AI app. Questions are answered without asking the person, so it must not look at anything but the map."""
    exp = QgsExpression(text)
    if shut := processing_tools.closed_functions(exp):
        raise ToolError(f"Geoduet does not run formulas with {shut}: they read the computer, not the map.")
    return exp


def _require_field(lyr: QgsVectorLayer, field: str) -> int:
    idx = lyr.fields().indexOf(field)
    if idx < 0:
        names = ", ".join(f.name() for f in lyr.fields()) or "(none)"
        raise ToolError(f"Layer '{lyr.name()}' has no field '{field}'. Fields: {names}.")
    return idx


def _parse_color(text: str, label: str = "color") -> QColor:
    col = QColor(text)
    if not col.isValid():
        raise ToolError(f"'{text}' is not a valid {label}. Use a name like 'red' or a hex code like '#1f78b4'.")
    return col


def _fmt_extent(rect: QgsRectangle) -> str:
    if rect.isEmpty():
        return "(empty)"
    return f"[{rect.xMinimum():.6g}, {rect.yMinimum():.6g}, {rect.xMaximum():.6g}, {rect.yMaximum():.6g}]"


def _layer_extent_in_crs(lyr, dest_crs: QgsCoordinateReferenceSystem) -> QgsRectangle:
    rect = QgsRectangle(lyr.extent())
    if rect.isEmpty():
        return rect
    if lyr.crs().isValid() and dest_crs.isValid() and lyr.crs() != dest_crs:
        xform = QgsCoordinateTransform(lyr.crs(), dest_crs, QgsProject.instance())
        rect = xform.transformBoundingBox(rect)
    return rect


def _grow_if_flat(rect: QgsRectangle, crs: QgsCoordinateReferenceSystem) -> QgsRectangle:
    out = QgsRectangle(rect)
    if out.width() <= 0 or out.height() <= 0:
        pad = 0.01 if crs.isValid() and crs.isGeographic() else 100.0
        out.grow(pad)
    return out


def _renderer_summary(lyr) -> str:
    if isinstance(lyr, QgsVectorLayer):
        r = lyr.renderer()
        if r is None:
            return "none"
        kind = r.type()
        if isinstance(r, QgsSingleSymbolRenderer) and r.symbol() is not None:
            return f"singleSymbol ({r.symbol().color().name()})"
        if isinstance(r, QgsCategorizedSymbolRenderer):
            return f"categorizedSymbol on '{r.classAttribute()}' ({len(r.categories())} categories)"
        if isinstance(r, QgsGraduatedSymbolRenderer):
            return f"graduatedSymbol on '{r.classAttribute()}' ({len(r.ranges())} ranges)"
        return kind
    if isinstance(lyr, QgsRasterLayer) and lyr.renderer() is not None:
        return lyr.renderer().type()
    return "unknown"


# --- inspection & rendering tools -----------------------------------------

def project_state(iface=None, **_) -> dict:
    """Compact snapshot of the open project, its layer tree, and layouts."""
    proj = QgsProject.instance()
    crs = proj.crs()
    crs_text = f"{crs.authid()} ({crs.description()})" if crs.isValid() else "(none)"
    lines = [
        f"Project: {proj.fileName() or '(unsaved)'}",
        f"Title: {proj.title() or '(untitled)'}  Unsaved changes: {'yes' if proj.isDirty() else 'no'}",
        f"CRS: {crs_text}",
    ]
    if iface is not None and iface.mapCanvas() is not None:
        lines.append(f"View extent: {_fmt_extent(iface.mapCanvas().extent())}")
    elif not proj.viewSettings().defaultViewExtent().isEmpty():
        lines.append(f"View extent: {_fmt_extent(QgsRectangle(proj.viewSettings().defaultViewExtent()))}")

    proj_auth = crs.authid()
    layers = proj.mapLayers()
    lines.append(f"Layers ({len(layers)}):")

    def walk(group: QgsLayerTreeGroup, indent: str) -> None:
        for child in group.children():
            if isinstance(child, QgsLayerTreeGroup):
                vis = "on" if child.isVisible() else "off"
                lines.append(f"{indent}[group, {vis}] {child.name()}")
                walk(child, indent + "  ")
            elif isinstance(child, QgsLayerTreeLayer):
                lyr = child.layer()
                if lyr is None:
                    continue
                vis = "on" if child.isVisible() else "off"
                l_crs = lyr.crs().authid()
                note = "  (CRS differs from project)" if l_crs and proj_auth and l_crs != proj_auth else ""
                if isinstance(lyr, QgsVectorLayer):
                    geom = _GEOM_NAMES.get(lyr.geometryType(), "Vector")
                    flt = f"  filter='{lyr.subsetString()}'" if lyr.subsetString() else ""
                    lines.append(
                        f"{indent}[vector/{geom}, {vis}] {lyr.name()} (id={lyr.id()}) "
                        f"— {lyr.featureCount()} features, {l_crs or 'no CRS'}{flt}{note}"
                    )
                elif isinstance(lyr, QgsRasterLayer):
                    lines.append(
                        f"{indent}[raster, {vis}] {lyr.name()} (id={lyr.id()}) "
                        f"— {lyr.width()}x{lyr.height()} px, {l_crs or 'no CRS'}{note}"
                    )
                else:
                    lines.append(f"{indent}[other, {vis}] {lyr.name()} (id={lyr.id()}) — {l_crs or 'no CRS'}{note}")

    walk(proj.layerTreeRoot(), "  ")
    layouts = proj.layoutManager().printLayouts()
    layout_names = ", ".join(lay.name() for lay in layouts) if layouts else "(none)"
    lines.append(f"Print layouts ({len(layouts)}): {layout_names}")
    return {"ok": True, "text": "\n".join(lines)}


def layer_info(layer: str = "", **_) -> dict:
    """Detailed report on one layer: fields with types and aliases, CRS, extent, style, sample rows."""
    lyr = resolve_layer(layer)
    proj = QgsProject.instance()
    node = proj.layerTreeRoot().findLayer(lyr.id())
    vis = "yes" if (node is not None and node.isVisible()) else "no"
    crs = lyr.crs()
    crs_text = f"{crs.authid()} ({crs.description()})" if crs.isValid() else "(none)"
    lines = [
        f"Layer: {lyr.name()} (id={lyr.id()})",
        f"Provider: {lyr.providerType()}  Visible: {vis}  Opacity: {lyr.opacity():.2f}",
        f"Source: {lyr.publicSource()}",   # without the database password
        f"CRS: {crs_text}",
        f"Extent: {_fmt_extent(lyr.extent())}",
        f"Renderer: {_renderer_summary(lyr)}",
    ]
    if isinstance(lyr, QgsVectorLayer):
        lines.append(f"Geometry: {_GEOM_NAMES.get(lyr.geometryType(), 'Unknown')}  Features: {lyr.featureCount()}")
        if lyr.subsetString():
            lines.append(f"Filter: {lyr.subsetString()}")
        if lyr.labelsEnabled() and lyr.labeling() is not None:
            try:
                lbl = lyr.labeling().settings().fieldName
            except AttributeError:
                lbl = "custom"
            lines.append(f"Labels: on ({lbl})")
        else:
            lines.append("Labels: off")
        lines.append("Fields:")
        for idx, f in enumerate(lyr.fields()):
            alias = lyr.attributeAlias(idx) or f.alias()
            alias_part = f", alias='{alias}'" if alias else ""
            lines.append(f"  - {f.name()} ({f.typeName()}{alias_part})")
        field_names = [f.name() for f in lyr.fields()]
        req = QgsFeatureRequest().setLimit(3)
        samples = []
        for feat in lyr.getFeatures(req):
            row = {k: _py_value(v) for k, v in zip(field_names, feat.attributes())}
            samples.append(row)
        lines.append(f"Sample rows ({len(samples)}):")
        for row in samples:
            lines.append(f"  {row}")
    elif isinstance(lyr, QgsRasterLayer):
        lines.append(f"Size: {lyr.width()}x{lyr.height()} px  Bands: {lyr.bandCount()}")
    return {"ok": True, "text": "\n".join(lines)}


def query_features(layer: str = "", expression: str = "", limit: int = 20, **_) -> dict:
    """Count and sample features matching a QGIS expression."""
    lyr = _require_vector(layer)
    cap = max(1, min(500, int(limit)))
    expr_str = (expression or "").strip()
    req = QgsFeatureRequest()
    if expr_str:
        exp = _formula(expr_str)
        if exp.hasParserError():
            return {"ok": False, "text": f"Expression error: {exp.parserErrorString()}"}
        known = {f.name().lower() for f in lyr.fields()}
        missing = [c for c in exp.referencedColumns() if c and c != "*" and c.lower() not in known]
        if missing:
            real = ", ".join(f.name() for f in lyr.fields()) or "(none)"
            return {"ok": False, "text": f"Unknown field(s) in expression: {', '.join(missing)}. Fields: {real}."}
        req.setFilterExpression(expr_str)

    field_names = [f.name() for f in lyr.fields()]
    count, rows, more, stop = 0, [], "", time.monotonic() + 5
    for feat in lyr.getFeatures(req):
        count += 1
        if len(rows) < cap:
            rows.append({"_id": feat.id()} | {k: _py_value(v) for k, v in zip(field_names, feat.attributes())})
        elif count % 500 == 0 and time.monotonic() > stop:   # counting runs in the QGIS window, so don't freeze it
            more = "At least "
            break
    lines = [f"{more}{count} feature(s) match on '{lyr.name()}'. Showing {len(rows)}:"]
    for row in rows:
        lines.append(f"  {row}")
    return {"ok": True, "text": "\n".join(lines)}


def unique_values(layer: str = "", field: str = "", limit: int = 50, **_) -> dict:
    """List unique values of one attribute field on a vector layer."""
    lyr = _require_vector(layer)
    idx = _require_field(lyr, field)
    cap = max(1, min(1000, int(limit)))
    raw = [_py_value(v) for v in lyr.uniqueValues(idx)]
    non_null = sorted((v for v in raw if v is not None), key=lambda x: (str(type(x).__name__), str(x)))
    values = non_null + ([None] if any(v is None for v in raw) else [])
    shown = values[:cap]
    more = f" (showing first {cap} of {len(values)})" if len(values) > cap else ""
    return {"ok": True, "text": f"{len(values)} unique value(s) in '{lyr.name()}.{field}'{more}: {shown}"}


def field_stats(layer: str = "", field: str = "", expression: str = "", group: str = "", **_) -> dict:
    """Exact numbers over a whole layer: a field, or a measure such as $area, optionally per group."""
    lyr = _require_vector(layer)
    context = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(lyr))
    proj = QgsProject.instance()
    measure = QgsDistanceArea()
    measure.setSourceCrs(lyr.crs(), proj.transformContext())
    measure.setEllipsoid(proj.ellipsoid())
    names = {f.name().lower(): f.name() for f in lyr.fields()}

    def ready(text: str, what: str) -> QgsExpression:
        exp = _formula(QgsExpression.quotedColumnRef(names[text.lower()]) if text.lower() in names else text)
        unknown = [c for c in exp.referencedColumns() if c and not c.startswith("*") and c.lower() not in names]
        if exp.hasParserError() or unknown:
            real = ", ".join(names.values()) or "(none)"
            raise ToolError(f"Could not read the {what} '{text}'. Use one of the fields ({real}) or a QGIS expression such as $area.")
        exp.setGeomCalculator(measure)
        exp.setDistanceUnits(proj.distanceUnits())
        exp.setAreaUnits(proj.areaUnits())
        exp.prepare(context)
        return exp

    value = ready((field or "").strip() or "1", "field")
    by = ready(group.strip(), "group") if (group or "").strip() else None
    req = QgsFeatureRequest()
    rule = ready(expression.strip(), "filter") if (expression or "").strip() else None
    if rule and not rule.needsGeometry():        # sizes in a filter are measured here, on the ellipsoid like the rest
        req.setFilterExpression(expression.strip())
        req.setExpressionContext(context)
    if not any(e.needsGeometry() for e in (value, by, rule) if e):
        req.setFlags(QgsFeatureRequest.Flag.NoGeometry)
    groups: dict = {}
    count, stop, partial, days = 0, time.monotonic() + 8, "", ()
    for feat in lyr.getFeatures(req):
        context.setFeature(feat)
        if rule and rule.needsGeometry() and not rule.evaluate(context):
            continue
        count += 1
        got = _py_value(value.evaluate(context))
        key = _py_value(by.evaluate(context)) if by else None
        rows, numbers = groups.setdefault(key if isinstance(key, (str, int, float, bool)) or key is None else str(key), [[0], []])
        rows[0] += 1
        if isinstance(got, (int, float)) and not isinstance(got, bool) and math.isfinite(got):
            numbers.append(got)
        elif by is None and isinstance(got, str) and re.match(r"\d{4}-\d\d-\d\d(T|$)", got):       # dates have a first and a last
            days = (min(days[0], got[:10]), max(days[1], got[:10])) if days else (got[:10],) * 2
        if count % 500 == 0 and time.monotonic() > stop:   # this runs in the QGIS window, so don't freeze it
            partial = f" Stopped after {count} features to keep QGIS usable: these numbers cover only that part."
            break
    label = (field or "").strip() or "features"
    unit = ""
    if label in ("$area", "$perimeter", "$length"):
        unit = ", in " + QgsUnitTypes.toString(proj.areaUnits() if label == "$area" else proj.distanceUnits())

    def line(rows: int, numbers: list) -> str:
        if not numbers or not (field or "").strip():
            return f"count {rows}" + ("" if not (field or "").strip() else ", no numbers")
        numbers = sorted(numbers)
        half = len(numbers) // 2
        median = numbers[half] if len(numbers) % 2 else (numbers[half - 1] + numbers[half]) / 2
        total = math.fsum(numbers)
        empty = f", without a number {rows - len(numbers)}" if rows > len(numbers) else ""
        return (f"count {rows}{empty}, sum {total:.10g}, min {numbers[0]:.10g}, max {numbers[-1]:.10g}, "
                f"mean {total / len(numbers):.10g}, median {median:.10g}{unit}")

    where = f" where {expression.strip()}" if rule else ""
    if by is None:
        rows, numbers = groups.get(None, [[0], []])
        found = {"count": rows[0], "partial": bool(partial), "unit": unit.removeprefix(", in ")}
        if numbers and (field or "").strip():          # for the ask bar, which puts them into a sentence
            found |= {"sum": math.fsum(numbers), "min": min(numbers), "max": max(numbers), "mean": math.fsum(numbers) / len(numbers),
                      "median": statistics.median(numbers)}
        elif days:
            found |= {"min": days[0], "max": days[1]}
            return {"ok": True, "text": f"{label} on '{lyr.name()}'{where}: count {rows[0]}, first {days[0]}, last {days[1]}.{partial}", "numbers": found}
        return {"ok": True, "text": f"{label} on '{lyr.name()}'{where}: {line(rows[0], numbers)}.{partial}", "numbers": found}
    order = sorted(groups.items(), key=lambda g: (-math.fsum(g[1][1]), -g[1][0][0]) if (field or "").strip() else (-g[1][0][0], 0))
    lines = [f"{label} on '{lyr.name()}'{where}, by {group.strip()} ({len(groups)} groups, {count} features):{partial}"]
    lines += [f"  {'(empty)' if k is None else k}: {line(r[0], n)}" for k, (r, n) in order[:60]]
    if len(order) > 60:
        lines.append(f"  … and {len(order) - 60} more groups")
    return {"ok": True, "text": "\n".join(lines)}


def map_image(
    width: int = 800,
    height: int | None = None,
    layers: list[str] | None = None,
    extent: list[float] | None = None,
    iface=None,
    **_,
) -> dict:
    """Render the current map (or chosen layers and extent) to a PNG image."""
    proj = QgsProject.instance()
    w = max(64, min(2048, int(width)))
    if layers is not None:
        render_layers = [resolve_layer(ref) for ref in layers]
    elif iface is not None and iface.mapCanvas() is not None:
        render_layers = list(iface.mapCanvas().layers())
    else:
        render_layers = [
            node.layer()
            for node in proj.layerTreeRoot().findLayers()
            if node.isVisible() and node.layer() is not None
        ]

    dest_crs = proj.crs()
    if not dest_crs.isValid():
        for lyr in render_layers:
            if lyr.crs().isValid():
                dest_crs = lyr.crs()
                break

    if extent is not None:
        xmin, ymin, xmax, ymax = (float(v) for v in extent)
        if xmin >= xmax or ymin >= ymax:
            return {"ok": False, "text": "Extent must be [xmin, ymin, xmax, ymax] with xmin < xmax and ymin < ymax."}
        rect = QgsRectangle(xmin, ymin, xmax, ymax)
    elif (
        layers is None
        and iface is not None
        and iface.mapCanvas() is not None
        and not iface.mapCanvas().extent().isEmpty()
    ):
        rect = QgsRectangle(iface.mapCanvas().extent())
    elif layers is None and not proj.viewSettings().defaultViewExtent().isEmpty():
        default_ext = proj.viewSettings().defaultViewExtent()
        rect = QgsRectangle(default_ext)
        if default_ext.crs().isValid() and dest_crs.isValid() and default_ext.crs() != dest_crs:
            xform = QgsCoordinateTransform(default_ext.crs(), dest_crs, proj)
            rect = xform.transformBoundingBox(rect)
    else:
        rect = QgsRectangle()
        for lyr in render_layers:
            part = _layer_extent_in_crs(lyr, dest_crs)
            if not part.isEmpty():
                rect.combineExtentWith(part)
        if not rect.isEmpty():
            rect = _grow_if_flat(rect, dest_crs)
            rect.scale(1.05)

    if rect.isEmpty():
        return {"ok": False, "text": "No map extent could be determined. Add a layer with data or pass an explicit extent."}

    if height is not None:
        h = max(64, min(2048, int(height)))
    else:
        ratio = rect.height() / rect.width() if rect.width() > 0 else 0.75
        h = max(64, min(2048, round(w * ratio)))

    settings = QgsMapSettings()
    settings.setDestinationCrs(dest_crs)
    settings.setLayers(render_layers)
    settings.setExtent(rect)
    settings.setOutputSize(QSize(w, h))
    settings.setOutputDpi(96)
    settings.setTransformContext(proj.transformContext())
    bg = proj.backgroundColor()
    settings.setBackgroundColor(bg if bg.isValid() and bg.alpha() > 0 else QColor(255, 255, 255))

    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    img = job.renderedImage()
    png = layout_tools.image_to_png(img)
    return {
        "ok": True,
        "text": (
            f"Rendered map ({w}x{h} px, {len(render_layers)} layer(s), "
            f"CRS {dest_crs.authid() or 'none'}, extent {_fmt_extent(rect)})."
        ),
        "image": base64.b64encode(png).decode("ascii"),
    }


def _zoom_to_features(layer: str, expression: str, iface) -> dict:
    """The features that fit, with some of their surroundings, and a short flash so that a small one is seen."""
    lyr, proj = _require_vector(layer), QgsProject.instance()
    exp = _formula(expression)
    if exp.hasParserError():
        return {"ok": False, "text": f"Expression error: {exp.parserErrorString()}"}
    request = QgsFeatureRequest(exp, QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(lyr)))
    request.setNoAttributes() if not exp.referencedColumns() else None
    box, ids, lyr_id = QgsRectangle(), [], lyr.id()
    box.setNull()
    for feature in lyr.getFeatures(request):
        if feature.hasGeometry() and not feature.geometry().isEmpty():
            found = feature.geometry().boundingBox()
            box.combineExtentWith(found) if ids else box.set(found.xMinimum(), found.yMinimum(), found.xMaximum(), found.yMaximum())
            ids.append(feature.id())
    if not ids:
        return {"ok": False, "text": f"Nothing on '{lyr.name()}' fits: {expression}"}
    crs = proj.crs() if proj.crs().isValid() else lyr.crs()
    if lyr.crs().isValid() and lyr.crs() != crs:
        box = QgsCoordinateTransform(lyr.crs(), crs, proj).transformBoundingBox(box)
    box = _grow_if_flat(box, crs)
    box.scale(2.5 if len(ids) == 1 else 1.2)
    text = f"Zoomed map view to {len(ids)} feature{'s' * (len(ids) != 1)} of '{lyr.name()}'."
    if iface is None or iface.mapCanvas() is None:
        proj.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(box, crs))
        return {"ok": True, "text": text}
    canvas = iface.mapCanvas()
    canvas.setExtent(box)
    canvas.refresh()
    if len(ids) <= 200:
        QTimer.singleShot(600, lambda: canvas.flashFeatureIds(lyr, ids) if proj.mapLayer(lyr_id) is not None else None)
    return {"ok": True, "text": text}


def zoom_to(layer: str = "", extent: list[float] | None = None, expression: str = "", iface=None, **_) -> dict:
    """Zoom the map view (or project default view extent when headless) to a layer, some of its features or an extent."""
    if layer and extent is None and (expression or "").strip():
        return _zoom_to_features(layer, expression.strip(), iface)
    proj = QgsProject.instance()
    dest_crs = proj.crs()
    if extent is not None:
        xmin, ymin, xmax, ymax = (float(v) for v in extent)
        if xmin >= xmax or ymin >= ymax:
            return {"ok": False, "text": "Extent must be [xmin, ymin, xmax, ymax] with xmin < xmax and ymin < ymax."}
        rect = QgsRectangle(xmin, ymin, xmax, ymax)
        target_label = f"extent {_fmt_extent(rect)}"
    elif layer:
        lyr = resolve_layer(layer)
        if not dest_crs.isValid() and lyr.crs().isValid():
            dest_crs = lyr.crs()
        rect = _layer_extent_in_crs(lyr, dest_crs)
        if rect.isEmpty():
            return {"ok": False, "text": f"Layer '{lyr.name()}' has an empty extent."}
        rect = _grow_if_flat(rect, dest_crs)
        rect.scale(1.05)
        target_label = f"layer '{lyr.name()}'"
    else:                                                                 # the whole map, without the background map of the world
        nodes = [n for n in proj.layerTreeRoot().findLayers() if n.layer() is not None and n.layer().isValid() and n.layer().providerType() not in ("wms", "arcgismapserver", "vectortile")]
        shown = [n.layer() for n in nodes if n.isVisible()] or [n.layer() for n in nodes]
        rect = QgsRectangle()
        for lyr in shown:
            if not dest_crs.isValid() and lyr.crs().isValid():
                dest_crs = lyr.crs()
            try:
                box = _layer_extent_in_crs(lyr, dest_crs)
            except QgsCsException:                                        # a layer that lies outside this coordinate system
                continue
            if not lyr.extent().isNull() and box.isFinite():
                rect = QgsRectangle(box) if rect.isNull() else rect
                rect.combineExtentWith(box)
        if rect.isNull():
            return {"ok": False, "text": "There is nothing in this project to zoom to yet."}
        rect = _grow_if_flat(rect, dest_crs)
        rect.scale(1.05)
        target_label = "the whole map"

    if iface is not None and iface.mapCanvas() is not None:
        canvas = iface.mapCanvas()
        canvas.setExtent(rect)
        canvas.refresh()
        return {"ok": True, "text": f"Zoomed map view to {target_label} ({_fmt_extent(rect)})."}
    proj.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(rect, dest_crs))
    return {"ok": True, "text": f"Set project view extent to {target_label} ({_fmt_extent(rect)})."}


# --- project and layer modification tools ---------------------------------

def add_layer(path: str = "", name: str = "", **_) -> dict:
    """Load a vector or raster dataset from disk into the open project."""
    raw = (path or "").strip()
    if not raw:
        return {"ok": False, "text": "Provide the file path of the layer to add."}
    base_path = raw.split("|", 1)[0]
    if not Path(base_path).exists():
        return {"ok": False, "text": f"'{base_path}' does not exist on this computer. Give the full path of a file or .gdb folder."}
    display = (name or "").strip() or Path(base_path).stem or "layer"
    lyr = QgsVectorLayer(raw, display, "ogr")
    if not lyr.isValid():
        lyr = QgsRasterLayer(raw, display, "gdal")
    if not lyr.isValid():
        return {"ok": False, "text": f"Could not load '{raw}' as a vector or raster layer. Check the path and file format."}
    QgsProject.instance().addMapLayer(lyr)
    detail = f"{lyr.featureCount()} features" if isinstance(lyr, QgsVectorLayer) else f"{lyr.width()}x{lyr.height()} px"
    return {"ok": True, "text": f"Added layer '{lyr.name()}' ({detail}, CRS {lyr.crs().authid() or 'none'})."}


def add_background_map(**_) -> dict:
    """OpenStreetMap under everything else, with the same address that QGIS itself comes with."""
    project = QgsProject.instance()
    for lyr in project.mapLayers().values():
        if "tile.openstreetmap.org" in lyr.source():
            return {"ok": True, "text": f"The background map '{lyr.name()}' is already in the project."}
    lyr = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmin=0&zmax=19", "OpenStreetMap", "wms")
    if not lyr.isValid():
        return {"ok": False, "text": "QGIS could not add OpenStreetMap. Add it by hand: Browser panel > XYZ Tiles > OpenStreetMap."}
    lyr.serverProperties().setAttribution("© OpenStreetMap contributors")
    lyr.serverProperties().setAttributionUrl("https://www.openstreetmap.org/copyright")
    project.addMapLayer(lyr, False)
    project.layerTreeRoot().insertLayer(-1, lyr)
    return {"ok": True, "text": "Added OpenStreetMap under the other layers. It needs the internet. Credit it on every map you "
                                "share: © OpenStreetMap contributors."}


def remove_layer(layer: str = "", **_) -> dict:
    """Remove a layer from the open project."""
    lyr = resolve_layer(layer)
    name, lid = lyr.name(), lyr.id()
    QgsProject.instance().removeMapLayer(lid)
    return {"ok": True, "text": f"Removed layer '{name}'."}


def rename_layer(layer: str = "", name: str = "", **_) -> dict:
    """Rename an existing layer in the open project."""
    new_name = (name or "").strip()
    if not new_name:
        return {"ok": False, "text": "Provide a non-empty new name for the layer."}
    lyr = resolve_layer(layer)
    old_name = lyr.name()
    lyr.setName(new_name)
    return {"ok": True, "text": f"Renamed layer '{old_name}' to '{new_name}'."}


def set_visibility(layer: str = "", visible: bool = True, **_) -> dict:
    """Show or hide a layer in the layer tree."""
    lyr = resolve_layer(layer)
    node = QgsProject.instance().layerTreeRoot().findLayer(lyr.id())
    if node is None:
        return {"ok": False, "text": f"Layer '{lyr.name()}' is not in the layer tree."}
    node.setItemVisibilityChecked(bool(visible))
    lyr.triggerRepaint()
    if visible and not node.isVisible():
        return {"ok": True, "text": f"Layer '{lyr.name()}' is switched on, but its group is still switched off."}
    return {"ok": True, "text": f"Layer '{lyr.name()}' is now {'visible' if visible else 'hidden'}."}


def _find_or_create_group(root: QgsLayerTreeGroup, group_path: str) -> QgsLayerTreeGroup:
    text = (group_path or "").strip()
    if not text:
        return root
    existing = root.findGroup(text)
    if existing is not None:
        return existing
    current = root
    for part in (p.strip() for p in text.split("/") if p.strip()):
        child = next((c for c in current.children() if isinstance(c, QgsLayerTreeGroup) and c.name() == part), None)
        current = child if child is not None else current.addGroup(part)
    return current


def move_layer(layer: str = "", group: str = "", position: int | None = None, **_) -> dict:
    """Move a layer into a group (created if needed) and optional 0-based position."""
    lyr = resolve_layer(layer)
    root = QgsProject.instance().layerTreeRoot()
    node = root.findLayer(lyr.id())
    if node is None:
        return {"ok": False, "text": f"Layer '{lyr.name()}' is not in the layer tree."}
    target = _find_or_create_group(root, group)
    old_parent = node.parent()
    siblings = list(target.children())

    if old_parent == target:
        old_idx = siblings.index(node)
        pos = len(siblings) - 1 if position is None else max(0, min(int(position), len(siblings) - 1))
        if pos != old_idx:
            # Insert the clone before removing the original so QGIS keeps the layer in the project.
            clone = node.clone()
            target.insertChildNode(pos + 1 if pos > old_idx else pos, clone)
            old_parent.removeChildNode(node)
    else:
        pos = len(siblings) if position is None else max(0, min(int(position), len(siblings)))
        clone = node.clone()
        target.insertChildNode(pos, clone)
        old_parent.removeChildNode(node)

    where = f"group '{target.name()}'" if target != root else "top level"
    return {"ok": True, "text": f"Moved layer '{lyr.name()}' to {where} at position {pos}."}


def set_filter(layer: str = "", expression: str = "", **_) -> dict:
    """Apply or clear a provider subset filter on a vector layer."""
    lyr = _require_vector(layer)
    expr_str = (expression or "").strip()
    old, counted = lyr.subsetString(), lyr.featureCount() >= 0
    # a GeoPackage takes any text as a filter; that it can't count any more is the only sign of a broken one
    if not lyr.setSubsetString(expr_str) or counted and lyr.featureCount() < 0:
        lyr.setSubsetString(old)
        return {
            "ok": False,
            "text": f"Could not apply filter '{expr_str}' to '{lyr.name()}', so nothing was changed. "
                    f"Its fields are: {', '.join(lyr.fields().names())}. Example: \"FIELD\" = 'value'",
        }
    lyr.triggerRepaint()
    if not expr_str:
        return {"ok": True, "text": f"Cleared filter on '{lyr.name()}' ({lyr.featureCount()} features)."}
    count = lyr.featureCount()
    left = "nothing matches, so the layer is empty on the map now" if count == 0 else f"{count} features match" if count > 0 else "not counted"
    return {"ok": True, "text": f"Applied filter '{expr_str}' on '{lyr.name()}' ({left})."}


def style_single(
    layer: str = "",
    color: str | None = None,
    size: float | None = None,
    opacity: float | None = None,
    **_,
) -> dict:
    """Apply a single-symbol renderer to a vector layer."""
    lyr = _require_vector(layer, need_geometry=True)
    col = _parse_color(color, "color") if color else None
    if size is not None and float(size) <= 0:
        return {"ok": False, "text": "Size must be greater than 0."}
    if opacity is not None and not (0.0 <= float(opacity) <= 1.0):
        return {"ok": False, "text": "Opacity must be between 0 and 1."}

    sym = QgsSymbol.defaultSymbol(lyr.geometryType())
    if col is not None:
        sym.setColor(col)
    if size is not None:
        geom = lyr.geometryType()
        if geom == Qgis.GeometryType.Point:
            sym.setSize(float(size))
        elif geom == Qgis.GeometryType.Line:
            sym.setWidth(float(size))
        elif sym.symbolLayerCount() > 0 and hasattr(sym.symbolLayer(0), "setStrokeWidth"):
            sym.symbolLayer(0).setStrokeWidth(float(size))
    lyr.setRenderer(QgsSingleSymbolRenderer(sym))
    if opacity is not None:
        lyr.setOpacity(float(opacity))
    lyr.triggerRepaint()
    parts = [f"color {sym.color().name()}"]
    if size is not None:
        parts.append(f"size {float(size):g} mm")
    if opacity is not None:
        parts.append(f"opacity {float(opacity):g}")
    return {"ok": True, "text": f"Styled '{lyr.name()}' with a single symbol ({', '.join(parts)})."}


def style_categories(layer: str = "", field: str = "", colors=None, **_) -> dict:
    """Style a vector layer by unique values of one field."""
    lyr = _require_vector(layer, need_geometry=True)
    idx = _require_field(lyr, field)
    raw = list(lyr.uniqueValues(idx))
    values = sorted((v for v in raw if _py_value(v) is not None), key=lambda x: (type(x).__name__, str(_py_value(x))))
    if not values:
        return {"ok": False, "text": f"Layer '{lyr.name()}' has no non-empty values in field '{field}'."}
    if len(values) > 250:
        return {"ok": False, "text": f"'{field}' has {len(values)} different values, too many for a legend. Use style_ranges or another field."}

    palette_list: list[QColor] | None = None
    palette_map: dict[str, QColor] | None = None
    if isinstance(colors, list) and colors:
        palette_list = [_parse_color(str(c), "category color") for c in colors]
    elif isinstance(colors, dict) and colors:
        palette_map = {str(k): _parse_color(str(v), f"color for '{k}'") for k, v in colors.items()}

    categories = []
    for i, val in enumerate(values):
        sym = QgsSymbol.defaultSymbol(lyr.geometryType())
        text = str(_py_value(val))
        if palette_map is not None and text in palette_map:
            col = palette_map[text]
        elif palette_list is not None:
            col = palette_list[i % len(palette_list)]
        else:
            col = QColor.fromHsv(int(360 * i / max(len(values), 1)) % 360, 175, 215)
        sym.setColor(col)
        categories.append(QgsRendererCategory(val, sym, text))

    lyr.setRenderer(QgsCategorizedSymbolRenderer(field, categories))
    lyr.triggerRepaint()
    hidden = f" Features without a value in '{field}' are not drawn." if len(values) < len(raw) else ""
    return {"ok": True, "text": f"Styled '{lyr.name()}' by '{field}' with {len(categories)} categories.{hidden}"}


def _resolve_ramp(name: str):
    key = (name or "Blues").strip()
    if "," in key:
        parts = [p.strip() for p in key.split(",") if p.strip()]
        if len(parts) >= 2:
            return QgsGradientColorRamp(_parse_color(parts[0], "start color"), _parse_color(parts[-1], "end color"))
    style = QgsStyle.defaultStyle()
    ramp = style.colorRamp(key)
    if ramp is not None:
        return ramp
    low = key.lower()
    for existing in style.colorRampNames():
        if existing.lower() == low:
            found = style.colorRamp(existing)
            if found is not None:
                return found
    if low in _FALLBACK_RAMPS:
        c1, c2 = _FALLBACK_RAMPS[low]
        return QgsGradientColorRamp(QColor(c1), QColor(c2))
    raise ToolError(
        f"Unknown color ramp '{name}'. Try Blues, Reds, Greens, Viridis, YlOrRd, or two colors like '#ffffcc,#bd0026'."
    )


def style_ranges(
    layer: str = "",
    field: str = "",
    classes: int = 5,
    method: str = "quantile",
    ramp: str = "Blues",
    **_,
) -> dict:
    """Style a vector layer by graduated numeric ranges."""
    lyr = _require_vector(layer, need_geometry=True)
    idx = _require_field(lyr, field)
    if not lyr.fields().at(idx).isNumeric():
        numeric = ", ".join(f.name() for f in lyr.fields() if f.isNumeric()) or "(none)"
        return {"ok": False, "text": f"Field '{field}' is not numeric. Numeric fields: {numeric}."}
    n_classes = max(2, min(20, int(classes)))
    cls_factory = _CLASS_METHODS.get((method or "quantile").strip().lower())
    if cls_factory is None:
        return {"ok": False, "text": f"Unknown method '{method}'. Use one of: {', '.join(_CLASS_METHODS)}."}

    color_ramp = _resolve_ramp(ramp)
    renderer = QgsGraduatedSymbolRenderer(field)
    renderer.setSourceSymbol(QgsSymbol.defaultSymbol(lyr.geometryType()))
    renderer.setSourceColorRamp(color_ramp)
    renderer.setClassificationMethod(cls_factory())
    renderer.updateClasses(lyr, n_classes)
    ranges = renderer.ranges()
    if not ranges:
        return {"ok": False, "text": f"Could not build value ranges from '{lyr.name()}.{field}'. Check that it has values."}
    lyr.setRenderer(renderer)
    lyr.triggerRepaint()
    bounds = ", ".join(f"{r.lowerValue():g}–{r.upperValue():g}" for r in ranges[:6])
    return {"ok": True, "text": f"Styled '{lyr.name()}' by '{field}' into {len(ranges)} {method} ranges ({bounds})."}


def label_layer(
    layer: str = "",
    field: str | None = None,
    expression: str | None = None,
    size: float = 10.0,
    color: str = "#000000",
    halo: bool | str = False,
    enabled: bool = True,
    **_,
) -> dict:
    """Configure and turn on (or off) simple labels on a vector layer."""
    lyr = _require_vector(layer)
    if not enabled:
        lyr.setLabelsEnabled(False)
        lyr.triggerRepaint()
        return {"ok": True, "text": f"Turned off labels on '{lyr.name()}'."}

    expr_str = (expression or "").strip()
    field_str = (field or "").strip()
    if not expr_str and not field_str:
        return {"ok": False, "text": "Provide either 'field' or 'expression' to label the layer."}
    if expr_str:
        exp = _formula(expr_str)
        if exp.hasParserError():
            return {"ok": False, "text": f"Label expression error: {exp.parserErrorString()}"}
    else:
        _require_field(lyr, field_str)
    if float(size) <= 0:
        return {"ok": False, "text": "Label size must be greater than 0."}
    text_col = _parse_color(color or "#000000", "label color")

    fmt = QgsTextFormat()
    fmt.setSize(float(size))
    fmt.setSizeUnit(Qgis.RenderUnit.Points)
    fmt.setColor(text_col)
    if halo:
        buf = QgsTextBufferSettings()
        buf.setEnabled(True)
        buf.setSize(1.0)
        buf.setSizeUnit(Qgis.RenderUnit.Points)
        buf.setColor(_parse_color(halo, "halo color") if isinstance(halo, str) else QColor("#ffffff"))
        fmt.setBuffer(buf)

    settings = QgsPalLayerSettings()
    settings.fieldName = expr_str or field_str
    settings.isExpression = bool(expr_str)
    settings.setFormat(fmt)
    lyr.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    lyr.setLabelsEnabled(True)
    lyr.triggerRepaint()
    source_desc = f"expression {expr_str}" if expr_str else f"field '{field_str}'"
    return {"ok": True, "text": f"Labelled '{lyr.name()}' using {source_desc} ({float(size):g} pt)."}


def set_project_crs(crs: str = "", **_) -> dict:
    """Change the open project's coordinate reference system."""
    text = (crs or "").strip()
    new_crs = QgsCoordinateReferenceSystem(text)
    if not new_crs.isValid():
        return {"ok": False, "text": f"'{text}' is not a valid coordinate system. Use a code like 'EPSG:4326'."}
    QgsProject.instance().setCrs(new_crs)
    return {"ok": True, "text": f"Project coordinate system set to {new_crs.authid() or text} ({new_crs.description()})."}


def save_project(path: str = "", overwrite: bool = False, **_) -> dict:
    """Save the open project, optionally to a new .qgz or .qgs path."""
    proj = QgsProject.instance()
    target = (path or "").strip()
    if target:
        dest = Path(target)
        if not dest.is_absolute() or dest.suffix.lower() not in (".qgz", ".qgs"):
            return {"ok": False, "text": "Give the full path of a file that ends in .qgz or .qgs."}
        if not dest.parent.exists():
            return {"ok": False, "text": f"Folder '{dest.parent}' does not exist. Choose an existing folder."}
        current = Path(proj.fileName()) if proj.fileName() else None
        if dest.exists() and dest != current and not overwrite:
            return {"ok": False, "text": f"'{dest}' already exists. Choose a new name or set overwrite to true."}
        ok = proj.write(str(dest))
    else:
        if not proj.fileName():
            return {"ok": False, "text": "The project has not been saved yet. Provide a file path such as '/path/map.qgz'."}
        ok = proj.write()
    if not ok:
        return {"ok": False, "text": "Could not save the project. Check the path and folder permissions."}
    return {"ok": True, "text": f"Saved project to {proj.fileName()}."}


def save_copy(path: str = "", data: str = "", **_) -> dict:
    """Write the project as it is now, with unsaved changes, to a new file. The open project stays where it was.

    `data`: a new .gdb folder that takes the layers ArcGIS Pro can't read; the copy points there."""
    dest = Path((path or "").strip())
    if not dest.is_absolute() or dest.suffix.lower() not in (".qgz", ".qgs"):
        return {"ok": False, "text": "Give the full path of a file that ends in .qgz or .qgs."}
    if dest.exists():
        return {"ok": False, "text": f"'{dest}' already exists. Choose a new name."}
    if not dest.parent.is_dir():
        return {"ok": False, "text": f"Folder '{dest.parent}' does not exist. Choose an existing folder."}
    gdb = Path((data or "").strip())
    if data and (not gdb.is_absolute() or gdb.suffix.lower() != ".gdb" or gdb.exists() or dest.suffix.lower() != ".qgz"):
        return {"ok": False, "text": "The data goes into a new folder that ends in .gdb, next to a copy that ends in .qgz."}
    proj = QgsProject.instance()
    name, dirty = proj.fileName(), proj.isDirty()
    try:
        ok = proj.write(str(dest))
    finally:                       # QGIS moves to the new file when it saves; go back
        proj.setFileName(name)
        proj.setDirty(dirty)
    if not ok:
        return {"ok": False, "text": "Could not write the copy. Check the folder permissions."}
    moved = carry.data_for_arcgis(dest, gdb) if data else 0
    extra = f" The data of {moved} layer{'s' * (moved != 1)} ArcGIS Pro can't read went into {gdb}." if moved else ""
    return {"ok": True, "text": f"Saved a copy to {dest}. The open project was not changed.{extra}"}


def open_project(path: str = "", **_) -> dict:
    """Open an existing .qgz or .qgs project file in QGIS."""
    raw = (path or "").strip()
    if not raw:
        return {"ok": False, "text": "Provide the path to a .qgz or .qgs project file."}
    target = Path(raw)
    if not target.is_file():
        return {"ok": False, "text": f"Project file '{target}' does not exist."}
    if target.suffix.lower() not in (".qgz", ".qgs"):
        return {"ok": False, "text": f"'{target.name}' is not a QGIS project file. Choose a .qgz or .qgs file."}
    proj = QgsProject.instance()
    if not proj.read(str(target)):
        return {"ok": False, "text": f"Could not open project '{target}'."}
    return {
        "ok": True,
        "text": (
            f"Opened project '{target}' ({len(proj.mapLayers())} layer(s), "
            f"CRS {proj.crs().authid() or 'none'})."
        ),
    }


# --- unified registry -----------------------------------------------------

_STR = {"type": "string"}
_EXTENT = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 4,
    "maxItems": 4,
    "description": "[xmin, ymin, xmax, ymax] in project CRS",
}

TOOLS: dict[str, dict] = {
    "project_state": {
        "description": (
            "Snapshot of the open QGIS project: file, CRS, layer tree, feature counts, "
            "CRS mismatches, and print layouts."
        ),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "changes": False,
        "func": project_state,
    },
    "layer_info": {
        "description": (
            "Inspect one layer: fields with types and aliases, CRS, extent, feature count, "
            "renderer summary, and 3 sample rows."
        ),
        "parameters": {
            "type": "object",
            "properties": {"layer": {"type": "string", "description": "Layer name or id"}},
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": layer_info,
    },
    "query_features": {
        "description": "Count and sample features on a vector layer matching a QGIS expression.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "expression": {"type": "string", "description": "QGIS filter expression (blank = all features)"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": "Max sample rows (default 20)",
                },
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": query_features,
    },
    "unique_values": {
        "description": "List distinct values of one attribute field on a vector layer.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "field": {"type": "string", "description": "Attribute field name"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Max values (default 50)",
                },
            },
            "required": ["layer", "field"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": unique_values,
    },
    "field_stats": {
        "description": (
            "Exact numbers over a whole layer: count, sum, min, max, mean and median of a number field, or of a measure "
            "such as $area or $length. With group: the same per value of another field."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "field": {"type": "string", "description": "Number field, or a QGIS expression such as $area. Empty: only count"},
                "expression": {"type": "string", "description": "Optional filter, such as \"type\" = 'park'"},
                "group": {"type": "string", "description": "Optional field to group by"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": field_stats,
    },
    "map_image": {
        "description": "Render the current map as a PNG image so you can inspect it.",
        "parameters": {
            "type": "object",
            "properties": {
                "width": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 2048,
                    "description": "Image width in pixels (default 800)",
                },
                "height": {
                    "type": "integer",
                    "minimum": 64,
                    "maximum": 2048,
                    "description": "Optional image height in pixels",
                },
                "layers": {"type": "array", "items": _STR, "description": "Optional layer names or ids to draw"},
                "extent": _EXTENT,
            },
            "additionalProperties": False,
        },
        "changes": False,
        "func": map_image,
    },
    "undo_last_change": {
        "description": (
            "Take back the last change you made to the open project, or the last few. Use it when the user says "
            "'undo' or doesn't like the result. Files that were written stay on disk."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "steps": {"type": "integer", "minimum": 1, "maximum": 20, "description": "How many changes to take back (default 1)"},
            },
            "additionalProperties": False,
        },
        "changes": True,
        "func": None,       # the server does it: it knows what was changed
    },
    "add_layer": {
        "description": "Load a vector or raster dataset from disk into the project.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path (or path|layername=name for GeoPackage/FileGDB)"},
                "name": {"type": "string", "description": "Optional display name in the layer tree"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": add_layer,
    },
    "add_background_map": {
        "description": "Put OpenStreetMap under all layers as a background map. Needs the internet.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "changes": True,
        "func": add_background_map,
    },
    "remove_layer": {
        "description": "Remove a layer from the open project.",
        "parameters": {
            "type": "object",
            "properties": {"layer": {"type": "string", "description": "Layer name or id"}},
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": remove_layer,
    },
    "rename_layer": {
        "description": "Rename a layer in the open project.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Current layer name or id"},
                "name": {"type": "string", "description": "New layer name"},
            },
            "required": ["layer", "name"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": rename_layer,
    },
    "set_visibility": {
        "description": "Show or hide a layer on the map.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "visible": {"type": "boolean", "description": "True to show, false to hide"},
            },
            "required": ["layer", "visible"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": set_visibility,
    },
    "move_layer": {
        "description": "Move a layer to a group (created if missing) and optional 0-based position.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "group": {"type": "string", "description": "Group name or 'Parent/Child' path (blank = top level)"},
                "position": {"type": "integer", "minimum": 0, "description": "0-based position inside the target group"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": move_layer,
    },
    "set_filter": {
        "description": "Set or clear a provider subset filter on a vector layer.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "expression": {"type": "string", "description": "Filter expression (empty string clears the filter)"},
            },
            "required": ["layer", "expression"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": set_filter,
    },
    "style_single": {
        "description": "Style a vector layer with one symbol (color, size in mm, opacity 0..1).",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "color": {"type": "string", "description": "Color name or #hex"},
                "size": {"type": "number", "description": "Point size, line width, or polygon outline width in mm"},
                "opacity": {"type": "number", "minimum": 0, "maximum": 1, "description": "Layer opacity from 0 to 1"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": style_single,
    },
    "style_categories": {
        "description": "Style a vector layer with one symbol per unique value of a field.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "field": {"type": "string", "description": "Attribute field name"},
                "colors": {
                    "anyOf": [
                        {"type": "array", "items": _STR},
                        {"type": "object", "additionalProperties": _STR},
                    ],
                    "description": "Optional list of colors or mapping of field values to colors",
                },
            },
            "required": ["layer", "field"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": style_categories,
    },
    "style_ranges": {
        "description": "Style a vector layer into graduated numeric value ranges.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "field": {"type": "string", "description": "Numeric attribute field name"},
                "classes": {
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 20,
                    "description": "Number of classes (default 5)",
                },
                "method": {
                    "type": "string",
                    "enum": ["equal_interval", "quantile", "jenks", "pretty", "stddev"],
                    "description": "Classification method (default quantile)",
                },
                "ramp": {"type": "string", "description": "Color ramp name (e.g. Blues, Viridis) or '#start,#end'"},
            },
            "required": ["layer", "field"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": style_ranges,
    },
    "label_layer": {
        "description": "Turn on or configure labels on a vector layer using a field or QGIS expression.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "field": {"type": "string", "description": "Attribute field to label with"},
                "expression": {"type": "string", "description": "QGIS expression to label with"},
                "size": {"type": "number", "description": "Font size in points (default 10)"},
                "color": {"type": "string", "description": "Text color name or #hex (default #000000)"},
                "halo": {
                    "anyOf": [{"type": "boolean"}, _STR],
                    "description": "True for a white halo, false for none, or a halo color string",
                },
                "enabled": {
                    "type": "boolean",
                    "description": "True to show labels, false to turn them off (default true)",
                },
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": label_layer,
    },
    "zoom_to": {
        "description": "Zoom the map view to a layer, to some of its features, or to an explicit [xmin, ymin, xmax, ymax] extent. With nothing given: the whole map.",
        "parameters": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or id"},
                "expression": {"type": "string", "description": "Only these features of the layer, such as \"name\" = 'Main St' or \"height\" = maximum(\"height\")"},
                "extent": _EXTENT,
            },
            "additionalProperties": False,
        },
        "changes": False,
        "func": zoom_to,
    },
    "set_project_crs": {
        "description": "Set the project coordinate reference system (e.g. 'EPSG:4326').",
        "parameters": {
            "type": "object",
            "properties": {"crs": {"type": "string", "description": "CRS code such as 'EPSG:4326' or WKT"}},
            "required": ["crs"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": set_project_crs,
    },
    "save_project": {
        "description": "Save the open QGIS project, optionally to a new .qgz or .qgs file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Optional target .qgz or .qgs path"},
                "overwrite": {"type": "boolean", "description": "Replace another existing project file (default false)"},
            },
            "additionalProperties": False,
        },
        "changes": True,
        "func": save_project,
    },
    "save_copy": {
        "description": "Write a copy of the open project, with unsaved changes, to a new file. The open project stays as it is.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "New .qgz or .qgs file"},
                           "data": {"type": "string", "description": "Only for ArcGIS Pro: new .gdb folder for the data of "
                                                                     "layers ArcGIS Pro can't read"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": save_copy,
    },
    "open_project": {
        "description": "Open an existing .qgz or .qgs project file in QGIS.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Path to a .qgz or .qgs file"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": open_project,
    },
}

TOOLS.update(processing_tools.TOOLS)
TOOLS.update(layout_tools.TOOLS)
TOOLS.update(compose.TOOLS)


def tool_specs() -> list[dict]:
    """Tool list in the contract format returned by GET /tools."""
    return [
        {
            "name": name,
            "description": spec["description"],
            "parameters": spec["parameters"],
            "changes": bool(spec["changes"]),
        }
        for name, spec in TOOLS.items()
    ]


def _check_schema(value, schema: dict, label: str) -> str:
    if "anyOf" in schema:
        if any(not _check_schema(value, sub, label) for sub in schema["anyOf"]):
            return ""
        return f"Argument '{label}' does not match an allowed type."
    expected = schema.get("type")
    if expected == "string" and not isinstance(value, str):
        return f"Argument '{label}' must be text."
    if expected == "boolean" and not isinstance(value, bool):
        return f"Argument '{label}' must be true or false."
    if expected == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
        return f"Argument '{label}' must be a whole number."
    if expected == "number" and (
        not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value))
    ):
        return f"Argument '{label}' must be a finite number."
    if expected == "array":
        if not isinstance(value, list):
            return f"Argument '{label}' must be a list."
        if "minItems" in schema and len(value) < schema["minItems"]:
            return f"Argument '{label}' must contain at least {schema['minItems']} item(s)."
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"Argument '{label}' must contain at most {schema['maxItems']} item(s)."
        if "items" in schema:
            for i, item in enumerate(value):
                if err := _check_schema(item, schema["items"], f"{label}[{i}]"):
                    return err
    if expected == "object":
        if not isinstance(value, dict):
            return f"Argument '{label}' must be an object."
        if isinstance(schema.get("additionalProperties"), dict):
            for k, v in value.items():
                if err := _check_schema(v, schema["additionalProperties"], f"{label}.{k}"):
                    return err
    if "enum" in schema and value not in schema["enum"]:
        choices = ", ".join(str(x) for x in schema["enum"])
        return f"Argument '{label}' must be one of: {choices}."
    if "minimum" in schema and isinstance(value, (int, float)) and value < schema["minimum"]:
        return f"Argument '{label}' must be at least {schema['minimum']}."
    if "maximum" in schema and isinstance(value, (int, float)) and value > schema["maximum"]:
        return f"Argument '{label}' must be at most {schema['maximum']}."
    return ""


def validate_args(name: str, args) -> str:
    """Validate tool arguments against the tool's JSON Schema; returns '' when valid."""
    if not isinstance(args, dict):
        return "Tool arguments must be a JSON object."
    schema = TOOLS[name]["parameters"]
    props = schema.get("properties") or {}
    for req in schema.get("required") or []:
        if req not in args or args[req] is None:
            return f"Missing required argument '{req}' for {name}."
    if schema.get("additionalProperties") is False:
        extra = [k for k in args if k not in props]
        if extra:
            allowed = ", ".join(sorted(props)) or "(none)"
            return f"Unknown argument(s) for {name}: {', '.join(extra)}. Accepted: {allowed}."
    for key, val in args.items():
        if val is None or key not in props:
            continue
        if err := _check_schema(val, props[key], key):
            return err
    return ""


def describe_action(name: str, args: dict) -> str:
    """One line for the approval question and the action log. It must show every file that is written."""
    a = dict(args) if isinstance(args, dict) else {}
    if layer := QgsProject.instance().mapLayer(str(a.get("layer") or "")):
        a["layer"] = layer.name()                 # an AI sends the long id, people know the name
    replace = ", replacing existing files" if a.get("overwrite") else ""
    descriptions = {
        "project_state": lambda: "Inspect project state",
        "layer_info": lambda: f"Inspect layer '{a.get('layer', '')}'",
        "query_features": lambda: f"Query features on '{a.get('layer', '')}'",
        "unique_values": lambda: f"List values of '{a.get('field', '')}' on '{a.get('layer', '')}'",
        "field_stats": lambda: f"Measure '{a.get('field') or 'features'}' on '{a.get('layer', '')}'",
        "map_image": lambda: "Capture map image",
        "find_algorithms": lambda: f"Search Processing tools for '{a.get('text', '')}'",
        "algorithm_help": lambda: f"Read help for {a.get('id', '')}",
        "run_algorithm": lambda: processing_tools.describe_run(**a),
        "add_layer": lambda: f"Add layer from '{a.get('path', '')}'",
        "add_background_map": lambda: "Add OpenStreetMap as a background map, loaded from the internet",
        "remove_layer": lambda: f"Remove layer '{a.get('layer', '')}'",
        "rename_layer": lambda: f"Rename layer '{a.get('layer', '')}' to '{a.get('name', '')}'",
        "set_visibility": lambda: f"{'Show' if a.get('visible') else 'Hide'} layer '{a.get('layer', '')}'",
        "move_layer": lambda: f"Move layer '{a.get('layer', '')}'",
        "set_filter": lambda: (
            f"Filter layer '{a.get('layer', '')}' with {a.get('expression')}" if a.get("expression") else f"Clear filter on '{a.get('layer', '')}'"
        ),
        "style_single": lambda: f"Style layer '{a.get('layer', '')}' with one symbol",
        "style_categories": lambda: f"Style layer '{a.get('layer', '')}' by '{a.get('field', '')}'",
        "style_ranges": lambda: f"Style layer '{a.get('layer', '')}' by ranges on '{a.get('field', '')}'",
        "label_layer": lambda: (
            f"Turn off labels on '{a.get('layer', '')}'"
            if a.get("enabled") is False
            else f"Label layer '{a.get('layer', '')}'"
        ),
        "zoom_to": lambda: f"Zoom to '{a.get('layer')}'" if a.get("layer") else "Zoom to map extent",
        "set_project_crs": lambda: f"Set project CRS to {a.get('crs', '')}",
        "save_project": lambda: f"Save project to '{a.get('path')}'{replace}" if a.get("path") else "Save project",
        "save_copy": lambda: f"Save a copy of the project to '{a.get('path', '')}'",
        "open_project": lambda: f"Close this project and open '{a.get('path', '')}'",
        "list_layouts": lambda: "List print layouts",
        "design_context": lambda: "Read what the page design needs to know",
        "compose_layout": lambda: (
            f"Build the page '{a.get('name', '')}'{', replacing the layout of that name' if a.get('replace') else ''}. "
            "Its map gets its own colours; the map window keeps yours"
        ),
        "layout_image": lambda: f"Preview layout '{a.get('name', '')}'",
        "export_layout": lambda: f"Export layout '{a.get('name', '')}' to '{a.get('path', '')}'{replace}",
    }
    builder = descriptions.get(name)
    text = " ".join((builder() if builder else f"Run {name}").split())   # a line break could hide the rest
    return text if len(text) <= 1500 else text[:1500] + "… (shortened)"


def execute_tool(
    name: str,
    args: dict,
    *,
    iface=None,
    on_done: Callable[[dict], None] | None = None,
    task_timeout_s: float = 600.0,
) -> dict | None:
    """Validate and execute a registered tool; returns a result dict or None when async."""
    if name not in TOOLS:
        known = ", ".join(sorted(TOOLS))
        return {"ok": False, "text": f"Unknown tool '{name}'. Available tools: {known}."}
    if err := validate_args(name, args):
        return {"ok": False, "text": err}
    try:
        if name == "run_algorithm":
            return processing_tools.run_algorithm(
                **args,
                on_done=on_done,
                timeout_s=task_timeout_s,
            )
        return TOOLS[name]["func"](iface=iface, **args)
    except ToolError as exc:
        return {"ok": False, "text": str(exc)}
    except Exception as exc:
        return {"ok": False, "text": f"Tool '{name}' failed: {exc}"}
