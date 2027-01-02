"""End-to-end test for the Geoduet QGIS plugin inside headless QGIS.

docker run --rm --network none -e QT_QPA_PLATFORM=offscreen -v "$PWD":/app:ro qgis/qgis:ltr \
    python3 -B /app/tests/test_plugin.py
"""

from __future__ import annotations

import base64
import configparser
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append("/usr/share/qgis/python/plugins")

from qgis.core import (  # noqa: E402
    Qgis,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsGeometry,
    QgsGraduatedSymbolRenderer,
    QgsLayoutItemLabel,
    QgsLayoutItemMap,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsPointXY,
    QgsPrintLayout,
    QgsProject,
    QgsRectangle,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsProcessingModelAlgorithm,
    QgsProcessingModelChildAlgorithm,
)
from qgis.gui import QgsGui  # noqa: E402
from qgis.PyQt.QtCore import Qt, QTimer  # noqa: E402
from qgis.PyQt.QtGui import QImage  # noqa: E402

QgsApplication.setPrefixPath("/usr", True)
app = QgsApplication([], True)
app.initQgis()

from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

from geoduet_qgis import __version__, backup, plugin, processing_tools, server as srv_mod, tools  # noqa: E402


# --- HTTP helpers running on a worker thread while Qt pumps on main -------

def _raw_exchange(port: int, raw: bytes, read_timeout: float = 15.0) -> tuple[int, dict | list | None]:
    with socket.create_connection(("127.0.0.1", port), timeout=read_timeout) as s:
        s.settimeout(read_timeout)
        try:
            s.sendall(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
        chunks = []
        while True:
            try:
                part = s.recv(65536)
            except (ConnectionResetError, TimeoutError):
                break
            if not part:
                break
            chunks.append(part)
    data = b"".join(chunks)
    assert data, "Server closed connection without sending an HTTP response"
    head, _, body = data.partition(b"\r\n\r\n")
    status_line = head.decode("latin-1").split("\r\n", 1)[0]
    code = int(status_line.split(" ", 2)[1])
    parsed = json.loads(body.decode("utf-8")) if body else None
    return code, parsed


def pump_until(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        app.processEvents()
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out waiting for Qt event loop condition")
        time.sleep(0.005)
    app.processEvents()


def http_send(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    host: str | None = None,
    extra_headers: dict[str, str] | None = None,
    body: bytes | None = None,
    content_length_override: int | None = None,
) -> tuple[int, dict | list | None]:
    payload = body or b""
    hdrs = {}
    if host is not None:
        hdrs["Host"] = host
    else:
        hdrs["Host"] = f"127.0.0.1:{port}"
    if token is not None:
        hdrs["X-Geoduet-Token"] = token
    if content_length_override is not None:
        hdrs["Content-Length"] = str(content_length_override)
    elif payload:
        hdrs["Content-Length"] = str(len(payload))
        hdrs["Content-Type"] = "application/json"
    if extra_headers:
        hdrs.update(extra_headers)
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
    raw = head.encode("latin-1") + payload

    box: dict = {}

    def worker() -> None:
        try:
            box["result"] = _raw_exchange(port, raw)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    pump_until(lambda: not t.is_alive(), timeout=20.0)
    if "error" in box:
        raise box["error"]
    return box["result"]


def call_tool(port: int, token: str, name: str, args: dict | None = None) -> dict:
    code, data = http_send(
        port,
        "POST",
        "/call",
        token=token,
        body=json.dumps({"name": name, "args": args or {}}).encode("utf-8"),
    )
    assert code == 200, (name, code, data)
    assert isinstance(data, dict) and "ok" in data and "text" in data, (name, data)
    return data


# --- 1. metadata.txt & icon checks ----------------------------------------

meta_path = ROOT / "geoduet_qgis" / "metadata.txt"
cfg = configparser.ConfigParser()
cfg.read(meta_path, encoding="utf-8")
gen = cfg["general"]
assert gen["name"] == "Geoduet"
assert gen["qgisMinimumVersion"] == "3.40"
assert gen["qgisMaximumVersion"] == "4.99"
assert gen["supportsQt6"] == "True"
assert gen["experimental"] == "False"
assert gen["version"] == __version__
assert gen["category"] == "Plugins"
assert gen["hasProcessingProvider"] == "yes"
assert gen["author"] == "Geoduet"
assert gen["email"] == "connect@geoduet.com"
assert gen["homepage"] == "https://geoduet.com/guide"
assert gen["repository"] == "https://github.com/thaparSAAB14/geoduet-qgis"
assert gen["tracker"] == gen["repository"] + "/issues"
assert "not open source" in gen["about"] and "https://geoduet.com/key" in gen["about"]   # plugins.qgis.org: say it when a plugin needs another program
assert gen["icon"] == "icon.svg"
assert "Geoduet app" in gen["about"] and "127.0.0.1" in gen["about"]
svg_text = (ROOT / "geoduet_qgis" / "icon.svg").read_text(encoding="utf-8")
for hex_col in ("#ffd000", "#0074cc", "#005f00"):
    assert hex_col in svg_text, hex_col

# --- 2. Build small test data (memory + GeoPackage + layout) --------------

work = Path(tempfile.mkdtemp(prefix="geoduet_plugin_test_"))
discovery = work / "geoduet" / "qgis.json"
backup_dir = work / "geoduet" / "backups"

points = QgsVectorLayer("Point?crs=EPSG:3005&field=NAME:string&field=KIND:string&field=POP:double", "Points", "memory")
points.setFieldAlias(2, "Population")
for i, (kind, pop) in enumerate([("school", 5.0), ("college", 50.0), ("clinic", 500.0), ("other", 7.0)]):
    feat = QgsFeature(points.fields())
    feat.setAttributes([f"P{i}", kind, pop])
    feat.setGeometry(QgsGeometry.fromWkt(f"POINT({1200000 + i * 1000} 480000)"))
    points.dataProvider().addFeature(feat)

squares_mem = QgsVectorLayer("Polygon?crs=EPSG:3005&field=VAL:double&field=ZONE:string", "Squares", "memory")
for i, zone in enumerate(("north", "central", "south")):
    feat = QgsFeature(squares_mem.fields())
    feat.setAttributes([float(i * 10 + 5), zone])
    x = 1200000 + i * 1000
    feat.setGeometry(
        QgsGeometry.fromWkt(f"POLYGON(({x} 481000,{x + 800} 481000,{x + 800} 481800,{x} 481800,{x} 481000))")
    )
    squares_mem.dataProvider().addFeature(feat)

gpkg_path = work / "squares.gpkg"
save_opts = QgsVectorFileWriter.SaveVectorOptions()
save_opts.driverName = "GPKG"
save_opts.layerName = "squares"
err_code, err_msg = QgsVectorFileWriter.writeAsVectorFormatV3(
    squares_mem, str(gpkg_path), QgsProject.instance().transformContext(), save_opts
)[:2]
no_error = getattr(getattr(QgsVectorFileWriter, "WriterError", QgsVectorFileWriter), "NoError", 0)
assert err_code == no_error, err_msg

project = QgsProject.instance()
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3005"))
project.setTitle("Geoduet Test Map")
project.addMapLayer(points)
squares = QgsVectorLayer(str(gpkg_path), "Squares", "ogr")
assert squares.isValid()
project.addMapLayer(squares)

# Add a second project file for open_project testing later
other_proj_path = work / "other.qgz"
assert project.write(str(other_proj_path))
main_proj_path = work / "main.qgz"
assert project.write(str(main_proj_path))

# Add a print layout named "Sheet"
layout = QgsPrintLayout(project)
layout.initializeDefaults()
layout.setName("Sheet")
map_item = QgsLayoutItemMap(layout)
map_item.setRect(0, 0, 180, 120)
layout.addLayoutItem(map_item)
map_item.attemptMove(QgsLayoutPoint(15, 25))
map_item.attemptResize(QgsLayoutSize(180, 120))
map_item.zoomToExtent(QgsRectangle(1199500, 479500, 1203500, 482500))
label_item = QgsLayoutItemLabel(layout)
label_item.setText("Geoduet Test Sheet")
layout.addLayoutItem(label_item)
label_item.attemptMove(QgsLayoutPoint(15, 8))
label_item.attemptResize(QgsLayoutSize(120, 12))
project.layoutManager().addLayout(layout)

# --- 3. Start server & test discovery file + security rules ---------------

srv = srv_mod.GeoduetServer(
    iface=None,
    approval_timeout_s=0.35,
    idle_timeout_s=30.0,
    discovery_path=discovery,
    backup_dir=backup_dir,
)
port = srv.start()
assert port > 0 and discovery.is_file()
if os.name == "posix":
    mode = stat.S_IMODE(discovery.stat().st_mode)
    assert mode == 0o600, oct(mode)
disc_data = json.loads(discovery.read_text(encoding="utf-8"))
assert disc_data == {
    "port": port,
    "token": srv.token,
    "pid": os.getpid(),
    "version": __version__,
    "protocol": 1,
}, disc_data

# Security refusals
code, _ = http_send(port, "GET", "/status")  # missing token
assert code == 403, code
code, _ = http_send(port, "GET", "/status", token="wrong-token")
assert code == 403, code
code, _ = http_send(port, "GET", "/status", token=srv.token, extra_headers={"Origin": "https://example.com"})
assert code == 403, code
code, _ = http_send(port, "GET", "/status", token=srv.token, host="evil.example:80")
assert code == 403, code
code, _ = http_send(port, "GET", "/status", token=srv.token, host="localhost.evil.example")
assert code == 403, code
code, _ = http_send(port, "GET", "/status", token=srv.token, host=f"localhost:{port}")
assert code == 200, code

# Oversize body (> 5 MB) and oversize headers (> 16 KB)
code, data = http_send(
    port,
    "POST",
    "/call",
    token=srv.token,
    body=b"x" * 128,
    content_length_override=srv_mod.MAX_BODY_BYTES + 1,
)
assert code == 413, (code, data)

code, data = http_send(
    port,
    "GET",
    "/status",
    token=srv.token,
    extra_headers={"X-Pad": "a" * (srv_mod.MAX_HEADER_BYTES + 100)},
)
assert code == 431, (code, data)

# Idle socket drop on a dedicated fast-timeout server
idle_disc = work / "geoduet" / "idle.json"
idle_srv = srv_mod.GeoduetServer(iface=None, idle_timeout_s=0.2, discovery_path=idle_disc, backup_dir=backup_dir)
idle_port = idle_srv.start()
idle_closed = threading.Event()


def _hold_idle() -> None:
    with socket.create_connection(("127.0.0.1", idle_port), timeout=5.0) as s:
        s.settimeout(3.0)
        if s.recv(16) == b"":
            idle_closed.set()


idle_thread = threading.Thread(target=_hold_idle, daemon=True)
idle_thread.start()
pump_until(lambda: not idle_thread.is_alive(), timeout=5.0)
assert idle_closed.is_set(), "Idle socket should be dropped by server"

# Discovery file ownership check: if another token replaced it, stop() must leave it alone
idle_disc.write_text(json.dumps({"port": 1, "token": "other-instance", "pid": 1, "version": "0.1.0", "protocol": 1}))
idle_srv.stop()
assert idle_disc.exists(), "stop() must not delete a discovery file owned by another instance"

# --- 4. GET /status, GET /tools, 404, 400 ---------------------------------

code, status = http_send(port, "GET", "/status", token=srv.token)
assert code == 200 and status["version"] == __version__ and status["layers"] == 2, status
assert status["qgis"] == Qgis.version() and status["title"] == "Geoduet Test Map"

code, tool_list = http_send(port, "GET", "/tools", token=srv.token)
assert code == 200 and isinstance(tool_list, list)
tool_names = {t["name"] for t in tool_list}
expected_tools = {
    "project_state", "layer_info", "query_features", "unique_values", "map_image",
    "find_algorithms", "algorithm_help", "run_algorithm", "undo_last_change", "add_layer", "add_background_map", "remove_layer",
    "rename_layer", "set_visibility", "move_layer", "set_filter", "style_single",
    "style_categories", "style_ranges", "label_layer", "zoom_to", "set_project_crs",
    "save_project", "list_layouts", "layout_image", "export_layout", "open_project",
    "field_stats", "save_copy",
    "design_context", "compose_layout",   # the page designer, tested in test_layout.py
}
assert expected_tools == tool_names, expected_tools ^ tool_names

code, _ = http_send(port, "GET", "/nope", token=srv.token)
assert code == 404
code, _ = http_send(port, "POST", "/call", token=srv.token, body=b"{not-json")
assert code == 400

# --- 5. Approval flow: allowed, refused, timed out, queued ----------------

assert not srv.allow_without_asking

# 5a. Allowed
seen = []


def _allow_once(req_id: str, summary: str) -> None:
    seen.append((req_id, summary))
    QTimer.singleShot(20, lambda: srv.decide_approval(True, req_id))


srv.approval_requested.connect(_allow_once)
res = call_tool(port, srv.token, "rename_layer", {"layer": "Points", "name": "PointsRenamed"})
srv.approval_requested.disconnect(_allow_once)
assert res["ok"] and len(seen) == 1 and project.mapLayersByName("PointsRenamed"), res

# 5b. Refused
def _refuse_once(req_id: str, _summary: str) -> None:
    QTimer.singleShot(20, lambda: srv.decide_approval(False, req_id))


srv.approval_requested.connect(_refuse_once)
res = call_tool(port, srv.token, "remove_layer", {"layer": "PointsRenamed"})
srv.approval_requested.disconnect(_refuse_once)
assert not res["ok"] and "refused" in res["text"].lower() and project.mapLayersByName("PointsRenamed"), res

# 5c. Timed out (no handler connected; approval_timeout_s=0.35)
res = call_tool(port, srv.token, "remove_layer", {"layer": "PointsRenamed"})
assert not res["ok"] and "refused" in res["text"].lower() and project.mapLayersByName("PointsRenamed"), res

# 5d. Queueing: two concurrent changes ask one at a time
active_count = 0
max_concurrent = 0
prompt_order = []


def _on_q_req(req_id: str, summary: str) -> None:
    global active_count, max_concurrent
    active_count += 1
    max_concurrent = max(max_concurrent, active_count)
    prompt_order.append(summary)
    QTimer.singleShot(40, lambda: srv.decide_approval(True, req_id))


def _on_q_clr(_req_id: str) -> None:
    global active_count
    active_count -= 1


srv.approval_requested.connect(_on_q_req)
srv.approval_cleared.connect(_on_q_clr)
q_results: dict[int, dict] = {}


def _bg_call(idx: int, name: str, args: dict, delay: float) -> None:
    if delay:
        time.sleep(delay)
    raw = (
        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Geoduet-Token: {srv.token}\r\n"
        f"Content-Type: application/json\r\n"
    ).encode("latin-1")
    body = json.dumps({"name": name, "args": args}).encode("utf-8")
    raw += f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1") + body
    _, data = _raw_exchange(port, raw)
    q_results[idx] = data


t1 = threading.Thread(target=_bg_call, args=(1, "rename_layer", {"layer": "PointsRenamed", "name": "Points"}, 0.0))
t2 = threading.Thread(target=_bg_call, args=(2, "set_visibility", {"layer": "Points", "visible": True}, 0.02))
t1.start()
t2.start()
pump_until(lambda: not t1.is_alive() and not t2.is_alive(), timeout=10.0)
srv.approval_requested.disconnect(_on_q_req)
srv.approval_cleared.disconnect(_on_q_clr)
assert q_results[1]["ok"] and q_results[2]["ok"], q_results
assert max_concurrent == 1 and len(prompt_order) == 2, (max_concurrent, prompt_order)

# --- 6. Exercise every single tool over HTTP ------------------------------

srv.allow_without_asking = True

# project_state
res = call_tool(port, srv.token, "project_state")
assert res["ok"] and "Points" in res["text"] and "Squares" in res["text"] and "Sheet" in res["text"], res

# layer_info (by name and by id, includes alias + 3 sample rows; missing layer lists real names)
res = call_tool(port, srv.token, "layer_info", {"layer": "Points"})
assert res["ok"] and "Population" in res["text"] and "P0" in res["text"] and "P2" in res["text"], res
res_id = call_tool(port, srv.token, "layer_info", {"layer": points.id()})
assert res_id["ok"] and "Points" in res_id["text"], res_id
res_miss = call_tool(port, srv.token, "layer_info", {"layer": "MissingLayer"})
assert not res_miss["ok"] and "Points" in res_miss["text"] and "Squares" in res_miss["text"], res_miss

# query_features
res = call_tool(port, srv.token, "query_features", {"layer": "Points", "expression": '"POP" >= 50', "limit": 10})
assert res["ok"] and "2 feature(s) match" in res["text"] and "college" in res["text"], res

# unique_values
res = call_tool(port, srv.token, "unique_values", {"layer": "Points", "field": "KIND", "limit": 20})
assert res["ok"] and "school" in res["text"] and "clinic" in res["text"], res

# field_stats: exact numbers, per group, measured sizes, clear mistakes
pops = [f["POP"] for f in points.getFeatures()]
res = call_tool(port, srv.token, "field_stats", {"layer": "Points", "field": "pop"})
assert res["ok"] and f"sum {sum(pops):g}" in res["text"] and f"max {max(pops):g}" in res["text"], (res, pops)
res = call_tool(port, srv.token, "field_stats", {"layer": "Points", "field": "POP", "expression": '"POP" >= 50'})
assert res["ok"] and "count 2," in res["text"], res
res = call_tool(port, srv.token, "field_stats", {"layer": "Points", "group": "KIND"})
assert res["ok"] and "school: count" in res["text"] and "clinic: count" in res["text"], res
res = call_tool(port, srv.token, "field_stats", {"layer": "Squares", "field": "$area"})
assert res["ok"] and "square met" in res["text"] and "sum" in res["text"], res
res = call_tool(port, srv.token, "field_stats", {"layer": "Squares", "field": "$area", "expression": "$area < 0"})
assert res["ok"] and "count 0" in res["text"], res
res = call_tool(port, srv.token, "field_stats", {"layer": "Points", "field": "nope"})
assert not res["ok"] and "POP" in res["text"], res
res = call_tool(port, srv.token, "field_stats", {"layer": "Points", "field": "KIND"})
assert res["ok"] and "no numbers" in res["text"], res

# style_single + map_image colour check
res = call_tool(port, srv.token, "style_single", {"layer": "Squares", "color": "#ff0000", "size": 0.4, "opacity": 1.0})
assert res["ok"], res
res = call_tool(port, srv.token, "map_image", {"width": 300, "layers": ["Squares"]})
assert res["ok"] and res.get("image"), res
png_bytes = base64.b64decode(res["image"])
assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
rendered = QImage.fromData(png_bytes)
assert not rendered.isNull() and rendered.width() == 300
red_pixels = sum(
    1
    for x in range(0, rendered.width(), 2)
    for y in range(0, rendered.height(), 2)
    if (c := rendered.pixelColor(x, y)).red() > 200 and c.green() < 60 and c.blue() < 60
)
assert red_pixels > 50, f"Expected red pixels from Squares layer, found {red_pixels}"

# style_categories
res = call_tool(
    port,
    srv.token,
    "style_categories",
    {"layer": "Points", "field": "KIND", "colors": {"school": "#0000ff", "clinic": "#ff0000"}},
)
assert res["ok"] and isinstance(points.renderer(), QgsCategorizedSymbolRenderer), res

# style_ranges
res = call_tool(
    port,
    srv.token,
    "style_ranges",
    {"layer": "Squares", "field": "VAL", "classes": 3, "method": "equal_interval", "ramp": "Blues"},
)
assert (
    res["ok"]
    and isinstance(squares.renderer(), QgsGraduatedSymbolRenderer)
    and len(squares.renderer().ranges()) >= 2
), res

# label_layer
res = call_tool(
    port,
    srv.token,
    "label_layer",
    {"layer": "Points", "expression": '"NAME" || \' (\' || "KIND" || \')\'', "size": 11, "color": "#112233", "halo": True},
)
assert res["ok"] and points.labelsEnabled(), res

# set_visibility
res = call_tool(port, srv.token, "set_visibility", {"layer": "Points", "visible": False})
assert res["ok"] and not project.layerTreeRoot().findLayer(points.id()).isVisible(), res
res = call_tool(port, srv.token, "set_visibility", {"layer": "Points", "visible": True})
assert res["ok"] and project.layerTreeRoot().findLayer(points.id()).isVisible(), res

# move_layer
res = call_tool(port, srv.token, "move_layer", {"layer": "Points", "group": "Analysis", "position": 0})
assert res["ok"], res
grp = project.layerTreeRoot().findGroup("Analysis")
assert grp is not None and grp.findLayer(points.id()) is not None

# set_filter (apply and clear)
res = call_tool(port, srv.token, "set_filter", {"layer": "Points", "expression": '"POP" < 100'})
assert res["ok"] and points.featureCount() == 3, res
res = call_tool(port, srv.token, "set_filter", {"layer": "Points", "expression": ""})
assert res["ok"] and points.featureCount() == 4, res

# zoom_to (layer and explicit extent)
res = call_tool(port, srv.token, "zoom_to", {"layer": "Squares"})
assert res["ok"] and not project.viewSettings().defaultViewExtent().isEmpty(), res
res = call_tool(port, srv.token, "zoom_to", {"extent": [1199000, 479000, 1204000, 483000]})
assert res["ok"], res

# set_project_crs
res = call_tool(port, srv.token, "set_project_crs", {"crs": "EPSG:4326"})
assert res["ok"] and project.crs().authid() == "EPSG:4326", res
res = call_tool(port, srv.token, "set_project_crs", {"crs": "EPSG:3005"})
assert res["ok"] and project.crs().authid() == "EPSG:3005", res

# find_algorithms & algorithm_help
res = call_tool(port, srv.token, "find_algorithms", {"text": "buffer"})
assert res["ok"] and "native:buffer" in res["text"], res
res = call_tool(port, srv.token, "algorithm_help", {"id": "native:buffer"})
assert res["ok"] and "DISTANCE" in res["text"] and "INPUT" in res["text"], res

# Code execution / SQL writes refused
for blocked_id in ("script:evil", "qgis:executesql", "native:spatialiteexecutesql", "gdal:executesql",
                   "gdal:rastercalculator", "qgis:advancedpythonfieldcalculator", "grass:r.mapcalc.simple",
                   "native:openurl", "native:httprequest", "native:truncatetable", "someplugin:anything",
                   # the internet, and files or tables that are changed in place
                   "native:fileuploader", "native:batchnominatimgeocoder", "native:downloadvectortiles", "native:zonalstatistics",
                   "gdal:rasterize_over", "gdal:rasterize_over_fixed_value", "gdal:assignprojection", "native:importintopostgis",
                   "native:importintospatialite", "gdal:importvectorintopostgisdatabasenewconnection"):
    res = call_tool(port, srv.token, "run_algorithm", {"id": blocked_id, "parameters": {}})
    assert not res["ok"] and "does not run this tool" in res["text"], (blocked_id, res)
for free in ("native:rastercalc", "native:zonalstatisticsfb", "gdal:rasterize", "native:package", "gdal:warpreproject", "native:buffer"):
    assert not processing_tools.is_blocked_algorithm(free), free
left = [a.id() for a in QgsApplication.processingRegistry().algorithms() if not processing_tools.is_blocked_algorithm(a.id(), a)]
known = {"native:createspatialindex", "native:createattributeindex", "gdal:overviews"}      # they add an index or smaller copies, nothing else
for a in left:
    names = {p.name().upper() for p in QgsApplication.processingRegistry().algorithmById(a).parameterDefinitions()}
    assert a == "gdal:gdal2tiles" or not names & {"URL", "HOST", "PASSWORD"}, (a, names)        # gdal2tiles only writes the address into a file
assert len(left) > 350 and known < set(left), len(left)
assert "native:truncatetable" not in call_tool(port, srv.token, "find_algorithms", {"text": "truncate table"})["text"]


# A model is refused when one of its steps is
def model_with(step: str) -> QgsProcessingModelAlgorithm:
    model = QgsProcessingModelAlgorithm("m", "g")
    child = QgsProcessingModelChildAlgorithm(step)
    child.setChildId("c")
    model.addChildAlgorithm(child)
    return model


assert processing_tools.is_blocked_algorithm("model:m", model_with("gdal:rastercalculator"))
assert not processing_tools.is_blocked_algorithm("model:m", model_with("native:buffer"))

# Switches that turn on code inside data files, typed plainly or hidden with quotes
for extra in ("--config GDAL_VRT_ENABLE_PYTHON YES", '--con"fig" X Y', "--optfile /tmp/x"):
    res = call_tool(port, srv.token, "run_algorithm", {"id": "gdal:translate", "parameters": {"INPUT": "x", "EXTRA": extra}})
    assert not res["ok"] and "Remove that option" in res["text"], res

# Formulas that look at the computer instead of the map; a question is answered without asking the person
os.environ["GEODUET_TEST_SECRET"] = "hunter2"
for tool, asked in (("query_features", {"expression": "env('GEODUET_TEST_SECRET') = 'hunter2'"}),
                    ("field_stats", {"group": "env('GEODUET_TEST_SECRET')"}), ("field_stats", {"field": "file_size('/etc/passwd')"}),
                    ("field_stats", {"expression": "eval('en' || 'v(1)') = 1"}), ("zoom_to", {"expression": "is_file('/etc/passwd')"}),
                    ("label_layer", {"expression": "\"name\" || env('GEODUET_TEST_SECRET')"})):
    res = tools.execute_tool(tool, {"layer": "Points"} | asked)
    assert not res["ok"] and "read the computer" in res["text"] and "hunter2" not in res["text"], (tool, asked, res)
registry = QgsApplication.processingRegistry()
out, why = processing_tools._prepare_parameters(registry.algorithmById("native:extractbyexpression"),
                                                {"INPUT": "Points", "EXPRESSION": "env('GEODUET_TEST_SECRET') = 1"}, False)
assert out is None and "read the computer" in why, why

# In Windows some GDAL tools are batch files, and Windows would run what follows an &
merge = registry.algorithmById("gdal:merge")
assert processing_tools._prepare_parameters(merge, {"INPUT": ["/x/a.tif"], "EXTRA": "a&calc.exe"}, False)[0] is not None
processing_tools._WINDOWS = True
for bad in ({"INPUT": ["/x/a.tif"], "EXTRA": "a&calc.exe"}, {"INPUT": ["/x/a&calc.exe&.tif"]}, {"INPUT": ["/x/a.tif"], "NODATA_INPUT": "%PATH%"}):
    out, why = processing_tools._prepare_parameters(merge, bad, False)
    assert out is None and "in Windows" in why, (bad, why)
assert processing_tools._prepare_parameters(merge, {"INPUT": ["/x/a.tif"], "EXTRA": "-of COG"}, False)[0] is not None
processing_tools._WINDOWS = os.name == "nt"

# Pages of an atlas never land on top of other files
full = Path(tempfile.mkdtemp())
(full / "output_1.png").write_text("mine")
atlas = registry.algorithmById("native:atlaslayouttoimage")
assert "not empty" in processing_tools._prepare_parameters(atlas, {"FOLDER": str(full)}, False)[1]
assert processing_tools._prepare_parameters(atlas, {"FOLDER": str(full)}, True)[0] and processing_tools._prepare_parameters(atlas, {"FOLDER": str(full / "new")}, False)[0]

# Outputs: full paths only; unknown parameters are named instead of ignored
res = call_tool(port, srv.token, "run_algorithm", {"id": "native:buffer", "parameters": {"INPUT": "Points", "OUTPUT": "x.gpkg"}})
assert not res["ok"] and "full path" in res["text"], res
res = call_tool(port, srv.token, "run_algorithm", {"id": "native:buffer", "parameters": {"INPUT": "Points", "RADIUS": 5}})
assert not res["ok"] and "no parameter RADIUS" in res["text"], res

# What the person is asked shows every path, on one line
text = tools.describe_action("run_algorithm", {"id": "native:buffer", "overwrite": True, "parameters": {"OUTPUT": "/data/a.gpkg"}})
assert "/data/a.gpkg" in text and "replacing" in text, text
text = tools.describe_action("run_algorithm", {"id": "native:extractbylocation", "parameters": {
    "INPUT": points.id(), "PREDICATE": [0, 6], "INTERSECT": "a | • Nothing changes", "OUTPUT": "TEMPORARY_OUTPUT"}})
assert text.startswith("Extract by location (native:extractbylocation) | ") and "are within" in text, text
assert points.name() in text and points.id() not in text and "temporary layer" in text and text.count(" | ") == 4, text
assert "SEGMENTS" not in (text := tools.describe_action("run_algorithm", {"id": "native:buffer", "parameters": {
    "INPUT": "Points", "SEGMENTS": 5, "DISTANCE": 100, "NONSENSE": 1}})) and "Segments" not in text, text
assert "Distance: 100" in text and "NONSENSE: 1" in text, text
assert plugin._short("Buffer | Input layer: A | Distance: 5") == "Buffer, Input layer: A" and len(plugin._short("x" * 900)) == 110

assert "\n" not in tools.describe_action("rename_layer", {"layer": "a", "name": "b\n\nAll fine"})
assert "/data/b.qgz" in tools.describe_action("open_project", {"path": "/data/b.qgz"})

# An in-between result that is not added to the project works as the input of the next step, by name or by id
before = len(project.mapLayers())
res = call_tool(port, srv.token, "run_algorithm",
                {"id": "native:buffer", "parameters": {"INPUT": "Points", "DISTANCE": 100}, "load_result": False})
assert res["ok"] and "kept for the next steps" in res["text"] and len(project.mapLayers()) == before, res
kept_id, kept_layer = list(processing_tools._KEPT.items())[-1]
for ref in (kept_layer.name(), kept_id):
    res = call_tool(port, srv.token, "run_algorithm", {
        "id": "native:centroids", "parameters": {"INPUT": ref}, "load_result": False})
    assert res["ok"] and f"{points.featureCount()} features" in res["text"], res
del kept_layer

# Every run is in Processing > History, with a command the person can repeat
stored = QgsGui.historyProviderRegistry().queryEntries(providerId="processing")  # keep the list: it owns the entries
entry = stored[-1].entry
assert entry["algorithm_id"] == "native:centroids" and "processing.run" in entry["python_command"], entry
assert "Run by Geoduet" in entry["log"] and entry["parameters"]["inputs"], entry

# Arguments of the wrong kind are answered, not crashed on
for bad in ({"id": 5}, {"id": "native:buffer", "parameters": [1]}):
    res = call_tool(port, srv.token, "run_algorithm", bad)
    assert not res["ok"] and res["text"], (bad, res)

# Two layers with one name: ask for the id instead of picking one
twin = points.clone()
project.addMapLayer(twin)
for tool, args in (("rename_layer", {"layer": "Points", "name": "X"}),
                   ("run_algorithm", {"id": "native:buffer", "parameters": {"INPUT": "Points"}})):
    res = call_tool(port, srv.token, tool, args)
    assert not res["ok"] and "2 layers are named" in res["text"], res
project.removeMapLayer(twin.id())
del twin

# A database password never leaves QGIS
secret = QgsVectorLayer("dbname='x' host=127.0.0.1 port=1 user='u' password='hunter2' key='id' table=\"t\" (geom)", "DB", "postgres")
project.addMapLayer(secret)
res = call_tool(port, srv.token, "layer_info", {"layer": "DB"})
assert res["ok"] and "hunter2" not in res["text"] and "127.0.0.1" in res["text"], res
project.removeMapLayer(secret.id())
del secret

# Only files on this computer can be added
for bad in ("/vsicurl/https://example.com/a.tif", "<VRTDataset/>", str(work / "missing.shp")):
    assert "does not exist" in call_tool(port, srv.token, "add_layer", {"path": bad})["text"], bad

# run_algorithm (async via QgsTask) + overwrite refusal + overwrite=true
res = call_tool(
    port,
    srv.token,
    "run_algorithm",
    {"id": "native:buffer", "parameters": {"INPUT": "Points", "DISTANCE": 100}, "load_result": True},
)
assert res["ok"] and "4 features" in res["text"], res

buf_out = work / "buffered.gpkg"
res = call_tool(
    port,
    srv.token,
    "run_algorithm",
    {"id": "native:buffer", "parameters": {"INPUT": "Points", "DISTANCE": 50, "OUTPUT": str(buf_out)}, "load_result": False},
)
assert res["ok"] and buf_out.is_file(), res
res = call_tool(
    port,
    srv.token,
    "run_algorithm",
    {"id": "native:buffer", "parameters": {"INPUT": "Points", "DISTANCE": 50, "OUTPUT": str(buf_out)}, "load_result": False},
)
assert not res["ok"] and "already exists" in res["text"].lower(), res
res = call_tool(
    port,
    srv.token,
    "run_algorithm",
    {
        "id": "native:buffer",
        "parameters": {"INPUT": "Points", "DISTANCE": 50, "OUTPUT": str(buf_out)},
        "load_result": False,
        "overwrite": True,
    },
)
assert res["ok"], res

# add_layer & remove_layer
res = call_tool(port, srv.token, "add_layer", {"path": str(buf_out), "name": "BufferedDisk"})
assert res["ok"] and project.mapLayersByName("BufferedDisk"), res
res = call_tool(port, srv.token, "remove_layer", {"layer": "BufferedDisk"})
assert res["ok"] and not project.mapLayersByName("BufferedDisk"), res

# a background map goes under everything, once, and is credited
res = call_tool(port, srv.token, "add_background_map")
osm = project.mapLayersByName("OpenStreetMap")
assert res["ok"] and len(osm) == 1 and project.layerTreeRoot().children()[-1].layerId() == osm[0].id(), res
assert "OpenStreetMap" in osm[0].serverProperties().attribution()
assert "already" in call_tool(port, srv.token, "add_background_map")["text"] and len(project.mapLayersByName("OpenStreetMap")) == 1
project.removeMapLayer(osm[0].id())

# the page designer reads the open project through the server too
res = call_tool(port, srv.token, "design_context")
assert res["ok"] and json.loads(res["text"]), res

# list_layouts, layout_image, export_layout
res = call_tool(port, srv.token, "list_layouts")
assert res["ok"] and "Sheet" in res["text"], res
res = call_tool(port, srv.token, "layout_image", {"name": "Sheet", "dpi": 72})
assert res["ok"] and base64.b64decode(res["image"])[:8] == b"\x89PNG\r\n\x1a\n", res

pdf_out = work / "sheet.pdf"
res = call_tool(port, srv.token, "export_layout", {"name": "Sheet", "path": str(pdf_out), "format": "pdf"})
assert res["ok"] and pdf_out.is_file() and pdf_out.stat().st_size > 100, res
res = call_tool(port, srv.token, "export_layout", {"name": "Sheet", "path": str(pdf_out), "format": "pdf"})
assert not res["ok"] and "already exists" in res["text"].lower(), res

res = call_tool(port, srv.token, "export_layout", {"name": "Sheet", "path": str(work / ".profile"), "format": "pdf"})
assert not res["ok"] and "must end in .pdf" in res["text"], res

# save_project: a project file only, and never over another one without saying so
for bad in (str(work / "notes.txt"), "map.qgz"):
    assert "ends in .qgz" in call_tool(port, srv.token, "save_project", {"path": bad})["text"], bad
res = call_tool(port, srv.token, "save_project", {"path": str(other_proj_path)})
assert not res["ok"] and "already exists" in res["text"], res
saved_path = work / "saved.qgz"
res = call_tool(port, srv.token, "save_project", {"path": str(saved_path)})
assert res["ok"] and saved_path.is_file() and Path(project.fileName()) == saved_path, res

# save_copy: a new file with the unsaved changes; the open project keeps its name and its "unsaved" mark
copy_path = work / "handover copy.qgz"
project.setDirty(True)
res = call_tool(port, srv.token, "save_copy", {"path": str(copy_path)})
assert res["ok"] and copy_path.is_file() and Path(project.fileName()) == saved_path and project.isDirty(), res
res = call_tool(port, srv.token, "save_copy", {"path": str(copy_path)})
assert not res["ok"] and "already exists" in res["text"], res

# --- 7. Backup made and restored ------------------------------------------

before_backups = backup.list_backups(project, backup_dir)
res = call_tool(port, srv.token, "remove_layer", {"layer": "Squares"})
assert res["ok"] and not project.mapLayersByName("Squares"), res
after_backups = backup.list_backups(project, backup_dir)
assert len(after_backups) == len(before_backups) + 1 or len(after_backups) == backup.MAX_BACKUPS
assert backup.restore_backup(after_backups[0], project)
restored = project.mapLayersByName("Squares")
assert restored and restored[0].isValid() and restored[0].featureCount() == 3, restored
assert Path(project.fileName()) == saved_path

# "Undo that": one change, then several; a temporary layer gets its contents back
scratch = QgsVectorLayer("Point?crs=EPSG:4326&field=n:integer", "Scratch", "memory")
spot = QgsFeature(scratch.fields())
spot.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(1, 2)))
spot["n"] = 7
scratch.dataProvider().addFeatures([spot])
project.addMapLayer(scratch)
srv._done.clear()
def undo(**args):
    return call_tool(port, srv.token, "undo_last_change", args)
assert not (res := undo())["ok"] and "no change to take back" in res["text"], res
for name, args in (("rename_layer", {"layer": "Squares", "name": "Blocks"}), ("remove_layer", {"layer": "Scratch"}),
                   ("set_visibility", {"layer": "Blocks", "visible": False}), ("save_copy", {"path": str(work / "copy.qgz")})):
    assert (res := call_tool(port, srv.token, name, args))["ok"], res
assert srv.last_changes() == ["Hide layer 'Blocks'", "Remove layer 'Scratch'", "Rename layer 'Squares' to 'Blocks'"], srv.last_changes()
res = undo()
assert res["ok"] and res["text"].startswith("Taken back: Hide layer 'Blocks'. 2 earlier changes") and not project.mapLayersByName("Scratch"), res
assert project.layerTreeRoot().findLayer(project.mapLayersByName("Blocks")[0]).itemVisibilityChecked()
assert srv.describe_undo({"steps": 2}) == "Undo: Remove layer 'Scratch'; Rename layer 'Squares' to 'Blocks'"
res = undo(steps=5)
back = project.mapLayersByName("Scratch")
assert res["ok"] and project.mapLayersByName("Squares") and [f["n"] for f in back[0].getFeatures()] == [7], res
assert Path(project.fileName()) == saved_path and not srv.last_changes()
# edits the person has not saved yet are never thrown away
assert call_tool(port, srv.token, "rename_layer", {"layer": "Squares", "name": "Blocks"})["ok"]
back[0].startEditing()
back[0].changeAttributeValue(next(back[0].getFeatures()).id(), 0, 8)
assert not (res := undo())["ok"] and "'Scratch' has edits that are not saved" in res["text"], res
back[0].commitChanges()
assert undo()["ok"] and project.mapLayersByName("Squares")
# another project: its changes are not this one's
assert call_tool(port, srv.token, "rename_layer", {"layer": "Squares", "name": "Blocks"})["ok"] and srv.last_changes()
assert undo()["ok"]
srv._done.append((backup.list_backups(project, backup_dir)[0], "x"))
srv._forget_changes()
assert not srv.last_changes()
project.removeMapLayer(project.mapLayersByName("Scratch")[0].id())
del back

# No backup, no change
real_backup, backup.create_backup = backup.create_backup, lambda *a, **k: None
res = call_tool(port, srv.token, "remove_layer", {"layer": "Squares"})
assert not res["ok"] and "Nothing was changed" in res["text"] and project.mapLayersByName("Squares"), res
backup.create_backup = real_backup

# The copy being restored survives the clean-up of old copies
oldest = backup.list_backups(project, backup_dir)[-1]
for _ in range(backup.MAX_BACKUPS + 1):
    assert backup.create_backup(project, "restore", backup_dir, keep=oldest)
assert oldest.is_file() and len(backup.list_backups(project, backup_dir)) == backup.MAX_BACKUPS + 1

# open_project
res = call_tool(port, srv.token, "open_project", {"path": str(other_proj_path)})
assert res["ok"] and Path(project.fileName()) == other_proj_path and project.mapLayersByName("Squares"), res

# --- 8. Dock widget smoke test & clean shutdown ---------------------------

dock = plugin.GeoduetDock(iface=None)
assert dock.status_label.text().startswith("Off.") and dock.toggle_btn.text() == plugin.TURN_ON
assert not dock.auto_approve_box.isChecked()
assert dock.approval_label.textFormat() == Qt.TextFormat.PlainText
dock.shutdown()
dock.deleteLater()

# Stop server and verify discovery file removal
srv.stop()
assert not discovery.exists(), "stop() should remove discovery file when it owns the token"

# Cleanup before QGIS exit
QgsApplication.taskManager().cancelAll()
app.processEvents()
del rendered, restored, label_item, map_item, layout, grp, squares, squares_mem, points, dock, srv, idle_srv
project.clear()
app.processEvents()
app.exitQgis()
print("all plugin tests passed in QGIS", Qgis.version(), flush=True)
