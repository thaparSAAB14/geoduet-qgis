"""Plugins > Geoduet > Check Geoduet…: the app tests every connection and says what to do about what doesn't work. Good to send with a question, too."""

from __future__ import annotations

from qgis.PyQt.QtCore import QProcess
from qgis.PyQt.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout

from . import native

WAIT = "Testing every connection. This can take a minute…"
NOTHING = "The Geoduet app doesn't start. Install it again: https://geoduet.com/guide#install. Your key and your settings stay."


def readable(raw: bytes) -> str:
    """Windows still has programs that don't write UTF-8."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("mbcs" if native.WINDOWS else "latin-1", "replace")


class CheckDialog(QDialog):
    def __init__(self, parent=None, *, command_fn=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Check Geoduet")
        self.resize(640, 380)
        layout = QVBoxLayout(self)
        self.text = QPlainTextEdit(WAIT, self)
        self.text.setReadOnly(True)
        layout.addWidget(self.text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.copy = buttons.addButton("Copy the text", QDialogButtonBox.ButtonRole.ActionRole)
        self.copy.setEnabled(False)
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.text.toPlainText()))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.finished.connect(self._told)
        self.process.errorOccurred.connect(lambda error: self._told() if error == QProcess.ProcessError.FailedToStart else None)
        try:
            command = (command_fn or native.app_command)()
        except native.AppError as exc:
            self._say(str(exc))
        else:
            self.process.start(command[0], [*command[1:], "check"])

    def _told(self, *_) -> None:
        self._say(readable(bytes(self.process.readAllStandardOutput())).strip() or NOTHING)

    def _say(self, text: str) -> None:
        self.text.setPlainText(text)
        self.copy.setEnabled(True)

    def done(self, result: int) -> None:  # noqa: A003 (Qt's name)
        """Closed before the answer: then nobody waits for it."""
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.finished.disconnect(self._told)
            self.process.kill()
            self.process.waitForFinished(2_000)
        super().done(result)
