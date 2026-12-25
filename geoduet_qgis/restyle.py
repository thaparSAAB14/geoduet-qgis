"""Give layers a second look for one page: an extra style per layer and a map theme that uses it. The first look stays."""

from __future__ import annotations

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsFillSymbol,
    QgsGraduatedSymbolRenderer,
    QgsLineSymbol,
    QgsMapThemeCollection,
    QgsMarkerSymbol,
    QgsProject,
    QgsRasterLayer,
    QgsRendererCategory,
    QgsRendererRange,
    QgsSimpleLineSymbolLayer,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsWkbTypes,
)
from qgis.PyQt.QtGui import QColor


def shade(stops: list[str], at: float) -> str:
    """A colour from a list of colours, at 0 for the first and 1 for the last."""
    if len(stops) == 1:
        return stops[0]
    pos = max(0.0, min(1.0, at)) * (len(stops) - 1)
    i = min(int(pos), len(stops) - 2)
    a, b, part = QColor(stops[i]), QColor(stops[i + 1]), pos - i
    mix = [round(x + (y - x) * part) for x, y in zip(a.getRgb(), b.getRgb())]
    return QColor(*mix).name(QColor.NameFormat.HexArgb if mix[3] < 255 else QColor.NameFormat.HexRgb)


def _line(color: str, width: float, look: dict) -> QgsLineSymbol:
    symbol = QgsLineSymbol.createSimple({
        "line_color": color, "line_width": str(width), "capstyle": "round", "joinstyle": "round",
        **({"use_custom_dash": "1", "customdash": look["dash"]} if look.get("dash") else {}),
    })
    if look.get("casing"):
        under = QgsSimpleLineSymbolLayer.create({
            "line_color": look["casing"], "line_width": str(width + look.get("casing_width", 0.3)),
            "capstyle": "round", "joinstyle": "round",
        })
        symbol.insertSymbolLayer(0, under)
        symbol.symbolLayer(1).setRenderingPass(1)
    return symbol


def _symbol(kind, old, look: dict, color: str, part: float):
    """The new symbol for one class. `part` is how wide its old line was, compared with the widest class."""
    if kind == QgsWkbTypes.LineGeometry:
        widths, colors = look.get("widths") or [look.get("width", 0.3)] * 2, look.get("colors")
        return _line(shade(colors, part) if colors else color, widths[0] + (widths[1] - widths[0]) * part, look)
    stroke = look.get("stroke")
    if kind == QgsWkbTypes.PolygonGeometry:
        return QgsFillSymbol.createSimple({
            "color": color, "outline_style": "solid" if stroke else "no", "outline_color": stroke or color,
            "outline_width": str(look.get("stroke_width", 0.1)), "joinstyle": "round",
        })
    size = old.size() if old is not None and look.get("size") is None else look.get("size", 2.0)
    return QgsMarkerSymbol.createSimple({
        "name": look.get("marker", "circle"), "color": color, "size": str(size), "outline_color": stroke or "#ffffff",
        "outline_width": str(look.get("stroke_width", 0.2)),
    })


def _recolour(layer: QgsVectorLayer, look: dict) -> bool:
    """Set a new renderer with the same classes. It is built here and not cloned: Python loses track of a clone when the
    layer throws it away, and then mistakes the next renderer at that address for the old one."""
    kind, old = layer.geometryType(), layer.renderer()
    base = look.get("color", "#888888")
    if isinstance(old, QgsSingleSymbolRenderer):
        layer.setRenderer(QgsSingleSymbolRenderer(_symbol(kind, old.symbol(), look, base, 1)))
        return True
    if not isinstance(old, (QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer)):
        return False
    ranges = isinstance(old, QgsGraduatedSymbolRenderer)
    items = old.ranges() if ranges else old.categories()
    widths = [i.symbol().width() if kind == QgsWkbTypes.LineGeometry else 1 for i in items]
    widest = max(widths, default=0) or 1
    fresh = []
    for i, item in enumerate(items):
        if ranges and look.get("ramp"):
            color = shade(look["ramp"], i / max(1, len(items) - 1))
        elif look.get("palette"):
            blank = not ranges and item.value() in ("", None)
            color = look.get("other", "#c9c9c9") if blank else look["palette"][i % len(look["palette"])]
        else:
            color = base
        symbol = _symbol(kind, item.symbol(), look, color, widths[i] / widest)
        fresh.append(QgsRendererRange(item.lowerValue(), item.upperValue(), symbol, item.label(), item.renderState()) if ranges
                     else QgsRendererCategory(item.value(), symbol, item.label(), item.renderState()))
    new = (QgsGraduatedSymbolRenderer if ranges else QgsCategorizedSymbolRenderer)(old.classAttribute(), fresh)
    new.setOrderBy(old.orderBy())
    new.setOrderByEnabled(old.orderByEnabled())
    if look.get("casing"):
        new.setUsingSymbolLevels(True)
    layer.setRenderer(new)
    return True


def _labels(layer: QgsVectorLayer, text: dict, as_format) -> None:
    labeling = layer.labeling()
    if not layer.labelsEnabled() or not isinstance(labeling, QgsVectorLayerSimpleLabeling):
        return
    settings = labeling.settings()
    settings.setFormat(as_format(text))
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))


def remember(name: str):
    """What the project has under this name now. Call the answer to put exactly that back."""
    project = QgsProject.instance()
    themes = project.mapThemeCollection()
    theme = themes.mapThemeState(name) if themes.hasMapTheme(name) else None
    kept = {i: v.styleManager().style(name) for i, v in project.mapLayers().items() if v.styleManager() and name in v.styleManager().styles()}

    def take_back() -> None:
        if themes.hasMapTheme(name):
            themes.removeMapTheme(name)
        for i, layer in project.mapLayers().items():
            styles = layer.styleManager()
            if styles is not None and name in styles.styles():
                if styles.currentStyle() == name:
                    styles.setCurrentStyle(next((s for s in styles.styles() if s != name), name))
                styles.removeStyle(name)
            if i in kept:
                styles.addStyle(name, kept[i])
        if theme is not None:
            themes.insert(name, theme)
    return take_back


def apply_look(name: str, looks: dict[str, dict], shown: list[str], as_format) -> list[str]:
    """Add the style `name` to the layers and a map theme of the same name. Returns notes for the user."""
    project, notes = QgsProject.instance(), []
    record = QgsMapThemeCollection.MapThemeRecord()
    for node in project.layerTreeRoot().findLayers():
        layer = node.layer()
        if layer is None or layer.id() not in shown:
            continue
        look, styles = looks.get(layer.id()), layer.styleManager()
        before = styles.currentStyle()
        if look:
            if name in styles.styles():
                if before == name:
                    before = next((s for s in styles.styles() if s != name), before)
                    styles.setCurrentStyle(before)
                styles.removeStyle(name)
            styles.addStyleFromLayer(name)
            styles.setCurrentStyle(name)
            try:
                if isinstance(layer, QgsVectorLayer):
                    if look.get("color") or look.get("ramp") or look.get("palette"):
                        if not _recolour(layer, look):
                            notes.append(f"'{layer.name()}' keeps its own colours, because its style is too special to recolour.")
                    if look.get("label"):
                        _labels(layer, look["label"], as_format)
                elif isinstance(layer, QgsRasterLayer) and "saturation" in look and layer.hueSaturationFilter():
                    layer.hueSaturationFilter().setSaturation(int(look["saturation"]))
                if "opacity" in look:
                    layer.setOpacity(float(look["opacity"]))
            finally:
                styles.setCurrentStyle(before)         # the map window keeps its own style, whatever happens
        entry = QgsMapThemeCollection.MapThemeLayerRecord(layer)
        entry.isVisible = True
        entry.usingCurrentStyle = True
        entry.currentStyle = name if look else before
        record.addLayerRecord(entry)
    themes = project.mapThemeCollection()
    if themes.hasMapTheme(name):
        themes.update(name, record)
    else:
        themes.insert(name, record)
    return notes
