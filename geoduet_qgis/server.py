"""Local HTTP server on the Qt event loop with security checks and non-blocking approvals."""

from __future__ import annotations

import json
import os
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from qgis.core import Qgis, QgsProject
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal
from qgis.PyQt.QtNetwork import QAbstractSocket, QHostAddress, QTcpServer

from . import __version__, backup, processing_tools, tools

DISCOVERY_PATH = Path.home() / ".geoduet" / "qgis.json"
PROTOCOL_VERSION = 1
MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_HISTORY = 20
NOT_UNDONE = {"open_project", "save_project", "save_copy", "export_layout"}       # they don't change what the open project shows


def _enum(cls, group: str, name: str):
    holder = getattr(cls, group, None)
    if holder is not None and hasattr(holder, name):
        return getattr(holder, name)
    return getattr(cls, name)


_CONNECTED = _enum(QAbstractSocket, "SocketState", "ConnectedState")


def _valid_host(host: str) -> bool:
    if not host:
        return False
    name, sep, port = host.strip().lower().partition(":")
    if name not in ("127.0.0.1", "localhost"):
        return False
    return not sep or port.isdigit()


def _chmod_owner(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        return


def _write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_owner(path.parent, 0o700)
    raw = json.dumps(payload).encode("utf-8")
    path.unlink(missing_ok=True)   # a leftover file could be readable by others
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    _chmod_owner(path, 0o600)


@dataclass
class _Client:
    sock: object
    timer: QTimer
    buf: bytearray = field(default_factory=bytearray)
    headers_done: bool = False
    request_line: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    content_length: int = 0
    body_start: int = 0
    in_flight: bool = False
    closed: bool = False


@dataclass
class _PendingApproval:
    request_id: str
    client: _Client
    name: str
    args: dict
    summary: str


class GeoduetServer(QObject):
    """Localhost-only HTTP server serving Geoduet tools on the QGIS main thread."""

    status_changed = pyqtSignal()
    action_logged = pyqtSignal(str, str, bool)
    approval_requested = pyqtSignal(str, str)
    approval_cleared = pyqtSignal(str)

    def __init__(
        self,
        iface=None,
        *,
        approval_timeout_s: float = 120.0,
        idle_timeout_s: float = 30.0,
        task_timeout_s: float = 600.0,
        discovery_path: Path | None = None,
        backup_dir: Path | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.iface = iface
        self.approval_timeout_s = float(approval_timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)
        self.task_timeout_s = float(task_timeout_s)
        self.discovery_path = Path(discovery_path) if discovery_path is not None else DISCOVERY_PATH
        self.backup_dir = Path(backup_dir) if backup_dir is not None else None

        self.token = secrets.token_hex(24)
        self.allow_without_asking = False
        self.last_used = 0.0   # a tool call
        self.history: deque[tuple[str, str, bool]] = deque(maxlen=MAX_HISTORY)

        self._done: list[tuple[Path, str]] = []       # changes to the open project: (copy from before it, what it was)
        self._undoing = False

        self._server = QTcpServer(self)
        self._server.newConnection.connect(self._accept)
        self._clients: dict[int, _Client] = {}
        self._approval_queue: deque[_PendingApproval] = deque()
        self._active_approval: _PendingApproval | None = None

        self._approval_timer = QTimer(self)
        self._approval_timer.setSingleShot(True)
        self._approval_timer.timeout.connect(self._on_approval_timeout)

        self._heartbeat = QTimer(self)
        self._heartbeat.timeout.connect(self._ensure_discovery)
        self._running = False
        self.open = False      # the switch in the panel: the AI apps of this computer can find us
        QgsProject.instance().cleared.connect(self._forget_changes)       # another project is being opened

    def start(self, tell: bool = True) -> int:
        """Listen on 127.0.0.1 on a random port. tell: write the file that leads the AI apps here. The AI in the panel doesn't need it:
        the panel hands it the port and the token."""
        if not self._running:
            self.token = secrets.token_hex(24)
            self.last_used = 0.0
            if not self._server.listen(QHostAddress("127.0.0.1"), 0):
                raise RuntimeError(f"Could not start the local server: {self._server.errorString()}")
            self._running = True
        if tell and not self.open:
            self.open = True
            self._write_discovery()
            self._heartbeat.start(10_000)
        self.status_changed.emit()
        return self.port()

    def stop(self) -> None:
        """Stop listening, clear queued approvals, cancel running tasks, and clean up discovery."""
        if not self._running:
            return
        self._running = self.open = False
        self._heartbeat.stop()
        self._approval_timer.stop()

        if self._active_approval is not None:
            active = self._active_approval
            self._active_approval = None
            self.approval_cleared.emit(active.request_id)
            self._send_json(active.client, b"200 OK", {"ok": False, "text": "Geoduet was switched off."})
        while self._approval_queue:
            queued = self._approval_queue.popleft()
            self._send_json(queued.client, b"200 OK", {"ok": False, "text": "Geoduet was switched off."})

        processing_tools.cancel_all()
        for client in list(self._clients.values()):
            self._drop_client(client)
        self._server.close()
        if self._owns_discovery():
            try:
                self.discovery_path.unlink(missing_ok=True)
            except OSError:
                self.status_changed.emit()
                return
        self.status_changed.emit()

    def is_running(self) -> bool:
        return self._running

    def port(self) -> int:
        return int(self._server.serverPort())

    def status_text(self) -> str:
        """Plain status line shown in the Geoduet dock."""
        if not self.open:
            return "Off. Your AI app cannot see or change this project."
        if not self.last_used:
            return "On. Ask your AI app something about this map."
        return f"On. Last used at {datetime.fromtimestamp(self.last_used):%H:%M}."

    def _write_discovery(self) -> None:
        _write_private_json(
            self.discovery_path,
            {
                "port": self.port(),
                "token": self.token,
                "pid": os.getpid(),
                "version": __version__,
                "protocol": PROTOCOL_VERSION,
            },
        )

    def _owns_discovery(self) -> bool:
        try:
            data = json.loads(self.discovery_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        token = data.get("token") if isinstance(data, dict) else ""
        return isinstance(token, str) and secrets.compare_digest(token, self.token)

    def _ensure_discovery(self) -> None:
        try:
            if self.open and not self.discovery_path.exists():
                self._write_discovery()
        except OSError:
            self.status_changed.emit()

    # --- TCP / HTTP handling ----------------------------------------------

    def _accept(self) -> None:
        try:
            while self._server.hasPendingConnections():
                sock = self._server.nextPendingConnection()
                if sock is None:
                    continue
                timer = QTimer(self)
                timer.setSingleShot(True)
                client = _Client(sock=sock, timer=timer)
                self._clients[id(sock)] = client
                timer.timeout.connect(lambda c=client: self._on_idle_timeout(c))
                sock.readyRead.connect(lambda c=client: self._on_ready_read(c))
                sock.disconnected.connect(lambda c=client: self._on_disconnected(c))
                timer.start(max(50, int(self.idle_timeout_s * 1000)))
        except Exception:
            self.status_changed.emit()

    def _on_idle_timeout(self, client: _Client) -> None:
        try:
            if not client.in_flight and not client.closed:
                self._drop_client(client)
        except Exception:
            client.closed = True

    def _on_disconnected(self, client: _Client) -> None:
        try:
            client.closed = True
            client.timer.stop()
            self._clients.pop(id(client.sock), None)
            if self._active_approval is not None and self._active_approval.client is client:
                req = self._active_approval
                self._active_approval = None
                self._approval_timer.stop()
                self.approval_cleared.emit(req.request_id)
                self._next_approval()
            client.sock.deleteLater()
        except Exception:
            client.closed = True

    def _drop_client(self, client: _Client) -> None:
        client.closed = True
        client.timer.stop()
        self._clients.pop(id(client.sock), None)
        try:
            client.sock.disconnectFromHost()
            client.sock.close()
        except Exception:
            return

    def _on_ready_read(self, client: _Client) -> None:
        try:
            if client.closed or client.in_flight:
                return
            chunk = bytes(client.sock.readAll())
            if not chunk:
                return
            client.timer.start(max(50, int(self.idle_timeout_s * 1000)))
            client.buf.extend(chunk)

            if not client.headers_done:
                end = client.buf.find(b"\r\n\r\n")
                if end < 0:
                    if len(client.buf) > MAX_HEADER_BYTES:
                        self._send_json(
                            client,
                            b"431 Request Header Fields Too Large",
                            {"ok": False, "text": "Request headers exceed the 16 KB limit."},
                        )
                    return
                if end > MAX_HEADER_BYTES:
                    self._send_json(
                        client,
                        b"431 Request Header Fields Too Large",
                        {"ok": False, "text": "Request headers exceed the 16 KB limit."},
                    )
                    return
                if not self._parse_headers(client, bytes(client.buf[:end])):
                    return
                client.body_start = end + 4
                client.headers_done = True

            body_len = len(client.buf) - client.body_start
            if body_len > MAX_BODY_BYTES:
                self._send_json(
                    client,
                    b"413 Payload Too Large",
                    {"ok": False, "text": "Request body exceeds the 5 MB limit."},
                )
                return
            if body_len < client.content_length:
                return

            body = bytes(client.buf[client.body_start : client.body_start + client.content_length])
            client.in_flight = True
            client.timer.stop()
            self._dispatch(client, body)
        except Exception:
            self._send_json(
                client,
                b"500 Internal Server Error",
                {"ok": False, "text": "The server could not process this request."},
            )

    def _parse_headers(self, client: _Client, head: bytes) -> bool:
        try:
            lines = head.decode("latin-1").split("\r\n")
        except UnicodeDecodeError:
            self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Malformed request headers."})
            return False
        if not lines or len(lines[0].split(" ")) < 2:
            self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Malformed request line."})
            return False

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            key, sep, val = line.partition(":")
            if not sep:
                self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Malformed header line."})
                return False
            headers[key.strip().lower()] = val.strip()

        if "transfer-encoding" in headers and headers["transfer-encoding"].lower() != "identity":
            self._send_json(
                client,
                b"411 Length Required",
                {"ok": False, "text": "Send Content-Length instead of chunked encoding."},
            )
            return False

        raw_len = headers.get("content-length", "0")
        if not (raw_len.isascii() and raw_len.isdigit()):
            self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Invalid Content-Length header."})
            return False
        length = int(raw_len)
        if length > MAX_BODY_BYTES:
            self._send_json(client, b"413 Payload Too Large", {"ok": False, "text": "Request body exceeds the 5 MB limit."})
            return False

        client.request_line = lines[0]
        client.headers = headers
        client.content_length = length
        return True

    def _send_json(self, client: _Client, status: bytes, payload: dict | list) -> None:
        if client.closed:
            return
        client.closed = True
        client.timer.stop()
        try:
            if client.sock.state() != _CONNECTED:
                return
            data = json.dumps(payload).encode("utf-8")
            response = (
                b"HTTP/1.1 "
                + status
                + b"\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"Content-Length: "
                + str(len(data)).encode("ascii")
                + b"\r\n"
                b"Connection: close\r\n\r\n"
                + data
            )
            client.sock.write(response)
            client.sock.flush()
            client.sock.disconnectFromHost()
        except Exception:
            return

    # --- security & routing -----------------------------------------------

    def _dispatch(self, client: _Client, body: bytes) -> None:
        headers = client.headers
        if not _valid_host(headers.get("host", "")):
            self._send_json(client, b"403 Forbidden", {"ok": False, "text": "Refused: Host must be 127.0.0.1 or localhost."})
            return
        if "origin" in headers:
            self._send_json(
                client,
                b"403 Forbidden",
                {"ok": False, "text": "Refused: browser Origin requests are not allowed."},
            )
            return
        token = headers.get("x-geoduet-token", "")
        if not secrets.compare_digest(token.encode("latin-1"), self.token.encode("ascii")):
            self._send_json(client, b"403 Forbidden", {"ok": False, "text": "Refused: missing or wrong X-Geoduet-Token."})
            return

        self.status_changed.emit()

        parts = client.request_line.split(" ", 2)
        method = parts[0].upper()
        path = parts[1].split("?", 1)[0]

        if method == "GET" and path == "/tools":
            self._send_json(client, b"200 OK", tools.tool_specs())
            return
        if method == "GET" and path == "/status":
            proj = QgsProject.instance()
            self._send_json(
                client,
                b"200 OK",
                {
                    "version": __version__,
                    "qgis": Qgis.version(),
                    "project": proj.fileName() or "",
                    "title": proj.title() or "",
                    "layers": len(proj.mapLayers()),
                    "dirty": bool(proj.isDirty()),
                },
            )
            return
        if method == "POST" and path == "/call":
            self._handle_call(client, body)
            return
        self._send_json(client, b"404 Not Found", {"ok": False, "text": "Unknown endpoint."})

    def _handle_call(self, client: _Client, body: bytes) -> None:
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Request body must be valid JSON."})
            return
        if not isinstance(req, dict):
            self._send_json(client, b"400 Bad Request", {"ok": False, "text": "Request body must be a JSON object."})
            return
        name = req.get("name")
        args = req.get("args") if req.get("args") is not None else {}
        if not isinstance(name, str) or not isinstance(args, dict):
            self._send_json(
                client,
                b"400 Bad Request",
                {"ok": False, "text": "Provide 'name' (text) and optional 'args' (object)."},
            )
            return

        if name not in tools.TOOLS:
            known = ", ".join(sorted(tools.TOOLS))
            self._reply_and_log(
                client,
                f"Unknown tool '{name}'",
                {"ok": False, "text": f"Unknown tool '{name}'. Available tools: {known}."},
            )
            return

        if err := tools.validate_args(name, args):
            self._reply_and_log(client, tools.describe_action(name, args), {"ok": False, "text": err})
            return

        if name == "run_algorithm" and processing_tools.is_blocked_algorithm(args.get("id", "")):
            self._reply_and_log(
                client,
                tools.describe_action(name, args),
                {"ok": False, "text": processing_tools.BLOCKED_MESSAGE},
            )
            return

        self.last_used = time.time()
        summary = self.describe_undo(args) if name == "undo_last_change" else tools.describe_action(name, args)
        changes = bool(tools.TOOLS[name]["changes"])
        if changes and not self.allow_without_asking:
            if summary.endswith("(shortened)"):
                text = "This request is too long to show to the person for approval. Split it or use shorter values."
                self._reply_and_log(client, summary, {"ok": False, "text": text})
                return
            pending = _PendingApproval(
                request_id=uuid.uuid4().hex,
                client=client,
                name=name,
                args=args,
                summary=summary,
            )
            self._approval_queue.append(pending)
            self._next_approval()
            return
        self._run_tool(client, name, args, summary, changes)

    # --- approval queue ---------------------------------------------------

    def _next_approval(self) -> None:
        if self._active_approval is not None:
            return
        while self._approval_queue:
            req = self._approval_queue.popleft()
            if req.client.closed:
                continue
            self._active_approval = req
            self._approval_timer.start(max(50, int(self.approval_timeout_s * 1000)))
            self.approval_requested.emit(req.request_id, req.summary)
            return

    def decide_approval(self, allowed: bool, request_id: str | None = None) -> bool:
        """Resolve the currently shown approval prompt from the dock or message bar."""
        try:
            req = self._active_approval
            if req is None:
                return False
            if request_id is not None and req.request_id != request_id:
                return False
            self._active_approval = None
            self._approval_timer.stop()
            self.approval_cleared.emit(req.request_id)

            if allowed:
                self._run_tool(req.client, req.name, req.args, req.summary, changes=True)
            else:
                self._reply_and_log(
                    req.client,
                    f"{req.summary} (refused)",
                    {"ok": False, "text": "The person in QGIS refused this change."},
                )
            self._next_approval()
            return True
        except Exception:
            return False

    def _on_approval_timeout(self) -> None:
        try:
            req = self._active_approval
            if req is None:
                return
            self._active_approval = None
            self.approval_cleared.emit(req.request_id)
            self._reply_and_log(
                req.client,
                f"{req.summary} (timed out)",
                {"ok": False, "text": "No reply in QGIS within the time limit, so the change was refused."},
            )
            self._next_approval()
        except Exception:
            self._active_approval = None

    # --- taking changes back ----------------------------------------------

    def _forget_changes(self) -> None:
        if not self._undoing:
            self._done.clear()

    def forget_changes_after(self, path: Path) -> None:
        """An older copy was restored: what came after it is gone already."""
        self._done = [(p, what) for p, what in self._done if p.name < path.name]

    def last_changes(self) -> list[str]:
        """What can be taken back in the open project, newest first."""
        self._done = [(path, what) for path, what in self._done if path.is_file()]
        return [what for _, what in reversed(self._done)]

    def marks(self) -> set[Path]:
        """One for every change that can be taken back: compare two of them to see how many were made in between."""
        return {path for path, _ in self._done}

    def describe_undo(self, args: dict) -> str:
        whats = self.last_changes()[:args.get("steps") or 1]
        return "Undo: " + "; ".join(whats) if whats else "Undo the last change"

    def undo(self, steps: int = 1) -> dict:
        """Put the project back to how it was before the last change, or the last few."""
        whats, project = self.last_changes()[:steps], QgsProject.instance()
        if not whats:
            return {"ok": False, "text": "There is no change to take back in this project. Older copies are under 'Undo to backup…' in the Geoduet panel."}
        path, emptied = self._done[-len(whats)][0], []
        if error := self.restore(path, "undo", emptied):
            return {"ok": False, "text": error}
        del self._done[-len(whats):]
        text = "Taken back: " + "; ".join(whats) + "."
        if left := len(self._done):
            text += f" {left} earlier change{'s' * (left > 1)} can still be taken back."
        if project.fileName():
            text += " The project file on disk is not saved yet."
        if emptied:
            text += f" These temporary layers were too large to remember and are empty now: {', '.join(emptied)}."
        return {"ok": True, "text": text}

    def restore(self, path: Path, reason: str = "restore", emptied: list | None = None) -> str:
        """Load a saved copy, keeping the map view; returns what went wrong, or ''."""
        project = QgsProject.instance()
        if layer := backup.unsaved_edits(project):
            return f"Nothing was changed: layer '{layer}' has edits that are not saved. Save or discard them in QGIS first."
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        view = canvas.extent() if canvas is not None else None
        try:
            saved = backup.create_backup(project, reason=reason, backup_dir=self.backup_dir, keep=path)
        except Exception:
            saved = None
        if saved is None:
            return "Nothing was changed, because the current project could not be saved first."
        self._undoing = True
        try:
            if not backup.restore_backup(path, project, emptied):
                return "The saved copy could not be opened."
        finally:
            self._undoing = False
        if canvas is not None:
            canvas.setExtent(view)
            canvas.refresh()
        return ""

    # --- tool execution & action log --------------------------------------

    def _run_tool(self, client: _Client, name: str, args: dict, summary: str, changes: bool) -> None:
        if name == "undo_last_change":
            self._reply_and_log(client, summary, self.undo(args.get("steps") or 1))
            return
        saved = None
        if changes:
            saved, error = self.save_first(name)
            if saved is None:
                self._reply_and_log(client, summary, {"ok": False, "text": error})
                return

        def on_done(result: dict) -> None:
            if saved and result.get("ok") and name not in NOT_UNDONE:
                self.remember(saved, summary)
            self._reply_and_log(client, summary, result)

        res = tools.execute_tool(
            name,
            args,
            iface=self.iface,
            on_done=on_done,
            task_timeout_s=self.task_timeout_s,
        )
        if res is not None:
            on_done(res)

    def save_first(self, reason: str) -> tuple[Path | None, str]:
        """A copy of the project from before a change, or None and what to tell the person."""
        try:
            saved, why = backup.create_backup(QgsProject.instance(), reason=reason, backup_dir=self.backup_dir), ""
        except Exception as exc:
            saved, why = None, f" ({exc})"
        return saved, "" if saved else f"Nothing was changed, because a backup of the project could not be saved{why}."

    def remember(self, saved: Path, summary: str) -> None:
        """This change can be taken back with the copy from before it."""
        self._done = self._done[1 - backup.MAX_BACKUPS:] + [(saved, summary)]

    def log(self, summary: str, ok: bool) -> None:
        stamp = datetime.now().strftime("%H:%M")
        self.history.append((stamp, summary, ok))
        self.action_logged.emit(stamp, summary, ok)

    def _reply_and_log(self, client: _Client, summary: str, result: dict) -> None:
        ok = bool(result.get("ok"))
        self.log(summary, ok)
        payload = {"ok": ok, "text": str(result.get("text", ""))}
        if "image" in result and result["image"]:
            payload["image"] = result["image"]
        self._send_json(client, b"200 OK", payload)
