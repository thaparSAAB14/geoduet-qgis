"""End-to-end tests for geoduet_qgis/finder.py inside real offscreen QGIS.

docker run --rm --network none -e QT_QPA_PLATFORM=offscreen -v "$PWD":/app:ro qgis/qgis:ltr \
    python3 -B /app/tests/test_finder.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

home = Path(tempfile.mkdtemp(prefix="geoduet_finder_home_"))
os.environ["HOME"] = str(home)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qgis.core import (  # noqa: E402
    Qgis,
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsFillSymbol,
    QgsGeometry,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsMeshLayer,
    QgsPalLayerSettings,
    QgsProject,
    QgsRasterBlock,
    QgsRasterFileWriter,
    QgsRasterLayer,
    QgsRectangle,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
    QgsVectorLayerSimpleLabeling,
)

QgsApplication.setPrefixPath("/usr", True)
app = QgsApplication([], False)
app.initQgis()

from geoduet_qgis import finder  # noqa: E402

NO_ERR = QgsVectorFileWriter.WriterError.NoError


def _pump_until(predicate, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        app.processEvents()
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for background task")
        time.sleep(0.01)
    app.processEvents()


def _mem_layer(geom: str, crs: str, fields: list[tuple[str, str]], rows: list[tuple[list, str]]) -> QgsVectorLayer:
    spec = f"{geom}?crs={crs}&" + "&".join(f"field={n}:{t}" for n, t in fields)
    lyr = QgsVectorLayer(spec, "tmp", "memory")
    assert lyr.isValid(), spec
    for attrs, wkt in rows:
        feat = QgsFeature(lyr.fields())
        feat.setAttributes(attrs)
        feat.setGeometry(QgsGeometry.fromWkt(wkt))
        lyr.dataProvider().addFeature(feat)
    return lyr


def _write_vector(lyr: QgsVectorLayer, path: Path, driver: str, layer_name: str = "") -> None:
    opt = QgsVectorFileWriter.SaveVectorOptions()
    opt.driverName = driver
    opt.fileEncoding = "UTF-8"
    if layer_name:
        opt.layerName = layer_name
    if path.exists():
        opt.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
    res = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, str(path), QgsProject.instance().transformContext(), opt)
    assert res[0] == NO_ERR, (path, driver, res)


def _write_geotiff(path: Path, crs_code: str = "EPSG:32631") -> None:
    writer = QgsRasterFileWriter(str(path))
    writer.setOutputFormat("GTiff")
    prov = writer.createOneBandRaster(
        Qgis.DataType.Byte,
        4,
        4,
        QgsRectangle(500000, 4500000, 500040, 4500040),
        QgsCoordinateReferenceSystem(crs_code),
    )
    assert prov is not None and prov.isValid(), path
    block = QgsRasterBlock(Qgis.DataType.Byte, 4, 4)
    for row in range(4):
        for col in range(4):
            block.setValue(row, col, 20 + row * 4 + col)
    prov.setEditable(True)
    assert prov.writeBlock(block, 1, 0, 0)
    prov.setEditable(False)
    del block, prov, writer


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(cur, d))]
        for fname in files:
            fpath = os.path.join(cur, fname)
            if os.path.islink(fpath):
                continue
            try:
                st = os.stat(fpath)
                snap[fpath] = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
    return snap


def _box(x: float, y: float, size: float = 50.0) -> str:
    return f"POLYGON(({x} {y},{x + size} {y},{x + size} {y + size},{x} {y + size},{x} {y}))"


# --- 1. Build datasets and a saved QGIS project ------------------------------

work = home / "workspace"
proj_dir = work / "proj"
old_dir = work / "old_data" / "Données été"
in_place = work / "in_place"
static_dir = work / "static"
for d in (proj_dir, old_dir, in_place, static_dir, home / "Documents", home / "Downloads", home / "Desktop"):
    d.mkdir(parents=True, exist_ok=True)

parks_mem = _mem_layer(
    "Polygon",
    "EPSG:32631",
    [("NAME", "string"), ("KIND", "string"), ("AREA_M", "double")],
    [
        (["Parc Nord", "public", 120.0], _box(500000, 4500000, 50)),
        (["Jardin Est", "private", 80.0], _box(500100, 4500000, 50)),
        (["Square Sud", "public", 25.0], _box(500200, 4500000, 20)),
    ],
)
routes_mem = _mem_layer(
    "LineString",
    "EPSG:32631",
    [("NAME", "string"), ("ROAD_CLS", "string")],
    [
        (["Rue A", "main"], "LINESTRING(500000 4500100,500200 4500100)"),
        (["Rue B", "local"], "LINESTRING(500000 4500150,500200 4500150)"),
    ],
)
bldg_mem = _mem_layer(
    "Polygon",
    "EPSG:32631",
    [("NAME", "string"), ("FLOORS", "integer")],
    [
        (["Halle", 3], "POLYGON((500010 4500200,500040 4500200,500040 4500230,500010 4500230,500010 4500200))"),
        (["Tour", 8], "POLYGON((500080 4500200,500110 4500200,500110 4500230,500080 4500230,500080 4500200))"),
    ],
)
gdb_roads_mem = _mem_layer(
    "LineString",
    "EPSG:32631",
    [("NAME", "string"), ("ROAD_CLS", "string")],
    [(["Avenue 1", "primary"], "LINESTRING(500000 4500300,500250 4500300)")],
)
streams_mem = _mem_layer(
    "LineString",
    "EPSG:32631",
    [("NAME", "string"), ("ORDER_N", "integer")],
    [
        (["Ruisseau 1", 1], "LINESTRING(500000 4500400,500100 4500400)"),
        (["Ruisseau 2", 3], "LINESTRING(500100 4500400,500250 4500400)"),
    ],
)
wells_mem_a = _mem_layer(
    "Point",
    "EPSG:32631",
    [("WELL_ID", "string")],
    [(["W1"], "POINT(500050 4500500)"), (["W2"], "POINT(500150 4500500)")],
)
wells_mem_b = _mem_layer(
    "Point",
    "EPSG:32631",
    [("WELL_ID", "string")],
    [
        (["W1"], "POINT(500050 4500500)"),
        (["W2"], "POINT(500150 4500500)"),
        (["W3"], "POINT(500250 4500500)"),
        (["W4"], "POINT(500350 4500500)"),
    ],
)
only_decoy_orig = _mem_layer(
    "Point",
    "EPSG:32631",
    [("NAME", "string"), ("NEEDED", "string")],
    [(["S1", "yes"], "POINT(500050 4500600)")],
)

parks_shp = old_dir / "parks.shp"
city_gpkg = old_dir / "city.gpkg"
elev_tif = old_dir / "elevation.tif"
archive_gdb = old_dir / "archive.gdb"
streams_shp = in_place / "streams.shp"
wells_old_shp = old_dir / "wells.shp"
only_decoy_old = old_dir / "only_decoy.shp"

_write_vector(parks_mem, parks_shp, "ESRI Shapefile")
_write_vector(routes_mem, city_gpkg, "GPKG", "routes")
_write_vector(bldg_mem, city_gpkg, "GPKG", "bâtiments")
_write_geotiff(elev_tif, "EPSG:32631")
_write_vector(gdb_roads_mem, archive_gdb, "OpenFileGDB", "roads")
_write_vector(streams_mem, streams_shp, "ESRI Shapefile")
_write_vector(wells_mem_a, wells_old_shp, "ESRI Shapefile")
_write_vector(only_decoy_orig, only_decoy_old, "ESRI Shapefile")

meta_csv = static_dir / "meta.csv"
meta_csv.write_text("kind,label_fr\npublic,Public\nprivate,Privé\n", encoding="utf-8")

# Build project with styles, labels, filter, alias, join, form settings, group, order, visibility
project = QgsProject.instance()
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:32631"))

meta_lyr = QgsVectorLayer(meta_csv.as_uri() + "?delimiter=,&geomType=none", "Meta Table", "delimitedtext")
parks_lyr = QgsVectorLayer(str(parks_shp), "City Parks", "ogr")
routes_lyr = QgsVectorLayer(f"{city_gpkg}|layername=routes", "Main Routes", "ogr")
bldg_lyr = QgsVectorLayer(f"{city_gpkg}|layername=bâtiments", "Buildings", "ogr")
elev_lyr = QgsRasterLayer(str(elev_tif), "Elevation DEM", "gdal")
gdb_lyr = QgsVectorLayer(f"{archive_gdb}|layername=roads", "GDB Roads", "ogr")
streams_lyr = QgsVectorLayer(str(streams_shp), "Streams", "ogr")
wells_lyr = QgsVectorLayer(str(wells_old_shp), "Wells", "ogr")
only_decoy_lyr = QgsVectorLayer(str(only_decoy_old), "Stations", "ogr")

for lyr in (meta_lyr, parks_lyr, routes_lyr, bldg_lyr, elev_lyr, gdb_lyr, streams_lyr, wells_lyr, only_decoy_lyr):
    assert lyr.isValid(), lyr.name()

# Rich settings on parks_lyr (style, labels, filter, alias, join, form settings)
parks_lyr.setRenderer(
    QgsCategorizedSymbolRenderer(
        "KIND",
        [
            QgsRendererCategory("public", QgsFillSymbol.createSimple({"color": "#228833"}), "Public"),
            QgsRendererCategory("private", QgsFillSymbol.createSimple({"color": "#cc6633"}), "Private"),
        ],
    )
)
pal = QgsPalLayerSettings()
pal.fieldName = "NAME"
pal.isExpression = False
parks_lyr.setLabeling(QgsVectorLayerSimpleLabeling(pal))
parks_lyr.setLabelsEnabled(True)
assert parks_lyr.setSubsetString('"AREA_M" >= 50')
assert parks_lyr.featureCount() == 2
parks_lyr.setFieldAlias(parks_lyr.fields().indexOf("AREA_M"), "Area (sq m)")
form_cfg = parks_lyr.editFormConfig()
name_idx = parks_lyr.fields().indexOf("NAME")
form_cfg.setReadOnly(name_idx, True)
form_cfg.setLabelOnTop(name_idx, True)
parks_lyr.setEditFormConfig(form_cfg)

# Style, filter & alias on streams_lyr (will migrate from .shp to .gpkg in same folder)
streams_lyr.setRenderer(
    QgsSingleSymbolRenderer(QgsLineSymbol.createSimple({"line_color": "#0055aa", "line_width": "0.8"}))
)
assert streams_lyr.setSubsetString('"ORDER_N" >= 2')
streams_lyr.setFieldAlias(streams_lyr.fields().indexOf("ORDER_N"), "Stream order")

# Style on only_decoy_lyr requiring field "NEEDED"
only_decoy_lyr.setRenderer(
    QgsCategorizedSymbolRenderer(
        "NEEDED",
        [QgsRendererCategory("yes", QgsMarkerSymbol.createSimple({"color": "#ff0000"}), "Yes")],
    )
)

# Add layers to project with explicit group, order, and visibility
project.addMapLayer(meta_lyr)
join = QgsVectorLayerJoinInfo()
join.setJoinLayer(meta_lyr)
join.setJoinFieldName("kind")
join.setTargetFieldName("KIND")
join.setUsingMemoryCache(True)
parks_lyr.addJoin(join)

root = project.layerTreeRoot()
city_grp = root.addGroup("City")
for lyr in (parks_lyr, routes_lyr):
    project.addMapLayer(lyr, False)
    city_grp.addLayer(lyr)
city_grp.findLayer(routes_lyr.id()).setItemVisibilityChecked(False)

for lyr in (bldg_lyr, elev_lyr, gdb_lyr, streams_lyr, wells_lyr, only_decoy_lyr):
    project.addMapLayer(lyr)

# Unreadable (non-file) broken layers, a valid memory layer, and an invalid mesh file layer
db_lyr = QgsVectorLayer("dbname='x' host=127.0.0.1 port=1 user='u' table=\"t\" (geom)", "PostGIS DB", "postgres")
wms_lyr = QgsRasterLayer("url=invalid://", "Web Map", "wms")
virt_lyr = QgsVectorLayer("?query=SELECT * FROM missing_table", "Broken Virtual", "virtual")
scratch_lyr = QgsVectorLayer("Point?crs=EPSG:32631", "Valid Scratch", "memory")
mesh_lyr = QgsMeshLayer(str(old_dir / "flow.2dm"), "Flow Mesh", "mdal")
assert scratch_lyr.isValid()
project.addMapLayer(scratch_lyr)
for lyr in (db_lyr, wms_lyr, virt_lyr, mesh_lyr):
    assert not lyr.isValid(), lyr.name()
    project.addMapLayer(lyr)

proj_file = proj_dir / "study.qgz"
assert project.write(str(proj_file))

# Remember ids and tree layout before closing
expected_ids = {
    "parks": parks_lyr.id(),
    "routes": routes_lyr.id(),
    "bldg": bldg_lyr.id(),
    "elev": elev_lyr.id(),
    "gdb": gdb_lyr.id(),
    "streams": streams_lyr.id(),
    "wells": wells_lyr.id(),
    "only_decoy": only_decoy_lyr.id(),
    "mesh": mesh_lyr.id(),
    "meta": meta_lyr.id(),
    "scratch": scratch_lyr.id(),
}
del meta_lyr, parks_lyr, routes_lyr, bldg_lyr, elev_lyr, gdb_lyr, streams_lyr, wells_lyr
del only_decoy_lyr, db_lyr, wms_lyr, virt_lyr, scratch_lyr, mesh_lyr, city_grp, root
project.clear()

# --- 2. Move/rename data, create decoys, twins, symlink loop, locked dir -----

# Convert streams.shp -> streams.gpkg in the same folder, remove old shapefile
streams_gpkg = in_place / "streams.gpkg"
_write_vector(streams_mem, streams_gpkg, "GPKG", "streams")
for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
    (in_place / f"streams{ext}").unlink(missing_ok=True)

# Move old_data -> moved_data/Données été (keeping accented subfolder name, renaming parent)
moved_dir = work / "moved_data" / "Données été"
moved_dir.parent.mkdir(parents=True, exist_ok=True)
shutil.move(str(old_dir), str(moved_dir))
shutil.rmtree(work / "old_data")

# Remove wells & only_decoy from moved_dir so we control their exact candidates
for stem in ("wells", "only_decoy"):
    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        (moved_dir / f"{stem}{ext}").unlink(missing_ok=True)

# Decoys with same names but different fields (and wrong geometry / wrong CRS probes)
decoy_dir = work / "decoys"
decoy_dir.mkdir()
decoy_parks = _mem_layer(
    "Polygon",
    "EPSG:32631",
    [("WRONG_A", "string"), ("WRONG_B", "double")],
    [(["x", 1.0], "POLYGON((500000 4500000,500010 4500000,500010 4500010,500000 4500010,500000 4500000))")],
)
_write_vector(decoy_parks, decoy_dir / "parks.shp", "ESRI Shapefile")

decoy_only = _mem_layer(
    "Point",
    "EPSG:32631",
    [("NAME", "string"), ("OTHER", "string")],
    [(["S1", "nope"], "POINT(500050 4500600)")],
)
_write_vector(decoy_only, decoy_dir / "only_decoy.shp", "ESRI Shapefile")

wrong_geom_shp = decoy_dir / "wrong_geom.shp"
_write_vector(
    _mem_layer("Point", "EPSG:32631", [("NAME", "string"), ("KIND", "string"), ("AREA_M", "double")],
               [(["P", "public", 99.0], "POINT(500000 4500000)")]),
    wrong_geom_shp,
    "ESRI Shapefile",
)
wrong_crs_shp = decoy_dir / "wrong_crs.shp"
_write_vector(
    _mem_layer("Polygon", "EPSG:4326", [("NAME", "string"), ("KIND", "string"), ("AREA_M", "double")],
               [(["P", "public", 99.0], "POLYGON((2 40,2.1 40,2.1 40.1,2 40.1,2 40))")]),
    wrong_crs_shp,
    "ESRI Shapefile",
)

# Two files with the same name and different content (both valid -> never guessed!)
twins_a = work / "twins" / "copy_a"
twins_b = work / "twins" / "copy_b"
twins_a.mkdir(parents=True)
twins_b.mkdir(parents=True)
_write_vector(wells_mem_a, twins_a / "wells.shp", "ESRI Shapefile")
_write_vector(wells_mem_b, twins_b / "wells.shp", "ESRI Shapefile")

# Incomplete shapefile (missing .shx and .dbf) + hidden/system folders that must be skipped
orphan_dir = work / "orphan"
orphan_dir.mkdir()
shutil.copy2(moved_dir / "parks.shp", orphan_dir / "parks.shp")

for ignored in (work / ".git", work / "node_modules"):
    ignored.mkdir()
    _write_vector(parks_mem, ignored / "parks.shp", "ESRI Shapefile")

# Symlink circles (direct self-loop and two-hop loop)
os.symlink(str(work), str(moved_dir / "loop_back"))
cyc_a, cyc_b = work / "cyc_a", work / "cyc_b"
cyc_a.mkdir()
cyc_b.mkdir()
os.symlink(str(cyc_b), str(cyc_a / "to_b"))
os.symlink(str(cyc_a), str(cyc_b / "to_a"))

# Folder without permission
locked_dir = work / "locked"
locked_dir.mkdir()
(locked_dir / "parks.shp").write_bytes(b"")
os.chmod(locked_dir, 0o000)

# Snapshot disk state so we can verify finder never modifies anything on disk
disk_before = _snapshot_tree(work)

try:
    # --- 3. Reopen the project and test broken() & unreadable() --------------
    assert project.read(str(proj_file))

    bad_files = finder.broken(project)
    bad_by_id = {b["id"]: b for b in bad_files}
    for key in ("parks", "routes", "bldg", "elev", "gdb", "streams", "wells", "only_decoy", "mesh"):
        assert expected_ids[key] in bad_by_id, (key, list(bad_by_id))
    assert expected_ids["meta"] not in bad_by_id, "valid working layer must not be in broken()"
    assert expected_ids["scratch"] not in bad_by_id, "memory layer must not be in broken()"
    assert bad_by_id[expected_ids["routes"]]["inside"] == "routes"
    assert bad_by_id[expected_ids["bldg"]]["inside"] == "bâtiments"
    assert bad_by_id[expected_ids["gdb"]]["inside"] == "roads"
    assert '"AREA_M" >= 50' in bad_by_id[expected_ids["parks"]]["options"]

    unr = finder.unreadable(project)
    unr_names = {u["name"]: u for u in unr}
    assert set(unr_names) == {"PostGIS DB", "Web Map", "Broken Virtual"}, unr_names
    assert "Database" in unr_names["PostGIS DB"]["why"]
    assert "Online" in unr_names["Web Map"]["why"]
    assert "Virtual" in unr_names["Broken Virtual"]["why"]
    assert all("!" not in u["why"] for u in unr)

    # --- 4. Test start_folders() ---------------------------------------------
    near = finder.start_folders(project, everywhere=False)
    near_real = [os.path.realpath(p) for p in near]
    assert os.path.realpath(str(proj_dir)) == near_real[0], near
    assert os.path.realpath(str(work)) in near_real, near
    assert os.path.realpath(str(static_dir)) in near_real, near
    assert os.path.realpath(str(in_place)) in near_real, near
    assert os.path.realpath(str(home / "Documents")) not in near_real, near

    wide = finder.start_folders(project, everywhere=True)
    wide_real = [os.path.realpath(p) for p in wide]
    for extra in ("Documents", "Downloads", "Desktop"):
        assert os.path.realpath(str(home / extra)) in wide_real, (extra, wide)

    # --- 5. Test Search(QgsTask) in the background ---------------------------
    progress_seen: list[float] = []
    done_tasks: list[finder.Search] = []
    task = finder.Search(bad_files, near, limit_s=30, max_files=50_000, on_done=done_tasks.append)
    task.progressChanged.connect(progress_seen.append)
    QgsApplication.taskManager().addTask(task)
    _pump_until(lambda: bool(done_tasks))

    assert not task.error, task.error
    assert not task.timed_out and not task.limit_hit and not task.stopped_why
    assert progress_seen, progress_seen          # the task itself is gone now: QGIS deletes finished tasks
    assert _snapshot_tree(work) == disk_before, "Search must never touch any file on disk"
    found_pairs = {(os.path.realpath(f["file"]), f["inside"]) for f in task.found}

    assert (os.path.realpath(str(moved_dir / "parks.shp")), "") in found_pairs
    assert (os.path.realpath(str(moved_dir / "city.gpkg")), "routes") in found_pairs
    assert (os.path.realpath(str(moved_dir / "city.gpkg")), "bâtiments") in found_pairs
    assert (os.path.realpath(str(moved_dir / "elevation.tif")), "") in found_pairs
    assert (os.path.realpath(str(moved_dir / "archive.gdb")), "roads") in found_pairs
    assert (os.path.realpath(str(streams_gpkg)), "streams") in found_pairs
    assert (os.path.realpath(str(twins_a / "wells.shp")), "") in found_pairs
    assert (os.path.realpath(str(twins_b / "wells.shp")), "") in found_pairs
    # Skipped: orphan .shp without .shx/.dbf, .git, node_modules
    assert all("orphan" not in f["file"] for f in task.found), task.found
    assert all(".git" not in f["file"] and "node_modules" not in f["file"] for f in task.found), task.found
    if os.geteuid() != 0:
        assert task.skipped_folders >= 1

    # Also verify PermissionError handling explicitly when running as root in Docker
    real_scandir = os.scandir

    def _deny_locked(path):
        if os.path.realpath(str(path)) == os.path.realpath(str(locked_dir)):
            raise PermissionError("Permission denied")
        return real_scandir(path)

    os.scandir = _deny_locked
    try:
        perm_task = finder.Search(bad_files, [str(work)], limit_s=15)
        assert perm_task.run()
        assert perm_task.skipped_folders >= 1
    finally:
        os.scandir = real_scandir

    # --- 6. Test match() & neighbour coherence -------------------------------
    matched = finder.match(bad_files, task.found, project=project)
    by_id = {m["id"]: m for m in matched}

    # Unique moved layers with high score + check ok -> sure=True
    for key in ("routes", "bldg", "elev", "gdb", "streams"):
        cands = by_id[expected_ids[key]]["candidates"]
        assert len(cands) == 1 and cands[0]["ok"] is True and cands[0]["sure"] is True, (key, cands)

    # Shapefile -> GeoPackage in same folder mentions other file type
    streams_cand = by_id[expected_ids["streams"]]["candidates"][0]
    assert "other file type" in streams_cand["why"] and "same folder" in streams_cand["why"], streams_cand

    # Parks has real file + decoy: real file ranked first, decoy marked ok=False, neither auto-sure
    parks_cands = by_id[expected_ids["parks"]]["candidates"]
    assert len(parks_cands) == 2, parks_cands
    assert os.path.realpath(parks_cands[0]["file"]) == os.path.realpath(str(moved_dir / "parks.shp"))
    assert parks_cands[0]["ok"] is True
    assert os.path.realpath(parks_cands[1]["file"]) == os.path.realpath(str(decoy_dir / "parks.shp"))
    assert parks_cands[1]["ok"] is False and "missing needed" in parks_cands[1]["check"].lower()
    assert not any(c["sure"] for c in parks_cands)

    # Only-decoy layer: single candidate, check fails -> NEVER sure!
    only_cands = by_id[expected_ids["only_decoy"]]["candidates"]
    assert len(only_cands) == 1 and only_cands[0]["ok"] is False and only_cands[0]["sure"] is False, only_cands
    assert "NEEDED" in only_cands[0]["check"], only_cands

    # Two files with same name and different content -> both listed, neither sure
    wells_cands = by_id[expected_ids["wells"]]["candidates"]
    assert len(wells_cands) == 2, wells_cands
    assert all(c["ok"] is True and c["sure"] is False for c in wells_cands), wells_cands

    # Neighbour coherence: moved folder with sibling layers beats isolated matching folder name
    synth_wanted = [
        {"id": "w1", "name": "A", "file": "/old/alpha/roads.shp", "inside": "", "options": ""},
        {"id": "w2", "name": "B", "file": "/old/alpha/rivers.shp", "inside": "", "options": ""},
    ]
    synth_found = [
        {"file": "/stray/alpha/roads.shp", "inside": ""},
        {"file": "/moved/renamed/roads.shp", "inside": ""},
        {"file": "/moved/renamed/rivers.shp", "inside": ""},
    ]
    synth_res = finder.match(synth_wanted, synth_found, project=project)
    assert synth_res[0]["candidates"][0]["file"] == "/moved/renamed/roads.shp", synth_res[0]
    assert synth_res[0]["candidates"][0]["score"] > synth_res[0]["candidates"][1]["score"], synth_res[0]

    # --- 7. Test check() directly (geometry, fields, CRS, valid) -------------
    c_ok = finder.check(expected_ids["parks"], {"file": str(moved_dir / "parks.shp"), "inside": ""}, project)
    assert c_ok["ok"] is True, c_ok

    c_fields = finder.check(expected_ids["parks"], {"file": str(decoy_dir / "parks.shp"), "inside": ""}, project)
    assert c_fields["ok"] is False and "KIND" in c_fields["why"] and "AREA_M" in c_fields["why"], c_fields

    c_geom = finder.check(expected_ids["parks"], {"file": str(wrong_geom_shp), "inside": ""}, project)
    assert c_geom["ok"] is False and "geometry" in c_geom["why"].lower(), c_geom

    c_crs = finder.check(expected_ids["parks"], {"file": str(wrong_crs_shp), "inside": ""}, project)
    assert c_crs["ok"] is False and "coordinate system" in c_crs["why"].lower(), c_crs

    # --- 8. Test repair() preserves everything, then test undo() -------------
    choices = {
        expected_ids["parks"]: parks_cands[0],
        expected_ids["routes"]: by_id[expected_ids["routes"]]["candidates"][0],
        expected_ids["bldg"]: by_id[expected_ids["bldg"]]["candidates"][0],
        expected_ids["elev"]: by_id[expected_ids["elev"]]["candidates"][0],
        expected_ids["gdb"]: by_id[expected_ids["gdb"]]["candidates"][0],
        expected_ids["streams"]: streams_cand,
        expected_ids["wells"]: wells_cands[0],
        expected_ids["mesh"]: {"file": str(work / "nonexistent.2dm"), "inside": ""},
    }
    res = finder.repair(choices, project=project)
    assert len(res["fixed"]) == 7, res
    assert len(res["failed"]) == 1 and res["failed"][0]["name"] == "Flow Mesh", res

    # Verify repaired parks layer kept style, labels, filter, alias, join, form settings, name, group, order, visibility
    p_lyr = project.mapLayer(expected_ids["parks"])
    assert p_lyr.isValid() and p_lyr.name() == "City Parks"
    assert isinstance(p_lyr.renderer(), QgsCategorizedSymbolRenderer) and p_lyr.renderer().classAttribute() == "KIND"
    assert p_lyr.labelsEnabled() and p_lyr.labeling().settings().fieldName == "NAME"
    assert p_lyr.subsetString() == '"AREA_M" >= 50' and p_lyr.featureCount() == 2
    assert p_lyr.attributeAlias(p_lyr.fields().indexOf("AREA_M")) == "Area (sq m)"
    assert len(p_lyr.vectorJoins()) == 1 and p_lyr.vectorJoins()[0].targetFieldName() == "KIND"
    p_form = p_lyr.editFormConfig()
    p_name_idx = p_lyr.fields().indexOf("NAME")
    assert p_form.readOnly(p_name_idx) and p_form.labelOnTop(p_name_idx)

    city_group = project.layerTreeRoot().findGroup("City")
    assert city_group is not None
    child_ids = [n.layerId() for n in city_group.children()]
    assert child_ids == [expected_ids["parks"], expected_ids["routes"]], child_ids
    assert city_group.findLayer(expected_ids["parks"]).itemVisibilityChecked() is True
    assert city_group.findLayer(expected_ids["routes"]).itemVisibilityChecked() is False

    # Verify GeoPackage two layers, GeoTIFF, GDB, and Shapefile -> GeoPackage migration
    r_lyr = project.mapLayer(expected_ids["routes"])
    b_lyr = project.mapLayer(expected_ids["bldg"])
    e_lyr = project.mapLayer(expected_ids["elev"])
    g_lyr = project.mapLayer(expected_ids["gdb"])
    s_lyr = project.mapLayer(expected_ids["streams"])
    assert r_lyr.isValid() and r_lyr.featureCount() == 2
    assert b_lyr.isValid() and b_lyr.featureCount() == 2
    assert e_lyr.isValid() and e_lyr.width() == 4 and e_lyr.height() == 4
    assert g_lyr.isValid() and g_lyr.featureCount() == 1
    assert s_lyr.isValid() and s_lyr.subsetString() == '"ORDER_N" >= 2' and s_lyr.featureCount() == 1
    assert s_lyr.attributeAlias(s_lyr.fields().indexOf("ORDER_N")) == "Stream order"
    assert s_lyr.renderer().symbol().color().name() == "#0055aa"

    # Test undo() brings layers back to their original broken sources
    undone = finder.undo(res["undo"], project=project)
    assert len(undone["restored"]) == 7 and not undone["failed"], undone
    assert not project.mapLayer(expected_ids["parks"]).isValid()
    assert not project.mapLayer(expected_ids["streams"]).isValid()
    assert not project.mapLayer(expected_ids["elev"]).isValid()
    assert project.mapLayer(expected_ids["parks"]).name() == "City Parks"
    assert isinstance(project.mapLayer(expected_ids["parks"]).renderer(), QgsCategorizedSymbolRenderer)

    # --- 9. Test Search cancel, time limit, and max_files --------------------
    many_dir = work / "many_folders"
    for i in range(12):
        sub = many_dir / f"sub_{i:02d}"
        sub.mkdir(parents=True)
        (sub / f"dummy_{i:02d}.txt").write_text("x", encoding="utf-8")

    # Cancel during search
    cancel_task = finder.Search(bad_files, [str(many_dir)], limit_s=30)
    calls = 0

    def _cancel_after_two(path):
        global calls
        calls += 1
        if calls >= 2:
            cancel_task.cancel()
        return real_scandir(path)

    os.scandir = _cancel_after_two
    try:
        ok = cancel_task.run()
    finally:
        os.scandir = real_scandir
    assert ok is False and cancel_task.isCanceled()
    assert "cancel" in cancel_task.stopped_why.lower() and calls < 12

    # Time limit during search
    slow_task = finder.Search(bad_files, [str(many_dir)], limit_s=0.05)
    slow_calls = 0

    def _slow_scandir(path):
        global slow_calls
        slow_calls += 1
        time.sleep(0.03)
        return real_scandir(path)

    os.scandir = _slow_scandir
    try:
        slow_task.run()
    finally:
        os.scandir = real_scandir
    assert slow_task.timed_out is True and "time limit" in slow_task.stopped_why.lower()
    assert slow_calls < 12, slow_calls

    # File limit during search
    cap_task = finder.Search(bad_files, [str(many_dir)], limit_s=30, max_files=3)
    cap_task.run()
    assert cap_task.limit_hit is True and cap_task.scanned <= 4

    # Verify nothing on disk in the original work tree was changed by finder
    for check_file in (moved_dir / "parks.shp", moved_dir / "parks.dbf", moved_dir / "elevation.tif"):
        st = os.stat(check_file)
        assert (st.st_size, st.st_mtime_ns) == disk_before[str(check_file)], check_file

    print("all finder checks passed in QGIS", Qgis.version(), flush=True)
finally:
    os.chmod(locked_dir, 0o700)
    for name in (
        "p_lyr", "r_lyr", "b_lyr", "e_lyr", "g_lyr", "s_lyr", "p_form", "city_group",
        "parks_mem", "routes_mem", "bldg_mem", "gdb_roads_mem", "streams_mem",
        "wells_mem_a", "wells_mem_b", "only_decoy_orig", "decoy_parks", "decoy_only",
        "task", "done_tasks", "perm_task", "cancel_task", "slow_task", "cap_task",
    ):
        globals().pop(name, None)
    project.clear()
    app.exitQgis()
