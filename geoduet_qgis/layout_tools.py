"""Print layout inspection, preview rendering, and export tools."""

from __future__ import annotations

import base64
from pathlib import Path

from qgis.core import QgsLayoutExporter, QgsProject
from qgis.PyQt.QtCore import QBuffer, QIODevice, QSize
from qgis.PyQt.QtGui import QImage


def _enum(cls, group: str, name: str):
    holder = getattr(cls, group, None)
    if holder is not None and hasattr(holder, name):
        return getattr(holder, name)
    return getattr(cls, name)


_WRITE_ONLY = _enum(QIODevice, "OpenModeFlag", "WriteOnly")
_EXPORT_SUCCESS = _enum(QgsLayoutExporter, "ExportResult", "Success")


def image_to_png(image: QImage) -> bytes:
    """Encode a QImage as PNG bytes."""
    buf = QBuffer()
    buf.open(_WRITE_ONLY)
    try:
        image.save(buf, "PNG")
        return bytes(buf.data())
    finally:
        buf.close()


def _resolve_layout(name: str):
    layouts = QgsProject.instance().layoutManager().printLayouts()
    if not layouts:
        return None, "The project has no print layouts. Create a layout in QGIS first."
    wanted = (name or "").strip()
    if not wanted:
        names = ", ".join(lay.name() for lay in layouts)
        return None, f"Choose a layout name. Available layouts: {names}."
    for lay in layouts:
        if lay.name() == wanted:
            return lay, ""
    names = ", ".join(lay.name() for lay in layouts)
    return None, f"No layout named '{wanted}'. Available layouts: {names}."


def list_layouts(**_) -> dict:
    """List every print layout in the open project."""
    layouts = QgsProject.instance().layoutManager().printLayouts()
    if not layouts:
        return {"ok": True, "text": "The project has no print layouts."}
    lines = [f"Print layouts ({len(layouts)}):"]
    for lay in layouts:
        pages = lay.pageCollection()
        count = pages.pageCount()
        if count:
            size = pages.page(0).pageSize()
            dims = f"{size.width():.1f}x{size.height():.1f} mm"
        else:
            dims = "no pages"
        items = [i for i in lay.items() if hasattr(i, "displayName")]
        lines.append(f"  - {lay.name()} ({count} page{'s' if count != 1 else ''}, {dims}, {len(items)} items)")
    return {"ok": True, "text": "\n".join(lines)}


def layout_image(name: str = "", dpi: int = 100, page: int = 1, **_) -> dict:
    """Render one page of a print layout to a PNG image."""
    lay, err = _resolve_layout(name)
    if lay is None:
        return {"ok": False, "text": err}
    page_count = lay.pageCollection().pageCount()
    if page_count < 1:
        return {"ok": False, "text": f"Layout '{lay.name()}' has no pages."}
    page_num = int(page)
    if page_num < 1 or page_num > page_count:
        return {"ok": False, "text": f"Page {page_num} is out of range. '{lay.name()}' has {page_count} page(s)."}
    dpi_val = max(36, min(300, int(dpi)))
    image = QgsLayoutExporter(lay).renderPageToImage(page_num - 1, QSize(), float(dpi_val))
    if image.isNull():
        return {"ok": False, "text": f"Could not render page {page_num} of layout '{lay.name()}'."}
    png = image_to_png(image)
    return {
        "ok": True,
        "text": f"Rendered layout '{lay.name()}' page {page_num} ({image.width()}x{image.height()} px at {dpi_val} dpi).",
        "image": base64.b64encode(png).decode("ascii"),
    }


def export_layout(
    name: str = "",
    path: str = "",
    format: str = "",
    dpi: int = 150,
    overwrite: bool = False,
    **_,
) -> dict:
    """Export a print layout to PDF, PNG, SVG, or JPEG."""
    lay, err = _resolve_layout(name)
    if lay is None:
        return {"ok": False, "text": err}
    out_str = (path or "").strip()
    if not out_str:
        return {"ok": False, "text": "Provide a destination file path for the export."}
    out_path = Path(out_str)
    if not out_path.is_absolute():
        return {"ok": False, "text": f"Give the full path, not '{out_str}'."}
    if not out_path.parent.exists():
        return {"ok": False, "text": f"Folder '{out_path.parent}' does not exist. Choose an existing folder."}
    if out_path.exists() and not overwrite:
        return {"ok": False, "text": f"File '{out_path}' already exists. Choose a new path or set overwrite to true."}

    ending = out_path.suffix.lstrip(".").lower()
    fmt = (format or ending).strip().lower()
    if fmt not in ("pdf", "png", "svg", "jpg", "jpeg"):
        return {"ok": False, "text": "Unsupported export format. Use pdf, png, svg, or jpg."}
    if ending.replace("jpeg", "jpg") != fmt.replace("jpeg", "jpg"):
        return {"ok": False, "text": f"The file name must end in .{fmt}."}
    dpi_val = max(36, min(600, int(dpi)))
    exporter = QgsLayoutExporter(lay)
    if fmt == "pdf":
        settings = QgsLayoutExporter.PdfExportSettings()
        settings.dpi = float(dpi_val)
        res = exporter.exportToPdf(str(out_path), settings)
    elif fmt == "svg":
        settings = QgsLayoutExporter.SvgExportSettings()
        settings.dpi = float(dpi_val)
        res = exporter.exportToSvg(str(out_path), settings)
    else:
        settings = QgsLayoutExporter.ImageExportSettings()
        settings.dpi = float(dpi_val)
        res = exporter.exportToImage(str(out_path), settings)
    if res != _EXPORT_SUCCESS:
        return {"ok": False, "text": f"Exporting layout '{lay.name()}' to '{out_path}' failed. Check that the folder can be written to."}
    return {"ok": True, "text": f"Exported layout '{lay.name()}' as {fmt.upper()} to {out_path}."}


TOOLS = {
    "list_layouts": {
        "description": "List every print layout in the open project with page count and size.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "changes": False,
        "func": list_layouts,
    },
    "layout_image": {
        "description": "Render a print layout page as a PNG image so you can inspect it.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact name of the print layout"},
                "dpi": {"type": "integer", "minimum": 36, "maximum": 300, "description": "Image resolution (default 100)"},
                "page": {"type": "integer", "minimum": 1, "description": "1-based page number (default 1)"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": layout_image,
    },
    "export_layout": {
        "description": "Export a print layout to a PDF, PNG, SVG, or JPG file on disk.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact name of the print layout"},
                "path": {"type": "string", "description": "Destination file path"},
                "format": {
                    "type": "string",
                    "enum": ["pdf", "png", "svg", "jpg", "jpeg"],
                    "description": "File format; inferred from path if omitted",
                },
                "dpi": {"type": "integer", "minimum": 36, "maximum": 600, "description": "Export resolution (default 150)"},
                "overwrite": {"type": "boolean", "description": "Replace an existing file (default false)"},
            },
            "required": ["name", "path"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": export_layout,
    },
}
