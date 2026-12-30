"""The ask bar runs plans with the plugin's tools, one Undo takes a whole plan back, and answers are sentences.
Run inside QGIS: python3 -B tests/test_ask.py"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp()

from qgis.core import QgsApplication, QgsFeature, QgsGeometry, QgsProject, QgsRenderContext, QgsVectorLayer  # noqa: E402
from qgis.PyQt.QtGui import QColor  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication, QPushButton, QScrollArea, QVBoxLayout, QWidget  # noqa: E402

app = QgsApplication([], True)
app.initQgis()
sys.path.append(str(Path(QgsApplication.pkgDataPath()) / "python" / "plugins"))
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

from geoduet_qgis import ask, facts  # noqa: E402
from geoduet_qgis.server import GeoduetServer  # noqa: E402

bad = 0
P = QgsProject.instance()


def check(name: str, ok, more="") -> None:
    global bad
    bad += not ok
    if not ok:
        print("FAILED", name, more)


def wait(ready, seconds=20) -> bool:
    until = time.monotonic() + seconds
    while not ready() and time.monotonic() < until:
        app.processEvents()
        time.sleep(0.01)
    return bool(ready())


def layer(name: str, kind: str, rows: list, fields: str, crs="EPSG:28992") -> QgsVectorLayer:
    made = QgsVectorLayer(f"{kind}?crs={crs}&{fields}", name, "memory")
    for shape, *values in rows:
        feature = QgsFeature(made.fields())
        feature.setGeometry(QgsGeometry.fromWkt(shape))
        feature.setAttributes(values)
        made.dataProvider().addFeature(feature)
    made.updateExtents()
    P.addMapLayer(made)
    return made


def square(x, y, s):
    return f"Polygon(({x} {y},{x + s} {y},{x + s} {y + s},{x} {y + s},{x} {y}))"


houses = layer("Buildings", "Polygon", [(square(121000 + i * 30, 487000, 20), 1600 + i * 10, 5.5 + i, "home" if i % 2 else "shop") for i in range(40)],
               "field=year:integer&field=height:double&field=use:string")
canals = layer("Canals", "LineString", [("LineString(121000 486990, 121300 486990)", "Singel")], "field=name:string")

# --- facts
seen = facts.collect()
by = {v["name"]: v for v in seen["layers"]}
check("facts: layers", set(by) == {"Buildings", "Canals"}, list(by))
year = next(f for f in by["Buildings"]["fields"] if f["name"] == "year")
check("facts: a field", (year["type"], year["distinct"], year["min"], year["max"], year["empty"]) == ("whole", 40, 1600, 1990, 0), year)
check("facts: values", next(f for f in by["Buildings"]["fields"] if f["name"] == "use")["values"] == ["shop", "home"], by["Buildings"]["fields"])
check("facts: units and shapes", by["Buildings"]["unit_m"] == 1.0 and by["Buildings"]["broken_shapes"] == 0 and by["Buildings"]["geometry"] == "polygon")
check("facts: a projection in metres", seen["metric_crs"] in ("EPSG:28992", "EPSG:32631"), seen["metric_crs"])
json.dumps(seen)

# --- plans
server = GeoduetServer()
runner = ask.Runner(server)
ends: list = []
runner.finished.connect(lambda ok, text: ends.append((ok, text)))


def run(say: str, *steps) -> tuple[bool, str]:
    ends.clear()
    runner.run({"status": "plan", "say": say, "steps": list(steps)})
    check(f"{say}: it ends", wait(lambda: ends))
    return ends[-1] if ends else (False, "")


ok, text = run("Count", {"tool": "field_stats", "args": {"layer": houses.id(), "field": "", "expression": '"year" < 1700'},
                         "answer": "{count} buildings are older than 1700"})
check("an answer is a sentence", ok and text == "10 buildings are older than 1700.", text)
ok, text = run("Area", {"tool": "field_stats", "args": {"layer": houses.id(), "field": "$area"}, "answer": "Buildings cover {sum} {unit}"})
check("areas in sizes people read", ok and text == "Buildings cover 1.60 ha." or text == "Buildings cover 1.6 ha.", text)
ok, text = run("Per use", {"tool": "field_stats", "args": {"layer": houses.id(), "field": "", "group": "use"}})
check("groups as lines", ok and "home: 20" in text and "shop: 20" in text, text)

ok, text = run("Near and coloured",
               {"tool": "run_algorithm", "name": "Buildings within 15 m of Canals", "args": {"id": "native:extractwithindistance", "parameters": {
                   "INPUT": houses.id(), "REFERENCE": canals.id(), "DISTANCE": 15, "OUTPUT": "TEMPORARY_OUTPUT"}}},
               {"tool": "style_categories", "args": {"layer": "$1", "field": "use"}},
               {"tool": "field_stats", "args": {"layer": "$1", "field": ""}, "answer": "{count} are close"})
near = P.mapLayersByName("Buildings within 15 m of Canals")
check("a new layer with the name of the wish", ok and len(near) == 1 and near[0].renderer().type() == "categorizedSymbol", text)
check("the answer names the layer", "New layer “Buildings within 15 m of Canals”: 11 features." in text and "11 are close" in text, text)
for v in P.mapLayers().values():                                    # blue and dark green on a dark page: something warm stands out
    if v.name() in ("Buildings", "Canals"):
        v.renderer().symbols(QgsRenderContext())[0].setColor(QColor("#1f6feb" if v.name() == "Canals" else "#0b3d2e"))
check("a new layer stands out", ask.standing_out(near[0]) in ("#ff4d2e", "#ffd21f", "#e5007d"), ask.standing_out(near[0]))
check("one thing to take back", server.last_changes() == ["Near and coloured"], server.last_changes())
gone = server.undo(1)
check("one undo takes the whole plan back", gone["ok"] and not P.mapLayersByName("Buildings within 15 m of Canals"), gone)

houses = P.mapLayersByName("Buildings")[0]
ok, text = run("In between", {"tool": "run_algorithm", "args": {"id": "native:reprojectlayer", "parameters": {
    "INPUT": houses.id(), "TARGET_CRS": "EPSG:32631", "OUTPUT": "TEMPORARY_OUTPUT"}}},
    {"tool": "run_algorithm", "name": "Around the buildings", "args": {"id": "native:buffer", "parameters": {
        "INPUT": "$1", "DISTANCE": 5, "SEGMENTS": 8, "DISSOLVE": True, "OUTPUT": "TEMPORARY_OUTPUT"}}})
check("a layer in between isn't shown", ok and len(P.mapLayers()) == 3 and P.mapLayersByName("Around the buildings"), (text, [v.name() for v in P.mapLayers().values()]))
server.undo(1)

houses = P.mapLayersByName("Buildings")[0]
ok, text = run("Half", {"tool": "set_filter", "args": {"layer": houses.id(), "expression": '"year" > 1800'}},
               {"tool": "style_ranges", "args": {"layer": houses.id(), "field": "nothing"}})
check("a failing step says what is done", not ok and "Undo takes them back" in text and server.last_changes() == ["Half"], text)
server.undo(1)
check("and that can be taken back", P.mapLayersByName("Buildings")[0].subsetString() == "")
ok, text = run("Not allowed", {"tool": "open_project", "args": {"path": "/etc/passwd"}})
check("only tools for wishes", not ok and "not one of the tools" in text, text)
ok, text = run("Too early", {"tool": "zoom_to", "args": {"layer": "$3"}})
check("a layer that no step made", not ok, text)
ok, text = run("Tallest", {"tool": "zoom_to", "args": {"layer": P.mapLayersByName("Buildings")[0].id(), "expression": '"height" = maximum("height")'}})
view = P.viewSettings().defaultViewExtent()
check("zoom to the tallest", ok and view.contains(QgsGeometry.fromWkt("Point(122180 487010)").asPoint()) and view.width() < 200, (text, view.toString()))
ok, text = run("Nothing there", {"tool": "zoom_to", "args": {"layer": P.mapLayersByName("Buildings")[0].id(), "expression": '"height" > 999'}})
check("zoom to nothing says so", not ok and "Nothing on" in text, text)
ok, text = run("Whole map", {"tool": "zoom_to", "args": {}})
view = P.viewSettings().defaultViewExtent()
check("zoom to the whole map", ok and all(view.contains(v.extent()) for v in P.mapLayers().values() if v.providerType() != "wms"), (text, view.toString()))
for kind, (driver, _) in ask.FORMATS.items():
    path = Path(tempfile.mkdtemp()) / f"out é.{kind}"
    saved = ask.save_layer(P.mapLayersByName("Buildings")[0], path, driver)
    back = QgsVectorLayer(str(path), "back", "ogr")
    check(f"saved as {kind}", saved["ok"] and back.isValid() and back.featureCount() == 40, (saved, back.isValid(), back.featureCount()))
check("sentence: no numbers", ask.sentence("Highest: {max}", {"count": 0}) == "Highest: no number")
check("sentence: big", ask.sentence("{count} of {sum} {unit}", {"count": 28491, "sum": 2_345_678.0, "unit": "square meters"}) == "28,491 of 2.35 km²",
      ask.sentence("{count} of {sum} {unit}", {"count": 28491, "sum": 2_345_678.0, "unit": "square meters"}))

# --- the helper: a small stand-in for the app
fake = Path(tempfile.mkdtemp()) / "app.py"
fake.write_text("""import json, sys
for line in sys.stdin:
    q = json.loads(line)
    if q["do"] == "crash": sys.exit(3)
    if q["do"] == "understand" and q["text"] == "zoom":
        out = {"status": "plan", "say": "Zoom", "steps": [{"tool": "zoom_to", "args": {"layer": LAYER}}]}
    elif q["do"] == "understand" and q["text"] == "zoo": out = {"status": "lost", "say": "I didn't understand “zoo”."}
    elif q["do"] == "understand": out = {"status": "ask", "say": "Which one?", "choices": [{"text": "zoom", "say": "Zoom to it"}]}
    elif q["do"] == "complete": out = [{"text": "zoom", "say": "Zoom"}]
    elif q["do"] == "checks": out = [{"id": "a", "kind": "fix", "title": "T & t", "why": "W", "weight": 9,
                                      "plan": {"status": "plan", "say": "Zoom", "steps": [{"tool": "zoom_to", "args": {"layer": LAYER}}]}}]
    else: out = True
    print(json.dumps({"id": q["id"], "result": out}), flush=True)
""".replace("LAYER", json.dumps(P.mapLayersByName("Buildings")[0].id())))
helper = ask.Helper(lambda: [sys.executable if "python" in sys.executable else "/usr/bin/python3", str(fake)])
got: list = []
helper.ask("understand", lambda r, e: got.append((r, e)), text="zoom")
check("the helper answers", wait(lambda: got) and got[0][0]["say"] == "Zoom", got)
got.clear()
helper.ask("crash", lambda r, e: got.append((r, e)))
check("a crash is told", wait(lambda: got) and "stopped" in got[0][1], got)
got.clear()
helper.ask("understand", lambda r, e: got.append((r, e)), text="zoom")
check("and it starts again", wait(lambda: got) and got[0][0], got)

bar = ask.AskBar(server, helper=helper)
bar.resize(360, 500)
bar.show()
check("suggestions appear", wait(lambda: bar._tips.count() == 1), bar._found)
bar.wish("something", run=False)
check("choices as buttons", wait(lambda: bar._choices.count() == 1) and bar.label.text() == "Which one?" and not bar.go.isEnabled())
bar._choices.itemAt(0).widget().click()
check("a choice fills the line and waits", wait(lambda: bar.go.isEnabled()) and bar.edit.text() == "zoom" and bar.label.text() == "Zoom")
bar.go.click()
check("the button does it", wait(lambda: bar.label.text() == "Done.") and bar.edit.text() == "", bar.label.text())

# many buttons below, as in the panel: the panel must not jump down to them while a wish runs
area, page = QScrollArea(), QWidget()
column = QVBoxLayout(page)
column.addWidget(bar)
for n in range(40):
    column.addWidget(QPushButton(f"below {n}", page))
area.setWidgetResizable(True)
area.setWidget(page)
area.resize(380, 300)
area.show()
QApplication.setActiveWindow(area)
for how in ("enter", "button", "suggestion", "choice"):
    wait(lambda: bar._tips.count() == 1)
    area.verticalScrollBar().setValue(0)
    bar.label.setText("")
    if how == "enter":
        bar.edit.setFocus()
        bar.edit.setText("zoom")
        bar._on_enter()
    elif how == "button":
        bar.wish("zoom", run=False)
        wait(lambda: bar.go.isEnabled())
        bar.go.setFocus()
        bar.go.click()
    elif how == "suggestion":
        wait(lambda: bar.tips.isVisible())
        button = bar._tips.itemAt(0).widget().findChild(QPushButton)
        button.setFocus()
        button.click()
    else:
        bar.wish("something", run=False)
        wait(lambda: bar._choices.count() == 1)
        bar._choices.itemAt(0).widget().setFocus()
        bar._choices.itemAt(0).widget().click()
        wait(lambda: bar.go.isEnabled())
        bar._on_enter()
    done = wait(lambda: bar.label.text() == "Done.")
    check(f"the panel stays where it is ({how})", done and area.verticalScrollBar().value() == 0 and QApplication.focusWidget() is bar.edit,
          (bar.label.text(), area.verticalScrollBar().value(), QApplication.focusWidget()))

# a word that is only half typed is no reason to complain
def typed(text: str) -> None:
    bar.edit.setText(text)
    bar.edit.textEdited.emit(text)


bar.edit.setFocus()
typed("zoo")
check("half a word: it waits", wait(bar._doubt.isActive) and bar.label.text() == "" and not bar.go.isEnabled(), bar.label.text())
typed("zoom")
check("the whole word", wait(lambda: bar.label.text() == "Zoom") and not bar._doubt.isActive(), bar.label.text())
typed("zoo")
check("after a pause it says so", wait(lambda: "didn't understand" in bar.label.text(), 5) and not bar._doubt.isActive(), bar.label.text())
typed("")
wait(lambda: bar.label.text() == "")
typed("zoo")
bar._on_enter()
check("with Enter it says so at once", wait(lambda: "didn't understand" in bar.label.text(), .8), bar.label.text())
typed("")
check("an empty line is quiet", wait(lambda: bar.label.text() == ""), bar.label.text())

bar._dismiss(bar._found[0])
bar._refresh_checks()
app.processEvents()
time.sleep(0.3)
app.processEvents()
check("a dismissed suggestion stays away", not bar._found, bar._found)
missing = ask.Helper(lambda: (_ for _ in ()).throw(ask.native.AppError("no app")))
got.clear()
missing.ask("understand", lambda r, e: got.append((r, e)))
check("without the app there is a message", wait(lambda: got) and got[0][1] == "no app", got)
bar.shutdown()
print("ask: all ok" if not bad else f"ask: {bad} failed")
sys.stdout.flush()
os._exit(1 if bad else 0)
