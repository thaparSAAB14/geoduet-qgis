"""The key of the Geoduet app on this computer. Without one, this is all the panel shows: where to get a free key, and a field for it.
With one, it is a line at the bottom of the panel. The app asks our server and decides; the plugin only passes it on.
Somebody who found the plugin in QGIS has no app yet: then the panel says where to get it, and goes on by itself when it is there.
"""

from __future__ import annotations

import json

from qgis.PyQt.QtCore import QProcess, QSettings, Qt, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import native

try:
    from . import bring             # only in the file from geoduet.com, which brings the app along. The plugin in QGIS's list has no such module
except ImportError:
    bring = None

SITE = "https://geoduet.com/"
OPEN = "geoduet/open"       # what the app said last time, so that the panel doesn't flicker when QGIS starts
OLD_APP = "The Geoduet app on this computer doesn't fit this plugin. Install the newest Geoduet from https://geoduet.com, then try again."
GET = "This panel works together with the Geoduet app for Windows. It's free for everyone."
THEN = "Our website gives you a key and a file for QGIS. Choose Plugins > Manage and Install Plugins… > Install from ZIP, and take that file. Then this panel goes on by itself."
FREE = "You need a key, and it's free. Type in your email address on our website, and you have it at once. Each computer needs a key of its own."
PATIENCE_MS = 45_000        # the app itself waits 20 s for our server
UPDATE_MS = 15 * 60_000     # a few MB over a slow line, and then the plugin in every QGIS profile
LOOK_AGAIN_MS = 6 * 3_600_000
APP_THERE_MS = 3_000        # it only looks for a small file


def open_site(url: str) -> None:
    """Our own pages only, whatever the answer of the app says."""
    QDesktopServices.openUrl(QUrl(url if url.startswith(SITE) else SITE))


class Account(QWidget):
    changed = pyqtSignal(bool)      # may Geoduet be used?

    def __init__(self, parent=None, *, command_fn=None) -> None:
        super().__init__(parent)
        self._command_fn = command_fn or native.app_command
        self._process: QProcess | None = None
        self.plan: dict = {}
        self.open = QSettings().value(OPEN, False, type=bool)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("Geoduet is free", self)
        font = self.title.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.25)
        self.title.setFont(font)
        layout.addWidget(self.title)
        row = QHBoxLayout()
        self.label = QLabel("", self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.coffee = QLabel(f'Do you like Geoduet? <a href="{SITE}coffee">Buy me a coffee</a>', self)
        self.coffee.linkActivated.connect(open_site)
        self.button = QPushButton("Key…", self)
        self.button.clicked.connect(self.ask)
        row.addWidget(self.label, 1)
        row.addWidget(self.coffee, 1)
        row.addWidget(self.button)
        layout.addLayout(row)
        self.newer = QWidget(self)              # only when a newer version is out
        line = QHBoxLayout(self.newer)
        line.setContentsMargins(0, 0, 0, 0)
        self.news = QLabel("", self.newer)
        self.news.setWordWrap(True)
        self.news.setTextFormat(Qt.TextFormat.PlainText)
        self.get_it = QPushButton("Update", self.newer)
        self.get_it.clicked.connect(self._on_update)
        line.addWidget(self.news, 1)
        line.addWidget(self.get_it)
        self.newer.hide()
        layout.addWidget(self.newer)
        self.get_app = QPushButton("Get Geoduet for Windows", self)
        self.get_key = QPushButton("Get my free key", self)
        for button in (self.get_app, self.get_key):
            button.clicked.connect(lambda: open_site(SITE + "key"))
            button.setMinimumHeight(40)
            font = button.font()
            font.setBold(True)
            button.setFont(font)
            layout.addWidget(button)
        self.then = QLabel(THEN, self)
        self.then.setWordWrap(True)
        layout.addWidget(self.then)
        self.set_up = bring.SetUp(self, open_site) if bring else None
        if self.set_up:
            self.set_up.done.connect(self.refresh)
            layout.addWidget(self.set_up)
        self.form = QWidget(self)
        fields = QVBoxLayout(self.form)
        fields.setContentsMargins(0, 0, 0, 0)
        self.key = QLineEdit(self.form)
        self.key.setPlaceholderText("Then paste your key here")
        self.key.setMinimumHeight(32)
        fields.addWidget(self.key)
        self.start = QPushButton("Start", self.form)
        self.start.setMinimumHeight(32)
        fields.addWidget(self.start)
        layout.addWidget(self.form)
        self.start.clicked.connect(self._on_start)
        self.key.returnPressed.connect(self._on_start)
        self._draw("" if self.open else "One moment…")
        self._again = QTimer(self)              # QGIS can stay open for weeks, and the app renews its pass when it is asked
        self._again.timeout.connect(self.refresh)
        self._again.start(LOOK_AGAIN_MS)
        self._app_there = QTimer(self)
        self._app_there.timeout.connect(self._look_for_app)
        self.refresh()

    def _draw(self, text: str) -> None:
        bringing = bool(bring) and bring.there()  # the app lies next to this plugin, and its place is somewhere else
        missing = bringing or text == native.NO_APP       # only the plugin is on this computer: a key is no use before the app is there
        get = missing and native.WINDOWS and not bringing
        text = "" if bringing else GET if get else text
        self.label.setText(text)
        self.label.setVisible(bool(text))
        self.title.setText("Geoduet needs Windows, for now" if missing and not native.WINDOWS else "Geoduet is free")
        self.title.setVisible(not self.open)
        self.form.setVisible(not self.open and not missing)
        self.get_app.setVisible(get)
        self.then.setVisible(get)
        self.get_key.setVisible(not self.open and not missing)
        self.coffee.setVisible(self.open and not text and not bringing)
        self.button.setVisible(self.open and bool(self.plan.get("key")) and not bringing)
        if self.set_up:
            self.set_up.setVisible(bringing)

    def _look_for_app(self) -> None:
        try:
            self._command_fn()
        except native.AppError:
            return
        self._app_there.stop()
        self.refresh()

    def refresh(self) -> None:
        if self._process is None:
            self._run(["plan", "--json"], "", self._on_plan)

    def _on_plan(self, good: bool, text: str) -> None:
        try:
            plan = json.loads(text) if good else {}
        except ValueError:
            plan = {}
        self.plan = plan if isinstance(plan, dict) and plan.get("plan") in ("none", "pro") else {}
        if not good and text == native.NO_APP:
            self._app_there.start(APP_THERE_MS)
        if not self.plan and not good and text != native.NO_APP:
            self._draw(text)                      # the app had a bad moment: that says nothing about the key
            return
        if self.get_it.isEnabled():               # not while it is at it, and what it said at the end stays
            new = self.plan.get("update") if isinstance(self.plan.get("update"), dict) else {}
            self.news.setText(f"Geoduet {new.get('version')} is out. {new.get('news') or ''}".strip())
            self.newer.setVisible(bool(new.get("version")))
        before, self.open = self.open, self.plan.get("plan") == "pro"
        if not self.plan:
            text = text if text == native.NO_APP else OLD_APP
        elif self.open:
            text = ""
        else:                                     # an older app still talks about its price and a trial here
            text = str(self.plan.get("text") or "") if self.plan.get("key") else FREE
        self._draw(text)
        if self.open != before:
            QSettings().setValue(OPEN, self.open)
            self.changed.emit(self.open)

    def _on_start(self) -> None:
        if not self.start.isEnabled():               # the Enter key doesn't know that
            return
        if not (typed := self.key.text().strip()):
            self.label.setText("Paste your key into the field first.")
            return
        self.start.setEnabled(False)
        self.label.setText("One moment…")

        def told(good: bool, text: str) -> None:
            self.start.setEnabled(True)
            self.label.setText(text)
            if good:
                self.key.clear()
                self.refresh()
        self._run(["activate", "-"], typed, told)

    def _on_update(self) -> None:
        for button in (self.get_it, self.button, self.start):       # another question to the app would end this one
            button.setEnabled(False)
        self.news.setText("Getting the newest Geoduet. This can take a few minutes…")

        def told(good: bool, text: str) -> None:
            for button in (self.button, self.start):
                button.setEnabled(True)
            self.get_it.setVisible(not good)
            self.get_it.setEnabled(not good)
            self.news.setText(text)
        self._run(["update"], "", told, UPDATE_MS)

    def _run(self, args: list[str], typed: str, done, patience_ms: int = PATIENCE_MS) -> None:
        """Start the app without holding up QGIS. done(it worked, what it said). Takes the place of a question that is still open."""
        if self._process is not None:
            self._process.kill()
        try:
            command = self._command_fn()
        except native.AppError as exc:
            done(False, str(exc))
            return
        process = self._process = QProcess(self)

        def finish(*_) -> None:
            if self._process is not process:       # another one took its place
                process.deleteLater()
                return
            self._process = None
            good = process.exitStatus() == QProcess.ExitStatus.NormalExit and process.exitCode() == 0 and \
                process.error() != QProcess.ProcessError.FailedToStart
            raw = process.readAllStandardOutput() if good else process.readAllStandardError()
            process.deleteLater()
            done(good, bytes(raw).decode("utf-8", "replace").strip() or "The Geoduet app did not answer. Try again.")

        process.finished.connect(finish)
        process.errorOccurred.connect(lambda error: finish() if error == QProcess.ProcessError.FailedToStart else None)
        process.started.connect(lambda: (process.write(typed.encode("utf-8")), process.closeWriteChannel()))
        patience = QTimer(process)                # goes away together with the process
        patience.setSingleShot(True)
        patience.timeout.connect(process.kill)
        patience.start(patience_ms)
        process.start(command[0], [*command[1:], *args])

    def ask(self) -> None:
        self.dialog(self.window()).exec()

    def dialog(self, parent=None) -> QDialog:
        """For a computer that has a key: another one, or take this one off."""
        box = QDialog(parent)
        box.setWindowTitle("Geoduet key")
        layout = QVBoxLayout(box)
        box.message = QLabel(str(self.plan.get("text") or ""), box)
        box.message.setWordWrap(True)
        box.message.setMinimumWidth(380)
        box.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(box.message)
        row = QHBoxLayout()
        box.key = QLineEdit(box)
        box.key.setPlaceholderText("Paste another key")
        box.use = QPushButton("Use this key", box)
        box.use.setEnabled(False)
        box.key.textChanged.connect(lambda text: box.use.setEnabled(bool(text.strip())))
        row.addWidget(box.key, 1)
        row.addWidget(box.use)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, box)
        box.off = buttons.addButton("Take it off this computer", QDialogButtonBox.ButtonRole.ActionRole)
        box.site = buttons.addButton("Get another free key", QDialogButtonBox.ButtonRole.ActionRole)
        box.site.clicked.connect(lambda: open_site(SITE + "key"))
        buttons.rejected.connect(box.reject)
        layout.addWidget(buttons)

        def go(args: list[str], typed: str) -> None:
            def told(good: bool, text: str) -> None:
                self.refresh()
                try:
                    box.message.setText(text)
                    box.off.setEnabled(not good)
                    box.use.setEnabled(not good)
                except RuntimeError:                   # the window was closed meanwhile
                    pass
            box.off.setEnabled(False)
            box.use.setEnabled(False)
            box.message.setText("One moment…")
            self._run(args, typed, told)

        box.off.clicked.connect(lambda: go(["release"], ""))
        box.use.clicked.connect(lambda: go(["activate", "-"], box.key.text().strip()))
        return box

    def shutdown(self) -> None:
        self._again.stop()
        self._app_there.stop()
        if self.set_up:
            self.set_up.shutdown()
        process, self._process = self._process, None
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(2_000)
