"""Build a print layout from a plain description: measure the text, fit the map, then place every item on the page."""

from __future__ import annotations

import base64
import json
import re
import math
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsMessageLog,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsFillSymbol,
    QgsGeometry,
    QgsExpressionContextUtils,
    QgsGradientFillSymbolLayer,
    QgsGraduatedSymbolRenderer,
    QgsLayerTreeGroup,
    QgsLayoutItem,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemMapGrid,
    QgsLayoutItemPicture,
    QgsLayoutItemScaleBar,
    QgsLayoutItemShape,
    QgsLayoutMeasurement,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsLayoutUtils,
    QgsLegendRenderer,
    QgsLegendStyle,
    QgsLineSymbol,
    QgsMapLayer,
    QgsPointXY,
    QgsPrintLayout,
    QgsProject,
    QgsProperty,
    QgsRasterLayer,
    QgsReadWriteContext,
    QgsRectangle,
    QgsSingleSymbolRenderer,
    QgsSymbolLayer,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsTextRenderer,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QByteArray, QSizeF, Qt
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter

from . import brand, restyle

_MM = Qgis.LayoutUnit.Millimeters
LEGEND_PART = getattr(Qgis, "LegendComponent", None) or QgsLegendStyle.Style   # QGIS 3.40 has the old name
_DPI = 600.0   # text is measured at this resolution, so that rounding does not show
_NICE = (1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 7.5, 8, 10)
_ALIGN = {"left": Qt.AlignmentFlag.AlignLeft, "center": Qt.AlignmentFlag.AlignHCenter, "right": Qt.AlignmentFlag.AlignRight}
_NORTH = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 30"><path d="M10 0 18 28 10 22.5z" fill="{c}"/>'
          '<path d="M10 1.8 3 26.2 10 21.3z" fill="none" stroke="{c}" stroke-width="1.3" stroke-linejoin="miter"/></svg>')


# --- text ---------------------------------------------------------------------------------------

def install_fonts(paths: list[str]) -> list[str]:
    """Add the design's fonts to QGIS, so that the layout looks the same the next time it is opened."""
    missing = []
    try:
        known = QFontDatabase()      # Qt 5 wants an object
    except TypeError:
        known = QFontDatabase        # Qt 6 has only the class
    for path in map(Path, paths):
        family, _, style = path.stem.partition("-")
        if any(f.replace(" ", "") == family and style in known.styles(f) for f in known.families()):
            continue
        ok = path.is_file() and QgsApplication.fontManager().installFontsFromData(
            QByteArray(path.read_bytes()), path.name, path.suffix.lstrip("."))[0]
        if not ok:
            missing.append(path.stem)
    return missing


def text_format(t: dict) -> QgsTextFormat:
    fmt, font = QgsTextFormat(), QFont(t.get("font", "Open Sans"))
    if t.get("style"):
        font.setStyleName(t["style"])
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, float(t.get("tracking", 0)))
    fmt.setFont(font)
    if t.get("style"):
        fmt.setNamedStyle(t["style"])
    fmt.setSize(float(t.get("size", 8)))
    fmt.setSizeUnit(Qgis.RenderUnit.Points)
    fmt.setColor(QColor(t.get("color", "#222222")))
    fmt.setLineHeight(float(t.get("line", 1.2)))
    if t.get("caps"):
        fmt.setCapitalization(Qgis.Capitalization.AllUppercase)
    if t.get("halo"):
        halo = QgsTextBufferSettings()
        halo.setEnabled(True)
        halo.setSize(float(t.get("halo_size", 0.7)))
        halo.setSizeUnit(Qgis.RenderUnit.Millimeters)
        halo.setColor(QColor(t["halo"]))
        fmt.setBuffer(halo)
    return fmt


class _Ruler:
    """Measures text in millimetres."""

    def __init__(self, layout) -> None:
        self.image = QImage(8, 8, QImage.Format.Format_ARGB32)
        self.image.setDotsPerMeterX(round(_DPI / 0.0254))
        self.image.setDotsPerMeterY(round(_DPI / 0.0254))
        self.painter = QPainter(self.image)
        self.context = QgsLayoutUtils.createRenderContextForLayout(layout, self.painter, _DPI)
        self.px = _DPI / 25.4

    def height(self, t: dict, text: str, width: float) -> float:
        return QgsTextRenderer.textHeight(
            self.context, text_format(t), text.split("\n"), Qgis.TextLayoutMode.Rectangle, None,
            Qgis.TextRendererFlag.WrapLines, width * self.px) / self.px

    def width(self, t: dict, text: str) -> float:
        return QgsTextRenderer.textWidth(self.context, text_format(t), text.split("\n")) / self.px

    def line(self, t: dict) -> float:
        return self.height(t, "Hg", 10_000)

    def fit(self, t: dict, text: str, width: float) -> dict:
        """Make the text smaller until its longest word fits the width and it needs no more than the allowed lines."""
        size, least = float(t["size"]), float(t.get("min_size", t["size"]))
        while True:
            now = {**t, "size": size}
            wide = max((self.width(now, w) for w in text.split()), default=0) > width
            tall = self.height(now, text, width) > self.line(now) * (t.get("lines", 99) - 1) * t.get("line", 1.2) + self.line(now) * 1.1
            if size <= least or not (wide or tall):
                return now
            size = max(least, size * 0.96)

    def close(self) -> None:
        self.painter.end()


# --- the page -----------------------------------------------------------------------------------

def _place(item, x: float, y: float, w: float, h: float) -> None:
    item.attemptMove(QgsLayoutPoint(x, y, _MM))
    item.attemptResize(QgsLayoutSize(w, h, _MM))


class _Page:
    def __init__(self, spec: dict, layout: QgsPrintLayout) -> None:
        self.spec, self.layout, self.ruler, self.notes = spec, layout, _Ruler(layout), []
        self.map: QgsLayoutItemMap | None = None
        self.done: dict[str, tuple[float, float, float, float]] = {}

    def add(self, item, name: str):
        self.layout.addLayoutItem(item)
        item.setId(name)
        return item

    # one method per kind of item; each returns the height it needs when it stands in a column

    def shape(self, s: dict, x: float, y: float, w: float, h: float) -> float:
        item = self.add(QgsLayoutItemShape(self.layout), s.get("name", "Shape"))
        item.setShapeType(QgsLayoutItemShape.Shape.Ellipse if s.get("round") else QgsLayoutItemShape.Shape.Rectangle)
        stroke = s.get("stroke")
        symbol = QgsFillSymbol.createSimple({
            "color": s.get("fill", "#00000000"), "style": "solid" if s.get("fill") else "no",
            "outline_style": "solid" if stroke else "no", "outline_color": stroke or "#000000",
            "outline_width": str(s.get("stroke_width", 0.2)), "joinstyle": "miter",
        })
        if s.get("fade"):   # from solid to clear, so that text on a map stays readable
            start, end = {"down": ((0.5, 0), (0.5, 1)), "up": ((0.5, 1), (0.5, 0)), "right": ((0, 0.5), (1, 0.5)),
                          "left": ((1, 0.5), (0, 0.5))}[s["fade"]]
            clear = QColor(s["fill"])
            clear.setAlpha(0)
            fade = QgsGradientFillSymbolLayer(QColor(s["fill"]), clear)
            fade.setReferencePoint1(_point(start))
            fade.setReferencePoint2(_point(end))
            symbol.changeSymbolLayer(0, fade)
        item.setSymbol(symbol)
        if s.get("radius"):
            item.setCornerRadius(QgsLayoutMeasurement(float(s["radius"]), _MM))
        if "opacity" in s:
            item.setItemOpacity(float(s["opacity"]))
        _place(item, x, y, w, h)
        return h

    def text(self, t: dict, x: float, y: float, w: float, h: float = 0) -> float:
        t = self.ruler.fit(t, t["text"], w) if t.get("lines") else t
        tall = self.ruler.height(t, t["text"], w) + 0.6
        item = self.add(QgsLayoutItemLabel(self.layout), t.get("name", "Text"))
        item.setText(t["text"].replace("[%", "[% '[%' %]"))          # a title is a title, also when it looks like a formula
        item.setTextFormat(text_format(t))
        item.setMarginX(0)
        item.setMarginY(0)
        item.setHAlign(_ALIGN[t.get("align", "left")])
        item.setVAlign(Qt.AlignmentFlag.AlignTop)
        if t.get("rotate"):
            item.setItemRotation(float(t["rotate"]))
        _place(item, x, y, w, max(tall, h))
        return tall

    def rule(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        thick, long = s.get("thick", 0.3), min(w, s.get("width", w))
        left = {"left": x, "center": x + (w - long) / 2, "right": x + w - long}[s.get("align", "left")]
        return self.shape({"name": "Rule", "fill": s["color"]}, left, y, long, thick)

    def scalebar(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        item = self.add(QgsLayoutItemScaleBar(self.layout), "Scale bar")
        item.setLinkedMap(self.map)
        item.setStyle(s.get("look", "Single Box"))
        miles = s.get("units") == "miles"
        per_mm = _metres_per_mm(self.map)
        parts = int(s.get("parts", 2))
        long = per_mm * min(w * 0.8, s.get("width", 40))        # metres the whole bar may cover
        unit, size = (("km", 1000) if long >= 2000 else ("m", 1)) if not miles else (("mi", 1609.344) if long >= 1609 else ("ft", 0.3048))
        step = _nice_below(long / parts / size)
        item.setUnits({"km": Qgis.DistanceUnit.Kilometers, "m": Qgis.DistanceUnit.Meters, "mi": Qgis.DistanceUnit.Miles,
                       "ft": Qgis.DistanceUnit.Feet}[unit])
        item.setMapUnitsPerScaleBarUnit(1)
        item.setUnitLabel(unit if Qgis.QGIS_VERSION_INT < 40300 else f" {unit}")   # QGIS 4.4 no longer adds the space itself
        item.setNumberOfSegments(parts)
        item.setNumberOfSegmentsLeft(0)
        item.setUnitsPerSegment(step)
        item.setHeight(float(s.get("thick", 1.1)))
        item.setLabelBarSpace(float(s.get("gap", 1.1)))
        item.setBoxContentSpace(0.3)
        item.setTextFormat(text_format(s["text"]))
        dark, light = s.get("color", "#222222"), s.get("light", "#ffffff")
        item.setFillSymbol(QgsFillSymbol.createSimple({"color": dark, "outline_style": "no"}))
        item.setAlternateFillSymbol(QgsFillSymbol.createSimple({"color": light, "outline_style": "no"}))
        for change in (item.setLineSymbol, item.setDivisionLineSymbol, item.setSubdivisionLineSymbol):
            change(QgsLineSymbol.createSimple({"line_color": dark, "line_width": str(s.get("line", 0.2)), "joinstyle": "miter"}))
        item.update()
        size_mm = item.minimumSize()
        left = {"left": x - 0.3, "center": x + (w - size_mm.width()) / 2, "right": x + w - size_mm.width()}[s.get("align", "left")]
        _place(item, left, y, size_mm.width(), size_mm.height())
        return size_mm.height()

    def north(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        tall = float(s.get("size", 9))
        wide = tall * 2 / 3
        item = self.add(QgsLayoutItemPicture(self.layout), "North arrow")
        svg = _NORTH.format(c=_color(s.get("color", "#222222")))
        item.setPicturePath("base64:" + base64.b64encode(svg.encode()).decode(), Qgis.PictureFormat.SVG)
        item.setLinkedMap(self.map)
        item.setNorthMode(QgsLayoutItemPicture.NorthMode.TrueNorth)
        left = {"left": x, "center": x + (w - wide) / 2, "right": x + w - wide}[s.get("align", "left")]
        _place(item, left, y, wide, tall)
        return tall

    def logo(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        """The user's own logo. The page description only says where it goes; the picture is the one saved in the panel."""
        saved = brand.picture()
        if saved is None:
            return 0
        data, kind, ratio = saved
        wide, tall = (float(v) for v in s["size"])
        wide = min(wide, tall * ratio)
        tall, pad = wide / ratio, float(s.get("pad", 0))
        all_wide = wide + 2 * pad
        left = {"left": x, "center": x + (w - all_wide) / 2, "right": x + w - all_wide}[s.get("align", "left")]
        if s.get("plate"):
            self.shape({"name": "Logo ground", "fill": _color(s["plate"]), "radius": s.get("radius", 0)}, left, y, all_wide, tall + 2 * pad)
        item = self.add(QgsLayoutItemPicture(self.layout), "Logo")
        item.setPicturePath(data, kind)
        item.setResizeMode(QgsLayoutItemPicture.ResizeMode.Zoom)
        _place(item, left + pad, y + pad, wide, tall)
        return tall + 2 * pad

    def legend(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        item = self.add(QgsLayoutItemLegend(self.layout), "Legend")
        item.setLinkedMap(self.map)
        item.setAutoUpdateModel(False)
        item.setResizeToContents(True)
        root = item.model().rootGroup()
        wanted = {e["layer"]: e for e in s["layers"]}
        _keep(root, wanted, s)
        for part, look in s["styles"].items():
            style = item.style(getattr(LEGEND_PART, part))
            style.setTextFormat(text_format(look))
            item.setStyle(getattr(LEGEND_PART, part), style)
        side = QgsLegendStyle.Side
        for part, where, gap in (("Group", side.Top, 0), ("Subgroup", side.Top, s.get("between", 3.2)), ("Subgroup", side.Bottom, 0.4),
                                 ("Symbol", side.Top, s.get("gap", 1.3)), ("SymbolLabel", side.Left, s.get("label_gap", 2)),
                                 ("SymbolLabel", side.Top, s.get("gap", 1.3))):
            item.setStyleMargin(getattr(LEGEND_PART, part), where, gap)
        item.setBoxSpace(0)
        item.setSymbolWidth(s.get("symbol", [6, 3.4])[0])
        item.setSymbolHeight(s.get("symbol", [6, 3.4])[1])
        item.setColumnCount(int(s.get("columns", 1)))
        item.setColumnSpace(6)
        item.setSplitLayer(True)
        item.setBackgroundEnabled(False)
        size = self.measure(item)
        if size.width() > w + 0.5:   # long names: wrap them instead of running off the page
            letters = max(8, int(w / (size.width() / max(len(t) for t in _legend_words(root)))) - 3)
            _wrap(root, item.model(), letters)
            item.setWrapString("\\n")
            size = self.measure(item)
        # the first heading brings its own space above it; start flush with the column
        first = root.findLayers()[:1]
        lead = s.get("between", 3.2) if first and QgsLegendRenderer.nodeLegendStyle(first[0], item.model()) == LEGEND_PART.Subgroup else 0
        item.attemptMove(QgsLayoutPoint(x, y - lead, _MM))
        return size.height() - lead

    def measure(self, item: QgsLayoutItemLegend) -> QSizeF:
        """QGIS only knows the size of a legend after drawing it once, so ask its renderer directly."""
        item.updateLegend()
        size = QgsLegendRenderer(item.model(), item.legendSettings()).minimumSize(self.ruler.context)
        item.attemptResize(QgsLayoutSize(size.width(), size.height(), _MM))
        return size

    def table(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        """Small facts: a grey name and a value, one per row."""
        left, at = s.get("left", w * 0.32), y
        for label, value in s["rows"]:
            value = value.replace("{scale}", self.scale_text())
            a = self.text({**s["label"], "text": label, "name": label}, x, at, left - 1.5)
            b = self.text({**s["value"], "text": value, "name": f"{label} text"}, x + left, at, w - left)
            at += max(a, b) + s.get("gap", 0.7)
        return at - y - s.get("gap", 0.7)

    def inset(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        tall = float(s["height"])
        layers = _world_layers(s)
        if not layers:
            return 0
        try:
            middle, area, home = _home(self.map, layers[0])
            crs = QgsCoordinateReferenceSystem.fromProj(
                f"+proj=laea +lat_0={middle.y():.2f} +lon_0={middle.x():.2f} +datum=WGS84 +units=m")
            to = QgsCoordinateTransform(layers[0].crs(), crs, QgsProject.instance())
            box, spot = to.transformBoundingBox(area), to.transform(QgsPointXY(middle))
        except (QgsCsException, ValueError):
            self.notes.append("The small locator map was left out, because the map's place on the earth isn't known.")
            return 0
        item = self.add(QgsLayoutItemMap(self.layout), "Locator map")
        _place(item, x, y, w, tall)
        item.setKeepLayerSet(True)
        item.setLayers(layers)
        item.setBackgroundColor(QColor(s["sea"]))
        QgsExpressionContextUtils.setLayoutItemVariable(item, "geoduet_home", home)
        item.setCrs(crs)
        box.scale(1.15)
        item.zoomToExtent(box)
        now = item.extent()
        px, py = (spot.x() - now.xMinimum()) / now.width() * w, (now.yMaximum() - spot.y()) / now.height() * tall
        dot = float(s.get("dot", 2.2))
        self.shape({"name": "Here", "round": True, "fill": s["here"], "stroke": s["sea"], "stroke_width": 0.35},
                   x + px - dot / 2, y + py - dot / 2, dot, dot)
        if s.get("frame"):
            self.shape({"name": "Locator frame", "stroke": s["frame"], "stroke_width": 0.15}, x, y, w, tall)
        return tall

    def row(self, s: dict, x: float, y: float, w: float, h: float = 0) -> float:
        """Items side by side: each has its share of the width."""
        gap, tallest = s.get("gap", 4), 0.0
        shares = [c.get("share", 1) for c in s["items"]]
        each, at = (w - gap * (len(shares) - 1)) / sum(shares), x
        for child, share in zip(s["items"], shares):
            tallest = max(tallest, self.column(child, at, y, each * share))
            at += each * share + gap
        return tallest

    def column(self, s: dict, x: float, y: float, w: float) -> float:
        at = y
        for child in s.get("items", [s]) if s["type"] in ("column", "stack") else [s]:
            if child["type"] == "space":
                at += child["size"]
                continue
            if child["type"] == "text" and not child["text"].strip():
                continue
            at += getattr(self, child["type"])(child, x, at, w) + child.get("after", 0)
        return at - y

    def stack(self, s: dict) -> None:
        """A column whose height is known only after everything in it is measured. It can hang from the bottom."""
        x, y, w, h = s["box"]
        pad = s.get("pad", 0)
        before = set(self.layout.items())
        card = self.shape({"name": "Card", **s["card"]}, x, y, w, 10) if s.get("card") else 0
        first = next((i for i in self.layout.items() if i not in before), None) if card else None
        before = set(self.layout.items())
        tall = self.column(s, x + pad, y + pad, w - 2 * pad) + 2 * pad
        top = y if s.get("from", "top") == "top" else y + h - tall
        other = self.done.get(s.get("below", ""))
        spare = [i for i in s.get("items", []) if i.get("spare")]
        if spare and other and top < other[1] + other[3] + s.get("gap", 0):        # it would run into the column above: leave out what can be missed
            for item in self.layout.items():
                if item not in before and isinstance(item, QgsLayoutItem):
                    self.layout.removeLayoutItem(item)
            if first is not None:
                self.layout.removeLayoutItem(first)
            self.stack({**s, "items": [i for i in s["items"] if not i.get("spare")]})
            return
        if top != y:
            for item in self.layout.items():
                if item not in before and hasattr(item, "positionWithUnits"):
                    at = item.positionWithUnits()
                    item.attemptMove(QgsLayoutPoint(at.x(), at.y() + top - y, _MM))
        if first is not None:
            _place(first, x, top, w, tall)
        self.done[s["name"]] = (x, top, w, tall)
        if tall > h + 0.5:
            self.notes.append(f"'{s['name']}' needs {tall:.0f} mm but has {h:.0f} mm. Use a larger page, shorter text or fewer legend layers.")

    # the main map

    def main_map(self, s: dict) -> None:
        x, y, w, h = s["box"]
        item = self.map = self.add(QgsLayoutItemMap(self.layout), "Map")
        _place(item, x, y, w, h)
        crs = QgsCoordinateReferenceSystem()
        if s.get("crs"):
            crs.createFromUserInput(s["crs"])
        if not crs.isValid():
            crs = _project_crs()
        item.setCrs(crs)
        item.setBackgroundColor(QColor(s.get("background", "#ffffff")))
        if self.spec.get("theme"):
            item.setFollowVisibilityPreset(True)
            item.setFollowVisibilityPresetName(self.spec["theme"]["name"])
        focus = _focus(s.get("focus") or {}, crs)
        fx, fy, fw, fh = s.get("free") or s["box"]           # the part of the map that nothing covers
        if s.get("crop"):
            focus = _crop(focus, fw / fh)
        per_mm = max(focus.width() / fw, focus.height() / fh) * (1 if s.get("crop") else 1 + s.get("margin", 0.08))
        per_mm /= max(0.1, min(10.0, float(s.get("zoom") or 1)))
        item.setExtent(_around(focus.center(), per_mm, (x, y, w, h), (fx, fy, fw, fh)))
        if s.get("nice_scale", True) and not crs.isGeographic():
            scale = _nice_above(item.scale() / 1.02) if not s.get("crop") else _nice_below(item.scale())
            per_mm *= scale / item.scale()
            item.setExtent(_around(focus.center(), per_mm, (x, y, w, h), (fx, fy, fw, fh)))
        if s.get("frame"):
            item.setFrameEnabled(True)
            item.setFrameStrokeColor(QColor(s["frame"]))
            item.setFrameStrokeWidth(QgsLayoutMeasurement(float(s.get("frame_width", 0.3)), _MM))
        if s.get("graticule"):
            self.graticule(item, s["graticule"])
        self.layout.setReferenceMap(item)

    def graticule(self, item: QgsLayoutItemMap, s: dict) -> None:
        world = QgsCoordinateReferenceSystem("EPSG:4326")
        try:
            box = _box_in(item.extent(), item.crs(), world)
        except (QgsCsException, ValueError):
            self.notes.append("The degree grid was left out, because this map shows more than its coordinate system can.")
            return
        step = next((d for d in (30, 20, 10, 5, 2, 1, 0.5, 1 / 4, 1 / 6, 1 / 12, 1 / 30, 1 / 60, 1 / 120, 1 / 240, 1 / 360)
                     if min(box.width(), box.height()) / d >= 1.6), 1 / 720)
        grid = QgsLayoutItemMapGrid("Graticule", item)
        grid.setCrs(world)
        grid.setIntervalX(step)
        grid.setIntervalY(step)
        grid.setStyle(QgsLayoutItemMapGrid.GridStyle.Solid)
        grid.setLineSymbol(QgsLineSymbol.createSimple({"line_color": s["color"], "line_width": str(s.get("width", 0.1))}))
        grid.setAnnotationEnabled(s.get("labels", True))
        grid.setAnnotationFormat(QgsLayoutItemMapGrid.AnnotationFormat.CustomFormat)
        grid.setAnnotationExpression(
            f"to_dm(@grid_number, if(@grid_axis='x','x','y'), {0 if step >= 1 / 60 else 1}, 'aligned')" if step < 1
            else "concat(abs(round(@grid_number)), '°', if(@grid_axis='x', if(@grid_number<0,'W','E'), if(@grid_number<0,'S','N')))")
        grid.setAnnotationTextFormat(text_format(s["text"]))
        grid.setAnnotationFrameDistance(1.2)
        for edge in (QgsLayoutItemMapGrid.BorderSide.Left, QgsLayoutItemMapGrid.BorderSide.Right):
            grid.setAnnotationDirection(QgsLayoutItemMapGrid.AnnotationDirection.Vertical, edge)
            grid.setAnnotationDisplay(QgsLayoutItemMapGrid.DisplayMode.LatitudeOnly, edge)
        for edge in (QgsLayoutItemMapGrid.BorderSide.Top, QgsLayoutItemMapGrid.BorderSide.Bottom):
            grid.setAnnotationDisplay(QgsLayoutItemMapGrid.DisplayMode.LongitudeOnly, edge)
        item.grids().addGrid(grid)
        item.updateBoundingRect()

    def scale_text(self) -> str:
        return f"1:{round(self.map.scale()):,}"


def _color(text: str) -> str:
    """A colour as #aarrggbb, and nothing else: it goes into expressions and drawings."""
    color = QColor(str(text))
    if not color.isValid():
        raise ValueError(f"'{text}' is not a colour. Write it like #2f6f8f.")
    return color.name(QColor.NameFormat.HexRgb if color.alpha() == 255 else QColor.NameFormat.HexArgb)


def _project_crs() -> QgsCoordinateReferenceSystem:
    """The coordinate system of the project, or of its first layer that has one."""
    project = QgsProject.instance()
    if project.crs().isValid():
        return project.crs()
    layers = [n.layer() for n in project.layerTreeRoot().findLayers()]
    return next((v.crs() for v in layers if v is not None and v.isValid() and v.crs().isValid()), QgsCoordinateReferenceSystem())


def _box_in(box: QgsRectangle, source: QgsCoordinateReferenceSystem, crs: QgsCoordinateReferenceSystem) -> QgsRectangle:
    """The box in another coordinate system. Web maps end before the poles, so a world layer is cut to what `crs` can show."""
    project, world = QgsProject.instance(), QgsCoordinateReferenceSystem("EPSG:4326")

    def turned(part: QgsRectangle, start: QgsCoordinateReferenceSystem) -> QgsRectangle:
        out = QgsCoordinateTransform(start, crs, project).transformBoundingBox(part)
        if not all(math.isfinite(v) for v in (out.xMinimum(), out.yMinimum(), out.xMaximum(), out.yMaximum())):
            raise ValueError("This area can't be shown in the coordinate system of the map.")
        return out
    try:
        return turned(box, source)
    except (QgsCsException, ValueError):
        part = QgsCoordinateTransform(source, world, project).transformBoundingBox(box)
        if not crs.bounds().isEmpty():
            part = part.intersect(crs.bounds())
        if part.isNull():
            raise
        return turned(part, world)


def _point(xy: tuple[float, float]):
    from qgis.PyQt.QtCore import QPointF
    return QPointF(*xy)


def _nice_above(value: float) -> float:
    base = 10 ** math.floor(math.log10(value))
    return next(n * base for n in _NICE if n * base >= value)


def _nice_below(value: float) -> float:
    base = 10 ** math.floor(math.log10(value))
    return next(n * base for n in (10, 8, 5, 4, 3, 2.5, 2, 1.5, 1) if n * base <= value * 1.0001)


def _metres_per_mm(item: QgsLayoutItemMap) -> float:
    """Measured across the middle of the map on the ellipsoid, so that it is right in any coordinate system."""
    from qgis.core import QgsDistanceArea
    ruler, box = QgsDistanceArea(), item.extent()
    ruler.setSourceCrs(item.crs(), QgsProject.instance().transformContext())
    ruler.setEllipsoid("WGS84")
    y = box.center().y()
    length = ruler.measureLine(QgsPointXY(box.xMinimum(), y), QgsPointXY(box.xMaximum(), y))
    return ruler.convertLengthMeasurement(length, Qgis.DistanceUnit.Meters) / item.sizeWithUnits().width()


def _around(center: QgsPointXY, per_mm: float, box: tuple, free: tuple) -> QgsRectangle:
    """The extent of the whole map box that puts `center` in the middle of its free part."""
    x, y, w, h = box
    left = center.x() - (free[0] + free[2] / 2 - x) * per_mm
    top = center.y() + (free[1] + free[3] / 2 - y) * per_mm
    return QgsRectangle(left, top - h * per_mm, left + w * per_mm, top)


def _crop(box: QgsRectangle, ratio: float) -> QgsRectangle:
    """The largest part around the middle with these proportions: no empty paper beside the data."""
    w, h, c = box.width(), box.height(), box.center()
    w, h = (h * ratio, h) if w / h > ratio else (w, w / ratio)
    return QgsRectangle(c.x() - w / 2, c.y() - h / 2, c.x() + w / 2, c.y() + h / 2)


def _focus(s: dict, crs: QgsCoordinateReferenceSystem) -> QgsRectangle:
    project, box = QgsProject.instance(), QgsRectangle()
    if not crs.isValid():
        raise ValueError("This project has no coordinate system yet. Click 'No CRS' at the bottom right of QGIS, choose one, then try again.")
    if s.get("extent"):
        try:
            box = _box_in(QgsRectangle(*s["extent"]), QgsCoordinateReferenceSystem(s.get("crs") or "EPSG:4326"), crs)
        except QgsCsException:
            raise ValueError("This area can't be shown in the coordinate system of the project.") from None
    for ref in s.get("layers", []) if box.isNull() else []:
        layer = project.mapLayer(ref)
        if layer is not None and not layer.extent().isNull():
            try:
                box.combineExtentWith(_box_in(layer.extent(), layer.crs(), crs))
            except (QgsCsException, ValueError):
                continue                               # the other layers still say where the map is
    if box.isNull():
        raise ValueError("The map has nothing to show. Choose a layer to focus on, or zoom to the area in QGIS first.")
    return _with_room(box, crs.isGeographic())


def _with_room(box: QgsRectangle, degrees: bool) -> QgsRectangle:
    """A single point or a straight line has no width or height: show the land around it."""
    longest = max(box.width(), box.height())
    least = longest / 20 if longest > (1e-5 if degrees else 1) else 0.02 if degrees else 2000     # under a metre is a point too
    if box.width() < least or box.height() < least:
        c, w, h = box.center(), max(box.width(), least), max(box.height(), least)
        return QgsRectangle(c.x() - w / 2, c.y() - h / 2, c.x() + w / 2, c.y() + h / 2)
    return box


def _keep(group: QgsLayerTreeGroup, wanted: dict, s: dict) -> None:
    """Leave only the wanted layers in the legend, without their groups, under readable names."""
    found = {n.layerId(): n for n in group.findLayers()}
    kept = [found[i].clone() for i in wanted if i in found]
    group.removeAllChildren()
    for node in kept:
        entry, layer = wanted[node.layerId()], node.layer()
        node.setItemVisibilityChecked(True)
        node.setCustomProperty("cached_name", entry["name"])
        node.setCustomProperty("legend/title-label", entry["name"])
        classes = isinstance(layer, QgsRasterLayer) or (isinstance(layer, QgsVectorLayer) and isinstance(
            layer.renderer(), (QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer)))
        heading = classes and not entry.get("single")
        QgsLegendRenderer.setNodeLegendStyle(node, LEGEND_PART.Subgroup if heading else LEGEND_PART.Hidden)
        node.setCustomProperty("showFeatureCount", False)
        if entry.get("single"):
            node.setCustomProperty("legend/node-order", "0")
        if not classes or entry.get("single"):
            node.setCustomProperty("legend/label-0", entry["name"])
        group.addChildNode(node)


def _legend_words(root: QgsLayerTreeGroup) -> list[str]:
    words = [str(n.customProperty("legend/title-label", n.name())) for n in root.findLayers()]
    for node in root.findLayers():
        renderer = node.layer().renderer() if isinstance(node.layer(), QgsVectorLayer) else None
        words += [i.label() for i in renderer.legendSymbolItems()] if renderer else []
    return words or ["x"]


def _wrap(root: QgsLayerTreeGroup, model, letters: int) -> None:
    import textwrap
    for node in root.findLayers():
        name = str(node.customProperty("legend/title-label", node.name()))
        node.setCustomProperty("legend/title-label", "\\n".join(textwrap.wrap(name, letters)) or name)
        renderer = node.layer().renderer() if isinstance(node.layer(), QgsVectorLayer) else None
        for i, entry in enumerate(renderer.legendSymbolItems() if renderer else []):
            text = str(node.customProperty(f"legend/label-{i}", entry.label()))
            node.setCustomProperty(f"legend/label-{i}", "\\n".join(textwrap.wrap(text, letters)) or text)
        model.refreshLayerLegend(node)


def _world_layers(s: dict) -> list:
    """Countries from the world map that comes with QGIS. They are not shown in the layer list."""
    project = QgsProject.instance()
    path = Path(QgsApplication.pkgDataPath()) / "resources" / "data" / "world_map.gpkg"
    s = {**s, "home": _color(s["home"]), "land": _color(s["land"]), "sea": _color(s["sea"])}
    mark = f"{s['land']} {s['home']} {s['sea']}"
    layer = next((v for v in project.mapLayers().values() if v.customProperty("geoduet/locator") == mark), None)
    if layer is None:
        layer = QgsVectorLayer(f"{path}|layername=countries", "Countries", "ogr")
        if not layer.isValid():
            return []
        symbol = QgsFillSymbol.createSimple({"color": s["land"], "outline_color": s["sea"], "outline_width": "0.12"})
        symbol.symbolLayer(0).setDataDefinedProperty(QgsSymbolLayer.Property.FillColor, QgsProperty.fromExpression(
            f"if(\"iso_a2\" = @geoduet_home, '{s['home']}', '{s['land']}')"))
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        layer.setCustomProperty("geoduet/locator", mark)
        layer.setFlags(QgsMapLayer.LayerFlag.Private)
        project.addMapLayer(layer, False)
    return [layer]


def _home(item: QgsLayoutItemMap, countries: QgsVectorLayer):
    """The middle of the map in degrees, and the box of the country (its main part) around it."""
    to = QgsCoordinateTransform(item.crs(), countries.crs(), QgsProject.instance())
    middle = to.transform(item.extent().center())
    around = QgsRectangle(middle.x() - 6, max(-88, middle.y() - 5), middle.x() + 6, min(88, middle.y() + 5))
    spot, best = QgsGeometry.fromPointXY(middle), None
    for feature in countries.getFeatures(QgsRectangle(middle.x() - 1, middle.y() - 1, middle.x() + 1, middle.y() + 1)):
        for part in feature.geometry().asGeometryCollection():
            if part.distance(spot) < 0.5 and (best is None or part.distance(spot) < best[0]):
                best = (part.distance(spot), part.boundingBox(), feature["iso_a2"])
    if best is None:
        return middle, around, ""
    box = best[1]
    if box.width() > 60:                                   # Russia, Canada: the neighbourhood says more
        box = QgsRectangle(middle.x() - 25, max(-85, middle.y() - 15), middle.x() + 25, min(85, middle.y() + 15))
    box.combineExtentWith(QgsRectangle(middle.x() - 2, middle.y() - 1.5, middle.x() + 2, middle.y() + 1.5))
    return middle, box, best[2]


# --- the tools ----------------------------------------------------------------------------------

def design_context(iface=None, **_) -> dict:
    """What a design needs to know about the open project, as JSON."""
    project, world = QgsProject.instance(), QgsCoordinateReferenceSystem("EPSG:4326")

    def degrees(box, crs):
        if box.isNull() or not crs.isValid():         # one point has no size, but it has a place
            return None
        try:
            r = QgsCoordinateTransform(crs, world, project).transformBoundingBox(box)
        except Exception:
            return None
        return [r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum()]

    layers = []
    for node in project.layerTreeRoot().findLayers():
        layer = node.layer()
        if layer is None or not layer.isValid():
            continue
        info = {"id": layer.id(), "name": layer.name(), "visible": node.isVisible(), "extent": degrees(layer.extent(), layer.crs()),
                "kind": "raster" if isinstance(layer, QgsRasterLayer) else "vector" if isinstance(layer, QgsVectorLayer) else "other"}
        if isinstance(layer, QgsVectorLayer):
            renderer = layer.renderer()
            info |= {"geometry": {0: "point", 1: "line", 2: "polygon"}.get(int(layer.geometryType()), "none"),
                     "style": renderer.type() if renderer else "", "features": layer.featureCount(), "labels": layer.labelsEnabled(),
                     "classes": [i.label() for i in renderer.legendSymbolItems()][:40] if renderer else [],
                     "field": renderer.classAttribute() if hasattr(renderer, "classAttribute") else ""}
            index = layer.fields().indexOf(info["field"]) if info["field"] else -1
            if index >= 0 and layer.attributeAlias(index):
                info["field_alias"] = layer.attributeAlias(index)
            info["colors"] = [i.symbol().color().name() for i in renderer.legendSymbolItems()[:5] if i.symbol()] if renderer else []
        # Where the data comes from, for the source line on a page: a web address without passwords, or just the file's name.
        where = layer.publicSource() if layer.providerType() != "memory" else ""
        info |= {k: v for k, v in (("rights", [r.strip() for r in layer.metadata().rights() if r.strip()]),
                                   ("attribution", layer.serverProperties().attribution().strip()),
                                   ("url", where if "http" in where else re.split(r"[\\\\/]", where.split("|")[0])[-1][:80])) if v}
        layers.append(info)
    canvas = iface.mapCanvas() if iface is not None else None
    view = degrees(canvas.extent(), canvas.mapSettings().destinationCrs()) if canvas is not None else None
    crs = _project_crs()
    facts = {"title": project.title(), "file": project.baseName(), "crs": crs.authid(), "crs_name": crs.description(),
             "geographic": crs.isGeographic(), "view": view, "layers": layers,
             "background": project.backgroundColor().name(), "author": project.metadata().author().strip(),
             "layouts": [v.name() for v in project.layoutManager().printLayouts()], "brand": brand.facts()}
    return {"ok": True, "text": json.dumps(facts, ensure_ascii=False)}


def _save_template(layout, name: str) -> str:
    """Also save the page as a reusable .qpt in the QGIS profile, so it shows under Layout Manager > New from template. Never fails the build."""
    try:
        folder = Path(QgsApplication.qgisSettingsDirPath()) / "composer_templates"
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9 _-]+", "", name).strip() or "Map page"
        if layout.saveAsTemplate(str(folder / f"{safe}.qpt"), QgsReadWriteContext()):
            return f"Saved a reusable template '{safe}' you can pick in Layout Manager > New from template."
    except Exception as exc:
        QgsMessageLog.logMessage(f"Geoduet could not save the layout template: {exc}", "Geoduet", Qgis.MessageLevel.Warning)
    return ""


def compose_layout(name: str = "", spec: dict | None = None, replace: bool = False, template: bool = False, **_) -> dict:
    """Build the page. An existing layout of that name is only replaced when `replace` is true.
    With `template` true, also save it as a reusable .qpt in the QGIS profile (the Create button does this)."""
    project, manager = QgsProject.instance(), QgsProject.instance().layoutManager()
    name = name.strip()
    old = next((v for v in manager.printLayouts() if v.name() == name), None)
    if not name or not spec:
        return {"ok": False, "text": "Give the layout a name and a description."}
    if old is not None and not replace:
        return {"ok": False, "text": f"There is already a layout named '{name}'. Choose another name, or set replace to true."}
    before, was_dirty, take_back = set(project.mapLayers()), project.isDirty(), None
    missing = install_fonts(spec.get("fonts") or [])
    layout = QgsPrintLayout(project)
    layout.initializeDefaults()
    layout.setName(name)
    page = _Page(spec, layout)
    if missing:
        page.notes.append(f"These fonts could not be added, so another font is used: {', '.join(missing)}.")
    try:
        sheet = layout.pageCollection().page(0)
        sheet.setPageSize(QgsLayoutSize(*spec["page"], _MM))
        layout.pageCollection().setPageStyleSymbol(
            QgsFillSymbol.createSimple({"color": spec.get("background", "#ffffff"), "outline_style": "no"}))
        layout.renderContext().setDpi(float(spec.get("dpi", 300)))
        theme = spec.get("theme")
        if theme:
            take_back = restyle.remember(theme["name"])
            page.notes += restyle.apply_look(theme["name"], theme.get("looks") or {}, theme["layers"], text_format)
        for s in spec["items"]:
            if s["type"] == "map":
                page.main_map(s)
            elif s["type"] == "stack":
                page.stack(s)
            else:
                getattr(page, s["type"])(s, *s["box"])
    except Exception as exc:                           # leave the project as it was
        if take_back:
            take_back()
        project.removeMapLayers([i for i in project.mapLayers() if i not in before])
        project.setDirty(was_dirty)
        if isinstance(exc, QgsCsException):
            return {"ok": False, "text": "Part of this map can't be drawn in the coordinate system of the project. Zoom to a smaller area and try again."}
        if isinstance(exc, ValueError):
            return {"ok": False, "text": str(exc)}
        raise
    finally:
        page.ruler.close()
    if old is not None:
        manager.removeLayout(old)
    layout.undoStack().stack().clear()
    manager.addLayout(layout)
    if template:
        note = _save_template(layout, name)
        if note:
            page.notes.append(note)
    facts = [f"Built the layout '{name}' at scale {page.scale_text()} on {spec['page'][0]:.0f} x {spec['page'][1]:.0f} mm."]
    return {"ok": True, "text": "\n".join(facts + [f"Note: {n}" for n in page.notes])}


TOOLS = {
    "design_context": {
        "description": "Facts about the open project that a page design needs, as JSON: layers, classes, areas and the current view.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "changes": False,
        "func": design_context,
    },
    "compose_layout": {
        "description": "Build a print layout from a full page description. Used by design_map_layout; prefer that tool.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name of the new print layout"},
                "spec": {"type": "object", "description": "The page: size, fonts, map theme and items in millimetres"},
                "replace": {"type": "boolean", "description": "Replace a layout that has this name (default false)"},
            },
            "required": ["name", "spec"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": compose_layout,
    },
}
