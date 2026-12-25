"""Find moved data files and repair broken layers in a QGIS project without changing anything on disk."""

from __future__ import annotations

import contextlib
import html
import os
import re
import sqlite3
import stat
import time
import unicodedata
from collections import deque
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse

from qgis.core import (
    Qgis,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsExpression,
    QgsExpressionContext,
    QgsGraduatedSymbolRenderer,
    QgsMapLayer,
    QgsMeshLayer,
    QgsProject,
    QgsRasterLayer,
    QgsReadWriteContext,
    QgsRenderContext,
    QgsRuleBasedLabeling,
    QgsRuleBasedRenderer,
    QgsSingleSymbolRenderer,
    QgsTask,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtXml import QDomDocument

try:
    from qgis.core import QgsPointCloudLayer
except ImportError:  # QGIS builds without point cloud support
    QgsPointCloudLayer = None


def _enum(cls, group: str, name: str):
    holder = getattr(cls, group, None)
    if holder is not None and hasattr(holder, name):
        return getattr(holder, name)
    return getattr(cls, name)


_CAN_CANCEL = _enum(QgsTask, "Flag", "CanCancel")
_FILE_LAYER_TYPES = tuple(t for t in (QgsVectorLayer, QgsRasterLayer, QgsMeshLayer, QgsPointCloudLayer) if t is not None)

_DB_PROVIDERS = {"postgres", "mssql", "oracle", "hana", "db2", "mysql", "odbc"}
_WEB_PROVIDERS = {
    "wms", "wmts", "wfs", "wcs", "arcgisfeatureserver", "arcgismapserver",
    "xyzvectortiles", "sensorthings", "afs", "ams",
}
_MEM_PROVIDERS = {"memory", "virtual"}
_VSI_WEB_PREFIXES = ("/vsicurl/", "/vsis3/", "/vsigs/", "/vsiaz/", "/vsioss/", "/vsiswift/", "/vsihdfs/")

_VECTOR_EXTS = {
    ".shp", ".gpkg", ".gdb", ".geojson", ".json", ".fgb", ".sqlite", ".db",
    ".kml", ".kmz", ".gml", ".tab", ".mif", ".dxf", ".dgn", ".gpx",
    ".csv", ".tsv", ".txt", ".xlsx", ".ods", ".parquet", ".dbf",
}
_RASTER_EXTS = {
    ".tif", ".tiff", ".img", ".jp2", ".ecw", ".sid", ".asc", ".dem", ".vrt",
    ".nc", ".hdf", ".hdf5", ".h5", ".mbtiles", ".png", ".jpg", ".jpeg", ".bmp",
    ".webp", ".rst", ".bil", ".bip", ".bsq", ".hgt", ".flt", ".grd", ".sdat", ".gpkg",
}
_POINTCLOUD_EXTS = {".las", ".laz", ".copc.laz", ".vpc", ".json"}
_MESH_EXTS = {".2dm", ".nc", ".grib", ".grb", ".grb2", ".sww", ".slf", ".xdmf", ".ply"}
_CONTAINER_EXTS = {".gpkg", ".gdb"}

_SKIP_DIRS = {
    "$recycle.bin", "$winreagent", "system volume information", "recycle.bin",
    "windows", "program files", "program files (x86)", "programdata", "appdata",
    "msocache", "winsxs", "perflogs", "node_modules", "__pycache__",
    ".git", ".svn", ".hg", ".venv", "site-packages", "lost+found",
}
_SKIP_ROOT_DIRS = {
    "proc", "sys", "dev", "run", "snap", "usr", "bin", "sbin", "lib", "lib64",
    "boot", "etc", "var", "system", "library", "applications", "private", "cores",
}
_BROAD_POSIX = {"/", "/tmp", "/var/tmp", "/home", "/users", "/mnt", "/media", "/volumes", "/opt", "/usr", "/var"}  # nosec B108: never searched
_SQL_KEYWORDS = {
    "and", "or", "not", "in", "is", "null", "like", "ilike", "between", "case",
    "when", "then", "else", "end", "true", "false", "cast", "as", "escape",
}

_GEOM_LABEL = {
    Qgis.GeometryType.Point: "points",
    Qgis.GeometryType.Line: "lines",
    Qgis.GeometryType.Polygon: "polygons",
    Qgis.GeometryType.Null: "tables without geometry",
}
_SYMBOL_TO_GEOM = {
    Qgis.SymbolType.Marker: Qgis.GeometryType.Point,
    Qgis.SymbolType.Line: Qgis.GeometryType.Line,
    Qgis.SymbolType.Fill: Qgis.GeometryType.Polygon,
}
_GDB_DATASET_RE = re.compile(
    rb"<(DE(?:FeatureClass|Table|RasterDataset|RasterCatalog|MosaicDataset)(?:Info)?)[ >].*?</\1>",
    re.S,
)
_SURE_SCORE = 70
_MAX_GDB_CATALOG = 20_000_000


# --- path helpers ------------------------------------------------------------

def _norm(text: str) -> str:
    """Case- and accent-normalized comparison key (handles macOS NFD vs NFC)."""
    return unicodedata.normalize("NFC", text or "").casefold()


def _os_path(path: str) -> str:
    """Add Windows extended-length prefix only when needed so long paths stay readable."""
    if os.name != "nt" or len(path) < 240 or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    if re.match(r"^[A-Za-z]:[\\/]", path):
        return "\\\\?\\" + path.replace("/", "\\")
    return path


def _clean_path(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _split_path(raw: str) -> tuple[str, list[str]]:
    """Split any POSIX or Windows path into (root, normalized parts) without touching disk."""
    s = _clean_path((raw or "").strip())
    if not s:
        return "", []
    root, rest = "", s
    if s.startswith(("\\\\", "//")):
        pieces = [p for p in s.replace("\\", "/").split("/") if p]
        if len(pieces) >= 2:
            root = f"//{pieces[0]}/{pieces[1]}"
            rest = "/".join(pieces[2:])
        else:
            return s, []
    elif m := re.match(r"^([A-Za-z]:)(?:[\\/](.*))?$", s):
        root, rest = m.group(1).lower(), m.group(2) or ""
    elif s.startswith("/"):
        root, rest = "/", s[1:]
    parts: list[str] = []
    for part in rest.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        if part == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(part)
    return root, parts


def _stem_ext(filename: str) -> tuple[str, str]:
    low = filename.lower()
    if low.endswith(".copc.laz"):
        return filename[:-9], ".copc.laz"
    stem, ext = os.path.splitext(filename)
    return stem, ext.lower()


def _ext_groups(ext: str, has_inside: bool = False) -> set[str]:
    low = ext.lower()
    groups = set()
    if low in _VECTOR_EXTS:
        groups.add("vector")
    if low in _RASTER_EXTS:
        groups.add("raster")
    if low in _POINTCLOUD_EXTS and (low != ".json" or not has_inside):
        groups.add("pointcloud")
    if low in _MESH_EXTS:
        groups.add("mesh")
    return groups


def _is_remote_or_db_uri(source: str, provider: str) -> str:
    """Return 'db', 'web', or '' for a source string."""
    s = (source or "").strip()
    low = s.lower()
    if provider in _DB_PROVIDERS:
        return "db"
    if provider in _WEB_PROVIDERS:
        return "web"
    if re.match(r"^(?:https?|ftp|s3|gs|az)://", low) or low.startswith(_VSI_WEB_PREFIXES):
        return "web"
    if low.startswith(("wms:", "wmts:", "wfs:", "<gdal_wms")):
        return "web"
    if provider == "vectortile" and ("http://" in low or "https://" in low):
        return "web"
    if provider == "ogr":
        if re.match(r"^(?:wfs|esrijson|oapif):", low):
            return "web"
        if re.match(r"^(?:pg|mysql|mssql|oci|sde|odbc|couchdb|elasticsearch):", low):
            return "db"
    return ""


def _resolve_relative(file_path: str, project_dir: str) -> str:
    if not file_path or not project_dir:
        return file_path
    root, _ = _split_path(file_path)
    if root:
        return file_path
    return os.path.normpath(os.path.join(project_dir, file_path))


def _parse_source(source: str, provider: str, project_dir: str = "") -> tuple[str, str, str] | None:
    """Extract (file_path, inside_layer, options) from a file layer source, or None when not file-based."""
    s = (source or "").strip()
    if not s or provider in _MEM_PROVIDERS or _is_remote_or_db_uri(s, provider):
        return None

    if provider == "delimitedtext":
        parsed = urlparse(s)
        if parsed.scheme in ("http", "https", "ftp"):
            return None
        if parsed.scheme == "file":
            path = unquote(parsed.path)
            if re.match(r"^/[A-Za-z]:/", path):
                path = path[1:]
            if parsed.netloc:
                path = f"//{parsed.netloc}{path}"
            return _resolve_relative(path, project_dir), "", parsed.query
        file_part, _, query = s.partition("?")
        return _resolve_relative(file_part, project_dir), "", query

    if provider == "spatialite":
        m_db = re.search(r"dbname='([^']+)'", s)
        if not m_db:
            return None
        m_tbl = re.search(r'table=(?:"([^"]+)"|\'([^\']+)\'|([^\s]+))', s)
        inside = (m_tbl.group(1) or m_tbl.group(2) or m_tbl.group(3)) if m_tbl else ""
        return _resolve_relative(m_db.group(1), project_dir), inside, s

    if provider == "gpx":
        file_part, sep, query = s.partition("?")
        return _resolve_relative(file_part, project_dir), "", (f"?{query}" if sep else "")

    if provider == "gdal":
        if m := re.match(r"^GPKG:(.+):([^:\\/]+)$", s, re.I):
            return _resolve_relative(m.group(1), project_dir), m.group(2), "GPKG:"
        if m := re.match(r'^([A-Z0-9_]{2,}):(?:"([^"]+)"|([^:]+)):(.+)$', s):
            return _resolve_relative(m.group(2) or m.group(3), project_dir), m.group(4), f"{m.group(1)}:"
        if "|layername=" in s.lower():
            head, _, tail = s.partition("|")
            inside = ""
            for part in tail.split("|"):
                if part.lower().startswith("layername="):
                    inside = part.split("=", 1)[1]
            return _resolve_relative(head, project_dir), inside, ""
        return _resolve_relative(s, project_dir), "", ""

    if provider == "ogr":
        idx = s.lower().find("|subset=")
        head, subset_opt = (s[:idx], s[idx:]) if idx >= 0 else (s, "")
        pieces = head.split("|")
        file_part, inside, extra = pieces[0], "", []
        for part in pieces[1:]:
            if part.lower().startswith("layername="):
                inside = part.split("=", 1)[1]
            elif part:
                extra.append(part)
        options = "".join(f"|{p}" for p in extra) + subset_opt
        return _resolve_relative(file_part, project_dir), inside, options

    if provider in ("mdal", "pdal", "copc", "ept", "vpc"):
        if m := re.match(r'^([A-Z0-9_]{2,}):(?:"([^"]+)"|([^:]+)):(.+)$', s):
            return _resolve_relative(m.group(2) or m.group(3), project_dir), m.group(4), f"{m.group(1)}:"
        file_part, sep, rest = s.partition("|")
        return _resolve_relative(file_part, project_dir), "", (f"|{rest}" if sep else "")

    return None


def _project_dir(project: QgsProject) -> str:
    raw = project.fileName() or project.originalPath() or ""
    return str(Path(raw).parent) if raw else (project.homePath() or "")


def _project_layers(project: QgsProject) -> list[QgsMapLayer]:
    """Visible/non-private layers in layer-tree order, followed by any unlisted project layers."""
    seen: set[str] = set()
    ordered: list[QgsMapLayer] = []
    root = project.layerTreeRoot()
    if root is not None:
        for node in root.findLayers():
            lyr = node.layer()
            if lyr is not None and lyr.id() not in seen:
                seen.add(lyr.id())
                ordered.append(lyr)
    for lid, lyr in project.mapLayers().items():
        if lid not in seen:
            ordered.append(lyr)
    return [lyr for lyr in ordered if not (lyr.flags() & QgsMapLayer.LayerFlag.Private)]


def _layer_subset(layer: QgsMapLayer) -> str:
    """Return a vector layer's filter, falling back to the raw source when the provider is invalid."""
    if not isinstance(layer, QgsVectorLayer):
        return ""
    sub = (layer.subsetString() or "").strip()
    if sub:
        return sub
    src = layer.source() or ""
    prov = layer.providerType()
    if prov == "ogr":
        idx = src.lower().find("|subset=")
        return src[idx + 8 :].strip() if idx >= 0 else ""
    if prov == "delimitedtext":
        for k, v in parse_qsl(urlparse(src).query, keep_blank_values=False):
            if k.lower() == "subset":
                return v.strip()
    if prov == "spatialite":
        m = re.search(r"\bsql=(.+)$", src)
        return m.group(1).strip() if m else ""
    return ""


# --- broken & unreadable -----------------------------------------------------

def broken(project: QgsProject | None = None) -> list[dict]:
    """Every invalid file-based layer (vector, raster, point cloud, mesh) in the project."""
    proj = project if project is not None else QgsProject.instance()
    pdir = _project_dir(proj)
    out: list[dict] = []
    for layer in _project_layers(proj):
        if layer.isValid() or not isinstance(layer, _FILE_LAYER_TYPES):
            continue
        parsed = _parse_source(layer.source(), layer.providerType(), pdir)
        if parsed is None:
            continue
        file_path, inside, options = parsed
        if isinstance(layer, QgsVectorLayer) and layer.providerType() == "ogr" and "|subset=" not in options.lower():
            if sub := _layer_subset(layer):
                options = f"{options}|subset={sub}"
        out.append({"id": layer.id(), "name": layer.name(), "file": file_path, "inside": inside, "options": options})
    return out


def unreadable(project: QgsProject | None = None) -> list[dict]:
    """Invalid layers that cannot be searched as files on disk (database, web, memory, virtual), with reasons."""
    proj = project if project is not None else QgsProject.instance()
    pdir = _project_dir(proj)
    out: list[dict] = []
    for layer in _project_layers(proj):
        if layer.isValid():
            continue
        prov = layer.providerType()
        if isinstance(layer, _FILE_LAYER_TYPES) and _parse_source(layer.source(), prov, pdir) is not None:
            continue
        kind = _is_remote_or_db_uri(layer.source(), prov)
        if kind == "db":
            why = "Database layer. Check the database connection and sign-in details in QGIS, then reconnect the layer."
        elif kind == "web":
            why = "Online map service. Check your internet connection or sign-in details in QGIS, then reload the layer."
        elif prov == "memory":
            why = "Temporary layer stored only in memory. It has no file on disk to look for."
        elif prov == "virtual":
            why = "Virtual layer built from a query on other layers. Fix the layers it depends on first."
        else:
            why = "This layer does not point to a file on disk. Reconnect it in QGIS."
        out.append({"id": layer.id(), "name": layer.name(), "provider": prov, "why": why})
    return out


# --- start folders -----------------------------------------------------------

def _is_safe_folder(path: Path, allow_broad: bool = False) -> bool:
    try:
        if not path.is_dir():
            return False
    except OSError:
        return False
    if allow_broad:
        return True
    if path == path.parent:
        return False
    low = str(path).rstrip("\\/").lower()
    if os.name == "nt":
        if re.fullmatch(r"[a-z]:", low) or low.endswith(":\\users"):
            return False
    elif low in _BROAD_POSIX:
        return False
    try:
        if path.resolve() == Path.home().resolve():
            return False
    except OSError:
        pass
    return True


def _windows_drives() -> list[str]:
    if os.name != "nt":
        return []
    if hasattr(os, "listdrives"):
        return [d for d in os.listdrives() if os.path.isdir(d)]
    return [f"{ch}:\\" for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{ch}:\\")]


def _common_prefix_parts(paths: list[tuple[str, list[str]]]) -> tuple[str, list[str]]:
    if not paths:
        return "", []
    root0, parts0 = paths[0]
    if any(r.lower() != root0.lower() for r, _ in paths[1:]):
        return "", []
    common = list(parts0)
    for _, parts in paths[1:]:
        n = 0
        while n < len(common) and n < len(parts) and _norm(common[n]) == _norm(parts[n]):
            n += 1
        common = common[:n]
    return root0, common


def _existing_ancestor(path: Path, max_up: int = 2) -> Path | None:
    cur = path
    for _ in range(max_up + 1):
        if _is_safe_folder(cur):
            return cur
        if cur == cur.parent:
            break
        cur = cur.parent
    return None


def _map_old_paths(old_files: list[str], anchors: list[Path]) -> list[Path]:
    """Map old folders and their common prefix onto existing places (same folder, renamed parent, other user/drive)."""
    dir_splits: list[tuple[str, list[str]]] = []
    candidates: list[Path] = []
    for raw in old_files:
        root, parts = _split_path(raw)
        if not parts:
            continue
        dir_parts = parts[:-1]
        dir_splits.append((root, dir_parts))
        if dir_parts and ((os.name == "nt" and re.match(r"^[a-z]:$", root)) or (os.name != "nt" and root == "/")):
            local = Path(root + os.sep, *dir_parts) if os.name == "nt" else Path("/", *dir_parts)
            if _is_safe_folder(local):
                candidates.append(local)
    if not dir_splits:
        return []

    root, common = _common_prefix_parts(dir_splits)
    targets = [(root, common)] if common else dir_splits

    home = Path.home()
    for t_root, t_parts in targets:
        if not t_parts:
            continue
        # 1. Existing ancestor on the same OS (e.g. a renamed sibling/parent folder)
        if (os.name == "nt" and re.match(r"^[a-z]:$", t_root)) or (os.name != "nt" and t_root == "/"):
            local = Path(t_root + os.sep, *t_parts) if os.name == "nt" else Path("/", *t_parts)
            if hit := _existing_ancestor(local, max_up=2):
                candidates.append(hit)
        # 2. Other user's home folder mapped onto this user's home folder
        if len(t_parts) >= 3 and t_parts[0].lower() in ("users", "home"):
            mapped = home.joinpath(*t_parts[2:])
            if hit := _existing_ancestor(mapped, max_up=len(t_parts) - 3):
                candidates.append(hit)
        # 3. Other drive letter on Windows
        if os.name == "nt" and re.match(r"^[a-z]:$", t_root):
            for drive in _windows_drives():
                if drive[:2].lower() == t_root:
                    continue
                if hit := _existing_ancestor(Path(drive, *t_parts), max_up=1):
                    candidates.append(hit)
        # 4. Shared tail mapped onto project or working layer folders
        for anchor in anchors:
            a_name = _norm(anchor.name)
            for i in range(len(t_parts) - 1, -1, -1):
                if _norm(t_parts[i]) == a_name and i + 1 < len(t_parts):
                    if hit := _existing_ancestor(anchor.joinpath(*t_parts[i + 1 :]), max_up=1):
                        candidates.append(hit)
                    break
    return candidates


def start_folders(project: QgsProject | None = None, everywhere: bool = False) -> list[str]:
    """Folders to search first, in priority order. Set everywhere=True to add Documents, Downloads, Desktop and drives."""
    proj = project if project is not None else QgsProject.instance()
    raw_list: list[tuple[Path, bool]] = []
    anchors: list[Path] = []

    for proj_path in (proj.fileName(), proj.originalPath()):
        if proj_path:
            pdir = Path(proj_path).parent
            raw_list.append((pdir, False))
            raw_list.append((pdir.parent, False))
            anchors.extend([pdir, pdir.parent])
    if proj.homePath():
        hp = Path(proj.homePath())
        raw_list.append((hp, False))
        anchors.append(hp)

    pdir_str = _project_dir(proj)
    for layer in _project_layers(proj):
        if not layer.isValid() or not isinstance(layer, _FILE_LAYER_TYPES):
            continue
        parsed = _parse_source(layer.source(), layer.providerType(), pdir_str)
        if parsed is None:
            continue
        folder = Path(parsed[0]).parent
        raw_list.append((folder, False))
        anchors.append(folder)

    old_files = [item["file"] for item in broken(proj)]
    for mapped in _map_old_paths(old_files, anchors):
        raw_list.append((mapped, False))

    if everywhere:
        home = Path.home()
        for name in ("Documents", "Downloads", "Desktop"):
            raw_list.append((home / name, True))
        if os.name == "nt":
            home_drive = str(home.anchor).lower()
            for drive in _windows_drives():
                if drive.lower() != home_drive:
                    raw_list.append((Path(drive), True))

    out: list[str] = []
    seen: set[str] = set()
    for folder, allow_broad in raw_list:
        if not _is_safe_folder(folder, allow_broad=allow_broad):
            continue
        try:
            key = os.path.normcase(os.path.realpath(str(folder)))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(str(folder))
    return out


# --- container inspection (thread-safe, no QGIS) -----------------------------

def _sqlite_ro_uri(path: str) -> str:
    clean = _clean_path(path)
    return Path(os.path.abspath(clean)).as_uri() + "?mode=ro"


def _gpkg_layers(path: str) -> list[str]:
    """List layer names inside a GeoPackage via read-only sqlite3."""
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=0.5)
    except (sqlite3.Error, OSError, ValueError):
        return []
    try:
        with contextlib.closing(conn):
            rows = conn.execute("SELECT table_name FROM gpkg_contents").fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
    except sqlite3.Error:
        return []


def _gdb_layers(gdb_path: str) -> list[str]:
    """List feature class and table names inside a File Geodatabase from its system catalog tables."""
    found: list[str] = []
    seen: set[str] = set()
    try:
        entries = list(os.scandir(_os_path(gdb_path)))
    except OSError:
        return []
    for entry in entries:
        low = entry.name.lower()
        if not low.endswith(".gdbtable"):
            continue
        try:
            num = int(low[:-9].removeprefix("a"), 16)
        except ValueError:
            continue
        if num > 8:  # only the lowest-numbered system tables hold the catalog XML
            continue
        try:
            if entry.stat().st_size > _MAX_GDB_CATALOG:
                continue
            with open(entry.path, "rb") as fh:
                data = fh.read(_MAX_GDB_CATALOG)
        except OSError:
            continue
        for match_obj in _GDB_DATASET_RE.finditer(data):
            xml = match_obj.group().decode("utf-8", "replace")
            m_name = re.search(r"<Name>(.*?)</Name>", xml)
            if not m_name:
                continue
            name = html.unescape(m_name.group(1)).strip()
            key = _norm(name)
            if name and not name.upper().startswith("GDB_") and key not in seen:
                seen.add(key)
                found.append(name)
    return found


# --- background search task --------------------------------------------------

def _is_hidden_dir(entry: os.DirEntry) -> bool:
    name = entry.name
    if name.startswith((".", "$")):
        return True
    if os.name == "nt":
        try:
            attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
            if attrs & (getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 2) | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 4)):
                return True
        except OSError:
            pass
    return False


def _should_skip_dir(entry: os.DirEntry, parent_path: str) -> bool:
    low = entry.name.lower()
    if low.endswith(".gdb"):
        return False
    if low in _SKIP_DIRS or _is_hidden_dir(entry):
        return True
    if low in _SKIP_ROOT_DIRS:
        p = _clean_path(parent_path).rstrip("\\/")
        if p in ("", "/") or re.fullmatch(r"[A-Za-z]:", p):
            return True
    return False


def _dir_key(path: str) -> tuple[int, int] | str | None:
    try:
        st = os.stat(_os_path(path))
    except OSError:
        return None
    if st.st_ino:
        return (st.st_dev, st.st_ino)
    try:
        return os.path.normcase(os.path.realpath(_os_path(path)))
    except OSError:
        return None


def _file_key(path: str) -> tuple[int, int] | str:
    try:
        st = os.stat(_os_path(path))
        if st.st_ino:
            return (st.st_dev, st.st_ino)
    except OSError:
        pass
    return os.path.normcase(_clean_path(path))


class Search(QgsTask):
    """Background folder search for missing layer files. Never touches the QGIS project from the thread."""

    def __init__(
        self,
        wanted: list[dict],
        folders: list[str],
        limit_s: float = 60,
        max_files: int = 400_000,
        on_done=None,
    ) -> None:
        super().__init__("Look for missing layer files", _CAN_CANCEL)
        self._wanted = [dict(w) for w in wanted]
        self._folders = [str(f) for f in folders if f]
        self._limit_s = max(0.0, float(limit_s))
        self._max_files = max(1, int(max_files))
        self._on_done = on_done

        self.found: list[dict] = []
        self.scanned = 0
        self.skipped_folders = 0
        self.timed_out = False
        self.limit_hit = False
        self.stopped_why = ""
        self.error = ""

    def _build_index(self) -> tuple[set[str], set[str], set[str], dict[str, list[str]], bool]:
        """Collect normalized target names, extensions and container hints from wanted items."""
        names: set[str] = set()
        exts: set[str] = set()
        groups: set[str] = set()
        gdb_wanted: dict[str, list[str]] = {}
        want_dbf = False

        for w in self._wanted:
            _, parts = _split_path(w.get("file", ""))
            fname = parts[-1] if parts else ""
            stem, ext = _stem_ext(fname)
            inside = (w.get("inside") or "").strip()
            if inside:
                names.add(_norm(inside))
            elif stem:
                names.add(_norm(stem))
            if ext:
                exts.add(ext)
                groups.update(_ext_groups(ext, bool(inside)))
                if ext == ".dbf":
                    want_dbf = True
                if ext == ".gdb" and fname:
                    gdb_wanted.setdefault(_norm(fname), []).append(inside)
        return names, exts, groups, gdb_wanted, want_dbf

    def run(self) -> bool:
        self.found = []
        self.scanned = 0
        self.skipped_folders = 0
        self.timed_out = False
        self.limit_hit = False
        self.stopped_why = ""
        self.error = ""

        if not self._wanted or not self._folders:
            self.setProgress(100)
            return not self.isCanceled()

        wanted_names, wanted_exts, wanted_groups, gdb_wanted, want_dbf = self._build_index()
        if not wanted_names:
            self.setProgress(100)
            return not self.isCanceled()

        deadline = time.monotonic() + self._limit_s
        visited: set[tuple[int, int] | str] = set()
        seen_found: set[tuple[tuple[int, int] | str, str]] = set()
        queue: deque[str] = deque()
        for folder in self._folders:
            key = _dir_key(folder)
            if key is not None and key not in visited:
                visited.add(key)
                queue.append(_clean_path(folder))

        done_dirs = 0
        total_dirs = len(queue)
        last_pct = -1

        def record(file_path: str, inside: str) -> None:
            clean = _clean_path(file_path)
            dedup = (_file_key(clean), _norm(inside))
            if dedup not in seen_found:
                seen_found.add(dedup)
                self.found.append({"file": clean, "inside": inside})

        def should_stop() -> bool:
            if self.isCanceled():
                self.stopped_why = "Search was cancelled."
                return True
            if time.monotonic() >= deadline:
                self.timed_out = True
                self.stopped_why = "Stopped after the time limit. Search a smaller folder to look deeper."
                return True
            if self.scanned >= self._max_files:
                self.limit_hit = True
                self.stopped_why = "Stopped after reaching the file limit. Search a smaller folder to look deeper."
                return True
            return False

        def report_progress() -> None:
            nonlocal last_pct
            if total_dirs <= 0:
                return
            pct = min(99, int(100 * done_dirs / max(total_dirs, 1)))
            if pct > last_pct:
                last_pct = pct
                self.setProgress(pct)

        try:
            while queue:
                if should_stop():
                    return not self.isCanceled()
                current = queue.popleft()
                done_dirs += 1
                report_progress()

                try:
                    with os.scandir(_os_path(current)) as it:
                        entries = list(it)
                except OSError:
                    self.skipped_folders += 1
                    continue

                dir_files: list[os.DirEntry] = []
                file_names_norm: set[str] = set()
                for entry in entries:
                    self.scanned += 1
                    if (self.scanned >= self._max_files or self.scanned % 200 == 0) and should_stop():
                        return not self.isCanceled()
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                    except OSError:
                        continue
                    if is_dir:
                        if entry.name.lower().endswith(".gdb"):
                            gkey = _dir_key(entry.path)
                            if gkey is not None and gkey not in visited:
                                visited.add(gkey)
                                self._scan_gdb(entry.path, entry.name, wanted_names, gdb_wanted, record)
                            continue
                        if _should_skip_dir(entry, current):
                            continue
                        key = _dir_key(entry.path)
                        if key is None:
                            self.skipped_folders += 1
                            continue
                        if key not in visited:
                            visited.add(key)
                            queue.append(_clean_path(entry.path))
                            total_dirs += 1
                        continue
                    try:
                        if entry.is_file(follow_symlinks=True):
                            dir_files.append(entry)
                            file_names_norm.add(_norm(entry.name))
                    except OSError:
                        continue

                for entry in dir_files:
                    stem, ext = _stem_ext(entry.name)
                    if not ext:
                        continue
                    if ext == ".gpkg":
                        if "vector" in wanted_groups or "raster" in wanted_groups or ".gpkg" in wanted_exts:
                            self._scan_gpkg(entry.path, stem, wanted_names, wanted_exts, record)
                        continue
                    stem_norm = _norm(stem)
                    if stem_norm not in wanted_names:
                        continue
                    if ext == ".shp":
                        if f"{stem_norm}.shx" in file_names_norm and f"{stem_norm}.dbf" in file_names_norm:
                            record(entry.path, "")
                        continue
                    if ext == ".dbf" and not want_dbf:
                        continue
                    cand_groups = _ext_groups(ext)
                    if ext in wanted_exts or (cand_groups & wanted_groups):
                        record(entry.path, "")
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            return False

        self.setProgress(100)
        return not self.isCanceled()

    def _scan_gdb(
        self,
        path: str,
        name: str,
        wanted_names: set[str],
        gdb_wanted: dict[str, list[str]],
        record,
    ) -> None:
        layers = _gdb_layers(path)
        matched = False
        for lyr in layers:
            if _norm(lyr) in wanted_names:
                record(path, lyr)
                matched = True
        if not matched and not layers:
            for inside in gdb_wanted.get(_norm(name), []):
                record(path, inside)

    def _scan_gpkg(
        self,
        path: str,
        stem: str,
        wanted_names: set[str],
        wanted_exts: set[str],
        record,
    ) -> None:
        layers = _gpkg_layers(path)
        matched = False
        for lyr in layers:
            if _norm(lyr) in wanted_names:
                record(path, lyr)
                matched = True
        if not matched and ".gpkg" in wanted_exts and _norm(stem) in wanted_names and len(layers) == 1:
            record(path, layers[0])

    def finished(self, result: bool) -> None:
        if self._on_done is not None:
            self._on_done(self)


# --- matching & neighbour coherence ------------------------------------------

def _as_candidate(item: dict | str | Path) -> dict:
    if isinstance(item, dict):
        return {"file": str(item.get("file") or ""), "inside": str(item.get("inside") or "")}
    text = str(item)
    if "|layername=" in text.lower():
        file_part, _, rest = text.partition("|")
        inside = ""
        for part in rest.split("|"):
            if part.lower().startswith("layername="):
                inside = part.split("=", 1)[1]
        return {"file": file_part, "inside": inside}
    return {"file": text, "inside": ""}


def _compatible(old_ext: str, new_ext: str, old_inside: str, new_inside: str) -> bool:
    if old_ext == new_ext:
        return True
    old_g = _ext_groups(old_ext, bool(old_inside))
    new_g = _ext_groups(new_ext, bool(new_inside))
    return bool(old_g & new_g)


def _folder_mappings(old_file: str, new_file: str) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """Prefix pairs (old_prefix -> new_prefix) that map old_file's folder onto new_file's folder."""
    old_root, old_parts = _split_path(old_file)
    new_root, new_parts = _split_path(new_file)
    old_dirs = [_norm(p) for p in old_parts[:-1]]
    new_dirs = [_norm(p) for p in new_parts[:-1]]
    old_seq = (old_root.lower(), *old_dirs)
    new_seq = (new_root.lower(), *new_dirs)
    if len(old_seq) < 2 or len(new_seq) < 2:
        return []
    suffix = 0
    while suffix < len(old_dirs) and suffix < len(new_dirs) and old_dirs[-1 - suffix] == new_dirs[-1 - suffix]:
        suffix += 1
    out = []
    for k in range(suffix + 1):
        op = old_seq[: len(old_seq) - k]
        np = new_seq[: len(new_seq) - k]
        op_ok = len(op) >= 2 or (len(op) == 1 and op[0] not in ("", "/"))
        np_ok = len(np) >= 2 or (len(np) == 1 and np[0] not in ("", "/"))
        if op_ok and np_ok and op != np:
            out.append((op, np))
    return out


def _folder_similarity(old_file: str, new_file: str) -> tuple[bool, int, bool, bool]:
    """-> (same_folder, matching_trailing_folder_count, same_grandparent, similar_parent_name)"""
    old_root, old_parts = _split_path(old_file)
    new_root, new_parts = _split_path(new_file)
    old_dirs = [_norm(p) for p in old_parts[:-1]]
    new_dirs = [_norm(p) for p in new_parts[:-1]]
    same_folder = old_root.lower() == new_root.lower() and old_dirs == new_dirs and bool(old_dirs)
    suffix = 0
    while suffix < len(old_dirs) and suffix < len(new_dirs) and old_dirs[-1 - suffix] == new_dirs[-1 - suffix]:
        suffix += 1
    same_grandparent = (
        not same_folder and suffix == 0 and len(old_dirs) >= 2 and len(new_dirs) >= 2 and old_dirs[-2] == new_dirs[-2]
    )
    similar_parent = False
    if not same_folder and suffix == 0 and old_dirs and new_dirs:
        a, b = old_dirs[-1], new_dirs[-1]
        similar_parent = len(a) >= 3 and len(b) >= 3 and (a in b or b in a)
    return same_folder, suffix, same_grandparent, similar_parent


def _reason(same_ext: bool, container_renamed: bool, new_ext: str, same_folder: bool, suffix: int, neighbours: int) -> str:
    if container_renamed:
        kind = "GeoPackage" if new_ext == ".gpkg" else "file geodatabase" if new_ext == ".gdb" else "container"
        head = f"same layer name in another {kind}"
    elif same_ext:
        head = "same name"
    else:
        head = "same name, other file type"

    if same_folder:
        return f"{head}, in the same folder"
    if suffix >= 1 and neighbours >= 1:
        return f"{head} and same folder names, in the same moved folder as other layers"
    if suffix >= 1:
        return f"{head} and same folder names"
    if neighbours >= 1:
        return f"{head}, in the same moved folder as other layers"
    return head


def match(wanted: list[dict], found: list[dict | str | Path], project: QgsProject | None = None) -> list[dict]:
    """Score and rank found candidates for each wanted layer, preferring candidates consistent with moved neighbours."""
    proj = project if project is not None else QgsProject.instance()
    found_items = [_as_candidate(f) for f in found]
    raw_pairs: list[tuple[dict, list[dict]]] = []
    mapping_layers: dict[tuple[tuple[str, ...], tuple[str, ...]], set[str]] = {}

    for w in wanted:
        wid = str(w.get("id") or "")
        old_file = str(w.get("file") or "")
        old_inside = str(w.get("inside") or "")
        _, old_parts = _split_path(old_file)
        old_stem, old_ext = _stem_ext(old_parts[-1] if old_parts else "")
        target = _norm(old_inside or old_stem)

        cands: list[dict] = []
        for f in found_items:
            new_file, new_inside = f["file"], f["inside"]
            _, new_parts = _split_path(new_file)
            if not new_parts:
                continue
            new_stem, new_ext = _stem_ext(new_parts[-1])
            cand_name = _norm(new_inside or new_stem)
            container_single = (
                not old_inside and old_ext in _CONTAINER_EXTS and new_ext == old_ext and _norm(new_stem) == target
            )
            if cand_name != target and not container_single:
                continue
            if not _compatible(old_ext, new_ext, old_inside, new_inside):
                continue

            maps = _folder_mappings(old_file, new_file)
            for m in maps:
                mapping_layers.setdefault(m, set()).add(wid)
            cands.append({
                "file": new_file,
                "inside": new_inside,
                "_old_ext": old_ext,
                "_new_ext": new_ext,
                "_old_stem": old_stem,
                "_new_stem": new_stem,
                "_maps": maps,
            })
        raw_pairs.append((w, cands))

    out: list[dict] = []
    for w, cands in raw_pairs:
        wid = str(w.get("id") or "")
        old_file = str(w.get("file") or "")
        old_inside = str(w.get("inside") or "")
        has_layer = proj.mapLayer(wid) is not None
        scored: list[dict] = []

        for c in cands:
            same_ext = c["_old_ext"] == c["_new_ext"]
            container_renamed = (
                same_ext
                and c["_old_ext"] in _CONTAINER_EXTS
                and bool(old_inside)
                and _norm(c["_old_stem"]) != _norm(c["_new_stem"])
            )
            if same_ext and not container_renamed:
                score = 70
            elif container_renamed:
                score = 62
            else:
                score = 55

            same_folder, suffix, same_gp, sim_parent = _folder_similarity(old_file, c["file"])
            if same_folder:
                score += 18
            elif suffix >= 2:
                score += 18
            elif suffix == 1:
                score += 12
            elif same_gp:
                score += 8
            elif sim_parent:
                score += 6

            best_support = max((len(mapping_layers.get(m, ())) for m in c["_maps"]), default=1)
            neighbours = max(0, best_support - 1)
            if neighbours >= 1:
                score += min(22, 14 + 4 * (neighbours - 1))
            score = min(100, score)

            why = _reason(same_ext, container_renamed, c["_new_ext"], same_folder, suffix, neighbours)
            entry = {"file": c["file"], "inside": c["inside"], "score": score, "why": why, "sure": False}
            if has_layer:
                verdict = check(wid, entry, project=proj)
                entry["ok"] = verdict["ok"]
                entry["check"] = verdict["why"]
            else:
                entry["ok"] = None
                entry["check"] = ""
            scored.append(entry)

        scored.sort(
            key=lambda item: (
                0 if item["ok"] is True else 1 if item["ok"] is None else 2,
                -item["score"],
                item["file"],
            )
        )
        if len(scored) == 1 and scored[0]["ok"] is True and scored[0]["score"] >= _SURE_SCORE:
            scored[0]["sure"] = True

        out.append({
            "id": wid,
            "name": str(w.get("name") or ""),
            "file": old_file,
            "inside": old_inside,
            "candidates": scored,
        })
    return out


# --- checking candidates -----------------------------------------------------

def _expr_fields(text: str, allow_raw: bool = False) -> set[str]:
    text = (text or "").strip()
    if not text:
        return set()
    exp = QgsExpression(text)
    if not exp.hasParserError():
        cols = {c for c in exp.referencedColumns() if c and c != "*"}
        if cols:
            return cols
    if allow_raw and not any(ch in text for ch in ("(", ")", "=", "<", ">", "+", "/", "*", "'")):
        return {text.strip('"')}
    # Fallback for provider-specific SQL filters that QgsExpression cannot parse
    stripped = re.sub(r"'(?:''|[^'])*'", " ", text)
    found = {m.group(1).replace('""', '"') for m in re.finditer(r'"((?:""|[^"])+)"', stripped)}
    if not found:
        for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", stripped):
            if tok.lower() not in _SQL_KEYWORDS:
                found.add(tok)
    return found


def _ddp_fields(props) -> set[str]:
    out: set[str] = set()
    if props is None:
        return out
    ctx = QgsExpressionContext()
    for key in props.propertyKeys():
        prop = props.property(key)
        if prop is not None and prop.isActive():
            out.update(c for c in prop.referencedFields(ctx) if c and c != "*")
    return out


def _label_settings_fields(settings) -> set[str]:
    out: set[str] = set()
    if settings is None:
        return out
    name = (getattr(settings, "fieldName", "") or "").strip()
    if name:
        if getattr(settings, "isExpression", False):
            out.update(_expr_fields(name))
        else:
            out.add(name)
    out.update(_ddp_fields(settings.dataDefinedProperties()))
    return out


def _needed_fields(layer: QgsVectorLayer, proj: QgsProject | None = None) -> set[str]:
    """Field names on this layer required by its style, labels, filter and joins."""
    needed: set[str] = set()
    renderer = layer.renderer()
    if renderer is not None:
        ctx = QgsRenderContext()
        with contextlib.suppress(Exception):
            needed.update(c for c in renderer.usedAttributes(ctx) if c and c != "*")
        if isinstance(renderer, (QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer)):
            needed.update(_expr_fields(renderer.classAttribute(), allow_raw=True))
        elif isinstance(renderer, QgsRuleBasedRenderer):
            stack = [renderer.rootRule()]
            while stack:
                rule = stack.pop()
                if rule is None:
                    continue
                if rule.filterExpression():
                    needed.update(_expr_fields(rule.filterExpression()))
                stack.extend(rule.children())

    if layer.labelsEnabled() and layer.labeling() is not None:
        labeling = layer.labeling()
        if isinstance(labeling, QgsVectorLayerSimpleLabeling):
            needed.update(_label_settings_fields(labeling.settings()))
        elif isinstance(labeling, QgsRuleBasedLabeling):
            stack = [labeling.rootRule()]
            while stack:
                rule = stack.pop()
                if rule is None:
                    continue
                if rule.active():
                    if rule.filterExpression():
                        needed.update(_expr_fields(rule.filterExpression()))
                    needed.update(_label_settings_fields(rule.settings()))
                stack.extend(rule.children())

    if sub := _layer_subset(layer):
        needed.update(_expr_fields(sub))

    join_prefixes: list[str] = []
    for join in layer.vectorJoins():
        if join.targetFieldName():
            needed.add(join.targetFieldName())
        prefix = join.prefix()
        if prefix:
            join_prefixes.append(prefix.casefold())
        else:
            jlayer = join.joinLayer() or (proj.mapLayer(join.joinLayerId()) if proj is not None else None)
            if jlayer is not None:
                join_prefixes.append(f"{jlayer.name()}_".casefold())

    virtual = {
        layer.fields().at(i).name().casefold()
        for i in range(layer.fields().count())
        if layer.expressionField(i)
    }
    out: set[str] = set()
    for col in needed:
        low = col.casefold()
        if low in virtual or any(low.startswith(p) for p in join_prefixes):
            continue
        out.add(col)
    return out


def _expected_geometry(layer: QgsVectorLayer):
    geom = layer.geometryType()
    if geom != Qgis.GeometryType.Unknown:
        return geom
    renderer = layer.renderer()
    if renderer is None:
        return Qgis.GeometryType.Unknown
    if isinstance(renderer, QgsSingleSymbolRenderer) and renderer.symbol() is not None:
        return _SYMBOL_TO_GEOM.get(renderer.symbol().type(), Qgis.GeometryType.Unknown)
    with contextlib.suppress(Exception):
        syms = renderer.symbols(QgsRenderContext())
        if syms:
            return _SYMBOL_TO_GEOM.get(syms[0].type(), Qgis.GeometryType.Unknown)
    return Qgis.GeometryType.Unknown


def _crs_equal(a: QgsCoordinateReferenceSystem, b: QgsCoordinateReferenceSystem) -> bool:
    if a == b:
        return True
    if a.authid() and b.authid() and a.authid() == b.authid():
        return True
    pa, pb = a.toProj(), b.toProj()
    return bool(pa and pb and pa == pb)


def _crs_name(crs: QgsCoordinateReferenceSystem) -> str:
    return crs.authid() or crs.description() or "unknown CRS"


def _build_source(
    layer: QgsMapLayer,
    old_source: str,
    old_provider: str,
    old_subset: str,
    candidate: dict,
    include_subset: bool,
) -> tuple[str, str]:
    """Build (new_source, new_provider) for a candidate without changing layer state."""
    cand_file = candidate["file"]
    cand_inside = candidate["inside"]
    _, ext = _stem_ext(cand_file)

    if isinstance(layer, QgsVectorLayer):
        if old_provider == "delimitedtext" and ext in (".csv", ".tsv", ".txt"):
            query = urlparse(old_source).query
            if not include_subset and query:
                query = "&".join(p for p in query.split("&") if not p.lower().startswith("subset="))
            uri = Path(os.path.abspath(cand_file)).as_uri()
            return (f"{uri}?{query}" if query else uri), "delimitedtext"
        if old_provider == "spatialite" and ext in (".sqlite", ".db"):
            updated = re.sub(r"dbname='[^']*'", f"dbname='{cand_file}'", old_source, count=1)
            if cand_inside:
                updated = re.sub(r'table=(?:"[^"]+"|\'[^\']+\'|[^\s]+)', f'table="{cand_inside}"', updated, count=1)
            if not include_subset:
                updated = re.sub(r"\s+sql=.+$", "", updated)
            return updated, "spatialite"
        if old_provider == "gpx" and ext == ".gpx":
            _, sep, query = old_source.partition("?")
            return (f"{cand_file}?{query}" if sep else cand_file), "gpx"

        parts = [cand_file]
        if cand_inside:
            parts.append(f"layername={cand_inside}")
        if old_provider == "ogr":
            idx = old_source.lower().find("|subset=")
            head = old_source[:idx] if idx >= 0 else old_source
            for opt in head.split("|")[1:]:
                if opt and not opt.lower().startswith("layername="):
                    parts.append(opt)
        built = "|".join(parts)
        if include_subset and old_subset:
            built += f"|subset={old_subset}"
        return built, "ogr"

    if isinstance(layer, QgsRasterLayer):
        if cand_inside and ext == ".gpkg":
            return f"GPKG:{cand_file}:{cand_inside}", "gdal"
        if cand_inside and (m := re.match(r"^([A-Z0-9_]{2,}):", old_source)):
            return f'{m.group(1)}:"{cand_file}":{cand_inside}', "gdal"
        return cand_file, (old_provider or "gdal")

    if isinstance(layer, QgsMeshLayer):
        return cand_file, (old_provider or "mdal")

    if QgsPointCloudLayer is not None and isinstance(layer, QgsPointCloudLayer):
        prov = old_provider or ("copc" if ext == ".copc.laz" else "vpc" if ext == ".vpc" else "pdal")
        return cand_file, prov

    return cand_file, old_provider


def _open_probe(layer: QgsMapLayer, uri: str, provider: str) -> QgsMapLayer | None:
    if isinstance(layer, QgsVectorLayer):
        return QgsVectorLayer(uri, "_probe", provider)
    if isinstance(layer, QgsRasterLayer):
        return QgsRasterLayer(uri, "_probe", provider)
    if isinstance(layer, QgsMeshLayer):
        return QgsMeshLayer(uri, "_probe", provider)
    if QgsPointCloudLayer is not None and isinstance(layer, QgsPointCloudLayer):
        return QgsPointCloudLayer(uri, "_probe", provider)
    return None


def check(layer_id: str, candidate: dict | str | Path, project: QgsProject | None = None) -> dict:
    """Open candidate and compare geometry type, needed fields, and projection with the project layer."""
    proj = project if project is not None else QgsProject.instance()
    layer = proj.mapLayer(layer_id)
    if layer is None:
        return {"ok": False, "why": "This layer is no longer in the project."}

    cand = _as_candidate(candidate)
    if not cand["file"] or not os.path.exists(_os_path(cand["file"])):
        return {"ok": False, "why": "The file does not exist on disk. Run the search again."}

    uri, provider = _build_source(layer, layer.source(), layer.providerType(), "", cand, include_subset=False)
    probe = _open_probe(layer, uri, provider)
    try:
        if probe is None or not probe.isValid():
            return {"ok": False, "why": "QGIS could not open this file for this layer. Choose another file."}

        needed: set[str] = set()
        if isinstance(layer, QgsVectorLayer) and isinstance(probe, QgsVectorLayer):
            old_geom, new_geom = _expected_geometry(layer), probe.geometryType()
            if (
                old_geom != Qgis.GeometryType.Unknown
                and new_geom != Qgis.GeometryType.Unknown
                and old_geom != new_geom
            ):
                want_g = _GEOM_LABEL.get(old_geom, "a different geometry")
                got_g = _GEOM_LABEL.get(new_geom, "another geometry")
                return {
                    "ok": False,
                    "why": f"Wrong geometry type: this layer needs {want_g}, "
                           f"but the file has {got_g}. Choose another file.",
                }

            needed = _needed_fields(layer, proj)
            have = {f.name().casefold() for f in probe.fields()}
            missing = [f for f in sorted(needed) if f.casefold() not in have]
            if missing:
                noun = "fields" if len(missing) > 1 else "field"
                pron = "these fields" if len(missing) > 1 else "this field"
                return {
                    "ok": False,
                    "why": f"Missing needed {noun}: {', '.join(missing)}. Choose a file that has {pron}.",
                }

        if isinstance(layer, QgsRasterLayer) and isinstance(probe, QgsRasterLayer):
            renderer = layer.renderer()
            if renderer is not None and hasattr(renderer, "usesBands"):
                used = [b for b in renderer.usesBands() if b > 0]
                if used and probe.bandCount() > 0 and max(used) > probe.bandCount():
                    return {
                        "ok": False,
                        "why": f"Not enough raster bands: this layer needs band {max(used)}, "
                               f"but the file has {probe.bandCount()}. Choose another file.",
                    }

        old_crs, new_crs = layer.crs(), probe.crs()
        if old_crs.isValid() and new_crs.isValid() and not _crs_equal(old_crs, new_crs):
            return {
                "ok": False,
                "why": f"Different coordinate system ({_crs_name(new_crs)} instead of {_crs_name(old_crs)}). "
                       "Check that the layer lines up before using it.",
            }

        if isinstance(layer, QgsVectorLayer):
            if old_crs.isValid() and not new_crs.isValid():
                return {
                    "ok": True,
                    "why": "Geometry and needed fields match, but the file has no coordinate system. "
                           "The layer's old one will be kept.",
                }
            if needed:
                return {"ok": True, "why": "Geometry, needed fields and coordinate system match."}
            return {"ok": True, "why": "Geometry and coordinate system match."}
        if isinstance(layer, QgsRasterLayer):
            return {"ok": True, "why": "Raster and coordinate system match."}
        return {"ok": True, "why": "Layer type and coordinate system match."}
    finally:
        del probe


# --- repair & undo -----------------------------------------------------------

def _restore_aliases(layer: QgsVectorLayer, aliases: dict[str, str]) -> None:
    if not aliases:
        return
    by_norm = {f.name().casefold(): idx for idx, f in enumerate(layer.fields())}
    for field_name, alias in aliases.items():
        if not alias:
            continue
        idx = layer.fields().indexOf(field_name)
        if idx < 0:
            idx = by_norm.get(field_name.casefold(), -1)
        if idx >= 0 and layer.attributeAlias(idx) != alias:
            layer.setFieldAlias(idx, alias)


def _restore_joins(layer: QgsVectorLayer, joins: list) -> None:
    if not joins or layer.vectorJoins():
        return
    for join in joins:
        layer.addJoin(join)


def _restore_look(layer: QgsMapLayer, project: QgsProject) -> None:
    """QGIS gives a layer that had no data a new random look once it has data again. Put back what the project file says."""
    document = QDomDocument()
    if not layer.originalXmlProperties() or not document.setContent(layer.originalXmlProperties()):
        return
    context = QgsReadWriteContext()
    context.setPathResolver(project.pathResolver())
    context.setProjectTranslator(project)
    layer.readSymbology(document.firstChild(), "", context)


def repair(choices: dict[str, dict | str | Path], project: QgsProject | None = None) -> dict:
    """Re-link layers to chosen files while keeping style, labels, joins, filter, aliases, order, visibility and forms."""
    proj = project if project is not None else QgsProject.instance()
    fixed: list[str] = []
    failed: list[dict] = []
    saved_old: dict[str, dict] = {}

    for layer_id, raw_cand in choices.items():
        layer = proj.mapLayer(layer_id)
        if layer is None:
            failed.append({"name": str(layer_id), "why": "This layer is no longer in the project."})
            continue

        old_source = layer.source()
        old_provider = layer.providerType()
        old_name = layer.name()
        old_subset = _layer_subset(layer)
        old_crs = layer.crs().toWkt() if layer.crs().isValid() else ""
        old_aliases = dict(layer.attributeAliases()) if isinstance(layer, QgsVectorLayer) else {}
        old_joins = list(layer.vectorJoins()) if isinstance(layer, QgsVectorLayer) else []

        cand = _as_candidate(raw_cand)
        if not cand["file"] or not os.path.exists(_os_path(cand["file"])):
            failed.append({"name": old_name, "why": "File not found on disk. Choose an existing file."})
            continue

        new_source, new_provider = _build_source(
            layer, old_source, old_provider, old_subset, cand, include_subset=True
        )
        had_data = layer.isValid()
        layer.setDataSource(new_source, old_name, new_provider, False)
        if layer.isValid() and not had_data:
            _restore_look(layer, proj)

        subset_ok = True
        if layer.isValid() and isinstance(layer, QgsVectorLayer) and old_subset:
            if (layer.subsetString() or "").strip() != old_subset:
                subset_ok = bool(layer.setSubsetString(old_subset))
            if subset_ok and layer.featureCount() < 0:
                subset_ok = False

        if not layer.isValid() or not subset_ok:
            layer.setDataSource(old_source, old_name, old_provider, False)
            if old_crs and not layer.crs().isValid():
                layer.setCrs(QgsCoordinateReferenceSystem.fromWkt(old_crs))
            why = (
                "The layer's filter did not work on this file. Check the field names and try again."
                if not subset_ok
                else "QGIS could not open this file for the layer. Choose another file."
            )
            failed.append({"name": old_name, "why": why})
            continue

        if isinstance(layer, QgsVectorLayer):
            _restore_joins(layer, old_joins)
            layer.updateFields()
            _restore_aliases(layer, old_aliases)
            layer.updateExtents()
        if old_crs and not layer.crs().isValid():
            layer.setCrs(QgsCoordinateReferenceSystem.fromWkt(old_crs))
        if layer.name() != old_name:
            layer.setName(old_name)
        layer.triggerRepaint()

        fixed.append(layer_id)
        saved_old[layer_id] = {
            "source": old_source,
            "provider": old_provider,
            "name": old_name,
            "subset": old_subset,
            "crs": old_crs,
            "aliases": old_aliases,
        }

    if fixed:
        proj.setDirty(True)
    return {"fixed": fixed, "failed": failed, "undo": saved_old}


def undo(old: dict[str, dict], project: QgsProject | None = None) -> dict:
    """Restore layer data sources saved by repair()."""
    proj = project if project is not None else QgsProject.instance()
    restored: list[str] = []
    failed: list[dict] = []

    for layer_id, saved in (old or {}).items():
        layer = proj.mapLayer(layer_id)
        if layer is None:
            failed.append({"name": str(saved.get("name") or layer_id), "why": "This layer is no longer in the project."})
            continue
        name = saved.get("name") or layer.name()
        layer.setDataSource(saved["source"], name, saved["provider"], False)
        if isinstance(layer, QgsVectorLayer):
            sub = saved.get("subset") or ""
            if sub and (layer.subsetString() or "").strip() != sub:
                layer.setSubsetString(sub)
            _restore_aliases(layer, saved.get("aliases") or {})
        if saved.get("crs") and not layer.crs().isValid():
            layer.setCrs(QgsCoordinateReferenceSystem.fromWkt(saved["crs"]))
        if layer.name() != name:
            layer.setName(name)
        layer.triggerRepaint()
        restored.append(layer_id)

    if restored:
        proj.setDirty(True)
    return {"restored": restored, "failed": failed}
