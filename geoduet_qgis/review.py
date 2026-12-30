"""The quiet "write a review" ask in the QGIS panel. It is asked at most once per computer, after real use (a few good conversions, and
not on the first day): either answer — "Write a review" or "Not now" — ends it for good. Nothing is offered in return, and everyone sees the
same words. The review itself is sent by the Geoduet app, which holds this computer's signed pass; this file never sees a licence key or an email.
"""

from __future__ import annotations

import time
from typing import Callable

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
)

FIRST, COUNT, ASKED = "geoduet/review/first", "geoduet/review/count", "geoduet/review/asked"
GOOD_USE = 3                 # ask only after this many maps have moved between the two programs
SETTLE = 18 * 3600           # and never in the first sitting: at least this long after the first one ("the second day")
MIN_WORDS, MAX_WORDS = 10, 600
MAX_NAME, MAX_JOB = 40, 60


def note_conversion() -> None:
    """One more map moved between ArcGIS and QGIS. Called on each real success, in either direction."""
    s = QSettings()
    if not s.value(FIRST):
        s.setValue(FIRST, time.time())
    s.setValue(COUNT, int(s.value(COUNT, 0) or 0) + 1)


def should_offer() -> bool:
    """Time to ask? Reaching GOOD_USE conversions already means a working licence or trial was in use, so we need no extra check."""
    s = QSettings()
    if s.value(ASKED, False, type=bool):
        return False
    try:
        first = float(s.value(FIRST) or 0)
        count = int(s.value(COUNT, 0) or 0)
    except (TypeError, ValueError):
        return False
    return first > 0 and count >= GOOD_USE and time.time() - first >= SETTLE


def mark_asked() -> None:
    """Either answer ends the asking, for good, on this computer."""
    QSettings().setValue(ASKED, True)


class ReviewDialog(QDialog):
    """Stars, a few words, a name, an optional job, and a tick to show it. No email. Sending replaces this computer's last review."""

    def __init__(self, submit: Callable[[dict, Callable[[object, str], None]], None], parent=None) -> None:
        super().__init__(parent)
        self._submit = submit
        self._rating = 0
        self.setWindowTitle("Write a review")
        self.setModal(True)
        box = QVBoxLayout(self)
        top = QLabel("How is Geoduet working for you? Your words appear on geoduet.com once we’ve had a look.", self)
        top.setWordWrap(True)
        top.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(top)

        stars = QHBoxLayout()
        stars.setSpacing(2)
        self._stars: list[QToolButton] = []
        for i in range(1, 6):
            star = QToolButton(self)
            star.setAutoRaise(True)
            star.setText("☆")
            star.setCursor(Qt.CursorShape.PointingHandCursor)
            font = star.font()
            font.setPointSize(font.pointSize() + 10)
            star.setFont(font)
            star.setAccessibleName(f"{i} star{'s' * (i != 1)}")
            star.clicked.connect(lambda _=False, n=i: self._set_rating(n))
            self._stars.append(star)
            stars.addWidget(star)
        stars.addStretch(1)
        box.addLayout(stars)

        self.body = QPlainTextEdit(self)
        self.body.setPlaceholderText("What did Geoduet help you do? What could be better?")
        self.body.setTabChangesFocus(True)
        self.body.setMinimumHeight(110)
        box.addWidget(self.body)
        self.counter = QLabel(f"0 / {MAX_WORDS}", self)
        self.counter.setAlignment(Qt.AlignmentFlag.AlignRight)
        box.addWidget(self.counter)

        self.name = QLineEdit(self)
        self.name.setMaxLength(MAX_NAME)
        self.name.setPlaceholderText("A name to show (first name or nickname)")
        box.addWidget(self.name)
        self.job = QLineEdit(self)
        self.job.setMaxLength(MAX_JOB)
        self.job.setPlaceholderText("Your job (optional)")
        box.addWidget(self.job)

        self.consent = QCheckBox("Show my review, name and words on geoduet.com.", self)
        box.addWidget(self.consent)
        note = QLabel("No email, and never your licence key. One review per computer — sending again replaces the last one.", self)
        note.setWordWrap(True)
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setEnabled(False)
        box.addWidget(note)
        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.hide()
        box.addWidget(self.status)

        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel = QPushButton("Not now", self)
        self.cancel.clicked.connect(self.reject)
        self.send = QPushButton("Send review", self)
        self.send.setDefault(True)
        self.send.clicked.connect(self._send)
        row.addWidget(self.cancel)
        row.addWidget(self.send)
        box.addLayout(row)

        self.body.textChanged.connect(self._check)
        self.name.textChanged.connect(self._check)
        self.job.textChanged.connect(self._check)
        self.consent.toggled.connect(self._check)
        self._check()
        self.resize(470, 470)

    def _set_rating(self, n: int) -> None:
        self._rating = n
        for i, star in enumerate(self._stars, 1):
            star.setText("★" if i <= n else "☆")
        self._check()

    def _words(self) -> str:
        return self.body.toPlainText().strip()

    def _ok(self) -> bool:
        return (1 <= self._rating <= 5 and MIN_WORDS <= len(self._words()) <= MAX_WORDS
                and 1 <= len(self.name.text().strip()) <= MAX_NAME and len(self.job.text().strip()) <= MAX_JOB and self.consent.isChecked())

    def _check(self) -> None:
        self.counter.setText(f"{len(self._words())} / {MAX_WORDS}")
        self.send.setEnabled(self._ok())

    def _send(self) -> None:
        if not self._ok():
            return
        self.send.setEnabled(False)
        self.cancel.setEnabled(False)
        self.status.setText("Sending…")
        self.status.show()
        data = {"stars": self._rating, "body": self._words(), "name": self.name.text().strip(), "job": self.job.text().strip(), "consent": True}
        self._submit(data, self._done)

    def _done(self, result: object, error: str) -> None:
        if isinstance(result, dict) and result.get("ok"):
            self.accept()
            return
        message = (result.get("text") if isinstance(result, dict) else None) or error or "That review couldn’t be sent. Please try again."
        self.status.setText(str(message))
        self.status.show()
        self.cancel.setEnabled(True)
        self._check()
