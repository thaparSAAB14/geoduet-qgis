"""ArcGIS Pro files as a natural part of QGIS: Project > Open, drag and drop, the Browser panel, the Processing Toolbox.

The conversion itself is done by the separate Geoduet app. This file finds that app, starts it and hands its result
to QGIS. The ArcGIS file is only read, and the converted project stays unsaved until the person saves it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsDataItem,
    QgsDataItemProvider,
    QgsLayerDefinition,
    QgsDirectoryItem,
    QgsProcessingAlgorithm,
    QgsProcessingAlgRunnerTask,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingFeedback,
    QgsProcessingOutputFile,
    QgsProcessingOutputHtml,
    QgsProcessingOutputString,
    QgsProcessingParameterFile,
    QgsProcessingParameterFolderDestination,
    QgsProcessingProvider,
    QgsProject,
    QgsSettings,
)
from qgis.gui import QgsCustomDropHandler, QgsCustomProjectOpenHandler, QgsDataItemGuiProvider, QgsGui
from qgis.PyQt.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QObject, QProcess, QProcessEnvironment, Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QAction, QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox, QPushButton

from . import ICON
from .tools import add_background_map, save_copy

PROJECT_FILES = (".aprx", ".mapx", ".pagx")
LAYER_FILES = (".lyrx",)
WINDOWS = sys.platform == "win32"      # the app runs nowhere else yet
NO_APP = (
    "This needs the Geoduet app on your computer. Get it at https://geoduet.com/try: "
    "everything is free for 7 days, without a card or an email address."
    if WINDOWS else
    "This needs the Geoduet app, and that runs only on Windows 10 and 11 for now. "
    "Would you use it on this computer? Write to connect@geoduet.com."
)
MAX_OPENED = 20  # conversions and folder checks kept in the work folder, so their reports stay readable


class AppError(RuntimeError):
    """The Geoduet app is missing or could not do it. The message is for the person using QGIS."""


# --- the Geoduet app ---------------------------------------------------------

def app_command() -> list[str]:
    """How to start the Geoduet app, as the app itself wrote it down."""
    try:
        command = json.loads((Path.home() / ".geoduet" / "app.json").read_text(encoding="utf-8"))["command"]
    except (OSError, ValueError, KeyError, TypeError):
        raise AppError(NO_APP) from None
    if (not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command)
            or not Path(command[0]).is_absolute() or not Path(command[0]).is_file()):
        raise AppError(NO_APP)
    return command


def _run_app(args: list[str], what: str, feedback=None, timeout_s: float = 300, beside: str = "") -> dict:
    """Start the app and wait for the last line it prints, which is its answer. `beside`: also look for drawings there."""
    command = app_command()
    process = QProcess()
    surroundings = QProcessEnvironment.systemEnvironment()
    places = [*([beside] if beside else []), *QgsApplication.svgPaths()]           # where symbol drawings live
    surroundings.insert("GEODUET_SVG_FOLDERS", os.pathsep.join(places))
    process.setProcessEnvironment(surroundings)
    process.start(command[0], [*command[1:], *args])
    if not process.waitForStarted(20_000):
        raise AppError(f"The Geoduet app did not start: {process.errorString()}")
    process.closeWriteChannel()
    until, out = time.monotonic() + timeout_s, b""
    while not process.waitForFinished(200) and process.state() != QProcess.ProcessState.NotRunning:
        out += bytes(process.readAllStandardOutput())
        stopped = feedback is not None and feedback.isCanceled()
        if stopped or time.monotonic() > until:
            process.kill()
            process.waitForFinished(5_000)
            raise AppError("Stopped." if stopped else f"{what} took too long.")
        if feedback is not None:
            _progress(out, feedback)
    out += bytes(process.readAllStandardOutput())
    try:
        answer = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
        if answer.get("error"):
            raise AppError(answer["error"])
        return answer
    except (ValueError, IndexError, KeyError, AttributeError, TypeError):
        detail = bytes(process.readAllStandardError()).decode("utf-8", "replace").strip().splitlines()
        raise AppError("The Geoduet app gave no usable answer" + (f": {detail[-1]}" if detail else ".")) from None


def _progress(out: bytes, feedback) -> None:
    """The folder check prints {"done", "all", "name"} for every file."""
    lines = out.decode("utf-8", "replace").splitlines()[:-1]
    try:
        step = json.loads(lines[-1]) if lines else {}
        if step.get("all"):
            feedback.setProgress(100 * step["done"] / step["all"])
            feedback.setProgressText(step["name"])
    except (ValueError, AttributeError):
        pass


def convert(source: str | Path, out_dir: str | Path, feedback=None, timeout_s: float = 300, beside: str = "") -> list[dict]:
    """Run the app on one file: [{"map", "project", "report", "layers"}]."""
    answer = _run_app([str(source), "-o", str(out_dir), "--json"], f"Converting {Path(source).name}", feedback, timeout_s, beside)
    if not answer.get("results"):
        raise AppError("The Geoduet app gave no usable answer.")
    return answer["results"]


def _work_folder(kind: str = "opened") -> Path:
    root = Path.home() / ".geoduet" / kind
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for old in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)[:-MAX_OPENED]:
        shutil.rmtree(old, ignore_errors=True)
    folder = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    folder.mkdir()
    return folder


def _can_write(folder: Path) -> bool:
    """Windows says yes to every folder that is asked about its rights, so try it."""
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def outcome(rows: list[dict]) -> str:
    """ "12 layers ready, 3 to check, 1 without its data" for one converted map."""
    count = {s: sum(r["status"] == s for r in rows) for s in ("ready", "check", "missing", "skipped")}
    parts = [f"{count['ready']} ready"]
    parts += [f"{count[s]} {words}" for s, words in
              (("check", "to check"), ("missing", "without their data"), ("skipped", "not supported yet")) if count[s]]
    return ", ".join(parts)


# --- opening -----------------------------------------------------------------

report_bar = None          # the message about the last opened file; the automatic map page adds its button there


class ArcGisFiles:
    """Opens ArcGIS files in this QGIS window."""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.on_open = None              # the panel's map pages want to know
        self.on_missing = None       # shows the window that looks for moved files
        self.on_convert = None       # a map moved between ArcGIS and QGIS, either way: real use, for the review ask

    def open_project(self, source: str) -> bool:
        """Fill the empty project QGIS has just made. False = nothing was opened, and the person knows why."""
        path = Path(source)
        try:
            results = convert(path, _work_folder())
        except (AppError, OSError) as e:
            self._tell(f"{path.name} was not opened.\n\n{e}")
            return False
        chosen = results[0]
        if len(results) > 1:
            names = [f"{i}. {r['map']}" for i, r in enumerate(results, 1)]
            with _ArrowCursor():
                pick, ok = QInputDialog.getItem(
                    self._window(), "Geoduet", f"{path.name} has {len(results)} maps. Which one do you want to open?",
                    names, 0, False)
            if not ok:
                return False
            chosen = results[names.index(pick)]
        project = QgsProject.instance()
        with _KeepBroken(self.on_missing is not None):
            read = project.read(chosen["project"])
        if not read:
            self._tell(f"QGIS could not read the converted project.\n\n{project.error()}")
            return False
        # An unsaved project that came from the ArcGIS file: QGIS lists that file under Recent Projects, and Save asks
        # for a new name in the same folder.
        project.setFileName(None)
        project.setOriginalPath(str(path))
        QgsSettings().setValue("UI/lastProjectDir", str(path.parent))
        QTimer.singleShot(0, lambda: project.setDirty(True))
        QTimer.singleShot(0, lambda: self._report(path.name, chosen))
        QTimer.singleShot(0, lambda: self._picture(chosen["report"]))
        if self.on_open:
            QTimer.singleShot(0, self.on_open)
        if self.on_convert:
            self.on_convert()
        return True

    def add_layers(self, source: str) -> bool:
        """Put the layers of an ArcGIS layer file (.lyrx) into the open project, groups included."""
        path, project = Path(source), QgsProject.instance()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            chosen = convert(path, _work_folder())[0]
            other, before = QgsProject(), len(project.mapLayers())
            if not other.read(chosen["project"]):
                raise AppError(f"QGIS could not read the converted layers. {other.error()}")
            qlr = str(Path(chosen["project"]).with_suffix(".qlr"))
            ok, problem = QgsLayerDefinition.exportLayerDefinition(qlr, other.layerTreeRoot().children())
            if ok:
                ok, problem = QgsLayerDefinition.loadLayerDefinition(qlr, project, project.layerTreeRoot())
            if not ok or len(project.mapLayers()) == before:
                raise AppError(problem or "The file has no layers that QGIS can use.")
        except (AppError, OSError) as e:
            self._tell(f"{path.name} was not added.\n\n{e}")
            return False
        finally:
            QApplication.restoreOverrideCursor()
        self._report(path.name, chosen)
        return True

    def open(self, source: str) -> None:
        """From a drop or a double click: QGIS first asks about unsaved changes, exactly as Project > Open does."""
        if Path(source).suffix.lower() in LAYER_FILES:
            self.add_layers(source)
        elif self.iface.newProject(True):
            self.iface.addProject(source)

    def _add_background(self, button) -> None:
        answer = add_background_map()
        if answer["ok"]:
            button.setEnabled(False)
        else:
            self._tell(answer["text"])

    def _find_missing(self, name: str, lost: int, widget, button) -> None:
        fixed = self.on_missing()
        if not fixed:
            return
        left = max(lost - fixed, 0)
        try:
            widget.setText(f"{name}: {fixed} layer{'s' * (fixed != 1)} found {'their' if fixed != 1 else 'its'} data again" + (f", {left} still without." if left else "."))
            button.setVisible(bool(left))
        except RuntimeError:            # the message was closed meanwhile
            pass

    def _picture(self, report: str) -> None:
        """Put a picture of the opened map into its report, as soon as QGIS has drawn it."""
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        if canvas is None:
            return

        self._no_picture()
        opened = QgsProject.instance().fileName()

        def drawn() -> None:
            self._no_picture()
            if QgsProject.instance().fileName() != opened:       # another project by now
                return
            image, data = canvas.grab().toImage(), QByteArray()
            if image.width() < 200 or image.height() < 150:
                return
            buffer = QBuffer(data)
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            image.scaledToWidth(min(1400, image.width()), Qt.TransformationMode.SmoothTransformation).save(buffer, "JPG", 86)
            figure = (f'<figure><img alt="" src="data:image/jpeg;base64,{bytes(data.toBase64()).decode()}">'
                      "<figcaption>The map in QGIS, right after it was opened.</figcaption></figure>")
            try:
                page = Path(report).read_text(encoding="utf-8")
                Path(report).write_text(page.replace("<!--picture-->", figure, 1), encoding="utf-8")
            except OSError:
                pass                                   # the report is complete without it

        self._drawn = drawn
        canvas.mapCanvasRefreshed.connect(drawn)

    def _no_picture(self) -> None:
        waiting, self._drawn = getattr(self, "_drawn", None), None
        if waiting is not None:
            self.iface.mapCanvas().mapCanvasRefreshed.disconnect(waiting)

    def stop(self) -> None:
        """The plugin is being switched off: nothing may come back to it later."""
        self._no_picture()
        for run in getattr(self, "_checks", []):
            if not run[-1]:
                run[2].cancel()

    def save_for_arcgis(self) -> None:
        """The open project, as it is now, as a project for ArcGIS Pro."""
        project, here = QgsProject.instance(), Path(QgsProject.instance().fileName() or QgsProject.instance().originalPath())
        if not project.mapLayers():
            self._tell("There is nothing to save for ArcGIS Pro yet. Open a project or add a layer first.")
            return
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", here.stem or project.title()).strip(" .") or "map"
        try:
            app_command()                              # before anything is written
        except AppError as e:
            self._tell(str(e))
            return
        folder = here.parent if here.name and _can_write(here.parent) else None
        if folder is None:
            picked = QFileDialog.getExistingDirectory(self._window(), "Where should the files for ArcGIS Pro go?",
                                                      QgsSettings().value("UI/lastProjectDir", "", type=str))
            if not picked:
                return
            folder = Path(picked)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            copy = _work_folder("sent") / f"{stem}.qgz"
            out = folder / f"{stem} for ArcGIS Pro"
            out.mkdir(parents=True, exist_ok=True)
            n = next(i for i in range(1, 1000) if not (out / f"data{'' if i == 1 else f' {i}'}.gdb").exists())
            saved = save_copy(str(copy), str(out / f"data{'' if n == 1 else f' {n}'}.gdb"))
            if not saved["ok"]:
                raise AppError(saved["text"])
            result = convert(copy, out, beside=str(here.parent) if here.name else "")[0]
        except (AppError, OSError) as e:
            self._tell(f"The project was not saved for ArcGIS Pro.\n\n{e}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        if self.on_convert:
            self.on_convert()
        bar = self.iface.messageBar() if self.iface is not None else None
        if bar is None:
            return
        pages = len(result.get("pages") or [])
        text = "1 map" + (f", {pages} page{'s' * (pages > 1)}" if pages else "")
        look = sum(row["status"] != "ready" for row in result["layers"])
        widget = bar.createMessage("Geoduet", f"Saved for ArcGIS Pro: {text}.")          # longer texts are cut off on a small screen
        buttons = [("Open folder", str(Path(result["project"]).parent)), (f"Show report ({look} to check)" if look else "Show report", result["report"])]
        if os.name == "nt":                            # Windows knows which program opens an .aprx
            buttons.insert(0, ("Open in ArcGIS Pro", result["project"]))
        for name, target in buttons:
            button = QPushButton(name, widget)
            button.clicked.connect(lambda _=False, target=target: QDesktopServices.openUrl(QUrl.fromLocalFile(target)))
            widget.layout().addWidget(button)
        bar.pushWidget(widget, Qgis.MessageLevel.Success, 0)

    def check_folder(self, folder: str = "") -> None:
        """Ask for a folder, check every ArcGIS file in it in the background, and open the report."""
        if not folder:
            start = QgsSettings().value("UI/lastProjectDir", "", type=str)
            folder = QFileDialog.getExistingDirectory(self._window(), "Which folder has your ArcGIS files?", start)
        if not folder:
            return
        algorithm = CheckFolder()
        algorithm.initAlgorithm()
        ready, why = algorithm.canExecute()
        if not ready:
            self._tell(why)
            return
        context, feedback = QgsProcessingContext(), QgsProcessingFeedback()
        task = QgsProcessingAlgRunnerTask(
            algorithm, {"INPUT": folder, "OUTPUT": str(_work_folder("checked"))}, context, feedback)
        self._checks = [c for c in getattr(self, "_checks", []) if not c[-1]]
        run = [algorithm, context, feedback, task, False]          # Python must hold on to them until the task is done
        self._checks.append(run)

        def done(ok: bool, results: dict) -> None:
            run[-1] = True
            self._checked(Path(folder).name or folder, ok, results, feedback)

        task.executed.connect(done)
        QgsApplication.taskManager().addTask(task)
        if self.iface is not None:
            self.iface.messageBar().pushMessage(
                "Geoduet", f"Checking the ArcGIS files in {Path(folder).name or folder}. You can keep working.",
                Qgis.MessageLevel.Info, 6)

    def _checked(self, name: str, ok: bool, results: dict, feedback) -> None:
        bar = self.iface.messageBar() if self.iface is not None else None
        if not ok or not results.get("REPORT"):
            if not feedback.isCanceled():
                text = results.get("SUMMARY") or feedback.textLog().strip().splitlines()[-1:] or ["It did not finish."]
                self._tell(f"{name} was not checked.\n\n{text if isinstance(text, str) else text[0]}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(results["REPORT"]))
        if bar is None:
            return
        widget = bar.createMessage("Geoduet", f"{name}: " + " ".join(results["SUMMARY"].splitlines()[:2]))
        button = QPushButton("Show report", widget)
        button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(results["REPORT"])))
        widget.layout().addWidget(button)
        bar.pushWidget(widget, Qgis.MessageLevel.Success, 0)

    def _window(self):
        return self.iface.mainWindow() if self.iface is not None else None

    def _tell(self, text: str) -> None:
        with _ArrowCursor():
            QMessageBox.warning(self._window(), "Geoduet", text)

    def _report(self, name: str, result: dict) -> None:
        bar = self.iface.messageBar() if self.iface is not None else None
        if bar is None:
            return
        rows = result["layers"]
        widget = bar.createMessage("Geoduet", f"{name}: {outcome(rows)}.")
        button = QPushButton("Show report", widget)
        button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(result["report"])))
        widget.layout().addWidget(button)
        if any(n.startswith("Esri basemap.") for r in rows for n in r["notes"]):
            background = QPushButton("Add OpenStreetMap", widget)
            background.setToolTip("Esri basemaps can't be used here. This puts OpenStreetMap under your layers. It needs the internet.")
            background.clicked.connect(lambda: self._add_background(background))
            widget.layout().addWidget(background)
        if self.on_missing is not None and any(r["status"] == "missing" for r in rows):
            find = QPushButton("Find missing data", widget)
            find.setToolTip("Looks for files that were moved and repairs all their layers together.")
            find.clicked.connect(lambda: self._find_missing(name, sum(r["status"] == "missing" for r in rows), widget, find))
            widget.layout().addWidget(find)
        good = all(r["status"] == "ready" for r in rows)
        bar.pushWidget(widget, Qgis.MessageLevel.Success if good else Qgis.MessageLevel.Info, 0)
        global report_bar
        report_bar = widget


class _KeepBroken(QObject):
    """While an ArcGIS project opens, layers without their data stay as they are: the message afterwards offers to find
    all of them together. Without this QGIS first shows a window in which each one is repaired by hand."""

    def __init__(self, on: bool) -> None:
        super().__init__()
        self._on = on and QApplication.instance() is not None

    def __enter__(self):
        if self._on:
            QApplication.instance().installEventFilter(self)

    def __exit__(self, *_):
        if self._on:
            QApplication.instance().removeEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Show and isinstance(watched, QDialog) and watched.objectName() == "QgsHandleBadLayersBase":
            watched.setWindowOpacity(0)
            QTimer.singleShot(0, watched.reject)        # its button "Keep Unavailable Layers"
        return False


class _ArrowCursor:
    """QGIS shows a waiting cursor while it opens a project; a question needs a normal one."""

    def __enter__(self):
        QApplication.setOverrideCursor(Qt.CursorShape.ArrowCursor)

    def __exit__(self, *_):
        QApplication.restoreOverrideCursor()


class ProjectOpenHandler(QgsCustomProjectOpenHandler):
    """Project > Open and Recent Projects."""

    def __init__(self, files: ArcGisFiles) -> None:
        super().__init__()
        self._files = files

    def filters(self):
        return ["ArcGIS Pro projects, maps and layouts (" + " ".join(f"*{s}" for s in PROJECT_FILES) + ")"]

    def handleProjectOpen(self, file):  # noqa: N802
        if Path(file).suffix.lower() not in PROJECT_FILES:
            return False
        self._files.open_project(file)
        return True  # also after a failure: the person has been told, and QGIS cannot read the file itself

    def createDocumentThumbnailAfterOpen(self):  # noqa: N802
        return True

    def icon(self):
        return QIcon(ICON)


class DropHandler(QgsCustomDropHandler):
    """Files dropped on the QGIS window."""

    def __init__(self, files: ArcGisFiles) -> None:
        super().__init__()
        self._files = files

    def handleFileDrop(self, file):  # noqa: N802
        if Path(file).suffix.lower() not in PROJECT_FILES + LAYER_FILES:
            return False
        QTimer.singleShot(0, lambda: self._files.open(file))
        return True


# --- Browser panel -----------------------------------------------------------

class BrowserProvider(QgsDataItemProvider):
    """Lists ArcGIS files. QGIS asks for every file in a folder, from a background thread, so this only looks at the
    name. The entries are plain QgsDataItems: QGIS 3 loses the Python half of a subclass."""

    def name(self):
        return "Geoduet"

    def capabilities(self):
        return Qgis.DataItemProviderCapability.Files

    def createDataItem(self, path, parentItem):  # noqa: N802
        if not path or not path.lower().endswith(PROJECT_FILES + LAYER_FILES):
            return None
        item = QgsDataItem(Qgis.BrowserItemType.Custom, parentItem, Path(path).name, path, "Geoduet")
        item.setIcon(QIcon(ICON))
        item.setState(Qgis.BrowserItemState.Populated)  # nothing inside to expand
        item.setToolTip(f"{path}\nArcGIS file. Double-click to open it with Geoduet.")
        return item


class BrowserActions(QgsDataItemGuiProvider):
    """Double click and context menu for those files."""

    def __init__(self, files: ArcGisFiles) -> None:
        super().__init__()
        self._files = files

    def name(self):
        return "Geoduet"

    def handleDoubleClick(self, item, context):  # noqa: N802
        if item.providerKey() != "Geoduet":
            return False
        path = item.path()  # the item may be gone by the time the file is open
        QTimer.singleShot(0, lambda: self._files.open(path))
        return True

    def populateContextMenu(self, item, menu, selectedItems, context):  # noqa: N802
        if isinstance(item, QgsDirectoryItem):
            folder = item.dirPath()
            action = QAction("Check ArcGIS Files in This Folder…", menu)
            action.setIcon(QIcon(ICON))
            action.triggered.connect(lambda: self._files.check_folder(folder))
            menu.addAction(action)
            return
        if item.providerKey() != "Geoduet":
            return
        path = item.path()
        layers = path.lower().endswith(LAYER_FILES)
        action = QAction("Add ArcGIS Layers to Project" if layers else "Open ArcGIS Project", menu)
        action.triggered.connect(lambda: self._files.open(path))
        menu.addAction(action)


# --- Processing Toolbox ------------------------------------------------------

class _Convert(QgsProcessingAlgorithm):
    """Shared by both directions. In the Toolbox this also gives batch mode, models and qgis_process."""

    NAME = TITLE = HELP = FILTER = ENDING = ""

    def createInstance(self):  # noqa: N802
        return type(self)()

    def name(self):
        return self.NAME

    def displayName(self):  # noqa: N802
        return self.TITLE

    def shortHelpString(self):  # noqa: N802
        return self.HELP

    def helpUrl(self):  # noqa: N802
        return "https://geoduet.com"

    def icon(self):
        return QIcon(ICON)

    def initAlgorithm(self, configuration=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterFile("INPUT", "File to convert", fileFilter=self.FILTER))
        self.addParameter(QgsProcessingParameterFolderDestination("OUTPUT", "Folder for the result"))
        self.addOutput(QgsProcessingOutputFile("PROJECT", "Converted project"))
        self.addOutput(QgsProcessingOutputHtml("REPORT", "Report"))

    def canExecute(self):  # noqa: N802
        try:
            app_command()
        except AppError as e:
            return False, str(e)
        return True, ""

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        source = self.parameterAsFile(parameters, "INPUT", context)
        folder = self.parameterAsFileOutput(parameters, "OUTPUT", context)
        try:
            results = convert(source, folder, feedback)
        except (AppError, OSError) as e:
            raise QgsProcessingException(str(e)) from None
        for r in results:
            feedback.pushInfo(f"{r['project']}: {outcome(r['layers'])}")
            for row in r["layers"]:
                for note in row["notes"]:
                    feedback.pushInfo(f"  {row['name']}: {note}")
        return {"OUTPUT": folder, "PROJECT": results[0]["project"], "REPORT": results[0]["report"]}


class ArcGisToQgis(_Convert):
    NAME = "arcgistoqgis"
    TITLE = "ArcGIS Pro to QGIS project"
    HELP = (
        "Turns an ArcGIS Pro project (.aprx), map (.mapx), layout (.pagx) or layer file (.lyrx) into a QGIS project, "
        "with a report of what to check. ArcGIS is not needed. The ArcGIS file is only read, and nothing is overwritten. "
        "Use Run as Batch Process for a whole folder. Needs the Geoduet app from geoduet.com."
    )
    FILTER = "ArcGIS Pro files (*.aprx *.mapx *.pagx *.lyrx)"


class QgisToArcGis(_Convert):
    NAME = "qgistoarcgis"
    TITLE = "QGIS project to ArcGIS Pro (beta)"
    HELP = (
        "Turns a saved QGIS project into an ArcGIS Pro project (.aprx) with its maps and page layouts, and a report of what "
        "to check. A double click opens it. The maps and pages are also saved as single files, for a project you already have. "
        "Beta: check the result in ArcGIS Pro before you rely on it. "
        "Needs the Geoduet app from geoduet.com."
    )
    FILTER = "QGIS projects (*.qgz *.qgs)"


class CheckFolder(QgsProcessingAlgorithm):
    """What a move to QGIS would bring, for a whole folder at once."""

    def createInstance(self):  # noqa: N802
        return CheckFolder()

    def name(self):
        return "checkfolder"

    def displayName(self):  # noqa: N802
        return "Check a folder of ArcGIS files"

    def shortHelpString(self):  # noqa: N802
        return (
            "Looks at every ArcGIS Pro project, map, layout and layer file in a folder and its subfolders, and writes one "
            "report: what carries over to QGIS, whose data was not found, and what to do first. Nothing is converted or "
            "changed. ArcGIS is not needed. Needs the Geoduet app from geoduet.com."
        )

    def helpUrl(self):  # noqa: N802
        return "https://geoduet.com"

    def icon(self):
        return QIcon(ICON)

    def initAlgorithm(self, configuration=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterFile("INPUT", "Folder to check", QgsProcessingParameterFile.Behavior.Folder))
        self.addParameter(QgsProcessingParameterFolderDestination("OUTPUT", "Folder for the report"))
        self.addOutput(QgsProcessingOutputHtml("REPORT", "Report"))
        self.addOutput(QgsProcessingOutputString("SUMMARY", "Summary"))

    canExecute = _Convert.canExecute

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        source = self.parameterAsFile(parameters, "INPUT", context)
        folder = self.parameterAsFileOutput(parameters, "OUTPUT", context)
        try:
            answer = _run_app(["scan", source, "-o", folder, "--json"], "The check", feedback, 4 * 3600)
        except (AppError, OSError) as e:
            raise QgsProcessingException(str(e)) from None
        for line in answer["text"].splitlines():
            feedback.pushInfo(line)
        return {"OUTPUT": folder, "REPORT": answer["report"], "SUMMARY": answer["text"]}


class GeoduetProvider(QgsProcessingProvider):
    def id(self):
        return "geoduet"

    def name(self):
        return "Geoduet"

    def icon(self):
        return QIcon(ICON)

    def loadAlgorithms(self):  # noqa: N802
        self.addAlgorithm(ArcGisToQgis())
        self.addAlgorithm(QgisToArcGis())
        self.addAlgorithm(CheckFolder())


# --- switching it on and off -------------------------------------------------

class Native:
    """The hooks into the QGIS window, added when the plugin loads and taken away when it unloads."""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.files = ArcGisFiles(iface)
        self.open_handler = ProjectOpenHandler(self.files)
        self.drop_handler = DropHandler(self.files)
        self.browser = BrowserProvider()
        self.browser_actions = BrowserActions(self.files)

    def add(self) -> None:
        self.iface.registerCustomProjectOpenHandler(self.open_handler)
        self.iface.registerCustomDropHandler(self.drop_handler)
        QgsApplication.dataItemProviderRegistry().addProvider(self.browser)
        QgsGui.dataItemGuiProviderRegistry().addProvider(self.browser_actions)

    def remove(self) -> None:
        self.files.stop()
        self.iface.unregisterCustomProjectOpenHandler(self.open_handler)
        self.iface.unregisterCustomDropHandler(self.drop_handler)
        QgsGui.dataItemGuiProviderRegistry().removeProvider(self.browser_actions)
        QgsApplication.dataItemProviderRegistry().removeProvider(self.browser)
