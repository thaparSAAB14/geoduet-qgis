"""Safe Processing algorithm discovery, documentation, and background execution."""

from __future__ import annotations

import os
import re
import uuid
from html import escape
from pathlib import Path
from typing import Callable

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsExpression,
    QgsMapLayer,
    QgsProcessingAlgRunnerTask,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingDestinationParameter,
    QgsProcessingFeedback,
    QgsProcessingModelAlgorithm,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterMapLayer,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterVectorLayer,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.gui import QgsGui
from qgis.PyQt.QtCore import QTimer


def _qgis_flag(qgis_enum: str, qgis_member: str, cls, cls_enum: str, cls_member: str):
    holder = getattr(Qgis, qgis_enum, None)
    if holder is not None and hasattr(holder, qgis_member):
        return getattr(holder, qgis_member)
    holder = getattr(cls, cls_enum, None)
    if holder is not None and hasattr(holder, cls_member):
        return getattr(holder, cls_member)
    return getattr(cls, cls_member)


_FLAG_HIDDEN = _qgis_flag(
    "ProcessingParameterFlag", "Hidden", QgsProcessingParameterDefinition, "Flag", "FlagHidden"
)
_FLAG_OPTIONAL = _qgis_flag(
    "ProcessingParameterFlag", "Optional", QgsProcessingParameterDefinition, "Flag", "FlagOptional"
)
_FLAG_NO_THREADING = _qgis_flag(
    "ProcessingAlgorithmFlag", "NoThreading", QgsProcessingAlgorithm, "Flag", "FlagNoThreading"
)

_LAYER_PARAM_TYPES = (
    QgsProcessingParameterMapLayer,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterVectorLayer,
    QgsProcessingParameterRasterLayer,
)

# Only tools that ship with QGIS and don't pass text through a shell or an interpreter (GRASS writes shell scripts).
_ALLOWED_PROVIDERS = {"native", "qgis", "gdal", "3d", "pdal", "model", "project"}
_BLOCKED_FRAGMENTS = ("sql", "python", "script",                                  # run code
                      "download", "upload", "geocoder", "http",                   # use the internet
                      "importinto", "postgis", "rasterize_over")                  # replace tables and pictures that are already there
_BLOCKED_IDS = {
    "gdal:rastercalculator",   # evaluates its formula as Python; native:rastercalc does not
    "native:openurl",          # can start a program
    # these change the file they are given, and a project backup can't bring that back
    "native:truncatetable", "native:zonalstatistics", "native:repairshapefile", "native:definecurrentprojection",
    "native:alignrasters", "gdal:assignprojection", "gdal:extractprojection",
}
_RISKY = _qgis_flag("ProcessingAlgorithmFlag", "SecurityRisk", QgsProcessingAlgorithm, "Flag", "FlagSecurityRisk")      # what QGIS itself warns about
_WINDOWS = os.name == "nt"
# These GDAL switches can turn on code inside data files.
_BLOCKED_GDAL_SWITCHES = ("--config", "--optfile", "gdal_vrt_enable_python")
BLOCKED_MESSAGE = (
    "Geoduet does not run this tool inside QGIS. It leaves out tools that run code or SQL, open programs, use the internet, "
    "or change a file or table instead of making a new one. Use another Processing tool, such as native:rastercalc for raster "
    "maths, native:zonalstatisticsfb for zonal statistics or gdal:rasterize for a new picture."
)

_HINTS = (
    ("crs", "The input layers may use different coordinate systems. Reproject them with native:reprojectlayer first."),
    ("projection", "The input layers may use different coordinate systems. Reproject them with native:reprojectlayer first."),
    ("geometry", "Try running native:fixgeometries on the input layer and run the tool again."),
    ("lock", "The output file is locked by another program. Choose a new file path."),
    ("in use", "The output file is in use by another program. Choose a new file path."),
    ("field", "Check the exact field names with layer_info before retrying."),
    (
        "permission",
        "QGIS cannot write to that folder. Choose another folder or omit the output path for a temporary layer.",
    ),
)

# Results that were not added to the project, so that the next step can still use them: layer id -> layer, newest last.
_KEPT: dict[str, QgsMapLayer] = {}
_MAX_KEPT = 20

# Keep task, algorithm, context, feedback, and timeout timer alive until task.executed fires.
_ACTIVE_RUNS: dict[str, dict] = {}


class _Feedback(QgsProcessingFeedback):
    def __init__(self) -> None:
        super().__init__()
        self.errors: list[str] = []

    def reportError(self, error, fatalError=False) -> None:  # noqa: N802 (QGIS virtual method)
        super().reportError(error, fatalError)
        if error:
            self.errors.append(str(error))


def is_blocked_algorithm(alg_id: str, alg=None) -> bool:
    """True when an algorithm could run code or SQL, start programs, use the internet or destroy data."""
    alg = alg or QgsApplication.processingRegistry().algorithmById((alg_id or "").strip())
    low = (alg.id() if alg is not None else alg_id or "").strip().lower()   # an alias resolves to its real id
    provider, _, name = low.partition(":")
    if name and (provider not in _ALLOWED_PROVIDERS or low in _BLOCKED_IDS):
        return True
    if alg is not None and alg.flags() & _RISKY:
        return True
    if provider not in ("model", "project") and any(frag in low for frag in _BLOCKED_FRAGMENTS):
        return True
    if isinstance(alg, QgsProcessingModelAlgorithm):
        return any(is_blocked_algorithm(child.algorithmId()) for child in alg.childAlgorithms().values())
    return False


def closed_functions(exp: QgsExpression) -> str:
    """The functions of a formula that look at the computer instead of the map: env() shows the passwords programs keep there."""
    return ", ".join(sorted(exp.referencedFunctions() & {"env", "eval", "eval_template", "exif", "file_exists", "file_size", "is_directory",
                                                         "is_file", "load_layer"}))


def _visible_params(alg) -> list:
    return [p for p in alg.parameterDefinitions() if not (p.flags() & _FLAG_HIDDEN)]


def _hint(message: str) -> str:
    low = message.lower()
    for needle, text in _HINTS:
        if needle in low:
            return f" {text}"
    return ""


def _strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", clean).strip()


def find_algorithms(text: str = "", **_) -> dict:
    """Search installed Processing algorithms by keywords, best matches first."""
    terms = (text or "").lower().split()
    if not terms:
        return {"ok": False, "text": "Enter one or more words to search for, such as 'buffer' or 'clip'."}
    hits = []
    for alg in QgsApplication.processingRegistry().algorithms():
        if is_blocked_algorithm(alg.id(), alg):
            continue
        hay = f"{alg.id()} {alg.displayName()} {alg.group()} {' '.join(alg.tags())}".lower()
        score = sum(t in hay for t in terms)
        if score:
            exact = 0 if alg.id().lower() == " ".join(terms) else 1
            hits.append((-score, exact, alg.id(), f"{alg.id()} — {alg.displayName()}"))
    if not hits:
        return {"ok": True, "text": f"No Processing algorithms match '{text}'. Try simpler words."}
    hits.sort()
    lines = [h[3] for h in hits[:30]]
    if len(hits) > 30:
        lines.append(f"... and {len(hits) - 30} more. Add more words to narrow the list.")
    return {"ok": True, "text": "\n".join(lines)}


def algorithm_help(id: str = "", **_) -> dict:
    """Show help text and parameters for one Processing algorithm id."""
    alg_id = (id or "").strip()
    if not alg_id:
        return {"ok": False, "text": "Provide an algorithm id, such as 'native:buffer'."}
    if is_blocked_algorithm(alg_id):
        return {"ok": False, "text": BLOCKED_MESSAGE}
    alg = QgsApplication.processingRegistry().algorithmById(alg_id)
    if alg is None:
        return {"ok": False, "text": f"No algorithm has id '{alg_id}'. Use find_algorithms to search."}
    if is_blocked_algorithm(alg_id, alg):
        return {"ok": False, "text": BLOCKED_MESSAGE}

    out = [f"{alg.id()} — {alg.displayName()}"]
    summary = _strip_html(alg.shortHelpString())[:700]
    if summary:
        out.append(summary)
    out.append("Parameters:")
    for p in _visible_params(alg):
        opt = " (optional)" if (p.flags() & _FLAG_OPTIONAL) else ""
        default = f"  default={p.defaultValue()!r}" if p.defaultValue() is not None else ""
        opts = f"  options={p.options()}" if hasattr(p, "options") and p.type() == "enum" else ""
        out.append(f"  {p.name()} [{p.type()}]{opt}: {p.description()}{default}{opts}")
    out.append(
        "Layer inputs accept a project layer name, layer id, or file path. "
        "Omitted outputs go to temporary files. Set load_result to true to add outputs to the project."
    )
    return {"ok": True, "text": "\n".join(out)}


def _in_words(p, value, project) -> str:
    """One parameter value the way QGIS shows it in its own dialog."""
    if isinstance(value, (list, tuple)):
        return ", ".join(_in_words(p, v, project) for v in value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    if p.type() == "enum" and str(value).isdigit() and int(value) < len(p.options()):
        return p.options()[int(value)]
    if isinstance(p, QgsProcessingDestinationParameter) and str(value) == "TEMPORARY_OUTPUT":
        return "temporary layer"
    layer = project.mapLayer(str(value)) or _KEPT.get(str(value))
    return layer.name() if layer is not None else str(value)


def describe_run(id: str = "", parameters=None, overwrite: bool = False, **_) -> str:
    """The approval question for one run, in the words of QGIS. Values that equal the tool's default are left out."""
    alg = QgsApplication.processingRegistry().algorithmById(str(id or "").strip())
    given = dict(parameters) if isinstance(parameters, dict) else {}
    title, parts, project = f"Run {id}", [], QgsProject.instance()
    if alg is not None:
        title = f"{alg.displayName()} ({alg.id()})"
        for p in alg.parameterDefinitions():
            if p.name() not in given:
                continue
            value = given.pop(p.name())
            if value != p.defaultValue() or isinstance(p, QgsProcessingDestinationParameter):
                parts.append(f"{p.description()}: {_in_words(p, value, project)}")
    parts += [f"{k}: {v}" for k, v in given.items()]
    parts = [part.replace(" | ", " / ") for part in parts]   # a value cannot pose as a line of its own
    return title + (", replacing existing files" if overwrite else "") + (" | " + " | ".join(parts) if parts else "")


def _resolve_layer_ref(ref: str) -> str | QgsMapLayer:
    proj = QgsProject.instance()
    if proj.mapLayer(ref) is not None:
        return ref
    matches = proj.mapLayersByName(ref)
    if len(matches) > 1:
        raise ValueError(f"{len(matches)} layers are named '{ref}'. Use the layer id from project_state.")
    if matches:
        return matches[0].id()
    return _KEPT.get(ref) or next((lyr for lyr in reversed(_KEPT.values()) if lyr.name() == ref), ref)


def _prepare_parameters(alg, raw_params: dict, overwrite: bool) -> tuple[dict | None, str]:
    params = dict(raw_params or {})
    plain = re.sub(r"[\"'\\^]", "", str(params)).lower()
    if alg.id().startswith("gdal:") and any(switch in plain for switch in _BLOCKED_GDAL_SWITCHES):
        return None, "Geoduet does not pass --config or --optfile to GDAL. Remove that option."
    for p in alg.parameterDefinitions():
        if p.type() == "expression" and isinstance(params.get(p.name()), str) and (shut := closed_functions(QgsExpression(params[p.name()]))):
            return None, f"Geoduet does not run formulas with {shut}: they read the computer, not the map."
    known = {p.name() for p in alg.parameterDefinitions()}
    if unknown := [k for k in params if k not in known]:
        return None, f"{alg.id()} has no parameter {', '.join(unknown)}. Its parameters: {', '.join(sorted(known))}."
    for p in alg.parameterDefinitions():
        name = p.name()
        if isinstance(p, _LAYER_PARAM_TYPES) and isinstance(params.get(name), str):
            params[name] = _resolve_layer_ref(params[name])
        elif isinstance(p, QgsProcessingParameterMultipleLayers) and isinstance(params.get(name), list):
            params[name] = [_resolve_layer_ref(v) if isinstance(v, str) else v for v in params[name]]
        elif isinstance(p, QgsProcessingDestinationParameter):
            required = not (p.flags() & _FLAG_OPTIONAL)
            val = params.get(name)
            if val is None or (isinstance(val, str) and not val.strip()):
                if required:
                    params[name] = "TEMPORARY_OUTPUT"
                continue
            if not isinstance(val, str):
                return None, f"Output '{name}' must be a file path."
            else:
                cleaned = val.strip()
                if cleaned == "TEMPORARY_OUTPUT" or cleaned.startswith("memory:"):
                    params[name] = cleaned
                    continue
                out_path = Path(cleaned)
                if not out_path.is_absolute():
                    return None, f"Give the full path for output '{name}', not '{cleaned}'."
                if not out_path.parent.exists():
                    return None, f"Folder '{out_path.parent}' for output '{name}' does not exist."
                if out_path.exists() and not overwrite:
                    return (
                        None,
                        f"Output file '{out_path}' already exists. Choose a new file path or set overwrite to true.",
                    )
                params[name] = str(out_path)
    folder = params.get("FOLDER") or params.get("OUTPUT_FOLDER")          # one file per page, under names nobody has seen yet
    if alg.id().startswith("native:atlaslayout") and isinstance(folder, str) and not overwrite and Path(folder).is_dir() and any(Path(folder).iterdir()):
        return None, f"The folder '{folder}' is not empty. Choose an empty folder or set overwrite to true."
    if _WINDOWS and alg.id().startswith("gdal:"):         # there, some of these tools are batch files: Windows would run what follows an &
        given = [v.source() if isinstance(v, QgsMapLayer) else (lyr.source() if (lyr := QgsProject.instance().mapLayer(str(v))) else str(v))
                 for value in params.values() for v in (value if isinstance(value, (list, tuple)) else [value])]
        if odd := next((c for text in given for c in "&|<>^%\r\n" if c in text), ""):
            return None, f"GDAL tools can't take the character {odd!r} in Windows. Use a native: tool, or save the layer under a simpler name first."
    return params, ""


def _format_results(alg_id: str, results: dict, context: QgsProcessingContext, load_result: bool) -> dict:
    short = alg_id.split(":")[-1]
    proj = QgsProject.instance()
    lines = [f"Finished {alg_id}:"]
    for key, val in (results or {}).items():
        layer = val if isinstance(val, QgsMapLayer) else None
        if layer is None and isinstance(val, str):
            layer = context.takeResultLayer(val)
        if layer is not None:
            if not layer.name() or layer.name().lower() == key.lower():
                layer.setName(f"{short}_{key.lower()}")
            if load_result:
                proj.addMapLayer(layer)
                lines.append(_describe_layer_output(key, layer, added=True))
            else:
                _KEPT[layer.id()] = layer
                while len(_KEPT) > _MAX_KEPT:
                    del _KEPT[next(iter(_KEPT))]
                lines.append(_describe_layer_output(key, layer, added=False))
            continue
        if isinstance(val, str) and load_result and Path(val).is_file():
            loaded = _load_file_output(val, f"{short}_{key.lower()}")
            if loaded is not None:
                proj.addMapLayer(loaded)
                lines.append(_describe_layer_output(key, loaded, added=True, path=val))
                continue
        lines.append(f"  {key}: {val}")
    return {"ok": True, "text": "\n".join(lines)}


def _load_file_output(path: str, name: str) -> QgsMapLayer | None:
    vec = QgsVectorLayer(path, name, "ogr")
    if vec.isValid():
        return vec
    ras = QgsRasterLayer(path, name, "gdal")
    if ras.isValid():
        return ras
    return None


def _describe_layer_output(key: str, layer: QgsMapLayer, added: bool, path: str = "") -> str:
    where = "added to project" if added else "kept for the next steps, not in the layer list"
    where += f" (id={layer.id()})"
    suffix = f", saved at {path}" if path else ""
    if hasattr(layer, "featureCount"):
        count = layer.featureCount()
        note = " (0 features: check input CRS or filter)" if count == 0 else ""
        return f"  {key}: '{layer.name()}' {where} — {count} features, CRS {layer.crs().authid()}{suffix}{note}"
    return f"  {key}: '{layer.name()}' {where} — CRS {layer.crs().authid()}{suffix}"


def _history_entry(alg, params: dict, context: QgsProcessingContext) -> dict:
    """What Processing itself writes down for a run, taken before the run uses the inputs up."""
    entry = {
        "python_command": alg.asPythonCommand(params, context),
        "algorithm_id": alg.id(),
        "parameters": alg.asMap(params, context),
    }
    command, ok = alg.asQgisProcessCommand(params, context)
    return entry | ({"process_command": command} if ok else {})


def _remember(entry: dict, result: dict) -> None:
    """Add a finished run to Processing > History, where the person can look at it, change it and run it again."""
    QgsGui.historyProviderRegistry().addEntry("processing", entry | {"log": f"Run by Geoduet. {escape(result['text'])}"})


def run_algorithm(
    id: str = "",
    parameters: dict | None = None,
    load_result: bool = True,
    overwrite: bool = False,
    on_done: Callable[[dict], None] | None = None,
    timeout_s: float = 600.0,
    **_,
) -> dict | None:
    """Run a Processing algorithm safely; long algorithms run in a QgsTask."""
    alg_id = (id or "").strip()
    if not alg_id:
        return {"ok": False, "text": "Provide an algorithm id, such as 'native:buffer'."}
    if is_blocked_algorithm(alg_id):
        return {"ok": False, "text": BLOCKED_MESSAGE}
    registry = QgsApplication.processingRegistry()
    proto = registry.algorithmById(alg_id)
    if proto is None:
        return {"ok": False, "text": f"No algorithm has id '{alg_id}'. Use find_algorithms to search."}
    if is_blocked_algorithm(alg_id, proto):
        return {"ok": False, "text": BLOCKED_MESSAGE}

    try:
        params, err = _prepare_parameters(proto, parameters or {}, bool(overwrite))
    except ValueError as exc:
        return {"ok": False, "text": str(exc)}
    if err:
        return {"ok": False, "text": err}

    context = QgsProcessingContext()
    context.setProject(QgsProject.instance())
    feedback = _Feedback()

    no_threading = bool(proto.flags() & _FLAG_NO_THREADING)
    if on_done is None or no_threading:
        alg = registry.createAlgorithmById(alg_id)
        record = _history_entry(alg, params, context)
        try:
            results, ok = alg.run(params, context, feedback)
        except Exception as exc:
            msg = str(exc) or "Processing failed."
            return {"ok": False, "text": f"Algorithm '{alg_id}' failed: {msg}{_hint(msg)}"}
        if not ok:
            detail = "; ".join(feedback.errors) or "The algorithm reported failure."
            return {"ok": False, "text": f"Algorithm '{alg_id}' failed: {detail}{_hint(detail)}"}
        done = _format_results(alg_id, results, context, bool(load_result))
        _remember(record, done)
        return done

    alg = registry.createAlgorithmById(alg_id)
    record = _history_entry(alg, params, context)
    task = QgsProcessingAlgRunnerTask(alg, params, context, feedback)
    if task.isCanceled():
        detail = "; ".join(feedback.errors) or "Could not prepare the algorithm inputs."
        return {"ok": False, "text": f"Algorithm '{alg_id}' could not start: {detail}{_hint(detail)}"}

    run_id = uuid.uuid4().hex
    timer = QTimer()
    timer.setSingleShot(True)
    state = {
        "task": task,
        "alg": alg,
        "context": context,
        "feedback": feedback,
        "timer": timer,
        "finished": False,
        "on_done": on_done,
    }
    _ACTIVE_RUNS[run_id] = state

    def finish(result: dict) -> None:
        if state["finished"]:
            return
        state["finished"] = True
        timer.stop()
        on_done(result)

    def on_timeout() -> None:
        feedback.cancel()
        task.cancel()
        span = f"{int(timeout_s // 60)} minutes" if timeout_s >= 60 else f"{timeout_s:g} seconds"
        finish({"ok": False, "text": f"Algorithm '{alg_id}' ran longer than {span} and was stopped."})

    def on_executed(successful: bool, results: dict) -> None:
        entry = _ACTIVE_RUNS.pop(run_id, state)
        timer.stop()
        if entry["finished"]:
            return
        if not successful:
            detail = "; ".join(feedback.errors) or "The algorithm did not finish."
            finish({"ok": False, "text": f"Algorithm '{alg_id}' failed: {detail}{_hint(detail)}"})
            return
        try:
            res = _format_results(alg_id, results, context, bool(load_result))
            _remember(record, res)
        except Exception as exc:
            res = {"ok": False, "text": f"Algorithm '{alg_id}' finished, but loading its output failed: {exc}"}
        finish(res)

    timer.timeout.connect(on_timeout)
    task.executed.connect(on_executed)
    timer.start(max(100, int(timeout_s * 1000)))
    QgsApplication.taskManager().addTask(task)
    return None


def cancel_all() -> None:
    """Cancel any in-flight Processing tasks when the plugin stops."""
    _KEPT.clear()
    for run_id in list(_ACTIVE_RUNS):
        entry = _ACTIVE_RUNS.pop(run_id, None)
        if not entry:
            continue
        entry["timer"].stop()
        if not entry["finished"]:
            entry["finished"] = True
            entry["feedback"].cancel()
            entry["task"].cancel()
            entry["on_done"]({"ok": False, "text": "Geoduet stopped before the Processing tool finished."})


TOOLS = {
    "find_algorithms": {
        "description": (
            "Search available Processing algorithms by keywords. "
            "Search first before calling algorithm_help or run_algorithm."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Search words such as 'buffer', 'clip', or 'reproject'"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": find_algorithms,
    },
    "algorithm_help": {
        "description": "Read the parameters, types, defaults, and help text for one Processing algorithm id.",
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Algorithm id such as 'native:buffer'"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "changes": False,
        "func": algorithm_help,
    },
    "run_algorithm": {
        "description": (
            "Run a safe Processing algorithm. Outputs go to temporary files or a named path and "
            "never overwrite an existing file unless overwrite is true. With load_result false a temporary result "
            "is kept for the next steps: pass its id as an input. For anything 'within X metres' use "
            "native:extractwithindistance, which measures exactly; a buffer is a rounded polygon and misses "
            "features near its edge."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Algorithm id such as 'native:buffer'"},
                "parameters": {"type": "object", "description": "Algorithm parameter values by name"},
                "load_result": {"type": "boolean", "description": "Add output layers to the project (default true); use false for in-between results"},
                "overwrite": {"type": "boolean", "description": "Replace an existing output file (default false)"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "changes": True,
        "func": run_algorithm,
    },
}
