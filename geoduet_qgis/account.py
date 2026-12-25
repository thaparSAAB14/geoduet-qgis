"""The licence of the Geoduet app on this computer. Without one, this is all the panel shows: a field for the key. With one, it is a line at the
bottom of the panel. The app checks the key and decides; the plugin only passes it on.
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
FIRST = "Paste the key from your email. This needs the internet for a moment. Once a key is in use, it can't be refunded."
PATIENCE_MS = 45_000        # the app itself waits 20 s for the licence server
LOOK_AGAIN_MS = 6 * 3_600_000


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
        self.form = QWidget(self)
        fields = QVBoxLayout(self.form)
        fields.setContentsMargins(0, 0, 0, 0)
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
        self.refresh()

    def _draw(self, text: str) -> None:
        self.label.setText(text)
        for part in (self.title, self.form):
            part.setVisible(not self.open)
        self.button.setVisible(self.open and bool(self.plan.get("key")))

    def refresh(self) -> None:
        if self._process is None:
            self._run(["plan", "--json"], "", self._on_plan)

    def _on_plan(self, good: bool, text: str) -> None:
        try:
            plan = json.loads(text) if good else {}
        except ValueError:
            plan = {}
        self.plan = plan if isinstance(plan, dict) and plan.get("plan") in ("none", "free", "pro") else {}
        if not self.plan and not good and text != native.NO_APP:
            self._draw(text)                      # the app had a bad moment: that says nothing about the licence
            return
        before, self.open = self.open, self.plan.get("plan") in ("free", "pro")
        fresh = self.plan.get("plan") == "none" and not self.plan.get("key")
        self._draw(FIRST if fresh else str(self.plan.get("text") or "") if self.plan else text if text == native.NO_APP else OLD_APP)
        if self.open != before:
            QSettings().setValue(OPEN, self.open)
            self.changed.emit(self.open)

    def _on_start(self) -> None:
        typed = self.key.text().strip()
        if not typed:
            self.label.setText("Paste the key from your email first.")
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

    def _run(self, args: list[str], typed: str, done) -> None:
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
        patience.start(PATIENCE_MS)
        process.start(command[0], [*command[1:], *args])

    def ask(self) -> None:
        self.dialog(self.window()).exec()

    def dialog(self, parent=None) -> QDialog:
        """For a computer that has a licence: another key, or take this one off."""
        box = QDialog(parent)
        box.setWindowTitle("Geoduet licence")
        layout = QVBoxLayout(box)
        box.message = QLabel(str(self.plan.get("text") or ""), box)
        box.message.setWordWrap(True)
        box.message.setMinimumWidth(380)
        box.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(box.message)
        row = QHBoxLayout()
        box.key = QLineEdit(box)
        box.key.setPlaceholderText("Paste another licence key")
        box.use = QPushButton("Use this key", box)
        box.use.setEnabled(False)
        box.key.textChanged.connect(lambda text: box.use.setEnabled(bool(text.strip())))
        row.addWidget(box.key, 1)
        row.addWidget(box.use)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, box)
        box.off = buttons.addButton("Take it off this computer", QDialogButtonBox.ButtonRole.ActionRole)
        site = buttons.addButton("My account", QDialogButtonBox.ButtonRole.ActionRole)
        site.clicked.connect(lambda: open_site(str(self.plan.get("account") or "")))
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
        process, self._process = self._process, None
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(2_000)
