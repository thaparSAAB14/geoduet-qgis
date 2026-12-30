"""Ready-made map pages panel: fetches design ideas from the Geoduet app and previews them without freezing QGIS."""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsFillSymbol,
    QgsLayoutExporter,
    QgsLayoutSize,
    QgsMapLayer,
    QgsPrintLayout,
    QgsProject,
)
from qgis.PyQt.QtCore import QByteArray, QPointF, QProcess, QRectF, QSettings, QSize, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QImage, QLinearGradient, QPainter, QPen, QPixmap
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import account, compose, layout_tools, native, restyle
from .brand import BrandDialog

AUTO_PAGE_KEY = "geoduet/auto_page"
AUTO_LAYOUT_NAME = "Map page"
DEBOUNCE_MS = 1500
RENDER_STEP_MS = 40
SOURCE_NOTE = " Data source left blank because none was found in the project."      # said once above the cards, not on each
SLOW_PREVIEW_S = 4.0          # QGIS stands still while it draws; after one slow preview the others stay sketches
PROCESS_TIMEOUT_MS = 30_000
CARD_COUNT = 4
MORE_COUNT = 48               # once the user asks for more, fetch the whole template catalogue to page through
THUMB_W = 220
THUMB_H = 148


def _auto_page_enabled() -> bool:
    val = QSettings().value(AUTO_PAGE_KEY, True)
    if isinstance(val, bool):
        return val
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(val)


def _is_converted_arcgis_project(project: QgsProject) -> bool:
    orig = project.originalPath() or ""
    return not project.fileName() and bool(orig) and Path(orig).suffix.lower() in native.PROJECT_FILES


def _collect_facts(iface=None) -> dict:
    """What compose.design_context() says about the project: the same facts an AI app gets."""
    raw = compose.design_context(iface=iface)
    return json.loads(raw["text"]) if raw.get("ok") else {"layers": []}


def _pen(color, width: float) -> QPen:
    pen = QPen(color if isinstance(color, QColor) else QColor(color))
    pen.setWidthF(float(width))
    return pen


def sketch_spec(spec: dict, max_w: int = THUMB_W, max_h: int = THUMB_H) -> QImage:
    """Draw a quick schematic sketch of a page description when a live render takes too long or is queued."""
    page = spec.get("page") or [297, 210]
    pw, ph = max(1.0, float(page[0])), max(1.0, float(page[1]))
    scale = min((max_w - 4) / pw, (max_h - 4) / ph)
    w, h = max(24, round(pw * scale)), max(24, round(ph * scale))
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(spec.get("background") or "#ffffff"))

    painter = QPainter(img)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        sx, sy = w / pw, h / ph

        def rect(box: list[float]) -> QRectF:
            return QRectF(box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy)

        def draw_stack_items(items: list[dict], x: float, y: float, bw: float, bh: float) -> None:
            cur_y = y + 2.0
            limit = y + bh - 2.0
            for child in items:
                if cur_y >= limit:
                    break
                kind = child.get("type")
                if kind == "space":
                    cur_y += max(1.5, float(child.get("size", 2)) * sy)
                elif kind == "text":
                    if not str(child.get("text") or "").strip():
                        continue
                    size_pt = float(child.get("size", 8))
                    bar_h = max(1.6, min(10.0, size_pt * 0.35 * sy))
                    bar_w = bw * (0.85 if size_pt >= 16 else 0.72 if size_pt >= 9 else 0.55)
                    col = QColor(child.get("color") or "#222222")
                    col.setAlpha(190 if size_pt >= 14 else 120)
                    align = child.get("align", "left")
                    bx = x + (bw - bar_w) / 2 if align == "center" else x + bw - bar_w if align == "right" else x
                    painter.fillRect(QRectF(bx, cur_y, bar_w, bar_h), col)
                    cur_y += bar_h + max(1.5, float(child.get("after", 1.5)) * sy)
                elif kind == "rule":
                    rw = min(bw, float(child.get("width", bw / sx)) * sx)
                    col = QColor(child.get("color") or "#888888")
                    painter.fillRect(QRectF(x, cur_y, rw, max(0.8, float(child.get("thick", 0.4)) * sy)), col)
                    cur_y += max(2.0, float(child.get("after", 2.0)) * sy)
                elif kind == "legend":
                    rows = min(4, max(1, len(child.get("layers") or [])))
                    for i in range(rows):
                        if cur_y + 3.0 > limit:
                            break
                        painter.fillRect(QRectF(x, cur_y, 5.0, 2.8), QColor("#6d8b99" if i % 2 == 0 else "#c98b5b"))
                        painter.fillRect(QRectF(x + 7.0, cur_y + 0.6, max(4.0, bw * 0.5), 1.6), QColor(120, 125, 130, 140))
                        cur_y += 4.2
                elif kind == "table":
                    for _ in (child.get("rows") or [])[:5]:
                        if cur_y + 2.5 > limit:
                            break
                        painter.fillRect(QRectF(x, cur_y, bw * 0.28, 1.4), QColor(130, 135, 140, 130))
                        painter.fillRect(QRectF(x + bw * 0.34, cur_y, bw * 0.52, 1.4), QColor(70, 80, 85, 150))
                        cur_y += 2.8
                elif kind == "inset":
                    ih = min(limit - cur_y, max(8.0, float(child.get("height", 20)) * sy))
                    painter.fillRect(QRectF(x, cur_y, bw, ih), QColor(child.get("land") or "#dce2e4"))
                    dot_col = QColor(child.get("here") or "#d2452d")
                    painter.fillRect(QRectF(x + bw * 0.45, cur_y + ih * 0.4, 3.0, 3.0), dot_col)
                    cur_y += ih + 2.5
                elif kind == "logo":
                    lw, lh = (float(v) * f for v, f in zip(child["size"], (sx, sy)))
                    align = child.get("align", "left")
                    lx = x + (bw - lw) / 2 if align == "center" else x + bw - lw if align == "right" else x
                    painter.fillRect(QRectF(lx, cur_y, lw, lh), QColor(150, 158, 163))
                    cur_y += lh + 2.0
                elif kind == "row":
                    painter.fillRect(QRectF(x, cur_y, bw * 0.42, 2.0), QColor(70, 80, 85, 170))
                    painter.fillRect(QRectF(x + bw - 5.0, cur_y - 1.5, 4.0, 5.0), QColor(70, 80, 85, 170))
                    cur_y += 5.5
                elif kind == "scalebar":
                    painter.fillRect(QRectF(x, cur_y, min(bw * 0.6, 26.0), 2.0), QColor(child.get("color") or "#333333"))
                    cur_y += 4.0

        for item in spec.get("items") or []:
            kind = item.get("type")
            box = item.get("box")
            if not box or len(box) != 4:
                continue
            r = rect(box)
            if kind == "map":
                bg = QColor(item.get("background") or "#e8edf0")
                painter.fillRect(r, bg)
                line_col = QColor(255, 255, 255, 45) if bg.lightness() < 90 else QColor(90, 115, 130, 55)
                painter.setPen(_pen(line_col, 1.0))
                painter.drawLine(QPointF(r.left() + r.width() * 0.15, r.top() + r.height() * 0.72),
                                 QPointF(r.left() + r.width() * 0.85, r.top() + r.height() * 0.28))
                painter.drawLine(QPointF(r.left() + r.width() * 0.25, r.top() + r.height() * 0.22),
                                 QPointF(r.left() + r.width() * 0.78, r.top() + r.height() * 0.80))
                if item.get("frame"):
                    painter.setPen(_pen(item["frame"], max(0.7, float(item.get("frame_width", 0.3)) * sx)))
                    painter.drawRect(r)
            elif kind == "shape":
                if item.get("fade") and item.get("fill"):
                    grad = QLinearGradient(r.topLeft(), r.bottomLeft())
                    c1, c2 = QColor(item["fill"]), QColor(item["fill"])
                    c2.setAlpha(0)
                    grad.setColorAt(0.0, c1)
                    grad.setColorAt(1.0, c2)
                    painter.fillRect(r, grad)
                elif item.get("fill"):
                    painter.fillRect(r, QColor(item["fill"]))
                if item.get("stroke"):
                    painter.setPen(_pen(item["stroke"], max(0.6, float(item.get("stroke_width", 0.25)) * sx)))
                    painter.drawRect(r)
            elif kind == "stack":
                card = item.get("card")
                if card and card.get("fill"):
                    c = QColor(card["fill"])
                    c.setAlphaF(float(card.get("opacity", 0.92)))
                    painter.fillRect(r, c)
                    if card.get("stroke"):
                        painter.setPen(_pen(card["stroke"], 0.7))
                        painter.drawRect(r)
                pad = float(item.get("pad", 0)) * sx
                draw_stack_items(item.get("items") or [], r.left() + pad, r.top() + pad,
                                 max(4.0, r.width() - 2 * pad), max(4.0, r.height() - 2 * pad))
            elif kind == "text" and str(item.get("text") or "").strip():
                painter.fillRect(QRectF(r.left(), r.top(), min(r.width(), 14.0), max(1.4, r.height() * 0.45)),
                                 QColor(item.get("color") or "#444444"))

        painter.setPen(_pen("#b8c0c4", 1.0))
        painter.drawRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0))
    finally:
        painter.end()
    return img


def _free_layout_name(base: str) -> str:
    existing = {lay.name() for lay in QgsProject.instance().layoutManager().printLayouts()}
    name, n = base, 1
    while name in existing:
        n += 1
        name = f"{base} ({n})"
    return name


def _safe_filename(text: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*]+', "_", text).strip(" ._")
    return clean or "map_page"


class _IdeaCard(QFrame):
    """One suggested page: preview picture, label, plain reason, and Add / Export buttons."""

    def __init__(self, idea: dict, on_add, on_export, parent=None) -> None:
        super().__init__(parent)
        self.idea = idea
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFrameShadow(QFrame.Shadow.Plain)

        box = QVBoxLayout(self)
        box.setContentsMargins(8, 8, 8, 8)
        box.setSpacing(6)

        self.picture = QLabel(self)
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.picture.setMinimumHeight(96)
        self.picture.setMaximumHeight(THUMB_H + 8)
        box.addWidget(self.picture)

        self.title_label = QLabel(str(idea.get("label") or "Map page"), self)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        font = self.title_label.font()
        font.setBold(True)
        self.title_label.setFont(font)
        box.addWidget(self.title_label)

        self.why_label = QLabel(str(idea.get("why") or "").replace(SOURCE_NOTE, ""), self)
        self.why_label.setTextFormat(Qt.TextFormat.PlainText)
        self.why_label.setWordWrap(True)
        box.addWidget(self.why_label)

        row = QHBoxLayout()
        row.setSpacing(6)
        if "spec" not in idea:                     # the free plan of the app names this design but doesn't make it
            self.picture.setText("Part of Geoduet Pro")
            plans_btn = QPushButton("See plans", self)
            plans_btn.clicked.connect(lambda: account.open_site(str(self.idea.get("pro") or "")))
            row.addWidget(plans_btn)
            box.addLayout(row)
            return
        self.add_btn = QPushButton("Add to project", self)
        self.export_btn = QPushButton("Export PDF", self)
        self.add_btn.clicked.connect(lambda: on_add(self.idea))
        self.export_btn.clicked.connect(lambda: on_export(self.idea))
        row.addWidget(self.add_btn)
        row.addWidget(self.export_btn)
        box.addLayout(row)

        self.set_image(sketch_spec(idea["spec"]), is_sketch=True)

    def set_image(self, image: QImage, is_sketch: bool = False, note: str = "") -> None:
        self.is_sketch = is_sketch
        pix = QPixmap.fromImage(image)
        if pix.width() > THUMB_W or pix.height() > THUMB_H:
            pix = pix.scaled(
                THUMB_W, THUMB_H,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.picture.setPixmap(pix)
        self.picture.setToolTip(note)


class Gallery(QWidget):
    """Map page gallery widget for the Geoduet dock panel."""

    def __init__(
        self,
        iface=None,
        parent=None,
        *,
        command_fn=None,
        debounce_ms: int = DEBOUNCE_MS,
        slow_preview_s: float = SLOW_PREVIEW_S,
    ) -> None:
        super().__init__(parent)
        self.iface = iface
        self._command_fn = command_fn or native.app_command
        self._debounce_ms = int(debounce_ms)
        self._slow_preview_s = float(slow_preview_s)

        self._closed = False
        self._busy = False
        self._run_id = 0
        self._render_gen = 0
        self._project_session = 0
        self._auto_done_session = -1
        self._request_count = CARD_COUNT
        self._page_offset = 0
        self._all_ideas: list[dict] = []
        self._cards: list[_IdeaCard] = []
        self._render_queue: list[tuple[int, _IdeaCard]] = []
        self._cards_dirty = False
        self._process: QProcess | None = None
        self._auto_bar_widget = None
        self._connections: list[tuple] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 4)
        root.setSpacing(8)

        self.auto_page_box = QCheckBox("Add a page automatically", self)
        self.auto_page_box.setToolTip("When you open an ArcGIS project that has no page yet, Geoduet adds the first idea as a layout.")
        self.auto_page_box.setChecked(_auto_page_enabled())
        self.auto_page_box.toggled.connect(self._on_auto_page_toggled)
        top = QHBoxLayout()
        top.addWidget(self.auto_page_box, 1)
        self.brand_btn = QPushButton("Your logo…", self)
        self.brand_btn.setToolTip("Put your logo, name and colour on the map pages. They stay on this computer.")
        self.brand_btn.clicked.connect(self._on_brand)
        top.addWidget(self.brand_btn)
        root.addLayout(top)

        self.status_label = QLabel("Add a layer to your project to see ready-made map pages.", self)
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.status_label)

        self.cards_host = QWidget(self)
        self.cards_layout = QVBoxLayout(self.cards_host)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(8)
        root.addWidget(self.cards_host)

        self.more_btn = QPushButton("More ideas", self)
        self.more_btn.setVisible(False)
        self.more_btn.clicked.connect(self._on_more_ideas)
        root.addWidget(self.more_btn)
        root.addStretch(1)

        self._reset_later = False
        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._start_refresh)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_next_card)

        self._proc_timer = QTimer(self)
        self._proc_timer.setSingleShot(True)
        self._proc_timer.timeout.connect(self._on_process_timeout)

        self._connect_project_signals()

    # --- signals & lifecycle -------------------------------------------------

    def _connect(self, signal, slot) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot))

    def _connect_project_signals(self) -> None:
        project = QgsProject.instance()
        self._connect(project.readProject, self._on_project_reset)
        self._connect(project.cleared, self._on_project_reset)
        self._connect(project.layersAdded, self._on_project_changed)
        self._connect(project.layersRemoved, self._on_project_changed)
        self._connect(project.crsChanged, self._on_project_changed)
        self._connect(project.metadataChanged, self._on_project_changed)
        tree = project.layerTreeRoot()
        if tree is not None:
            self._connect(tree.visibilityChanged, self._on_project_changed)
            self._connect(tree.layerOrderChanged, self._on_project_changed)

    def _on_brand(self) -> None:
        if BrandDialog(self.window()).exec():
            self._page_offset = 0
            self.refresh_soon()

    def _on_auto_page_toggled(self, checked: bool) -> None:
        QSettings().setValue(AUTO_PAGE_KEY, bool(checked))

    def _not_busy(self) -> None:
        self._busy = False
        if self._reset_later:
            self._reset_later = False
            QTimer.singleShot(0, self._on_project_reset)

    def _on_project_reset(self, *_) -> None:
        if self._closed:
            return
        if self._busy:                                   # another project was opened while a page was being drawn
            self._reset_later = True
            return
        self._project_session += 1
        self._request_count = CARD_COUNT
        self._page_offset = 0
        self._all_ideas = []
        self._cards_dirty = False
        self._clear_auto_bar()
        self._cancel_work()
        self._clear_cards()
        self._schedule_refresh()

    def _on_project_changed(self, *_) -> None:
        if self._closed or self._busy:
            return
        self._request_count = CARD_COUNT
        self._page_offset = 0
        self._cancel_work()
        self._schedule_refresh()

    def refresh_soon(self) -> None:
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        if self._closed:
            return
        if not self._cards and QgsProject.instance().mapLayers():
            self._set_status("Finding map page ideas…")
        self._debounce_timer.start(max(0, self._debounce_ms))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closed:
            return
        if self._cards_dirty and self._all_ideas:
            self._cards_dirty = False
            self._show_current_page()
            return
        if self._render_queue and not self._render_timer.isActive():
            self._render_timer.start(RENDER_STEP_MS)
            return
        if not self._all_ideas and self._process is None and not self._debounce_timer.isActive():
            self._start_refresh()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._render_timer.stop()

    def _cancel_work(self) -> None:
        self._render_timer.stop()
        self._render_queue.clear()
        self._render_gen += 1
        self._stop_process()

    def _stop_process(self) -> None:
        self._proc_timer.stop()
        proc = self._process
        self._process = None
        if proc is None:
            return
        try:
            proc.blockSignals(True)
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
                proc.waitForFinished(2000)
            proc.deleteLater()
        except RuntimeError:
            pass

    def shutdown(self) -> None:
        """Disconnect every signal, stop timers, and kill any running process."""
        if self._closed:
            return
        self._closed = True
        self._debounce_timer.stop()
        self._render_timer.stop()
        self._proc_timer.stop()
        self._render_queue.clear()
        self._stop_process()
        self._clear_auto_bar()
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connections.clear()

    # --- fetching ideas via QProcess -----------------------------------------

    def _should_auto_add(self) -> bool:
        project = QgsProject.instance()
        return (
            self.auto_page_box.isChecked()
            and self._auto_done_session != self._project_session
            and _is_converted_arcgis_project(project)
            and not project.layoutManager().printLayouts()
        )

    def _start_refresh(self) -> None:
        if self._closed:
            return
        want_auto = self._should_auto_add()
        if not self.isVisible() and not want_auto:
            return
        self._cancel_work()
        try:
            cmd = self._command_fn()
        except native.AppError as exc:
            self._clear_cards()
            self._set_status(str(exc))
            return
        facts = _collect_facts(self.iface)
        payload = json.dumps(facts, ensure_ascii=False).encode("utf-8")

        self._run_id += 1
        run_id = self._run_id
        proc = QProcess(self)
        self._process = proc

        def on_started() -> None:
            if run_id != self._run_id or self._closed or self._process is not proc:
                return
            proc.write(QByteArray(payload))
            proc.closeWriteChannel()

        def on_finished(exit_code: int, exit_status) -> None:
            self._on_process_finished(run_id, proc, exit_code, exit_status)

        def on_error(_err) -> None:
            if run_id != self._run_id or self._closed or self._process is not proc:
                return
            if proc.state() == QProcess.ProcessState.NotRunning:
                self._stop_process()
                self._clear_cards()
                self._set_status("Could not start the Geoduet app. Check that it is installed and try again.")

        proc.started.connect(on_started)
        proc.finished.connect(on_finished)
        proc.errorOccurred.connect(on_error)
        self._set_status("Finding map page ideas…")
        self._proc_timer.start(PROCESS_TIMEOUT_MS)
        proc.start(cmd[0], [*cmd[1:], "ideas", "--count", str(self._request_count)])

    def _on_process_timeout(self) -> None:
        if self._closed:
            return
        self._run_id += 1
        self._stop_process()
        self._clear_cards()
        self._set_status("The Geoduet app took too long to reply. Try again in a moment.")

    def _on_process_finished(self, run_id: int, proc: QProcess, exit_code: int, exit_status) -> None:
        if run_id != self._run_id or self._closed or self._process is not proc:
            return
        self._proc_timer.stop()
        out = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace").strip()
        err = bytes(proc.readAllStandardError()).decode("utf-8", "replace").strip()
        self._process = None
        proc.deleteLater()

        if exit_status != QProcess.ExitStatus.NormalExit or exit_code != 0:
            detail = err.splitlines()[-1] if err else ""
            self._clear_cards()
            self._set_status(
                f"Could not get map page ideas ({detail}). Check your project layers and try again."
                if detail else "Could not get map page ideas. Check your project layers and try again."
            )
            return

        try:
            line = out.splitlines()[-1] if out else "[]"
            parsed = json.loads(line)
        except ValueError:
            self._clear_cards()
            self._set_status("The Geoduet app returned an unreadable answer. Update the app and try again.")
            return

        if isinstance(parsed, dict):
            if parsed.get("error"):
                self._clear_cards()
                self._set_status(str(parsed["error"]))
                return
            parsed = parsed.get("ideas")
        if not isinstance(parsed, list):
            self._clear_cards()
            self._set_status("The Geoduet app returned an unexpected answer. Update the app and try again.")
            return

        valid = [
            i for i in parsed
            if isinstance(i, dict) and i.get("id") and i.get("label") and (isinstance(i.get("spec"), dict) or "spec" not in i and i.get("pro"))
        ]
        ready = [i for i in valid if "spec" in i]
        self._all_ideas = valid
        if not valid:
            self._clear_cards()
            self._set_status("Add a visible layer with map data to see ready-made pages.")
            return

        if ready and self._should_auto_add():
            self._auto_add_best(ready[0])

        if self.isVisible():
            self._cards_dirty = False
            self._show_current_page()
        else:
            self._cards_dirty = True

    # --- cards & sequential preview rendering --------------------------------

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))

    def _clear_cards(self) -> None:
        now = QApplication.focusWidget()
        if now is not None and self.isAncestorOf(now):
            self.brand_btn.setFocus()             # a card that goes away with the keyboard would make the panel jump
        self._render_timer.stop()
        self._render_queue.clear()
        self._cards.clear()
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.more_btn.setVisible(False)

    def _show_current_page(self) -> None:
        self._clear_cards()
        if not self._all_ideas:
            self._set_status("Add a visible layer with map data to see ready-made pages.")
            return
        no_source = all(SOURCE_NOTE in str(i.get("why")) for i in self._all_ideas)
        said = ["The project doesn’t say where its data comes from, so the pages leave the source blank."] if no_source else []
        if any(i.get("brand") for i in self._all_ideas):
            said.append("Your logo on map pages is part of Geoduet Pro.")
        self._set_status(" ".join(said))
        start = self._page_offset if self._page_offset < len(self._all_ideas) else 0
        shown = self._all_ideas[start : start + CARD_COUNT]
        self._render_gen += 1
        gen = self._render_gen
        for idea in shown:
            card = _IdeaCard(idea, self.add_idea_to_project, self._on_export_clicked, self.cards_host)
            self.cards_layout.addWidget(card)
            self._cards.append(card)
            if "spec" in idea:
                self._render_queue.append((gen, card))
        self.more_btn.setVisible(True)
        at_end = start > 0 and start + CARD_COUNT >= len(self._all_ideas)
        self.more_btn.setText("Back to top 4" if at_end else "More ideas")
        if self.isVisible() and self._render_queue:
            self._render_timer.start(RENDER_STEP_MS)

    def _on_more_ideas(self) -> None:
        if self._closed:
            return
        if self._request_count <= CARD_COUNT:
            self._request_count = MORE_COUNT
            self._page_offset = CARD_COUNT
            self._start_refresh()
            return
        if len(self._all_ideas) <= CARD_COUNT:
            self._page_offset = 0
            self._start_refresh()
            return
        next_offset = self._page_offset + CARD_COUNT
        self._page_offset = 0 if next_offset >= len(self._all_ideas) else next_offset
        self._show_current_page()

    def _render_next_card(self) -> None:
        if self._closed or not self.isVisible() or not self._render_queue:
            return
        gen, card = self._render_queue.pop(0)
        if gen != self._render_gen or card not in self._cards:
            if self._render_queue and self.isVisible():
                self._render_timer.start(RENDER_STEP_MS)
            return

        spec = card.idea["spec"]
        started = time.monotonic()
        try:
            image = self._render_spec_image(spec)
        except Exception:
            image = None
        slow = time.monotonic() - started > self._slow_preview_s

        if gen == self._render_gen and not self._closed and card in self._cards:
            if image is None or image.isNull():
                card.set_image(sketch_spec(spec), is_sketch=True, note="Showing a page sketch.")
            else:
                card.set_image(image, is_sketch=False)
            if slow and self._render_queue:
                self._render_queue.clear()
                self._set_status("This project takes long to draw, so the other pages are shown as sketches.")

        if self._render_queue and self.isVisible() and not self._closed:
            self._render_timer.start(RENDER_STEP_MS)

    def _with_transient_layout(self, spec: dict, dpi: float | None, callback):
        """Build a temporary layout, run callback(layout), and leave project styles, themes and dirty state untouched."""
        project = QgsProject.instance()
        was_dirty = project.isDirty()
        before_layers = set(project.mapLayers())
        styles_before = {lid: layer.styleManager().currentStyle() for lid, layer in project.mapLayers().items() if layer.styleManager()}
        canvas = self.iface.mapCanvas() if self.iface is not None and hasattr(self.iface, "mapCanvas") else None
        temp_theme = f"__geoduet_temp_{uuid.uuid4().hex[:8]}"
        work_spec = copy.deepcopy(spec)
        if work_spec.get("theme"):
            work_spec["theme"]["name"] = temp_theme

        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        page = compose._Page(work_spec, layout)
        self._busy = True
        if canvas is not None:
            canvas.freeze(True)                          # the page borrows the layers; the map window must not flicker
        try:
            compose.install_fonts(work_spec.get("fonts") or [])
            pw, ph = work_spec["page"]
            sheet = layout.pageCollection().page(0)
            sheet.setPageSize(QgsLayoutSize(pw, ph, compose._MM))
            layout.pageCollection().setPageStyleSymbol(
                QgsFillSymbol.createSimple({"color": work_spec.get("background", "#ffffff"), "outline_style": "no"}))
            use_dpi = dpi if dpi is not None else max(18.0, min(65.0, 240.0 * 25.4 / max(pw, ph, 1.0)))
            layout.renderContext().setDpi(float(use_dpi))
            theme = work_spec.get("theme")
            if theme:
                restyle.apply_look(theme["name"], theme.get("looks") or {}, theme["layers"], compose.text_format)
            for item in work_spec["items"]:
                if item["type"] == "map":
                    page.main_map(item)
                elif item["type"] == "stack":
                    page.stack(item)
                else:
                    getattr(page, item["type"])(item, *item["box"])
            return callback(layout, float(use_dpi))
        finally:
            page.ruler.close()
            del page, layout
            if temp_theme in project.mapThemeCollection().mapThemes() or work_spec.get("theme"):
                themes = project.mapThemeCollection()
                if themes.hasMapTheme(temp_theme):
                    themes.removeMapTheme(temp_theme)
                for layer in project.mapLayers().values():
                    sm = layer.styleManager()
                    if sm is not None and temp_theme in sm.styles():
                        if sm.currentStyle() == temp_theme:
                            sm.setCurrentStyle(styles_before.get(layer.id(), "default"))
                        sm.removeStyle(temp_theme)
            if not self._reset_later:                    # else these are the layers and the state of another project
                for lid in set(project.mapLayers()) - before_layers:
                    lyr = project.mapLayer(lid)
                    if lyr is not None and bool(lyr.flags() & QgsMapLayer.LayerFlag.Private):
                        project.removeMapLayer(lid)
                project.setDirty(was_dirty)
            if canvas is not None:
                canvas.freeze(False)
            self._not_busy()

    def _render_spec_image(self, spec: dict) -> QImage:
        return self._with_transient_layout(
            spec,
            None,
            lambda layout, dpi: QgsLayoutExporter(layout).renderPageToImage(0, QSize(), dpi),
        )

    # --- user actions & auto-page --------------------------------------------

    def _spec_now(self, idea: dict) -> dict:
        """The page, with the area that is on the screen now: people move the map after the ideas were made."""
        spec = copy.deepcopy(idea["spec"])
        maps = [i["focus"] for i in spec["items"] if i.get("type") == "map" and (i.get("focus") or {}).get("screen")]
        view = _collect_facts(self.iface).get("view") if maps else None
        for focus in maps:
            focus["extent"] = view or focus["extent"]
        return spec

    def add_idea_to_project(self, idea: dict, name: str = "") -> str | None:
        """Add an idea to the project as a real print layout without changing the user's active layer styles."""
        layout_name = name or _free_layout_name(str(idea.get("label") or AUTO_LAYOUT_NAME))
        spec = self._spec_now(idea)
        if spec.get("theme"):
            spec["theme"]["name"] = f"Geoduet {layout_name}"
        self._busy = True
        try:
            res = compose.compose_layout(name=layout_name, spec=spec, replace=False, template=True)
        finally:
            self._not_busy()
        if not res.get("ok"):
            self._warn(str(res.get("text") or "Could not add the map page to the project."))
            return None
        if not name:
            self._open_layout(layout_name)
            bar = self.iface.messageBar() if self.iface is not None else None
            if bar is not None:
                bar.pushMessage(
                    "Geoduet", f'Added map page "{layout_name}" to the project.', Qgis.MessageLevel.Success, 4
                )
        return layout_name

    def export_idea_pdf(self, idea: dict, path: str) -> tuple[bool, str]:
        """Export an idea directly to PDF without adding a layout or modifying project styles."""
        out_path = Path(path)
        if out_path.suffix.lower() != ".pdf":
            out_path = out_path.with_name(out_path.name + ".pdf")
            if out_path.exists():                        # the dialog only asked about the name without .pdf
                return False, f"{out_path.name} already exists. Choose another name."

        def do_export(layout: QgsPrintLayout, dpi: float):
            settings = QgsLayoutExporter.PdfExportSettings()
            settings.dpi = dpi
            return QgsLayoutExporter(layout).exportToPdf(str(out_path), settings)

        try:
            res = self._with_transient_layout(self._spec_now(idea), 300.0, do_export)
        except Exception as exc:
            return False, f"Could not export PDF: {exc}"
        if res != layout_tools._EXPORT_SUCCESS:
            return False, f"Could not write {out_path}. Check that the folder can be written to and try again."
        return True, f"Exported PDF to {out_path}."

    def _on_export_clicked(self, idea: dict) -> None:
        project = QgsProject.instance()
        base_dir = Path(project.fileName()).parent if project.fileName() else (
            Path(project.originalPath()).parent if project.originalPath() else Path.home()
        )
        suggested = str(base_dir / f"{_safe_filename(str(idea.get('label') or 'map_page'))}.pdf")
        session = self._project_session
        chosen, _ = QFileDialog.getSaveFileName(self, "Export PDF", suggested, "PDF files (*.pdf)")
        if not chosen or self._closed:
            return
        if session != self._project_session:              # an AI app can open another project while this window is up
            self._warn("Another project was opened in the meantime, so nothing was exported. Choose a page of the open project.")
            return
        ok, message = self.export_idea_pdf(idea, chosen)
        if not ok:
            self._warn(message)
            return
        bar = self.iface.messageBar() if self.iface is not None else None
        if bar is not None:
            bar.pushMessage("Geoduet", message, Qgis.MessageLevel.Success, 5)

    def _auto_add_best(self, idea: dict) -> None:
        self._auto_done_session = self._project_session
        added = self.add_idea_to_project(idea, name=AUTO_LAYOUT_NAME)
        if added is None:
            return
        bar = self.iface.messageBar() if self.iface is not None else None
        if bar is None:
            return
        self._clear_auto_bar()
        if self._join_report_bar(bar):
            return
        widget = bar.createMessage("Geoduet", f'Added "{AUTO_LAYOUT_NAME}" ({idea["label"]}) for this ArcGIS project.')
        open_btn = QPushButton("Open page", widget)
        remove_btn = QPushButton("Remove", widget)
        open_btn.clicked.connect(lambda: self._open_layout(AUTO_LAYOUT_NAME))
        remove_btn.clicked.connect(self._remove_auto_page)
        widget.layout().addWidget(open_btn)
        widget.layout().addWidget(remove_btn)
        bar.pushWidget(widget, Qgis.MessageLevel.Info, 0)
        self._auto_bar_widget = widget

    def _join_report_bar(self, bar) -> bool:
        """One message, not two on top of each other: the report's own message gets the button for the page."""
        report, native.report_bar = native.report_bar, None
        try:
            if report is None or report not in bar.items():
                return False
            report.setText(f"{report.text().rstrip('.')}. A map page is ready too.")
            button = QPushButton("Open map page", report)
            button.clicked.connect(lambda: self._open_layout(AUTO_LAYOUT_NAME))
            report.layout().addWidget(button)
        except (AttributeError, RuntimeError):          # closed in the meantime
            return False
        return True

    def _remove_auto_page(self) -> None:
        project = QgsProject.instance()
        manager = project.layoutManager()
        target = next((lay for lay in manager.printLayouts() if lay.name() == AUTO_LAYOUT_NAME), None)
        if target is not None:
            self._busy = True
            try:
                manager.removeLayout(target)
                theme_name = f"Geoduet {AUTO_LAYOUT_NAME}"
                themes = project.mapThemeCollection()
                if themes.hasMapTheme(theme_name):
                    themes.removeMapTheme(theme_name)
                for layer in project.mapLayers().values():
                    sm = layer.styleManager()
                    if sm is not None and theme_name in sm.styles():
                        if sm.currentStyle() == theme_name:
                            fallback = next((s for s in sm.styles() if s != theme_name), "default")
                            sm.setCurrentStyle(fallback)
                        sm.removeStyle(theme_name)
            finally:
                self._not_busy()
        self._clear_auto_bar()

    def _clear_auto_bar(self) -> None:
        if self._auto_bar_widget is not None and self.iface is not None and self.iface.messageBar() is not None:
            try:
                self.iface.messageBar().popWidget(self._auto_bar_widget)
            except RuntimeError:
                pass
        self._auto_bar_widget = None

    def _open_layout(self, name: str) -> None:
        if self.iface is None or not hasattr(self.iface, "openLayoutDesigner"):
            return
        lay = next((v for v in QgsProject.instance().layoutManager().printLayouts() if v.name() == name), None)
        if lay is not None:
            self.iface.openLayoutDesigner(lay)

    def _warn(self, text: str) -> None:
        if self.iface is not None and self.iface.messageBar() is not None:
            self.iface.messageBar().pushMessage("Geoduet", text, Qgis.MessageLevel.Warning, 6)
        else:
            QMessageBox.warning(self, "Geoduet", text)
