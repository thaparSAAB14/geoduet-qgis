"""The user's own logo, name and colour for the map pages. They stay in the settings folder of QGIS on this computer."""

from __future__ import annotations

import base64
import json
import math
import re
from pathlib import Path

from qgis.core import Qgis, QgsApplication
from qgis.gui import QgsColorButton
from qgis.PyQt.QtCore import QRectF, QSize, Qt
from qgis.PyQt.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap
from qgis.PyQt.QtSvg import QSvgRenderer
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

LONGEST = 1200                 # pixels: sharp in print, and small enough to travel inside the project file
SVG_LIMIT = 1_000_000
KINDS = "Pictures (*.svg *.png *.jpg *.jpeg *.webp *.bmp)"


def _folder() -> Path:
    return Path(QgsApplication.qgisSettingsDirPath()) / "geoduet"


def load() -> dict:
    """What was saved: name, color, and for a logo its file, its shape and how light it is. Empty when nothing was."""
    try:
        saved = json.loads((_folder() / "brand.json").read_text(encoding="utf-8"))
        logo = _folder() / str(saved.get("logo") or "-")
        found = {"name": str(saved.get("name") or "")[:80], "color": str(saved.get("color") or "")}
        if not re.fullmatch(r"#[0-9a-f]{6}", found["color"]):
            found["color"] = ""
        if logo.name in ("logo.svg", "logo.png") and logo.is_file():
            found |= {"logo": str(logo), "ratio": min(12.0, max(0.1, float(saved["ratio"]))), "tone": float(saved["tone"]), "solid": bool(saved["solid"])}
            if re.fullmatch(r"#[0-9a-f]{6}", str(saved.get("ground") or "")):
                found["ground"] = saved["ground"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    return {k: v for k, v in found.items() if v != ""}


def facts() -> dict:
    """The same without the file: a page design only needs to know its shape."""
    return {k: v for k, v in load().items() if k != "logo"}


def picture() -> tuple[str, object, float] | None:
    """The logo in the way a layout keeps it: inside the project, so that it is still there on another computer."""
    saved = load()
    if "logo" not in saved:
        return None
    path = Path(saved["logo"])
    kind = Qgis.PictureFormat.SVG if path.suffix == ".svg" else Qgis.PictureFormat.Raster
    return "base64:" + base64.b64encode(path.read_bytes()).decode(), kind, saved["ratio"]


def _drawn(path: Path, longest: int) -> QImage:
    """The picture with its transparency, at most this large."""
    if path.suffix.lower() == ".svg":
        if path.stat().st_size > SVG_LIMIT:
            raise ValueError("This SVG file is very large. Save the logo as a PNG picture and choose that.")
        drawing = QSvgRenderer(str(path))
        size = drawing.viewBoxF().size() if drawing.viewBoxF().isValid() and not drawing.viewBoxF().isEmpty() else drawing.defaultSize()
        if not drawing.isValid() or size.width() <= 0 or size.height() <= 0:
            raise ValueError("This SVG file can't be read. Save the logo as a PNG picture and choose that.")
        k = longest / max(size.width(), size.height())
        image = QImage(max(1, round(size.width() * k)), max(1, round(size.height() * k)), QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        drawing.render(painter, QRectF(0, 0, image.width(), image.height()))
        painter.end()
        return image
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    reader.setDecideFormatFromContent(True)
    image = reader.read()
    if image.isNull():
        raise ValueError("This picture can't be read. Choose a PNG, JPG or SVG file.")
    image = image.convertToFormat(QImage.Format.Format_ARGB32)
    return image.scaled(QSize(longest, longest), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation) \
        if max(image.width(), image.height()) > longest else image


def _far(a: QColor, b: QColor) -> int:
    return max(abs(a.red() - b.red()), abs(a.green() - b.green()), abs(a.blue() - b.blue()), abs(a.alpha() - b.alpha()))


def _ground(image: QImage) -> str:
    """The plain colour around a logo that has no clear background, or nothing."""
    x, y = image.width() - 1, image.height() - 1
    corners = [image.pixelColor(*at) for at in ((0, 0), (x, 0), (0, y), (x, y), (x // 2, 0), (x // 2, y))]
    return corners[0].name() if corners[0].alpha() > 250 and all(_far(c, corners[0]) < 12 for c in corners) else ""


def _trimmed(image: QImage, ground: str) -> QImage:
    """Without the empty edge that many logos have. It would make the logo look small and out of line."""
    small = image.scaled(QSize(160, 160), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    empty = QColor(ground)
    seen = [(x, y) for y in range(small.height()) for x in range(small.width())
            if (_far(small.pixelColor(x, y), empty) > 14 if ground else small.pixelColor(x, y).alpha() > 8)]
    if not seen:
        raise ValueError("This picture is empty. Choose another one.")
    kx, ky = image.width() / small.width(), image.height() / small.height()
    left, top = math.floor(min(x for x, _ in seen) * kx), math.floor(min(y for _, y in seen) * ky)
    right, bottom = math.ceil((max(x for x, _ in seen) + 1) * kx), math.ceil((max(y for _, y in seen) + 1) * ky)
    return image.copy(left, top, min(image.width(), right) - left, min(image.height(), bottom) - top)


def _nature(image: QImage) -> dict:
    """How light the logo is, whether it has a background of its own, and its main colour."""
    small = image.scaled(QSize(64, 64), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    light = weight = clear = 0.0
    hues: dict[int, list[float]] = {}
    for y in range(64):
        for x in range(64):
            c = small.pixelColor(x, y)
            a = c.alphaF()
            clear += a < 0.5
            light += a * (0.299 * c.redF() + 0.587 * c.greenF() + 0.114 * c.blueF())
            weight += a
            vivid = a * c.hsvSaturationF() * c.valueF()
            if vivid > 0.25:
                bin_ = hues.setdefault(int(c.hsvHueF() * 11.99), [0.0, 0.0, 0.0, 0.0])
                for i, v in enumerate((vivid, vivid * c.redF(), vivid * c.greenF(), vivid * c.blueF())):
                    bin_[i] += v
    main = max(hues.values(), default=None, key=lambda b: b[0])
    color = QColor.fromRgbF(*(v / main[0] for v in main[1:])).name() if main and main[0] > 40 else ""
    return {"tone": round(light / max(weight, 1e-6), 3), "solid": clear < 0.01 * 64 * 64, "color": color}


def look_at(path: str) -> dict:
    """What a picture would give: raises ValueError when it can't be used."""
    file = Path(path)
    if not file.is_file():
        raise ValueError("This picture isn't there any more. Choose it again.")
    image = _drawn(file, LONGEST)
    ground = _ground(image)
    if file.suffix.lower() != ".svg":
        image = _trimmed(image, ground)
    seen = _nature(image)
    return {"image": image, "ratio": round(image.width() / image.height(), 4), **seen, "solid": bool(ground) or seen["solid"], "ground": ground}


def save(name: str = "", color: str = "", logo: str = "") -> None:
    """Keep these. `logo` is a picture file, or the saved one to leave it as it is. Nothing at all takes everything away."""
    folder, old = _folder(), load()
    folder.mkdir(parents=True, exist_ok=True)
    kept = {"name": " ".join(name.split())[:80], "color": QColor(color).name() if color and QColor(color).isValid() else ""}
    if logo and logo == old.get("logo"):
        kept |= {"logo": Path(logo).name, "ratio": old["ratio"], "tone": old["tone"], "solid": old["solid"], "ground": old.get("ground", "")}
    elif logo:
        seen = look_at(logo)
        # first a whole new file, then the name: a full disk must not cost the old logo
        file = folder / ("logo.svg" if Path(logo).suffix.lower() == ".svg" else "logo.png")
        part = file.with_suffix(".part")
        if file.suffix == ".svg":
            part.write_bytes(Path(logo).read_bytes())
        elif not seen["image"].save(str(part), "PNG"):
            raise ValueError(f"The logo could not be saved in {folder}.")
        part.replace(file)
        kept |= {"logo": file.name, "ratio": seen["ratio"], "tone": seen["tone"], "solid": seen["solid"], "ground": seen["ground"]}
    part = folder / "brand.part"
    part.write_text(json.dumps(kept), encoding="utf-8")
    part.replace(folder / "brand.json")
    for other in ("logo.svg", "logo.png"):
        if other != kept.get("logo"):
            (folder / other).unlink(missing_ok=True)


class BrandDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Your logo on map pages")
        saved = load()
        self.logo = saved.get("logo", "")
        layout = QVBoxLayout(self)
        self.preview = QLabel(self)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(340, 110)
        self.preview.setStyleSheet("background: #ffffff; border: 1px solid #c4c4c4; color: #555555;")
        layout.addWidget(self.preview)
        row = QHBoxLayout()
        self.choose_btn = QPushButton("Choose picture…", self)
        self.choose_btn.clicked.connect(self._choose)
        self.remove_btn = QPushButton("Remove picture", self)
        self.remove_btn.clicked.connect(lambda: self.use(""))
        row.addWidget(self.choose_btn)
        row.addWidget(self.remove_btn)
        row.addStretch(1)
        layout.addLayout(row)
        form = QFormLayout()
        self.name = QLineEdit(saved.get("name", ""), self)
        self.name.setMaxLength(80)
        self.name.setPlaceholderText("Shown as the author of the map")
        self.color = QgsColorButton(self)
        self.color.setShowNull(True, "Colour of the design")
        self.color.setAllowOpacity(False)
        if saved.get("color"):
            self.color.setColor(QColor(saved["color"]))
        else:
            self.color.setToNull()
        form.addRow("Name", self.name)
        form.addRow("Colour", self.color)
        layout.addLayout(form)
        self.message = QLabel("", self)
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.use(self.logo, first=True)

    def _choose(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose your logo", "", KINDS)
        if path:
            self.use(path)

    def use(self, path: str, first: bool = False) -> None:
        """Show this picture. A new one also brings its main colour, if none was chosen yet."""
        self.message.setText("")
        if path:
            try:
                seen = look_at(path)
            except (OSError, ValueError) as exc:
                self.message.setText(str(exc))
                if not first:
                    return
                path = ""
            else:
                on = seen["ground"] or ("#2b2f33" if seen["tone"] > 0.82 and not seen["solid"] else "#ffffff")        # a white logo needs a dark ground
                self.preview.setStyleSheet(f"background: {on}; border: 1px solid #c4c4c4;")
                self.preview.setPixmap(QPixmap.fromImage(seen["image"]).scaled(
                    QSize(300, 90), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                if not first and seen["color"] and self.color.isNull():
                    self.color.setColor(QColor(seen["color"]))
        self.logo = path
        if not path:
            self.preview.setStyleSheet("background: #ffffff; border: 1px solid #c4c4c4; color: #555555;")
            self.preview.setText("No picture yet. PNG and SVG with a clear background look best.")
        self.remove_btn.setEnabled(bool(path))

    def _save(self) -> None:
        try:
            save(self.name.text(), "" if self.color.isNull() else self.color.color().name(), self.logo)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            return
        self.accept()
