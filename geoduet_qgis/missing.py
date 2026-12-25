"""The window that finds moved data: looks through folders, shows what it found for every broken layer, repairs them together."""

from __future__ import annotations

from pathlib import Path

from qgis.core import QgsApplication, QgsProject
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from . import finder

BROWSE = "Choose a file…"
LIMIT_S = 90


class MissingDialog(QDialog):
    def __init__(self, server, iface=None, parent=None, start: bool = True) -> None:
        super().__init__(parent)
        self.server, self.iface = server, iface
        self.fixed: list[str] = []
        self.wanted = finder.broken()
        self._found: list[dict] = []
        self._rows: list[dict] = []
        self._folders = finder.start_folders()
        self._task: finder.Search | None = None
        self._build()
        if not self.wanted:
            others = finder.unreadable()
            self.note.setText("All files of this project are where they should be." + (
                " These layers come from somewhere else and don't answer: " + "; ".join(f"{o['name']} ({o['why']})" for o in others) if others else ""))
            for widget in (self.again, self.add, self.everywhere, self.table, self.repair_btn):
                widget.setEnabled(False)
        elif start:
            QTimer.singleShot(0, self.look)

    def _build(self) -> None:
        self.setWindowTitle("Find missing data")
        self.resize(760, 420)
        box = QVBoxLayout(self)
        box.setSpacing(8)
        self.note = QLabel("", self)
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.note)
        self.bar = QProgressBar(self)
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(6)
        self.bar.hide()
        box.addWidget(self.bar)
        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(["Layer", "Found file", "Check"])
        self.table.verticalHeader().hide()
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(True)
        self.table.itemChanged.connect(self._count)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        box.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.add = QPushButton("Look in another folder…", self)
        self.add.clicked.connect(self._on_add)
        self.again = QPushButton("Look again", self)
        self.again.clicked.connect(self._on_look)
        self.everywhere = QCheckBox("Look everywhere", self)
        self.everywhere.setToolTip("Also looks in your documents, downloads, desktop and other drives. This can take a few minutes.")
        row.addWidget(self.add)
        row.addWidget(self.again)
        row.addWidget(self.everywhere)
        row.addStretch(1)
        self.repair_btn = QPushButton("Repair", self)
        self.repair_btn.setDefault(True)
        self.repair_btn.setEnabled(False)
        self.repair_btn.clicked.connect(self._on_repair)
        close = QPushButton("Close", self)
        close.clicked.connect(self.reject)
        row.addWidget(close)
        row.addWidget(self.repair_btn)
        box.addLayout(row)

    # --- looking -----------------------------------------------------------

    def _on_look(self) -> None:
        if self._task is not None:
            self._task.cancel()
        else:
            self.look()

    def _on_add(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Where could the data be?", self._folders[0] if self._folders else str(Path.home()))
        if chosen:
            self._folders = [chosen, *[f for f in self._folders if f != chosen]]
            self.look()

    def look(self) -> None:
        if self._task is not None or not self.wanted:
            return
        folders = list(dict.fromkeys(self._folders + (finder.start_folders(everywhere=True) if self.everywhere.isChecked() else [])))
        count = len(self.wanted)
        self.note.setText(f"{count} layer{'s have' if count != 1 else ' has'} lost {'their files' if count != 1 else 'its file'}. Looking in "
                          f"{', '.join(folders[:3])}{f' and {len(folders) - 3} more folders' if len(folders) > 3 else ''}…")
        self.bar.show()
        self.again.setText("Stop")
        self.add.setEnabled(False)
        self.repair_btn.setEnabled(False)
        self._task = finder.Search(self.wanted, folders, limit_s=LIMIT_S * (4 if self.everywhere.isChecked() else 1), on_done=self._on_searched)
        QgsApplication.taskManager().addTask(self._task)

    def _on_searched(self, task) -> None:
        self._task = None
        seen = {(f["file"], f["inside"]) for f in self._found}
        self._found += [f for f in task.found if (f["file"], f["inside"]) not in seen]
        self.bar.hide()
        self.again.setText("Look again")
        self.add.setEnabled(True)
        why = " The search was stopped early." if task.isCanceled() else " Not every folder was looked at: too many files. Choose the folder where the data is." \
            if task.timed_out or task.limit_hit else ""
        self._show(why)

    def _show(self, more: str = "") -> None:
        self._rows = finder.match(self.wanted, self._found)
        self.table.blockSignals(True)                     # the counting starts when all rows are there
        self.table.setRowCount(0)
        for n, row in enumerate(self._rows):
            self.table.insertRow(n)
            name = QTableWidgetItem(row["name"])
            name.setToolTip(row["file"])
            sure = bool(row["candidates"]) and row["candidates"][0]["sure"]
            name.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            name.setCheckState(Qt.CheckState.Checked if sure else Qt.CheckState.Unchecked)
            self.table.setItem(n, 0, name)
            pick = QComboBox(self.table)
            pick.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            for c in row["candidates"][:20]:
                pick.addItem(c["file"] + (f"  ›  {c['inside']}" if c["inside"] else ""))
                pick.setItemData(pick.count() - 1, c["file"], Qt.ItemDataRole.ToolTipRole)
            if not row["candidates"]:
                pick.addItem("Not found")
            pick.addItem(BROWSE)
            pick.activated.connect(lambda index, n=n: self._on_pick(n, index))
            self.table.setCellWidget(n, 1, pick)
            self.table.setItem(n, 2, QTableWidgetItem(""))
            self._explain(n)
        self.table.blockSignals(False)
        self.table.resizeRowsToContents()
        found = sum(bool(r["candidates"]) for r in self._rows)
        self.note.setText(f"{found} of {len(self._rows)} missing files found. Nothing on your disk is changed, only where the project looks.{more}")
        self._count()

    def _candidate(self, n: int) -> dict | None:
        index, found = self.table.cellWidget(n, 1).currentIndex(), self._rows[n]["candidates"]
        return found[index] if 0 <= index < len(found) else None

    def _explain(self, n: int) -> None:
        chosen, found = self._candidate(n), self._rows[n]["candidates"]
        text = "Choose the file yourself, or look in another folder." if chosen is None else ". ".join(
            t.rstrip(".") for t in ((chosen["check"] if not chosen["ok"] else "") or "Fits", chosen["why"],
                                    f"{len(found)} files fit the name, please check" if len(found) > 1 else "") if t) + "."
        self.table.item(n, 2).setText(text)

    def _on_pick(self, n: int, index: int) -> None:
        if self.table.cellWidget(n, 1).itemText(index) == BROWSE:
            row = self._rows[n]
            chosen, _ = QFileDialog.getOpenFileName(self, f"The file for “{row['name']}”", self._folders[0] if self._folders else "")
            pick = self.table.cellWidget(n, 1)
            if not chosen:
                pick.setCurrentIndex(0)
                return
            candidate = {"file": chosen, "inside": row["inside"] if chosen.lower().endswith((".gpkg", ".gdb")) else "", "score": 100, "why": "Chosen by you",
                         "sure": False}
            verdict = finder.check(row["id"], candidate)
            row["candidates"].insert(0, candidate | {"ok": verdict["ok"], "check": verdict["why"]})
            if pick.itemText(0) == "Not found":
                pick.removeItem(0)
            pick.insertItem(0, chosen)
            pick.setCurrentIndex(0)
        chosen = self._candidate(n)
        self.table.item(n, 0).setCheckState(Qt.CheckState.Checked if chosen and chosen["ok"] else Qt.CheckState.Unchecked)
        self._explain(n)
        self._count()

    def _checked(self) -> dict[str, dict]:
        rows = range(self.table.rowCount())
        return {self._rows[n]["id"]: c for n in rows if self.table.item(n, 0).checkState() == Qt.CheckState.Checked and (c := self._candidate(n))}

    def _count(self, *_) -> None:
        count = len(self._checked())
        self.repair_btn.setText(f"Repair {count} layer{'s' * (count != 1)}" if count else "Repair")
        self.repair_btn.setEnabled(bool(count) and self._task is None)

    # --- repairing ---------------------------------------------------------

    def _on_repair(self) -> None:
        choices = self._checked()
        if not choices:
            return
        saved, error = self.server.save_first("find_missing")
        if saved is None:
            self.note.setText(error)
            return
        project = QgsProject.instance()
        names = {i: project.mapLayer(i).name() for i in choices if project.mapLayer(i) is not None}
        result = finder.repair(choices)
        done = [names.get(i, i) for i in result["fixed"]]
        if done:
            what = f"Find missing data: {', '.join(done[:4])}{f' and {len(done) - 4} more' if len(done) > 4 else ''}"
            self.server.remember(saved, what)
            self.server.log(what, True)
            self.fixed += done
        if self.iface is not None:
            self.iface.mapCanvas().refreshAllLayers()
        self.wanted = finder.broken()
        if not self.wanted and not result["failed"]:
            self.accept()
            return
        self._show(" " + " ".join(f"{f['name']}: {f['why']}" for f in result["failed"]) if result["failed"] else "")

    def done(self, code: int) -> None:
        if self._task is not None:                 # the search must not come back to a closed window
            self._task._on_done = None
            self._task.cancel()
            self._task = None
        super().done(code)
