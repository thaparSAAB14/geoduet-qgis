"""The licence of the Geoduet app on this computer. Without one, this is all the panel shows: a button for the free trial and a field for the key.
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

SITE = "https://geoduet.com/"
OPEN = "geoduet/open"       # what the app said last time, so that the panel doesn't flicker when QGIS starts
OLD_APP = "The Geoduet app on this computer doesn't fit this plugin. Install the newest Geoduet from https://geoduet.com, then try again."
TITLES = {"ready": "Try Geoduet free for 7 days", "over": "Your free trial is over"}
GET = "This panel works together with the Geoduet app for Windows. Everything is included in the free week. No card and no email address, and it ends by itself."
THEN = "After the installation this panel goes on by itself. If you have a licence key, you can paste it here then."
TRY = "Everything is included. No card and no email address, and it ends by itself. This needs the internet for a moment."
FIRST = "Paste the key from your email. This needs the internet for a moment. Once a key is in use, it can't be refunded."
PATIENCE_MS = 45_000        # the app itself waits 20 s for the licence server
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
        self._said = ""             # why the last try to start didn't work
        self.plan: dict = {}
        self.open = QSettings().value(OPEN, False, type=bool)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("Start using Geoduet", self)
        font = self.title.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() * 1.25)
        self.title.setFont(font)
        layout.addWidget(self.title)
        row = QHBoxLayout()
        self.label = QLabel("", self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.button = QPushButton("Licence…", self)
        self.button.clicked.connect(self.ask)
        row.addWidget(self.label, 1)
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
        self.get_app.clicked.connect(lambda: open_site(SITE + "try"))
        self.free = QPushButton("Start free trial", self)
        self.free.clicked.connect(self._on_trial)
        for button in (self.get_app, self.free):
            button.setMinimumHeight(40)
            font = button.font()
            font.setBold(True)
            button.setFont(font)
            layout.addWidget(button)
        self.then = QLabel(THEN, self)
        self.then.setWordWrap(True)
        layout.addWidget(self.then)
        self.form = QWidget(self)
        fields = QVBoxLayout(self.form)
        fields.setContentsMargins(0, 0, 0, 0)
        self.hint = QLabel("Do you have a licence key? Paste it here. Once a key is in use, it can't be refunded.", self.form)
        self.hint.setWordWrap(True)
        self.hint.setContentsMargins(0, 14, 0, 0)
        fields.addWidget(self.hint)
        self.key = QLineEdit(self.form)
        self.key.setPlaceholderText("Paste your licence key")
        self.key.setMinimumHeight(32)
        fields.addWidget(self.key)
        buttons = QHBoxLayout()
        self.start = QPushButton("Start", self.form)
        self.start.setMinimumHeight(32)
        self.get = QPushButton("Get a key", self.form)
        self.get.setMinimumHeight(32)
        buttons.addWidget(self.start, 1)
        buttons.addWidget(self.get)
        fields.addLayout(buttons)
        layout.addWidget(self.form)
        self.start.clicked.connect(self._on_start)
        self.key.returnPressed.connect(self._on_start)
        self.get.clicked.connect(lambda: open_site(str(self.plan.get("buy") or "")))
        self._draw("" if self.open else "One moment…")
        self._again = QTimer(self)              # QGIS can stay open for weeks, and the app renews the licence when it is asked
        self._again.timeout.connect(self.refresh)
        self._again.start(LOOK_AGAIN_MS)
        self._app_there = QTimer(self)
        self._app_there.timeout.connect(self._look_for_app)
        self.refresh()

    def _draw(self, text: str) -> None:
        missing = text == native.NO_APP           # only the plugin is on this computer: a key is no use before the app is there
        get = missing and native.WINDOWS
        self.label.setText(GET if get else text)
        trial = self.plan.get("trial")            # ready, on, over, or nothing: then there is a key, or an app that knows no trial
        self.title.setText(TITLES["ready"] if get else "Geoduet needs Windows, for now" if missing else TITLES.get(trial, "Start using Geoduet"))
        self.title.setVisible(not self.open)
        self.form.setVisible(not self.open and not missing)
        self.get_app.setVisible(get)
        self.then.setVisible(get)
        self.free.setVisible(not self.open and trial == "ready")
        self.hint.setVisible(not self.open and trial in TITLES)
        self.button.setVisible(self.open and bool(self.plan.get("key")))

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
        self.plan = plan if isinstance(plan, dict) and plan.get("plan") in ("none", "free", "pro") else {}
        if not good and text == native.NO_APP:
            self._app_there.start(APP_THERE_MS)
        if not self.plan and not good and text != native.NO_APP:
            self._draw(text)                      # the app had a bad moment: that says nothing about the licence
            return
        if self.get_it.isEnabled():               # not while it is at it, and what it said at the end stays
            new = self.plan.get("update") if isinstance(self.plan.get("update"), dict) else {}
            self.news.setText(f"Geoduet {new.get('version')} is out. {new.get('news') or ''}".strip())
            self.newer.setVisible(bool(new.get("version")))
        before, self.open = self.open, self.plan.get("plan") in ("free", "pro")
        if not self.plan:
            text = text if text == native.NO_APP else OLD_APP
        elif self.plan.get("trial") == "ready":
            text = self._said or TRY
        elif "trial" not in self.plan and not self.open and not self.plan.get("key"):      # an app from before the trial
            text = FIRST
        else:
            text = str(self.plan.get("text") or "")
        self._draw(text)
        if self.open != before:
            QSettings().setValue(OPEN, self.open)
            self.changed.emit(self.open)

    def _on_start(self) -> None:
        if not self.start.isEnabled():               # the Enter key doesn't know that
            return
        if typed := self.key.text().strip():
            self._begin(["activate", "-"], typed)
        else:
            self.label.setText("Paste the key from your email first.")

    def _on_trial(self) -> None:
        self._begin(["trial"], "")

    def _begin(self, args: list[str], typed: str) -> None:
        for button in (self.start, self.free):
            button.setEnabled(False)
        self.label.setText("One moment…")

        def told(good: bool, text: str) -> None:
            for button in (self.start, self.free):
                button.setEnabled(True)
            self.label.setText(text)
            self._said = "" if good else text
            if good:
                self.key.clear()
            if good or args == ["trial"]:            # a no can mean that this computer has had its trial: the app knows
                self.refresh()
        self._run(args, typed, told)

    def _on_update(self) -> None:
        for button in (self.get_it, self.button, self.start, self.free):       # another question to the app would end this one
            button.setEnabled(False)
        self.news.setText("Getting the newest Geoduet. This can take a few minutes…")

        def told(good: bool, text: str) -> None:
            for button in (self.button, self.start, self.free):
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
        """For a computer that has a licence: another key, or take this one off. During the free trial: the first key."""
        trial = self.plan.get("trial") == "on"
        box = QDialog(parent)
        box.setWindowTitle("Geoduet licence")
        layout = QVBoxLayout(box)
        box.message = QLabel(str(self.plan.get("text") or "") + (" Once a licence key is in use, it can't be refunded." if trial else ""), box)
        box.message.setWordWrap(True)
        box.message.setMinimumWidth(380)
        box.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(box.message)
        row = QHBoxLayout()
        box.key = QLineEdit(box)
        box.key.setPlaceholderText("Paste your licence key" if trial else "Paste another licence key")
        box.use = QPushButton("Use this key", box)
        box.use.setEnabled(False)
        box.key.textChanged.connect(lambda text: box.use.setEnabled(bool(text.strip())))
        row.addWidget(box.key, 1)
        row.addWidget(box.use)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, box)
        box.off = buttons.addButton("Take it off this computer", QDialogButtonBox.ButtonRole.ActionRole)
        if trial:                                    # nothing to take to another computer, and hiding it doesn't last in every Qt
            buttons.removeButton(box.off)
        box.site = buttons.addButton("Buy Geoduet" if trial else "My account", QDialogButtonBox.ButtonRole.ActionRole)
        box.site.clicked.connect(lambda: open_site(str(self.plan.get("buy" if trial else "account") or "")))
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
        process, self._process = self._process, None
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(2_000)
