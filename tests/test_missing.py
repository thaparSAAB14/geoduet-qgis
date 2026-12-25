"""The window for missing data finds a moved folder, repairs the layers and can be undone.
Run inside QGIS: python3 -B tests/test_missing.py"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HOME"] = tempfile.mkdtemp()

from qgis.core import QgsApplication, QgsFeature, QgsGeometry, QgsProject, QgsVectorFileWriter, QgsVectorLayer  # noqa: E402
from qgis.PyQt.QtGui import QColor  # noqa: E402

app = QgsApplication([], True)
app.initQgis()
from geoduet_qgis import missing  # noqa: E402
from geoduet_qgis.server import GeoduetServer  # noqa: E402

work = Path(tempfile.mkdtemp()) / "job"
(work / "data").mkdir(parents=True)
P = QgsProject.instance()


def wait(ready, seconds=30):
    until = time.monotonic() + seconds
    while not ready() and time.monotonic() < until:
        app.processEvents()
        time.sleep(0.01)
    return ready()


for name in ("roads", "parks", "stops"):
    made = QgsVectorLayer("Point?crs=EPSG:28992&field=name:string(20)", name, "memory")
    f = QgsFeature(made.fields())
    f.setGeometry(QgsGeometry.fromWkt("Point(121000 487000)"))
    f.setAttributes([name])
    made.dataProvider().addFeature(f)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "ESRI Shapefile"
    QgsVectorFileWriter.writeAsVectorFormatV3(made, str(work / "data" / f"{name}.shp"), P.transformContext(), options)
    layer = QgsVectorLayer(str(work / "data" / f"{name}.shp"), name.title(), "ogr")
    layer.renderer().symbol().setColor(QColor("#123456"))
    P.addMapLayer(layer)
P.write(str(work / "map.qgz"))
(work / "new place").mkdir()
shutil.move(str(work / "data"), str(work / "new place" / "data"))
for ending in ("shp", "shx", "dbf"):                      # a second file with the name of one layer: the person chooses
    (work / "copy").mkdir(exist_ok=True)
    shutil.copy(work / "new place" / "data" / f"stops.{ending}", work / "copy" / f"stops.{ending}")
P.clear()
assert P.read(str(work / "map.qgz")) and not any(v.isValid() for v in P.mapLayers().values())

server = GeoduetServer(backup_dir=Path(tempfile.mkdtemp()))
window = missing.MissingDialog(server)
window.show()
assert wait(lambda: window.table.rowCount() == 3 and window._task is None), window.note.text()
print(window.note.text())
rows = {window._rows[n]["name"]: n for n in range(3)}
checks = {name: window.table.item(n, 0).checkState().value if hasattr(window.table.item(n, 0).checkState(), "value")
          else int(window.table.item(n, 0).checkState()) for name, n in rows.items()}
assert checks["Roads"] and checks["Parks"] and not checks["Stops"], checks
assert "2 files fit" in window.table.item(rows["Stops"], 2).text(), window.table.item(rows["Stops"], 2).text()
assert window.repair_btn.text() == "Repair 2 layers" and window.repair_btn.isEnabled()
window.repair_btn.click()
assert sorted(window.fixed) == ["Parks", "Roads"], window.fixed
roads = P.mapLayersByName("Roads")[0]
assert roads.isValid() and roads.renderer().symbol().color().name() == "#123456"
assert window.table.rowCount() == 1 and "1 of 1" in window.note.text(), window.note.text()
window._on_pick(0, 0)
window.repair_btn.click()
assert window.fixed[-1] == "Stops" and all(v.isValid() for v in P.mapLayers().values()) and not window.isVisible()
assert len(server.last_changes()) == 2 and server.undo(2)["ok"]
assert not any(v.isValid() for v in P.mapLayers().values())

# A converted ArcGIS project doesn't say which geometry a layer has. QGIS then forgets the look of a repaired layer.
import re  # noqa: E402

text = (work / "map.qgs").read_text(encoding="utf-8") if P.write(str(work / "map.qgs")) else ""
bare, count = re.subn(r'(<maplayer\b[^>]*?) (?:geometry|wkbType)="[^"]*"', r"\1", text)
while count:
    bare, count = re.subn(r'(<maplayer\b[^>]*?) (?:geometry|wkbType)="[^"]*"', r"\1", bare)
assert "wkbType=" not in "".join(re.findall(r"<maplayer\b[^>]*>", bare)) and bare != text
(work / "map.qgs").write_text(bare, encoding="utf-8")
P.clear()
assert P.read(str(work / "map.qgs"))
window = missing.MissingDialog(server)
window.show()
assert wait(lambda: window.table.rowCount() == 3 and window._task is None), window.note.text()
window.repair_btn.click()
for name in ("Roads", "Parks"):
    layer = P.mapLayersByName(name)[0]
    assert layer.isValid() and layer.renderer().symbol().color().name() == "#123456", (name, layer.renderer().symbol().color().name())
window.reject()

fine = missing.MissingDialog(server)
fine.show()
fine.reject()                                             # closing while it looks must not crash
app.processEvents()
P.clear()
none = missing.MissingDialog(server)
assert "where they should be" in none.note.text() and not none.repair_btn.isEnabled()
print("missing: all ok")
sys.stdout.flush()
os._exit(0)
