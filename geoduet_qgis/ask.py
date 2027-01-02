"""The ask bar: type what the map should do, see what will happen, press Enter. No AI app, no internet: the Geoduet app
understands the words by rules, this file asks it, shows the plan and runs it with the plugin's own tools.

"Ask AI" gives the same line to an AI with the person's own key (ai.py). It works through the same local server, with the same
questions before a change, as an AI app from outside."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsLocatorFilter,
    QgsLocatorResult,
    QgsMapLayer,
    QgsMapLayerStyle,
    QgsProject,
    QgsRenderContext,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QByteArray, QEvent, QObject, QProcess, QSettings, QStringListModel, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCompleter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import ai, compose, facts, native, review, tools

WAIT_MS = 12_000
CHAT_MS = 900_000       # between two signs of life of the AI: it may think for minutes, and a change waits for the person
SLOW = "The Geoduet app took too long to reply. Try again."
DOUBT_MS = 900          # that long without a new letter, and the last word counts as finished
MOST_WORDS = 300        # letters that the rules still look at; an AI gets more
OLD_APP = "The Geoduet app is older than this plugin. Install the newest Geoduet, then try again."
NEW_COLORS = ("#ff4d2e", "#ffd21f", "#e5007d", "#00b8d9", "#1f6feb", "#12a150", "#7a3cff")                # for layers made by a wish
SHOWN = 3               # suggestions at once
DISMISSED = "geoduet/dismissed"
ALLOWED = {"style_single", "style_categories", "style_ranges", "label_layer", "set_filter", "set_visibility", "rename_layer", "remove_layer",
           "move_layer", "zoom_to", "add_background_map", "set_project_crs", "field_stats", "run_algorithm", "save_project"}
FORMATS = {"xlsx": ("XLSX", "Excel"), "csv": ("CSV", "CSV"), "geojson": ("GeoJSON", "GeoJSON"), "gpkg": ("GPKG", "GeoPackage"),
           "shp": ("ESRI Shapefile", "Shapefile"), "kml": ("KML", "KML"), "dxf": ("DXF", "DXF")}
_BIGGER = {"square meters": ((1e6, "km²"), (1e4, "ha"), (1, "m²")), "meters": ((1e3, "km"), (1, "m"))}


class Helper(QObject):
    """The Geoduet app, kept running: questions go in and answers come out, one JSON line each."""

    def __init__(self, command_fn: Callable[[], list[str]] | None = None, parent=None, part: str = "think") -> None:
        super().__init__(parent)
        self._command_fn, self._part = command_fn or native.app_command, part
        self._process: QProcess | None = None
        self._waiting: dict[int, tuple[Callable, QTimer, Callable | None]] = {}
        self._last, self._rest, self._answered = 0, b"", False
        self._facts: dict = {}              # a new process has to hear them first

    def running(self) -> bool:
        return self._process is not None and self._process.state() != QProcess.ProcessState.NotRunning

    def ask(self, do: str, done: Callable[[object, str], None], wait_ms: int = WAIT_MS, step: Callable[[str], None] | None = None, **more) -> int:
        """done(result, error) is called later, exactly once, unless the question is dropped. step(text) while it goes on."""
        self._last += 1
        number = self._last
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self._finish(number, None, SLOW))
        self._waiting[number] = (done, timer, step)
        timer.start(wait_ms)
        try:
            fresh = self._start()
        except native.AppError as exc:
            message = str(exc)
            QTimer.singleShot(0, lambda: self._finish(number, None, message))
            return number
        if do == "facts":
            self._facts = more
        elif fresh and self._facts:
            self._write(0, "facts", self._facts)
        self._write(number, do, more)
        return number

    def _write(self, number: int, do: str, more: dict) -> None:
        self._process.write(QByteArray(json.dumps({"id": number, "do": do} | more, ensure_ascii=False).encode() + b"\n"))

    def drop(self, number: int) -> None:
        found = self._waiting.pop(number, None)
        if found:
            found[1].stop()
            found[1].deleteLater()

    def stop(self) -> None:
        for number in list(self._waiting):
            self.drop(number)
        process, self._process = self._process, None
        if process is not None:
            process.blockSignals(True)
            process.closeWriteChannel()                    # the app ends by itself when nobody asks any more
            if not process.waitForFinished(300):
                process.kill()
                process.waitForFinished(2_000)
            process.deleteLater()

    def _start(self) -> bool:
        """True: this is a new process."""
        if self.running():
            return False
        command = self._command_fn()
        self._rest, self._answered = b"", False
        process = self._process = QProcess(self)
        process.readyReadStandardOutput.connect(self._read)
        process.finished.connect(lambda *_: self._ended(process))
        process.errorOccurred.connect(lambda *_: self._ended(process) if process.state() == QProcess.ProcessState.NotRunning else None)
        process.start(command[0], [*command[1:], self._part])
        return True

    def _ended(self, process: QProcess) -> None:
        if process is not self._process:
            return
        self._process = None
        process.deleteLater()
        message = "The Geoduet app stopped. Try again." if self._answered else OLD_APP
        for number in list(self._waiting):
            self._finish(number, None, message)

    def _read(self) -> None:
        if self._process is None:
            return
        *lines, self._rest = (self._rest + bytes(self._process.readAllStandardOutput())).split(b"\n")
        for line in lines:
            try:
                out = json.loads(line.decode("utf-8", "replace"))
                number = out["id"]
            except (ValueError, KeyError, TypeError):
                continue
            self._answered = True
            if "step" not in out:
                self._finish(number, out.get("result"), str(out.get("error") or ""))
            elif number in self._waiting:
                _, timer, step = self._waiting[number]
                timer.start()                              # it is alive: the time starts again
                if step:
                    step(str(out["step"]))

    def _finish(self, number: int, result, error: str) -> None:
        found = self._waiting.get(number)
        if found is None:
            return
        self.drop(number)
        found[0](result, error)


def _number(value: float) -> str:
    if float(value).is_integer() and abs(value) < 1e15:
        return f"{int(value):,}"
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:,.1f}" if abs(value) >= 10 else f"{value:.3g}"


def sentence(template: str, numbers: dict) -> str:
    """Fill the numbers in, in a size that people read: 1,234,567 square meters are 1.2 km²."""
    unit = str(numbers.get("unit") or "")

    def fill(found) -> str:
        name = found.group(1)
        if name == "unit":
            return unit
        value = numbers.get(name)
        if value is None:
            return "no number"
        if isinstance(value, str):                    # a date
            return value
        if name == "count" or not unit:
            return _number(value)
        size, short = next(((s, u) for s, u in _BIGGER.get(unit, ()) if abs(value) >= s), (1, _BIGGER.get(unit, ((1, unit),))[-1][1]))
        return f"{_number(value / size)} {short}"

    text = re.sub(r"\{(\w+)\}(?:\s*\{unit\})?", fill, template)
    return text + (" (only part of the layer was counted, it is very large)" if numbers.get("partial") else "")


class Runner(QObject):
    """Runs a plan step by step. One copy of the project is saved before the first change, so one Undo takes all of it back."""

    step = pyqtSignal(str)
    finished = pyqtSignal(bool, str)          # did it all work, what to tell the person

    def __init__(self, server, iface=None, actions: dict[str, Callable] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.server, self.iface = server, iface
        self.actions = actions or {}
        self._made: list[str] = []
        self._plan: dict | None = None

    def busy(self) -> bool:
        return self._plan is not None

    def run(self, plan: dict) -> None:
        if self._plan is not None:
            return
        self._plan, self._made, self._said = plan, [], []
        self._saved, self._changed, self._project = None, False, QgsProject.instance().fileName()
        self._next(0)

    def _end(self, ok: bool, text: str) -> None:
        plan, self._plan = self._plan, None
        if self._saved is not None and self._changed:
            self.server.remember(self._saved, plan["say"])
        if any(not s["tool"].startswith("@") or s["tool"] == "@page" for s in plan["steps"]):
            self.server.log(plan["say"], ok)
        self.finished.emit(ok, text)

    def _fill(self, value):
        """"$2" is the layer that step 2 made."""
        if isinstance(value, str) and re.fullmatch(r"\$\d+", value):
            place = int(value[1:]) - 1
            if place >= len(self._made) or not self._made[place]:
                raise tools.ToolError("An earlier step made no layer.")
            return self._made[place]
        if isinstance(value, dict):
            return {k: self._fill(v) for k, v in value.items()}
        return [self._fill(v) for v in value] if isinstance(value, list) else value

    def _next(self, n: int) -> None:
        steps = self._plan["steps"]
        if n >= len(steps):
            self._end(True, " ".join(self._said) or "Done.")
            return
        step, tool = steps[n], steps[n]["tool"]
        self.step.emit(str(step.get("say") or ""))
        try:
            args = self._fill(step.get("args") or {})
        except tools.ToolError as exc:
            self._failed(step, str(exc))
            return
        if tool == "undo_last_change":
            result = self.server.undo(int(args.get("steps") or 1))
            self._after(n, step, result, set())
            return
        if tool == "save_project" and not QgsProject.instance().fileName():
            tool = "@save_as"
        if tool.startswith("@"):
            action = self.actions.get(tool)
            if action is None:
                self._failed(step, "This can't be done here.")
                return
            if tool == "@page" and not self._save(step):
                return
            action(args, lambda result: self._after(n, step, result, set()))
            return
        if tool not in ALLOWED:
            self._failed(step, f"'{tool}' is not one of the tools for typed wishes.")
            return
        if tools.TOOLS[tool]["changes"] and tool != "save_project" and not self._save(step):
            return
        before = set(QgsProject.instance().mapLayers())
        if tool == "run_algorithm":
            args = {"load_result": bool(step.get("name"))} | args
        result = tools.execute_tool(tool, args, iface=self.iface, on_done=lambda r: self._after(n, step, r, before))
        if result is not None:
            self._after(n, step, result, before)

    def _save(self, step: dict) -> bool:
        if self._saved is None:
            self._saved, error = self.server.save_first("ask")
            if self._saved is None:
                self._failed(step, error)
                return False
        return True

    def _failed(self, step: dict, why: str) -> None:
        done = f" The steps before it are done: Undo takes them back. ({'; '.join(self._said)})" if self._changed and self._said else \
            " The steps before it are done: Undo takes them back." if self._changed else ""
        self._end(False, f"{why}{done}")

    def _after(self, n: int, step: dict, result: dict, before: set) -> None:
        if self._plan is None:
            return
        if not result.get("ok"):
            self._failed(step, str(result.get("text") or "That didn't work."))
            return
        tool, made = step["tool"], ""
        if tool == "run_algorithm":
            project = QgsProject.instance()
            new = [project.mapLayer(i) for i in project.mapLayers() if i not in before]
            kept = re.search(r"\(id=(\S+)\)", str(result.get("text") or ""))
            made = new[0].id() if new else kept.group(1) if kept else ""
            if new and step.get("name"):
                self._dress(new[0], str(step["name"]), step)
        elif result.get("layer"):
            made = str(result["layer"])
        self._made.append(made)
        if tool in tools.TOOLS and tools.TOOLS[tool]["changes"] and tool != "save_project" and (tool != "run_algorithm" or step.get("name")) \
                or tool == "@page":
            self._changed = True
        if step.get("answer") and result.get("numbers"):
            self._said.append(sentence(str(step["answer"]), result["numbers"]) + ".")
        elif tool == "field_stats":
            self._said.append("\n" + _table(str(result.get("text") or "")))
        elif result.get("say"):
            self._said.append(str(result["say"]))
        elif tool == "undo_last_change":
            self._said.append(str(result.get("text") or ""))
        self._next(n + 1)

    def _dress(self, layer: QgsMapLayer, name: str, step: dict) -> None:
        """A layer made by a wish gets a short name and a colour that stands out."""
        layer.setName(name)
        layer.setCustomProperty("geoduet/wish", str(self._plan["say"])[:300])
        if not isinstance(layer, QgsVectorLayer):
            return
        found = layer.featureCount()
        self._said.append(f"New layer “{name}”: {found:,} {'feature' if found == 1 else 'features'}." if found else f"Nothing fits: “{name}” is empty.")
        source = QgsProject.instance().mapLayer(str((step["args"].get("parameters") or {}).get("INPUT") or ""))
        if step["args"].get("id") == "native:fixgeometries" and source is not None:       # it stands in for the old layer
            style = QgsMapLayerStyle()
            style.readFromLayer(source)
            style.writeToLayer(layer)
            layer.setName(name)
            root = QgsProject.instance().layerTreeRoot()
            old, new = root.findLayer(source.id()), root.findLayer(layer.id())
            if old is not None and new is not None:
                moved = new.clone()
                old.parent().insertChildNode(old.parent().children().index(old), moved)
                new.parent().removeChildNode(new)
            return
        color = standing_out(layer)
        tools.execute_tool("style_single", {"layer": layer.id(), "color": color}, iface=self.iface)


def standing_out(layer: QgsMapLayer) -> str:
    """The colour that is easiest to tell from everything that is drawn now."""
    project = QgsProject.instance()
    drawn = [project.backgroundColor()]
    for node in project.layerTreeRoot().findLayers():
        other = node.layer()
        if other is not None and other is not layer and node.isVisible() and isinstance(other, QgsVectorLayer) and other.renderer() is not None:
            drawn += [s.color() for s in other.renderer().symbols(QgsRenderContext())[:30]]

    def apart(name: str) -> float:
        c = QColor(name)
        return min(2 * (c.red() - d.red()) ** 2 + 4 * (c.green() - d.green()) ** 2 + 3 * (c.blue() - d.blue()) ** 2 for d in drawn)
    return max(NEW_COLORS, key=apart)


def _table(text: str) -> str:
    """The groups of field_stats as short lines."""
    lines = [re.sub(r", no numbers|, (?:median|mean) [^,]*|(?<=: )count ", "", v.strip()) for v in text.splitlines()[1:]]
    return "\n".join(lines[:12] + ([f"… and {len(lines) - 12} more"] if len(lines) > 12 else []))


def save_layer(layer: QgsVectorLayer, path: Path, driver: str) -> dict:
    """The layer with its filter as a file; web formats get the coordinates they need."""
    project, options = QgsProject.instance(), QgsVectorFileWriter.SaveVectorOptions()
    options.driverName, options.layerName, options.fileEncoding = driver, path.stem, "UTF-8"
    options.skipAttributeCreation = driver == "DXF"
    if driver in ("GeoJSON", "KML") and layer.crs().isValid():
        options.ct = QgsCoordinateTransform(layer.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), project)
    code, message, *_ = QgsVectorFileWriter.writeAsVectorFormatV3(layer, str(path), project.transformContext(), options)
    if code != QgsVectorFileWriter.WriterError.NoError:
        return {"ok": False, "text": f"The file could not be written: {message}"}
    return {"ok": True, "say": f"Saved {max(0, layer.featureCount()):,} rows: {path}"}


class AskBar(QWidget):
    """The line to type in, what it would do, the answer, and up to three suggestions for the open project."""

    def __init__(self, server, gallery=None, files=None, iface=None, helper: Helper | None = None, parent=None, ai_helper: Helper | None = None) -> None:
        super().__init__(parent)
        self.server, self.gallery, self.files, self.iface = server, gallery, files, iface
        self.helper = helper or Helper(parent=self)
        self.ai = ai_helper or Helper(parent=self, part="chat")
        self._asking = False                     # the AI is at work
        self._marks: set = set()                 # what could be taken back before it began
        self._undo_steps = 1
        self.runner = Runner(server, iface, {
            "@page": self._make_page, "@export": self._export, "@to_arcgis": self._to_arcgis, "@open_arcgis": self._open_arcgis,
            "@find_missing": self._find_missing, "@checks": self._show_checks, "@save_layer": self._save_layer, "@save_as": self._save_as, "@table": self._open_table}, self)
        self._plan: dict | None = None
        self._run_when_ready, self._stale, self._page = False, True, ""
        self._questions: dict[str, int] = {}
        self._found: list[dict] = []
        self._show_all = self._closed = False
        self._connections: list[tuple] = []
        self._doubt = QTimer(self)               # "I didn't understand" waits until the last word is finished
        self._doubt.setSingleShot(True)
        self._doubt.timeout.connect(lambda: self._say(*self._doubted))
        self._doubted: tuple = ("", None)
        self._build()
        self.runner.step.connect(lambda text: self._say(f"{text}…" if text else "Working…"))
        self.runner.finished.connect(self._on_finished)
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.timeout.connect(self._look_up)
        self._look = QTimer(self)
        self._look.setSingleShot(True)
        self._look.timeout.connect(self._refresh_checks)
        project = QgsProject.instance()
        for signal, slot in ((project.layersAdded, self._on_layers), (project.layersRemoved, self._changed), (project.readProject, self._new_project),
                             (project.cleared, self._new_project), (project.crsChanged, self._changed)):
            signal.connect(slot)
            self._connections.append((signal, slot))
        self._on_layers(list(project.mapLayers().values()))

    # --- how it looks ------------------------------------------------------

    def _build(self) -> None:
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        self.edit = QLineEdit(self)
        self.edit.setPlaceholderText("Tell the map what to do")
        self.edit.setToolTip("For example: colour buildings by height. Works without an AI app and without the internet.")
        self.edit.setClearButtonEnabled(True)
        self.edit.setMinimumHeight(34)
        self.edit.setMaxLength(2000)
        self.edit.setAccessibleName("Tell the map what to do")
        self.edit.textEdited.connect(self._on_typed)
        self.edit.returnPressed.connect(self._on_enter)
        self.edit.installEventFilter(self)
        self._words = QStringListModel(self)
        completer = QCompleter(self._words, self)
        completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        completer.setMaxVisibleItems(6)
        completer.activated.connect(lambda *_: QTimer.singleShot(0, self._look_up))
        self.edit.setCompleter(completer)
        box.addWidget(self.edit)
        row = QHBoxLayout()
        row.setSpacing(4)
        self.go = QPushButton("Do it", self)
        self.go.setToolTip("Enter. Works without an AI and without the internet.")
        self.go.setEnabled(False)
        self.go.clicked.connect(self._on_enter)
        self.ask_ai = QPushButton("Ask AI", self)
        self.ask_ai.clicked.connect(self._on_ask_ai)
        for button in (self.go, self.ask_ai):
            button.setMinimumHeight(30)
            row.addWidget(button, 1)
        box.addLayout(row)
        self.your_ai = QPushButton("Your AI…", self)          # the panel puts it beside the switch for AI apps
        self.your_ai.setToolTip("Connect an AI app you have, or use an API key of your own")
        self.your_ai.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Expanding)
        self.your_ai.clicked.connect(self.choose_ai)
        self._show_ai()
        self.label = QLabel("", self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label.hide()
        box.addWidget(self.label)
        self.undo = QPushButton("Undo", self)
        self.undo.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.undo.clicked.connect(self._on_undo)
        self.undo.hide()
        self.fresh = QToolButton(self)
        self.fresh.setText("New conversation")
        self.fresh.setToolTip("The AI forgets what was said. Shorter conversations cost less.")
        self.fresh.setAutoRaise(True)
        self.fresh.clicked.connect(self._on_fresh)
        self.fresh.hide()
        after = QHBoxLayout()
        after.addWidget(self.undo)
        after.addWidget(self.fresh)
        after.addStretch(1)
        box.addLayout(after)
        self.choices = QWidget(self)
        self._choices = QVBoxLayout(self.choices)
        self._choices.setContentsMargins(0, 0, 0, 0)
        self._choices.setSpacing(4)
        self.choices.hide()
        box.addWidget(self.choices)
        self.tips = QWidget(self)
        self._tips = QVBoxLayout(self.tips)
        self._tips.setContentsMargins(0, 4, 0, 0)
        self._tips.setSpacing(6)
        self.tips.hide()
        box.addWidget(self.tips)
        self.review_line = QFrame(self)
        self.review_line.setFrameShape(QFrame.Shape.StyledPanel)
        line = QVBoxLayout(self.review_line)
        line.setContentsMargins(8, 6, 6, 6)
        line.setSpacing(4)
        words = QLabel("Getting good use out of Geoduet? A short review helps other people find it.", self.review_line)
        words.setWordWrap(True)
        words.setTextFormat(Qt.TextFormat.PlainText)
        line.addWidget(words)
        buttons = QHBoxLayout()
        write = QPushButton("Write a review", self.review_line)
        write.clicked.connect(self._write_review)
        later = QToolButton(self.review_line)
        later.setAutoRaise(True)
        later.setText("Not now")
        later.clicked.connect(self._skip_review)
        buttons.addWidget(write)
        buttons.addStretch(1)
        buttons.addWidget(later)
        line.addLayout(buttons)
        self.review_line.hide()
        box.addWidget(self.review_line)

    def _hold(self) -> None:
        """Keep the keyboard in the line. When a button that has it goes away, Qt hands it to the next one, far down, and scrolls the panel there."""
        now = QApplication.focusWidget()
        if now is not None and now is not self.edit and self.isAncestorOf(now):
            self.edit.setFocus()

    def _empty(self, layout) -> None:
        self._hold()
        while layout.count():
            widget = layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _say(self, text: str, choices: list[dict] | None = None) -> None:
        self._doubt.stop()
        self.label.setText(text)
        self.label.setVisible(bool(text))
        self._empty(self._choices)
        for choice in (choices or [])[:6]:
            button = QPushButton(str(choice.get("say") or choice["text"]).replace("&", "&&"), self.choices)
            button.setStyleSheet("text-align: left; padding: 5px 8px;")
            button.setToolTip(str(choice["text"]))
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)    # a long name must not push the panel wide
            button.clicked.connect(lambda _=False, text=str(choice["text"]): self.wish(text, run=False))
            self._choices.addWidget(button)
        self.choices.setVisible(bool(choices))
        self._show_tips()

    def busy(self) -> bool:
        return self._asking or self.runner.busy()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.edit and event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) \
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if not self._asking:                 # there the button means Stop
                self._on_ask_ai()
            return True
        if watched is self.edit and event.type() == QEvent.Type.FocusIn:
            self._send_facts()
            if not self.edit.text().strip():
                QTimer.singleShot(0, self._look_up)
        return super().eventFilter(watched, event)

    # --- what the project looks like ---------------------------------------

    def _on_layers(self, layers) -> None:
        for layer in layers:
            layer.dataSourceChanged.connect(lambda key=layer.id(): self._edited(key))
            if isinstance(layer, QgsVectorLayer):
                key = layer.id()
                layer.afterCommitChanges.connect(lambda key=key: self._edited(key))
        self._changed()

    def _edited(self, layer_id: str) -> None:
        facts.forget(layer_id)
        self._changed()

    def _new_project(self, *_) -> None:
        facts.forget()
        if not self._asking:                      # else the AI opened it, and goes on with it
            self.undo.hide()
            self._say("")
            if not self.server._undoing:
                self._forget_talk()
        self._changed()

    def _changed(self, *_) -> None:
        self._stale = True
        if not self._closed:
            self._look.start(900)

    def _send_facts(self) -> None:
        self.helper.ask("facts", lambda *_: None, facts=facts.collect(self.iface))
        self._stale = False

    # --- typing ------------------------------------------------------------

    def _on_typed(self, *_) -> None:
        self._plan = None
        self.go.setEnabled(False)
        self.undo.hide()
        self.fresh.hide()
        self._doubt.stop()
        self._typing.start(70)

    def _question(self, do: str, done: Callable, **more) -> None:
        """Only the newest question of a kind counts."""
        if do in self._questions:
            self.helper.drop(self._questions[do])
        self._questions[do] = self.helper.ask(do, done, **more)

    def _look_up(self) -> None:
        if self._closed or self.busy():
            return
        self._typing.stop()
        text = self.edit.text().strip()
        if len(text) > MOST_WORDS:
            self._run_when_ready = False
            self.go.setEnabled(False)
            self._say("That is a lot at once. Ask AI can read it, or say it in fewer words.")
            return
        if self._stale:
            self._send_facts()
        if self.edit.hasFocus():
            self._question("complete", lambda found, error: self._on_words(text, found), text=text)
        if text:
            self._question("understand", lambda plan, error: self._on_plan(text, plan, error), text=text)
        else:
            self._run_when_ready = False
            self._say("")

    def _on_words(self, text: str, found) -> None:
        if text != self.edit.text().strip() or not self.edit.hasFocus() or not isinstance(found, list) or self.busy():
            return
        words = [str(v["text"]) for v in found if isinstance(v, dict) and v.get("text") and v["text"] != text]
        self._words.setStringList(words)
        if words:
            self.edit.completer().complete()
        else:
            self.edit.completer().popup().hide()

    def _on_plan(self, text: str, plan, error: str) -> None:
        if text != self.edit.text().strip() or self.busy():
            return
        run, self._run_when_ready = self._run_when_ready, False
        if not isinstance(plan, dict):
            self._say(error or "The Geoduet app gave no usable answer.")
            return
        ready = plan.get("status") == "plan" and bool(plan.get("steps"))
        self._plan = plan if ready else None
        self.go.setEnabled(ready)
        notes = [*map(str, plan.get("notes") or []), *(["Ask AI may understand it."] if plan.get("status") == "lost" and text and ai.chosen() else [])]
        said = "\n".join([str(plan.get("say") or ""), *notes]).strip(), None if ready else plan.get("choices")
        if plan.get("status") == "lost" and not run and self.edit.hasFocus():      # the last word may be only half typed
            self._say("")
            self._doubted = said
            self._doubt.start(DOUBT_MS)
            return
        self._say(*said)
        if run and ready:
            self._do(plan)

    def wish(self, text: str, run: bool = True) -> None:
        """A wish from somewhere else: a button, or the search bar of QGIS."""
        self.edit.setText(text)
        self._plan, self._run_when_ready = None, run
        self.undo.hide()
        self.fresh.hide()
        self._look_up()

    def _on_enter(self) -> None:
        self.edit.completer().popup().hide()
        if self.busy() or not self.edit.text().strip():
            return
        if self._plan is None:                    # Enter came before the answer, or there was only a question back
            self._run_when_ready = True
            self._look_up()
        else:
            self._do(self._plan)

    # --- doing -------------------------------------------------------------

    def _do(self, plan: dict) -> None:
        self._plan = None
        self._hold()
        self.go.setEnabled(False)
        self.edit.setReadOnly(True)               # not disabled: that would send the keyboard away
        self._typing.stop()
        self._say("Working…")
        self.runner.run(plan)

    def _on_finished(self, ok: bool, text: str) -> None:
        self.edit.setReadOnly(False)
        if ok:
            self.edit.clear()
        self._say(text)
        self._offer_undo(int(self.runner._changed and bool(self.server.last_changes())))
        self._changed()

    def _offer_undo(self, steps: int) -> None:
        self._undo_steps = steps
        self.undo.setText("Undo" if steps < 2 else f"Undo all {steps} changes")
        self.undo.setVisible(steps > 0)

    def _on_undo(self) -> None:
        self._hold()
        self.undo.hide()
        self._say(str(self.server.undo(self._undo_steps).get("text") or ""))
        self._changed()

    # --- the person's own AI -----------------------------------------------

    def _show_ai(self) -> None:
        name = str(ai.chosen().get("model") or "")
        self.ask_ai.setToolTip(f"Ctrl+Enter. {name} does it with Geoduet's tools, and QGIS asks you before every change." if name else
                               "Give this to an AI, with an API key of your own")

    def choose_ai(self) -> None:
        if not self._asking:
            window = ai.Window(self.ai, self.window())
            window.exec()
            window.deleteLater()
            self._show_ai()

    def _on_ask_ai(self) -> None:
        if self._asking:
            self._say("Stopping…")
            self.ai.ask("stop", lambda *_: None)
            return
        self.edit.completer().popup().hide()
        text = self.edit.text().strip()
        if self.runner.busy():
            return
        if not ai.chosen():
            self.choose_ai()
            return
        if not text:
            self._say("Type what the AI should do first.")
            self.edit.setFocus()
            return
        try:
            link = {"port": self.server.start(tell=False), "token": self.server.token}
        except RuntimeError as exc:
            self._say(str(exc))
            return
        self._hold()
        self._typing.stop()
        self._plan, self._run_when_ready, self._asking, self._marks = None, False, True, self.server.marks()
        self.edit.setReadOnly(True)
        self.ask_ai.setText("Stop")
        for part in (self.go, self.your_ai):
            part.setEnabled(False)
        for part in (self.undo, self.fresh):
            part.hide()
        self._say("Thinking…")
        self.ai.ask("chat", self._on_ai, CHAT_MS, lambda step: self._say(f"{step}…"), text=text, link=link)

    def _on_ai(self, result, error: str) -> None:
        self._asking = False
        self.edit.setReadOnly(False)
        self.ask_ai.setText("Ask AI")
        self.your_ai.setEnabled(True)
        good = isinstance(result, dict)
        if good:
            self.edit.clear()
            self._say(f"{result.get('text')}\n\n{result.get('model')}, {int(result.get('tokens') or 0):,} tokens")
        else:
            self._say(error or "The AI gave no answer. Try again.")
            if error == SLOW:
                self.ai.stop()
        self._offer_undo(len(self.server.marks() - self._marks))
        self.fresh.setVisible(good)
        self._changed()

    def stop_ai(self) -> None:
        """At once: the key stopped working, or the person switched AI off."""
        self.ai.stop()
        if self._asking:
            self._on_ai(None, "Stopped.")

    def _forget_talk(self) -> None:
        self.fresh.hide()
        if self.ai.running():
            self.ai.ask("new", lambda *_: None)

    def _on_fresh(self) -> None:
        self._hold()
        self._forget_talk()
        self._say("")
        self.edit.setFocus()

    def _make_page(self, args: dict, done: Callable[[dict], None]) -> None:
        known = json.loads(compose.design_context(iface=self.iface)["text"])

        def ready(made, error: str) -> None:
            if not isinstance(made, dict):
                done({"ok": False, "text": error or "The Geoduet app made no page."})
                return
            name = self.gallery.add_idea_to_project(made)
            if name is None:
                done({"ok": False, "text": "The page could not be made."})
                return
            self._page = name
            done({"ok": True, "say": " ".join([f"The page “{name}” is ready.", *map(str, made.get("notes") or [])])})

        self.helper.ask("page", ready, page=args, facts=known)

    def _export(self, args: dict, done: Callable[[dict], None]) -> None:
        names = [v.name() for v in QgsProject.instance().layoutManager().printLayouts()]
        name = args.get("layout") or (self._page if self._page in names else names[-1] if names else "")
        if name not in names:
            done({"ok": False, "text": "There is no map page yet. Type: make an A4 page."})
            return
        kind = str(args.get("format") or "pdf").lower()
        safe = re.sub(r'[\\/:*?"<>|]+', " ", name).strip() or "map"
        chosen, _ = QFileDialog.getSaveFileName(self, f"Export “{name}”", str(self._folder() / f"{safe}.{kind}"), f"{kind.upper()} files (*.{kind})")
        if not chosen:
            done({"ok": False, "text": "Nothing was exported."})
            return
        chosen = Path(chosen)
        sure = chosen.suffix.lower() == f".{kind}"                       # then the window has asked about replacing it
        path = chosen if sure else chosen.with_name(f"{chosen.name}.{kind}")
        result = tools.execute_tool("export_layout", {"name": name, "path": str(path), "format": kind, "dpi": 300, "overwrite": sure}, iface=self.iface)
        done({**result, "say": f"Saved: {path}"} if result.get("ok") else result)

    def _save_layer(self, args: dict, done: Callable[[dict], None]) -> None:
        kind = str(args.get("format") or "xlsx").lower()
        layer = QgsProject.instance().mapLayer(str(args.get("layer") or ""))
        if not isinstance(layer, QgsVectorLayer) or kind not in FORMATS:
            done({"ok": False, "text": "This layer can't be saved that way."})
            return
        driver, what = FORMATS[kind]
        safe = layer.name().replace(" where ", " ")
        for sign, word in ((">=", "from"), ("<=", "up to"), (">", "over"), ("<", "under")):
            safe = safe.replace(sign, word)
        safe = " ".join(re.sub(r'[\\/:*?"<>|]+', " ", safe).split()) or "layer"
        chosen, _ = QFileDialog.getSaveFileName(self, f"Save “{layer.name()}”", str(self._folder() / f"{safe}.{kind}"), f"{what} (*.{kind})")
        if not chosen:
            done({"ok": False, "text": "Nothing was saved."})
            return
        path = Path(chosen) if chosen.lower().endswith(f".{kind}") else Path(f"{chosen}.{kind}")
        if str(path) != chosen and path.exists() or str(path) in layer.source():
            done({"ok": False, "text": f"{path.name} already exists. Choose another name."})
            return
        done(save_layer(layer, path, driver))

    def _open_table(self, args: dict, done: Callable[[dict], None]) -> None:
        layer = QgsProject.instance().mapLayer(str(args.get("layer") or ""))
        if not isinstance(layer, QgsVectorLayer) or self.iface is None:
            done({"ok": False, "text": "This layer has no table."})
            return
        self.iface.showAttributeTable(layer, str(args.get("expression") or ""))
        done({"ok": True, "say": f"The table of {layer.name()} is open."})

    def _save_as(self, _args: dict, done: Callable[[dict], None]) -> None:
        chosen, _ = QFileDialog.getSaveFileName(self, "Save the project", str(Path.home() / "map.qgz"), "QGIS projects (*.qgz *.qgs)")
        if not chosen:
            done({"ok": False, "text": "Nothing was saved."})
            return
        path = chosen if chosen.lower().endswith((".qgz", ".qgs")) else f"{chosen}.qgz"
        result = tools.execute_tool("save_project", {"path": path, "overwrite": path == chosen}, iface=self.iface)
        done(result | {"say": f"Saved: {path}"})

    def _folder(self) -> Path:
        project = QgsProject.instance()
        return Path(project.fileName()).parent if project.fileName() else Path.home()

    def _to_arcgis(self, _args: dict, done: Callable[[dict], None]) -> None:
        if self.files is None:
            done({"ok": False, "text": "This can't be done here."})
            return
        self.files.save_for_arcgis()
        done({"ok": True, "say": ""})

    def _open_arcgis(self, _args: dict, done: Callable[[dict], None]) -> None:
        chosen, _ = QFileDialog.getOpenFileName(self, "Open ArcGIS Pro file", str(Path.home()), "ArcGIS Pro (*.aprx *.mapx *.lyrx *.pagx)")
        if chosen and self.files is not None:
            QTimer.singleShot(0, lambda: self.files.open(chosen))
        done({"ok": bool(chosen), "text": "Nothing was opened.", "say": ""})

    def _find_missing(self, _args: dict, done: Callable[[dict], None]) -> None:
        from .missing import MissingDialog
        window = MissingDialog(self.server, self.iface, self)
        window.exec()
        fixed = window.fixed
        done({"ok": True, "say": f"{len(fixed)} layer{'s work' if len(fixed) != 1 else ' works'} again: {', '.join(fixed)}." if fixed
              else "No layer was changed."})

    # --- suggestions -------------------------------------------------------

    def _dismissed(self) -> list[str]:
        saved = QSettings().value(DISMISSED) or []
        return [saved] if isinstance(saved, str) else [str(v) for v in saved]

    def _key(self, tip: dict) -> str:
        return f"{QgsProject.instance().fileName() or QgsProject.instance().originalPath()}|{tip['id']}"

    def _refresh_checks(self) -> None:
        if self._closed or not self.isVisible() or self.busy():
            return
        self._send_facts()
        self._offer_review()
        self._question("checks", self._on_checks)

    def _offer_review(self) -> None:
        """A quiet line, once per computer, after real use. Either button ends it (review.mark_asked)."""
        if (not self._closed and self.isVisible() and not self.busy() and self.choices.isHidden()
                and not self.edit.text().strip() and review.should_offer()):
            self.review_line.show()

    def _skip_review(self) -> None:
        review.mark_asked()
        self.review_line.hide()

    def _write_review(self) -> None:
        review.mark_asked()
        self.review_line.hide()
        review.ReviewDialog(self._send_review, self).exec()

    def _send_review(self, data: dict, done: Callable[[object, str], None]) -> None:
        self.helper.ask("review", done, **data)

    def _on_checks(self, found, _error: str) -> None:
        hidden = set(self._dismissed())
        self._found = [t for t in found if isinstance(t, dict) and t.get("plan") and self._key(t) not in hidden] if isinstance(found, list) else []
        self._draw_tips()

    def _draw_tips(self) -> None:
        self._empty(self._tips)
        shown = self._found if self._show_all else self._found[:SHOWN]
        for tip in shown:
            self._tips.addWidget(self._tip(tip))
        if len(self._found) > len(shown):
            more = QToolButton(self.tips)
            more.setAutoRaise(True)
            more.setText(f"{len(self._found) - len(shown)} more")
            more.clicked.connect(self._on_more)
            self._tips.addWidget(more)
        self._show_tips()

    def _show_tips(self) -> None:
        """Suggestions step aside while somebody is typing or choosing."""
        self.tips.setVisible(bool(self._found) and not self.edit.text().strip() and self.choices.isHidden())

    def _on_more(self) -> None:
        self._show_all = True
        self._draw_tips()

    def _tip(self, tip: dict) -> QFrame:
        frame = QFrame(self.tips)
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        box = QVBoxLayout(frame)
        box.setContentsMargins(8, 6, 6, 6)
        box.setSpacing(4)
        for text, bold in ((str(tip.get("title") or ""), True), (str(tip.get("why") or ""), False)):
            label = QLabel(text, frame)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            if bold:
                font = label.font()
                font.setBold(True)
                label.setFont(font)
            box.addWidget(label)
        row = QHBoxLayout()
        say = str(tip["plan"].get("say") or "Do it")
        button = QPushButton((say if len(say) <= 28 else "Do it").replace("&", "&&"), frame)
        button.setToolTip(say)
        button.clicked.connect(lambda: None if self.busy() else self._do(tip["plan"]))
        away = QToolButton(frame)
        away.setAutoRaise(True)
        away.setText("Not now")
        away.clicked.connect(lambda: self._dismiss(tip))
        row.addWidget(button)
        row.addStretch(1)
        row.addWidget(away)
        box.addLayout(row)
        return frame

    def _dismiss(self, tip: dict) -> None:
        QSettings().setValue(DISMISSED, [*self._dismissed(), self._key(tip)][-300:])
        self._found = [t for t in self._found if t is not tip]
        self._draw_tips()

    def _show_checks(self, _args: dict, done: Callable[[dict], None]) -> None:
        self._send_facts()

        def ready(found, error: str) -> None:
            if not isinstance(found, list):
                done({"ok": False, "text": error or "The Geoduet app gave no usable answer."})
                return
            self._show_all = True
            QSettings().setValue(DISMISSED, [k for k in self._dismissed() if k not in {self._key(t) for t in found}])
            self._on_checks(found, "")
            done({"ok": True, "say": f"{len(found)} suggestion{'s' * (len(found) != 1)} for this project." if found else "Nothing to repair or improve was found."})

        self.helper.ask("checks", ready)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._offer_review()
        if self._stale or not self._found:
            self._look.start(300)

    def shutdown(self) -> None:
        self._closed = True
        self._typing.stop()
        self._doubt.stop()
        self._look.stop()
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connections.clear()
        self.helper.stop()
        self.ai.stop()


class AskFilter(QgsLocatorFilter):
    """Ctrl+K in QGIS: whatever is typed there can be handed to the ask bar, which shows what it would do."""

    def __init__(self, on_wish: Callable[[str], None]) -> None:
        super().__init__()
        self._on_wish = on_wish

    def clone(self):
        return AskFilter(self._on_wish)

    def name(self) -> str:
        return "geoduet"

    def displayName(self) -> str:  # noqa: N802
        return "Geoduet: tell the map what to do"

    def prefix(self) -> str:
        return "geo"

    def priority(self):
        return QgsLocatorFilter.Priority.Low

    def flags(self):
        return QgsLocatorFilter.Flag.FlagFast              # nothing is searched here, so no thread is needed

    def fetchResults(self, string: str, context, feedback) -> None:  # noqa: N802
        text = string.strip()
        if len(text) < 4 or (" " not in text and not context.usingPrefix):
            return
        result = QgsLocatorResult(self, f"Geoduet: {text}", text)
        result.icon = _icon()
        result.score = 0.1
        self.resultFetched.emit(result)

    def triggerResult(self, result) -> None:  # noqa: N802
        text = result.userData() if callable(result.userData) else result.userData
        QTimer.singleShot(0, lambda: self._on_wish(str(text)))


def _icon() -> QIcon:
    return QIcon(str(Path(__file__).with_name("icon.svg")))
