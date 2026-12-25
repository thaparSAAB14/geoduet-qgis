"""The window "Your AI": connect an AI app of this computer, or put in an API key of your own for "Ask AI" in the panel.

The Geoduet app does the work and keeps the key. This file shows what it says and never stores a key."""

from __future__ import annotations

import json
from pathlib import Path

from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

LIST_MS, CONNECT_MS, TEST_MS = 60_000, 120_000, 330_000       # a model on this computer may have to be loaded first
SWITCH = "Let my AI app work in QGIS"


def chosen() -> dict:
    """{"provider", "model"} of the AI that was set up with a key, or {}. The key in the file is sealed; nobody needs it here."""
    try:
        data = json.loads((Path.home() / ".geoduet" / "ai.json").read_text(encoding="utf-8"))
        return {"provider": str(data["provider"]), "model": str(data["model"])} if data["model"] else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _text(words: str, parent: QWidget, bold: bool = False, small: bool = False) -> QLabel:
    label = QLabel(words, parent)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    font = label.font()
    font.setBold(bold)
    if small:
        font.setPointSizeF(font.pointSizeF() * 0.92)
    label.setFont(font)
    return label


class Window(QDialog):
    def __init__(self, helper, parent=None) -> None:
        super().__init__(parent)
        self.helper = helper
        self._pages: dict[str, str] = {}            # where people get a key
        self._now: dict = {}                        # what is saved
        self._open: list[int] = []                  # questions to the app
        self._listing: int | None = None            # the one for the list of models
        self.setWindowTitle("Your AI")
        outer = QVBoxLayout(self)
        page = QWidget(self)
        box = QVBoxLayout(page)
        box.setSpacing(8)
        box.addWidget(_text("In your maps an AI can only use Geoduet's own tools. It can't run code there, and QGIS asks you before every change.", page))

        box.addWidget(_text("An AI app you already have", page, bold=True))
        box.addWidget(_text(f"Works with your subscription. Connect it, start it again, then switch on “{SWITCH}” in the panel.", page))
        self.apps = QWidget(page)
        self._rows = QGridLayout(self.apps)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setColumnStretch(0, 1)
        box.addWidget(self.apps)
        self.more = _text("", page, small=True)
        box.addWidget(self.more)
        self.other = QPushButton("Another app…", page)
        self.other.clicked.connect(lambda: self._connect("other"))
        line = QHBoxLayout()
        line.addWidget(self.other)
        line.addStretch(1)
        box.addLayout(line)
        self.told = _text("", page)
        self.told.hide()
        box.addWidget(self.told)

        rule = QFrame(page)
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFrameShadow(QFrame.Shadow.Sunken)
        box.addWidget(rule)

        box.addWidget(_text("Or ask an AI right in the panel, with an API key of your own", page, bold=True))
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.who = QComboBox(page)
        self.who.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.url = QLineEdit(page)
        self.url.setPlaceholderText("http://localhost:1234/v1")
        self.key = QLineEdit(page)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.get = QPushButton("Get a key", page)
        self.get.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self._pages.get(self.who.currentData()) or "")))
        self.model = QComboBox(page)
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.model.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.model.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        beside = QHBoxLayout()
        beside.addWidget(self.key, 1)
        beside.addWidget(self.get)
        self.url_name = QLabel("Address", page)
        for name, field in (("Who runs it", self.who), (self.url_name, self.url), ("API key", beside), ("Model", self.model)):
            form.addRow(name, field)
        box.addLayout(form)
        buttons = QHBoxLayout()
        self.save = QPushButton("Save and test", page)
        self.save.clicked.connect(self._save)
        self.remove = QPushButton("Remove the key", page)
        self.remove.clicked.connect(lambda: self._question("forget", self._on_state))
        buttons.addWidget(self.save, 1)
        buttons.addWidget(self.remove)
        box.addLayout(buttons)
        self.message = _text("", page)
        self.message.hide()
        box.addWidget(self.message)
        box.addWidget(_text("The provider charges your account for what the AI reads and writes. What you ask, and what the AI looks at (names, tables, "
                            "pictures of the map), goes from this computer straight to the provider. Geoduet's website never gets any of it, and your key "
                            "stays on this computer.", page, small=True))
        box.addStretch(1)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        outer.addWidget(scroll, 1)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close.rejected.connect(self.reject)
        outer.addWidget(close)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)            # Enter in a field must not press the first button of the window
        self.resize(500, 640)

        self._wait = QTimer(self)                   # the list of models is asked for when the typing stops
        self._wait.setSingleShot(True)
        self._wait.timeout.connect(self._list)
        self.who.currentIndexChanged.connect(self._on_who)
        self.key.textChanged.connect(lambda: self._wait.start(700))
        self.url.textChanged.connect(lambda: self._wait.start(700))
        self.key.returnPressed.connect(self._list)
        self._enable(False)
        self._question("state", self._on_state)
        self._question("apps", self._on_apps, LIST_MS)

    def _question(self, do: str, then, wait_ms: int = 12_000, **more) -> int:
        self._open.append(self.helper.ask(do, then, wait_ms, **more))
        return self._open[-1]

    def done(self, code: int) -> None:              # Qt calls this for every way of closing
        self._wait.stop()
        for number in self._open:                   # an answer that still comes would find no window
            self.helper.drop(number)
        super().done(code)

    def _say(self, label: QLabel, text: str) -> None:
        label.setText(text)
        label.setVisible(bool(text))

    # --- AI apps -----------------------------------------------------------

    def _on_apps(self, found, error: str) -> None:
        while self._rows.count():
            old = self._rows.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        if not isinstance(found, list):
            self._say(self.told, error)
            return
        here = [a for a in found if a.get("installed")]
        for row, app in enumerate(here):
            name = str(app["label"])
            self._rows.addWidget(_text(name, self.apps), row, 0)
            button = QPushButton("Connected" if app.get("connected") else "Connect", self.apps)
            button.setAutoDefault(False)
            button.setEnabled(not app.get("connected"))
            button.setAccessibleName(f"{button.text()}: {name}")
            button.clicked.connect(lambda _=False, app_id=str(app["id"]): self._connect(app_id))
            self._rows.addWidget(button, row, 1)
        away = ", ".join(str(a["label"]) for a in found if not a.get("installed"))
        self._say(self.more, (f"Not found on this computer: {away}." if here else f"None of these was found on this computer: {away}.") if away else "")

    def _connect(self, app_id: str) -> None:
        self.apps.setEnabled(False)
        self._say(self.told, "One moment…")

        def told(said, error: str) -> None:
            self.apps.setEnabled(True)
            self._say(self.told, str(said or error))
            if app_id != "other":
                self._question("apps", self._on_apps, LIST_MS)
        self._question("connect", told, CONNECT_MS, app=app_id)

    # --- a key -------------------------------------------------------------

    def _enable(self, on: bool) -> None:
        for part in (self.who, self.url, self.key, self.get, self.model, self.save):
            part.setEnabled(on)
        self.remove.setEnabled(on and bool(self._now.get("provider")))

    def _on_state(self, now, error: str) -> None:
        if not isinstance(now, dict):
            self._say(self.message, error)
            return
        self._now = now
        self._pages = {str(p["id"]): str(p["page"]) for p in now["providers"]}
        self.who.blockSignals(True)
        self.who.clear()
        for provider in now["providers"]:
            self.who.addItem(str(provider["label"]), str(provider["id"]))
        self.who.setCurrentIndex(max(0, self.who.findData(now.get("provider") or "")))
        self.who.blockSignals(False)
        self._enable(True)
        self._say(self.message, f"{now['model']} is ready. Type in the panel what you want, then press Ask AI." if now.get("provider") else "")
        self._on_who()

    def _on_who(self, *_) -> None:
        """The fields for this provider, with what is saved in them."""
        who = self.who.currentData()
        mine = who == self._now.get("provider")
        for field, text in ((self.url, str(self._now.get("url") or "") if mine else ""), (self.key, "")):
            field.blockSignals(True)
            field.setText(text)
            field.blockSignals(False)
        for part in (self.url, self.url_name):
            part.setVisible(who == "other")
        self.get.setVisible(bool(self._pages.get(who)))
        self.key.setPlaceholderText(f"Saved ({self._now['key']})" if mine and self._now.get("key") else
                                    "Only if it asks for one" if who == "other" else "Paste your key")
        self.model.clear()
        self.model.setEditText(str(self._now.get("model") or "") if mine else "")
        if mine:
            self._list()

    def _ask(self) -> dict:
        return {"provider": self.who.currentData(), "key": self.key.text(), "url": self.url.text().strip()}

    def _list(self) -> None:
        self._wait.stop()
        ask = self._ask()
        saved = ask["provider"] == self._now.get("provider")
        if not (ask["url"] if ask["provider"] == "other" else len(ask["key"].strip()) > 15 or saved):
            return
        if self._listing is not None:
            self.helper.drop(self._listing)
        if ask["key"] or not saved:
            self._say(self.message, "Looking for its models…")

        def found(names, error: str) -> None:
            self._listing = None
            before = self.model.currentText().strip()
            if not isinstance(names, list):
                self._say(self.message, error)
                return
            self.model.clear()
            self.model.addItems([str(n) for n in names])
            self.model.setEditText(before or str(names[0]))
            if ask["key"] or not saved:
                self._say(self.message, "Choose a model, then press Save and test.")
        self._listing = self._question("models", found, LIST_MS, **ask)

    def _save(self) -> None:
        self._wait.stop()
        self._enable(False)
        self._say(self.message, "Asking the AI a short question…")

        def tested(now, error: str) -> None:
            if isinstance(now, dict):
                self._on_state(now, "")
            else:
                self._enable(True)
                self._say(self.message, error)
        self._question("save", tested, TEST_MS, **self._ask(), model=self.model.currentText().strip())
