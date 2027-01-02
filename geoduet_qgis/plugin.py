"""QGIS plugin glue: menu entry, toolbar button, dock widget, approval bar, and backup restore."""

from __future__ import annotations

from datetime import datetime
from html import escape

from qgis.core import Qgis, QgsApplication, QgsProject
from qgis.PyQt.QtCore import QEvent, Qt, QTimer
from qgis.PyQt.QtGui import QAction, QIcon
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import ICON, backup, native, review
from .account import SITE, Account, bring, open_site
from .ask import AskBar, AskFilter
from .check import CheckDialog
from .gallery import Gallery
from .missing import MissingDialog
from .server import GeoduetServer, MAX_HISTORY


TURN_ON, TURN_OFF = "Let my AI app work in QGIS", "Stop my AI app"


def _short(summary: str) -> str:
    """The first two parts of an action, for one line of space."""
    text = ", ".join(summary.split(" | ")[:2])
    return text if len(text) <= 110 else text[:109] + "…"


class GeoduetDock(QDockWidget):
    """Compact panel for controlling the local Geoduet connection inside QGIS."""

    def __init__(self, iface=None, parent=None, files=None) -> None:
        super().__init__("Geoduet", parent)
        self.setObjectName("GeoduetDock")
        self.iface = iface
        self.server = GeoduetServer(iface=iface, parent=self)
        self._active_request_id: str | None = None
        self._bar_widget = None

        whole = QWidget(self)               # a question to the user stays on top; everything else scrolls, so it fits a small screen
        top = QVBoxLayout(whole)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(0)
        page = QWidget(whole)
        around = QVBoxLayout(page)
        around.setContentsMargins(10, 10, 10, 10)
        around.setSpacing(8)
        body = self.tools = QWidget(page)          # hidden until this computer has a key
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.toggle_btn = QPushButton(TURN_ON, body)
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setMinimumHeight(40)
        font = self.toggle_btn.font()
        font.setBold(True)
        self.toggle_btn.setFont(font)
        self.toggle_btn.toggled.connect(self._on_toggle)
        ai_row = QHBoxLayout()
        ai_row.addWidget(self.toggle_btn, 1)
        layout.addLayout(ai_row)

        self.status_label = QLabel(self.server.status_text(), body)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.auto_approve_box = QCheckBox("Allow changes without asking", body)
        self.auto_approve_box.setChecked(False)
        self.auto_approve_box.toggled.connect(self._on_auto_approve)
        layout.addWidget(self.auto_approve_box)

        self.approval_frame = QFrame(whole)
        self.approval_frame.setFrameShape(QFrame.Shape.StyledPanel)
        self.approval_frame.setFrameShadow(QFrame.Shadow.Raised)
        bar_layout = QVBoxLayout(self.approval_frame)
        bar_layout.setContentsMargins(8, 8, 8, 8)
        bar_layout.setSpacing(6)
        self.approval_label = QLabel("", self.approval_frame)
        self.approval_label.setWordWrap(True)
        self.approval_label.setTextFormat(Qt.TextFormat.PlainText)   # names and paths must show as they are
        bar_layout.addWidget(self.approval_label)
        btn_row = QHBoxLayout()
        self.allow_btn = QPushButton("Allow", self.approval_frame)
        self.refuse_btn = QPushButton("Refuse", self.approval_frame)
        self.allow_btn.clicked.connect(lambda: self._decide(True))
        self.refuse_btn.clicked.connect(lambda: self._decide(False))
        btn_row.addWidget(self.allow_btn)
        btn_row.addWidget(self.refuse_btn)
        bar_layout.addLayout(btn_row)
        self.approval_frame.setVisible(False)
        top.addWidget(self.approval_frame)

        self.action_label = QLabel("Recent actions", body)
        self.action_label.hide()
        layout.addWidget(self.action_label)
        self.action_list = QListWidget(body)
        self.action_list.setFixedHeight(76)
        self.action_list.hide()             # until there is something in it
        self.action_list.setWordWrap(True)
        self.action_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.action_list)

        undo_row = QHBoxLayout()
        self.undo_last_btn = QPushButton("Undo last change", body)
        self.undo_last_btn.clicked.connect(self._on_undo_last)
        self.undo_btn = QPushButton("Undo to backup…", body)
        self.undo_btn.clicked.connect(self._on_undo_backup)
        undo_row.addWidget(self.undo_last_btn)
        undo_row.addWidget(self.undo_btn)
        layout.addLayout(undo_row)

        sep = QFrame(body)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(sep)

        self.gallery_toggle = QToolButton(body)
        self.gallery_toggle.setText("Map pages")
        self.gallery_toggle.setCheckable(True)
        self.gallery_toggle.setChecked(True)
        self.gallery_toggle.setAutoRaise(True)
        self.gallery_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.gallery_toggle.setArrowType(Qt.ArrowType.DownArrow)
        self.gallery_toggle.toggled.connect(self._on_gallery_toggled)
        layout.addWidget(self.gallery_toggle)

        self.gallery = Gallery(iface=iface, parent=body)
        layout.addWidget(self.gallery)

        self.ask = AskBar(self.server, self.gallery, files, iface, parent=body)     # works without any AI, so it comes first
        layout.insertWidget(0, self.ask)
        ai_row.addWidget(self.ask.your_ai)
        self.account = Account(page)
        self.account.changed.connect(self._on_key)
        self.tools.setVisible(self.account.open)
        around.addWidget(self.tools)
        around.addWidget(self.account)
        around.addStretch(1)

        self.scroll = QScrollArea(whole)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(page)
        self._page = page
        page.installEventFilter(self)
        self._fit()
        top.addWidget(self.scroll, 1)
        self.setWidget(whole)

        self.server.status_changed.connect(self._refresh_status)
        self.server.action_logged.connect(self._on_action_logged)
        self.server.approval_requested.connect(self._on_approval_requested)
        self.server.approval_cleared.connect(self._on_approval_cleared)

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._refresh_status)
        self._ui_timer.start(15_000)

    def _fit(self) -> None:
        """Never narrower than what is in it: there is no scroll bar for sideways."""
        need = self._page.minimumSizeHint().width() + self.scroll.verticalScrollBar().sizeHint().width()
        self.scroll.setMinimumWidth(max(340, min(need, 480)))

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._page and event.type() == QEvent.Type.LayoutRequest:
            self._fit()
        return super().eventFilter(watched, event)

    def _on_toggle(self, checked: bool) -> None:
        if checked:
            try:
                self.server.start()
            except RuntimeError as exc:
                self.toggle_btn.blockSignals(True)
                self.toggle_btn.setChecked(False)
                self.toggle_btn.blockSignals(False)
                QMessageBox.warning(self, "Geoduet", f"Could not start the local connection: {exc}")
        else:
            self.ask.stop_ai()
            self.server.stop()
        self._refresh_status()

    def _on_key(self, may_be_used: bool) -> None:
        if not may_be_used:
            self.toggle_btn.setChecked(False)      # no AI in QGIS either
            self.ask.stop_ai()
            self.server.stop()
        self.tools.setVisible(may_be_used)

    def _on_auto_approve(self, checked: bool) -> None:
        self.server.allow_without_asking = bool(checked)

    def _on_gallery_toggled(self, checked: bool) -> None:
        self.gallery.setVisible(bool(checked))
        self.gallery_toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)

    def _refresh_status(self) -> None:
        self.status_label.setText(self.server.status_text())
        self.toggle_btn.setText(TURN_OFF if self.toggle_btn.isChecked() else TURN_ON)
        self._show_undo()

    def _show_undo(self) -> None:
        done = self.server.last_changes()
        self.undo_last_btn.setEnabled(bool(done))
        self.undo_last_btn.setToolTip(escape(done[0]) if done else "Geoduet has changed nothing in this project yet.")

    def _on_action_logged(self, stamp: str, summary: str, ok: bool) -> None:
        item = QListWidgetItem(f"{stamp}  {_short(summary)}" + ("" if ok else "  (did not work)"))
        item.setToolTip(escape(summary))
        self.action_list.insertItem(0, item)
        self.action_label.show()
        self.action_list.show()
        while self.action_list.count() > MAX_HISTORY:
            self.action_list.takeItem(self.action_list.count() - 1)
        self._show_undo()

    def _on_approval_requested(self, request_id: str, summary: str) -> None:
        self._active_request_id = request_id
        self.approval_label.setText("Your AI wants to:\n" + summary.replace(" | ", "\n• "))
        self.approval_frame.setVisible(True)
        if self.iface is not None and _short(summary) != summary:
            self.show()   # the bar above the map has room for the short version only
        self._show_message_bar(request_id, summary)

    def _on_approval_cleared(self, request_id: str) -> None:
        if self._active_request_id == request_id:
            self._active_request_id = None
            self.approval_frame.setVisible(False)
            self.approval_label.setText("")
            self._clear_message_bar()

    def _decide(self, allowed: bool, request_id: str | None = None) -> None:
        target = request_id or self._active_request_id
        if target is not None:
            self.server.decide_approval(allowed, target)

    def _show_message_bar(self, request_id: str, summary: str) -> None:
        self._clear_message_bar()
        if self.iface is None or self.iface.messageBar() is None:
            return
        bar = self.iface.messageBar()
        widget = bar.createMessage("Geoduet", escape(_short(summary)) + "?")
        allow_btn = QPushButton("Allow", widget)
        refuse_btn = QPushButton("Refuse", widget)
        allow_btn.clicked.connect(lambda: self._decide(True, request_id))
        refuse_btn.clicked.connect(lambda: self._decide(False, request_id))
        widget.layout().addWidget(allow_btn)
        widget.layout().addWidget(refuse_btn)
        bar.pushWidget(widget, Qgis.MessageLevel.Info, int(self.server.approval_timeout_s))
        self._bar_widget = widget

    def _clear_message_bar(self) -> None:
        if self._bar_widget is not None and self.iface is not None and self.iface.messageBar() is not None:
            try:
                self.iface.messageBar().popWidget(self._bar_widget)
            except RuntimeError:
                self._bar_widget = None
                return
        self._bar_widget = None

    def _on_undo_last(self) -> None:
        what = self.server.describe_undo({})
        result = self.server.undo()
        self._on_action_logged(datetime.now().strftime("%H:%M"), what, result["ok"])
        if self.iface is not None and self.iface.messageBar() is not None:
            level = Qgis.MessageLevel.Info if result["ok"] else Qgis.MessageLevel.Warning
            self.iface.messageBar().pushMessage("Geoduet", result["text"], level, 8)

    def _on_undo_backup(self) -> None:
        project = QgsProject.instance()
        copies = backup.list_backups(project, self.server.backup_dir)
        if not copies:
            QMessageBox.information(
                self,
                "Geoduet",
                "No saved backups were found for this project yet. A backup is created automatically before any change.",
            )
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Undo to backup")
        layout = QVBoxLayout(dialog)
        heading = "Choose a saved copy of this project to restore:"
        if not project.fileName():
            heading = "This project has no file yet. These copies come from all projects without a file:"
        layout.addWidget(QLabel(heading, dialog))
        picker = QListWidget(dialog)
        for path in copies:
            picker.addItem(backup.backup_label(path))
        picker.setCurrentRow(0)
        layout.addWidget(picker)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        row = picker.currentRow()
        if row < 0 or row >= len(copies):
            return
        chosen = copies[row]
        label = backup.backup_label(chosen)
        answer = QMessageBox.question(
            self,
            "Restore backup",
            f"Restore the project to {label}? The project as it is now is saved as a backup first.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        emptied = []
        if error := self.server.restore(chosen, "restore", emptied):
            QMessageBox.warning(self, "Geoduet", error)
            return
        self.server.forget_changes_after(chosen)
        if emptied:
            QMessageBox.information(self, "Geoduet", "QGIS never saves the contents of temporary layers, so these are empty now: " + ", ".join(emptied))
        if self.iface is not None and self.iface.messageBar() is not None:
            self.iface.messageBar().pushMessage(
                "Geoduet",
                f"Restored backup ({label}). Save the project when ready.",
                Qgis.MessageLevel.Info,
                5,
            )

    def shutdown(self) -> None:
        """Stop timers, clear notifications, and stop the local server."""
        self._ui_timer.stop()
        self.gallery.shutdown()
        self.account.shutdown()
        self.ask.shutdown()
        self._clear_message_bar()
        self.server.stop()


class GeoduetPlugin:
    """QGIS plugin wrapper: registers menu and toolbar action only on load."""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.action: QAction | None = None
        self.dock: GeoduetDock | None = None
        self.native: native.Native | None = None
        self.provider: native.GeoduetProvider | None = None
        self.search: AskFilter | None = None

    def initProcessing(self) -> None:  # noqa: N802 (also called by qgis_process, which has no window)
        self.provider = native.GeoduetProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self) -> None:  # noqa: N802 (QGIS plugin interface)
        self.initProcessing()
        self.native = native.Native(self.iface)
        self.native.add()
        self.native.files.on_open = self._on_arcgis_opened
        self.native.files.on_missing = self.find_missing
        self.native.files.on_convert = review.note_conversion
        self.action = QAction(QIcon(ICON), "Geoduet", self.iface.mainWindow())
        self.action.triggered.connect(self.toggle_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("Geoduet", self.action)
        self.check_action = QAction("Check a Folder of ArcGIS Files…", self.iface.mainWindow())
        self.check_action.triggered.connect(lambda: self.native.files.check_folder())
        self.iface.addPluginToMenu("Geoduet", self.check_action)
        self.missing_action = QAction("Find Missing Data…", self.iface.mainWindow())
        self.missing_action.triggered.connect(lambda: self.find_missing())
        self.iface.addPluginToMenu("Geoduet", self.missing_action)
        self.send_action = QAction(QIcon(ICON), "Save for ArcGIS Pro (Beta)", self.iface.mainWindow())
        self.send_action.triggered.connect(lambda: self.native.files.save_for_arcgis())
        self.iface.addPluginToMenu("Geoduet", self.send_action)
        self.iface.addProjectExportAction(self.send_action)          # Project > Import/Export
        self.test_action = QAction("Check Geoduet…", self.iface.mainWindow())
        self.test_action.triggered.connect(lambda: CheckDialog(self.iface.mainWindow()).exec())
        self.iface.addPluginToMenu("Geoduet", self.test_action)
        self.guide_action = QAction("Guide", self.iface.mainWindow())
        self.guide_action.triggered.connect(lambda: open_site(SITE + "guide"))
        self.iface.addPluginToMenu("Geoduet", self.guide_action)
        self.search = AskFilter(self._on_wish)
        self.iface.registerLocatorFilter(self.search)
        if bring and bring.there():
            QTimer.singleShot(0, self._first_steps)

    def _first_steps(self) -> None:
        """Just installed from our file: the panel has the button that goes on from here."""
        if self.native is not None and self.dock is None:       # by now the plugin can be gone again
            self.toggle_dock()

    def _make_dock(self) -> None:
        self.dock = GeoduetDock(self.iface, self.iface.mainWindow(), self.native.files if self.native else None)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)

    def _on_arcgis_opened(self) -> None:
        """A map page for an ArcGIS project comes even when nobody has opened the panel yet."""
        if self.dock is None:
            self._make_dock()
            self.dock.hide()
            self.dock.gallery.refresh_soon()

    def find_missing(self) -> int:
        """Files that were moved: find them and repair their layers. Returns how many work again."""
        if self.dock is None:
            self._make_dock()
            self.dock.hide()
        if not self.dock.account.open:
            self.dock.show()                       # it asks for the key
            self.dock.raise_()
            return 0
        window = MissingDialog(self.dock.server, self.iface, self.iface.mainWindow())
        window.exec()
        if window.fixed:
            self.dock.gallery.refresh_soon()
        return len(window.fixed)

    def _on_wish(self, text: str) -> None:
        """Typed in the search bar of QGIS: show the panel with what this would do."""
        if self.dock is None:
            self._make_dock()
        self.dock.show()
        self.dock.raise_()
        if self.dock.account.open:
            self.dock.ask.edit.setFocus()
            self.dock.ask.wish(text, run=False)

    def toggle_dock(self) -> None:
        if self.dock is None:
            self._make_dock()
            self.dock.show()
            return
        if self.dock.isVisible():
            self.dock.hide()
        else:
            self.dock.show()
            self.dock.raise_()

    def unload(self) -> None:
        if self.search is not None:
            self.iface.deregisterLocatorFilter(self.search)
            self.search = None
        if self.native is not None:
            self.native.remove()
            self.native = None
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
        if self.dock is not None:
            self.dock.shutdown()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            for action in (self.action, self.check_action, self.missing_action, self.send_action, self.test_action, self.guide_action):
                self.iface.removePluginMenu("Geoduet", action)
            self.iface.removeProjectExportAction(self.send_action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None
