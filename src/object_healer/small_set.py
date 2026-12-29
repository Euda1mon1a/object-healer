"""Fettle's small set: the tools sized for a local model (`fettle mcp --slice slm`).

`local_tools` serves them: it holds each call to the table at the end of this file and turns a
ToolError into the one line the model reads. The handlers run the same engine code as the
window and the full slice and return one compact dict.

Every call that opens a mesh or a project runs in a worker process that `bounded` stops above
a memory ceiling, so a hostile or huge file cannot use up the Mac. `WORK` lists those handlers.

Nothing here slices, prints or opens a window. The two tools that write (`fix`, `fill`) have
the engine work in the private folder `lt.new_file` makes, because it leaves `.part` files
beside whatever it writes. One finished file then appears at `output`, which must not exist
yet. A failed or interrupted call leaves nothing there.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

from . import __version__, bounded, local_tools as lt, shared_attention
from .bambu_profiles import account_home

ToolError = lt.ToolError
IDENTITY = "fettle-mcp-slm"
SUMMARY = ("Repair or measure a finished 3D print file (STL, 3MF), or fill a plate with copies; "
           "not to design, cut or join parts.")
MESH_EXTENSIONS = (".stl", ".obj", ".ply", ".glb", ".gltf")
INPUT_EXTENSIONS = (".3mf",) + MESH_EXTENSIONS
# A .gltf export writes its buffers into sibling files, so the small set never makes one.
FIX_OUTPUT_EXTENSIONS = (".3mf", ".stl", ".obj", ".ply", ".glb")
FIX_MODES = ("heal_and_presets", "heal", "presets")
PRINTERS = ("source", "a1", "h2c")
HEAL_TIMEOUT_S = 240
MAX_FILL_COUNT = 500
MAX_ERROR_CHARS = lt.ERROR_CHARS
LIST_LIMIT = 5
_SETTINGS = "Metadata/project_settings.config"
_WINDOW_BINARY = "/Fettle.app/Contents/MacOS/Fettle"
_FOCUS_KEYS = (
    "active_tab", "selected_path", "output_path", "target_printer", "status", "revert_count",
    "defect_count", "view_mode", "orient_mode", "prefer_bed_face", "updated_at",
)


def one_line(text: Any, limit: int = MAX_ERROR_CHARS) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _listed(values) -> str:
    return ", ".join(values)


def _in_range(name: str, value: int, minimum: int, maximum: int | None = None) -> int:
    if value < minimum or (maximum is not None and value > maximum):
        span = f"from {minimum} to {maximum}" if maximum is not None else f"of {minimum} or more"
        raise ToolError(f"{name} must be a whole number {span}; got {value}.")
    return value


def _process_table():
    import ctypes
    lib = ctypes.CDLL(None, use_errno=True)
    lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.proc_listallpids.restype = ctypes.c_int
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidpath.restype = ctypes.c_int
    return ctypes, lib


def _executable_of(pid: int) -> str:
    """The executable path of a process this user may look at, or '' when it cannot be read."""
    try:
        ctypes, lib = _process_table()
        buffer = ctypes.create_string_buffer(4096)
        return os.fsdecode(buffer.value) if lib.proc_pidpath(int(pid), buffer, 4096) > 0 else ""
    except (OSError, AttributeError, ValueError):
        return ""


def window_running() -> bool | None:
    """Whether a Fettle window process exists. None when the process table cannot be read.

    Reads executable paths only: no Apple events, no arguments, and nothing is started.
    """
    try:
        ctypes, lib = _process_table()
        count = lib.proc_listallpids(None, 0)
        if count <= 0:
            return None
        pids = (ctypes.c_int * (count + 64))()
        count = lib.proc_listallpids(pids, ctypes.sizeof(pids))
        if count <= 0:
            return None
        buffer = ctypes.create_string_buffer(4096)
        for pid in pids[:count]:
            if lib.proc_pidpath(pid, buffer, 4096) > 0 and os.fsdecode(buffer.value).endswith(_WINDOW_BINARY):
                return True
        return False
    except (OSError, AttributeError, ValueError):
        return None


def focus_is_live(focus: dict[str, Any]) -> bool:
    """Whether the window that published this focus is still running.

    The focus file outlives the window, so its `present` flag alone says nothing about now.
    """
    pid = focus.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # another user's process reused the number
    except OSError:
        return False
    executable = _executable_of(pid)
    if not executable:
        return True  # alive, and the path cannot be read: do not call a live window closed
    return executable.endswith(_WINDOW_BINARY) or os.path.basename(executable).lower().startswith("python")


def _focused_file() -> Path:
    focus = shared_attention.read_ui_focus()
    if not focus.get("present"):
        raise ToolError('Nothing is focused: the Fettle window has not shown a file. '
                        'Give the file path instead of "focused".')
    if not focus_is_live(focus):
        raise ToolError('Nothing is focused: the Fettle window that showed a file has closed. '
                        'Give the file path instead of "focused".')
    try:
        return shared_attention.resolve_focused_file()
    except FileNotFoundError:
        raise ToolError('The file the Fettle window showed is no longer on disk. '
                        'Give the file path instead of "focused".') from None


def input_file(path: str, extensions: tuple[str, ...], *, focused: bool = True) -> Path:
    if focused and path.strip().lower() in ("", "focused"):
        source = _focused_file()
    else:
        source = Path(lt.absolute(path)).resolve()
        if not source.is_file():
            raise ToolError(f"No file at {source}. Give the path of an existing {_listed(extensions)} file.")
    if source.suffix.lower() not in extensions:
        raise ToolError(f'Fettle cannot take a "{source.suffix.lower() or "no extension"}" file here. '
                        f"Use one of: {_listed(extensions)}.")
    return source


def output_file(output: str, extensions: tuple[str, ...]) -> Path:
    """The path a new-file tool will create, with an extension the engine can write."""
    destination = Path(lt.absolute(output, "output"))
    suffix = destination.suffix.lower()
    if suffix not in extensions or destination.name.lower().endswith(".gcode.3mf"):
        raise ToolError(f'output cannot end in "{suffix or "no extension"}" here. Use one of: {_listed(extensions)}.')
    return destination


def _engine_error(error: BaseException, what: str) -> ToolError:
    """One plain line for a failure inside the engine. Never a traceback."""
    if isinstance(error, ToolError):
        return error
    if isinstance(error, zipfile.BadZipFile):
        return ToolError(f"{what} is not a readable .3mf archive.")
    if isinstance(error, PermissionError):
        return ToolError(one_line(f"Fettle is not allowed to open {error.filename or what}."))
    if isinstance(error, FileNotFoundError):
        return ToolError(one_line(f"A file Fettle needs is missing: {error.filename or error}."))
    if isinstance(error, KeyError):  # zipfile puts a whole sentence in its KeyError
        missing = str(error.args[0]) if error.args else "expected part"
        named = re.search(r"There is no item named '([^']+)'", missing)
        return ToolError(one_line(f"{what} has no {named[1] if named else missing}; "
                                  "it is not a complete Bambu Studio project."))
    return ToolError(one_line(str(error) or type(error).__name__))


def _project_settings(source: Path) -> dict[str, Any] | None:
    """A .3mf's Bambu settings, or None when it is a plain .3mf that has none."""
    try:
        with zipfile.ZipFile(source) as archive:
            if _SETTINGS not in archive.namelist():
                return None
            settings = json.loads(archive.read(_SETTINGS))
    except (OSError, zipfile.BadZipFile) as error:
        raise _engine_error(error, source.name) from None
    except ValueError:
        settings = None
    if not isinstance(settings, dict):
        raise ToolError(f"The Bambu settings in {source.name} cannot be read. Save it again in Bambu Studio.")
    return settings


@contextmanager
def _scratch_in(folder: str):
    """Keep the temporary files of the engine and of Blender in the folder a stop removes.

    A stop does not unwind the engine, so what it left in TMPDIR would stay there. The server
    answers one call at a time, so nothing else reads this setting meanwhile.
    """
    before, tempfile.tempdir = tempfile.tempdir, folder
    inherited = os.environ.get("TMPDIR")
    os.environ["TMPDIR"] = folder
    try:
        yield
    finally:
        tempfile.tempdir = before
        if inherited is None:
            del os.environ["TMPDIR"]
        else:
            os.environ["TMPDIR"] = inherited


def _clip(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return one_line(value)


def window_open(focus: dict[str, Any] | None = None) -> bool | None:
    """Whether Fettle's window is open now: its own focus record first, then the process table."""
    if focus is None:
        focus = shared_attention.read_ui_focus()
    if focus.get("present") and focus_is_live(focus):
        return True
    return window_running()


def status() -> dict[str, Any]:
    """Version, whether the window is open, and whether the heavy parts are there. Starts nothing."""
    from . import mcp_server
    doc = mcp_server.tool_status(verify_model=False)
    del doc["mcp_slm_bytes"]
    for block in ("stomata", "local_model", "ui_focus"):
        doc[block] = {key: _clip(value) for key, value in doc[block].items()}
    return doc


def what_is_this(since_revision: int | None = None) -> dict[str, Any]:
    """What the window last published. `live` says whether that is still on screen."""
    if since_revision is not None:
        _in_range("since_revision", since_revision, 0)
    focus = shared_attention.read_ui_focus(since_revision=since_revision)
    present = bool(focus.get("present"))
    doc: dict[str, Any] = {
        "ok": True,
        "present": present,
        "live": present and focus_is_live(focus),
        "window_open": window_open(focus),
        "revision": int(focus.get("revision") or 0),
    }
    if "unchanged" in focus:
        doc["unchanged"] = bool(focus["unchanged"])
    if present:
        for key in _FOCUS_KEYS:
            doc[key] = _clip(focus.get(key))
    return doc


def inspect(path: str = "focused", plate: int = 1) -> dict[str, Any]:
    """Measure a mesh, or one plate of a project, and read the project's Bambu settings.

    A file that cannot be measured, or a plate the project does not have, is an error.
    """
    source = input_file(path, INPUT_EXTENSIONS)
    _in_range("plate", plate, 1, 64)
    from . import mcp_server, measure
    try:
        project = source.suffix.lower() == ".3mf"
        geometry = measure.project(source, plate, LIST_LIMIT) if project else measure.mesh(source)
        doc = mcp_server.tool_inspect(str(source), plate=plate, geometry=False)
        doc["geometry"] = geometry
    except Exception as error:  # noqa: BLE001 - every engine failure becomes one line
        raise _engine_error(error, source.name) from None
    for key in ("printer", "process", "support_type", "support_style"):  # text the file holds
        if key in doc:
            doc[key] = _clip(doc[key])
    if isinstance(doc.get("filaments"), list):
        doc["filaments_total"] = len(doc["filaments"])
        doc["filaments"] = [_clip(name) for name in doc["filaments"][:16]]
    elif "filaments" in doc:
        doc["filaments"] = _clip(doc["filaments"])
    audit = doc.get("bambu_audit")
    if isinstance(audit, dict):
        audit["reverts"] = [{key: _clip(value) for key, value in revert.items()}
                            for revert in list(audit.get("reverts") or [])[:LIST_LIMIT]]
        audit["errors"] = [one_line(text, 200) for text in list(audit.get("errors") or [])[:3]]
    return doc


def _first(items: Any) -> list[str]:
    return [one_line(item, 200) for item in list(items or [])[:LIST_LIMIT]]


def _require_presets(target: str) -> str | None:
    """The machine preset for an A1 or H2C target, or None for the project's own printer.

    Retargeting copies values out of Bambu Studio's installed presets. Without them the engine
    would quietly write a half-converted project, so the small set refuses instead.
    """
    if target == "source":
        return None
    from . import assemble, mcp_server
    machine = mcp_server._resolve_target_machine(target, None)
    if not (assemble.BBL_SYSTEM / "machine" / f"{machine}.json").is_file():
        raise ToolError(f'Bambu Studio\'s system presets were not found, so printer "{target}" is unavailable. '
                        'Use printer "source".')
    return machine


def _fix_files(path: str, output: str, mode: str, printer: str) -> tuple[Path, Path]:
    """The source and the new file of a `fix` call, checked without opening either."""
    source = input_file(path, INPUT_EXTENSIONS)
    project = source.suffix.lower() == ".3mf"
    meshes = tuple(ext for ext in FIX_OUTPUT_EXTENSIONS if ext != ".3mf")
    if mode == "presets" and not project:
        raise ToolError('mode "presets" needs a .3mf project. Use mode "heal" for a '
                        f"{_listed(MESH_EXTENSIONS)} file.")
    if printer != "source" and (not project or mode == "heal"):
        raise ToolError(f'printer "{printer}" needs a .3mf project and mode "heal_and_presets" or "presets". '
                        'Use printer "source" here.')
    return source, output_file(output, (".3mf",) if project else meshes)


def fix(path: str, output: str, mode: str = "heal_and_presets", printer: str = "source") -> dict[str, Any]:
    """Heal the mesh and/or fix a project's Bambu presets into the new file `output`."""
    started = time.perf_counter()
    source, destination = _fix_files(path, output, mode, printer)
    project = source.suffix.lower() == ".3mf"
    has_settings = project and _project_settings(source) is not None
    if project and not has_settings:
        if printer != "source":
            raise ToolError(f'{one_line(source.name, 80)} has no Bambu settings, so its printer cannot be '
                            'changed. Use printer "source".')
        if mode == "presets":
            raise ToolError(f'{one_line(source.name, 80)} has no Bambu settings to fix. Use mode "heal".')
    try:
        machine = _require_presets(printer)
        with lt.new_file(str(destination)) as staged, _scratch_in(os.path.dirname(staged)):
            if mode == "presets":
                from . import bambu_prepare
                report = bambu_prepare.quick_fix_project(source, staged, machine=machine)
                doc: dict[str, Any] = {
                    "ok": True, "mode": "presets", "source": str(source), "output": str(destination),
                    "machine": report["machine"], "process": report["process"],
                    "reverting_settings": report["reverting_settings"],
                    "changes": _first(report["changes"]), "changes_total": len(report["changes"]),
                }
            else:
                from . import blender
                try:
                    blender_path = blender.find_blender()
                except blender.BlenderNotFound:
                    raise ToolError('Blender is not installed, so Fettle cannot heal a mesh. '
                                    'mode "presets" still works for a .3mf project.') from None
                with_presets = mode == "heal_and_presets" and has_settings
                healed = blender.heal_file(
                    str(source), staged, blender=blender_path, timeout=HEAL_TIMEOUT_S,
                    fix_bambu=with_presets, bambu_machine=machine,
                )
                if not healed.ok:
                    raise ToolError(one_line(f"Fettle could not heal {source.name}: {healed.reason or 'no reason given'}"))
                notes = list(healed.notes or [])
                if mode == "heal_and_presets" and project and not has_settings:
                    notes.insert(0, "This .3mf has no Bambu settings, so only the mesh was checked and repaired.")
                doc = {
                    "ok": True, "mode": "heal_and_presets" if with_presets else "heal",
                    "source": str(source), "output": str(destination),
                    "vertices": healed.vertices, "faces": healed.faces, "validated_closed_mesh": True,
                    "notes": _first(notes), "notes_total": len(notes),
                }
                if destination.suffix.lower() == ".glb":
                    doc["up_axis"] = "y"  # the glTF standard; every other output keeps Z up
    except Exception as error:  # noqa: BLE001 - every engine failure becomes one line
        raise _engine_error(error, source.name) from None
    doc["size_bytes"] = destination.stat().st_size
    doc["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    return doc


def _require_millimetres(source: Path) -> None:
    """Refuse a project in another unit: the plate is in millimetres and `plate_fill` reads no unit."""
    from . import measure
    with zipfile.ZipFile(source) as archive:
        other = sorted(measure.units(archive) - {"millimeter"})
    if other:
        raise ToolError(f"{one_line(source.name, 80)} is not measured in millimetres (its unit: {', '.join(other)}). "
                        "Save it again in Bambu Studio, which writes millimetres.")


def _require_height(plan, printer: str) -> tuple[float, float]:
    """The part's height and the height the printer reaches, in mm. Refuses a part that is taller.

    With two nozzles the lower reach counts, as the plate is where every nozzle reaches.
    """
    from . import measure, plate_fill
    try:
        nozzles = [float(value) for value in plan.cfg.get("extruder_printable_height") or []]
        reach = min([float(plan.cfg["printable_height"]), *nozzles])
        if not math.isfinite(reach):
            raise ValueError(reach)
    except (KeyError, TypeError, ValueError):
        raise ToolError("The project does not say how tall its printer can print, so Fettle cannot tell "
                        "whether the part fits. Save it again in Bambu Studio.") from None
    box = measure._box(plan.points, plate_fill.IDENT[:9])
    height = box[5] - box[2]
    if not height <= reach + 0.01:  # also true for a height that is not a number
        limit = f"{reach:g} mm" + (" with every nozzle" if len(nozzles) > 1 else "")
        raise ToolError(f'The part is {round(height, 2):g} mm tall; printer "{printer}" prints up to {limit}, '
                        "so no copy fits.")
    return height, reach


def _layout(path: str, printer: str, copies: int = 1):
    """The source, its plan, that plan laid out for `copies`, and what a new printer changed.

    Another printer goes through the preset change `fix` uses, which keeps each filament's material
    and says what it replaced. `plate_fill` could convert by itself, but it would put PLA in every
    slot and turn supports on, so it is always handed settings that already suit the printer.
    """
    from . import assemble, bambu_prepare, plate_fill
    source = input_file(path, (".3mf",), focused=False)
    settings = _project_settings(source)
    if settings is None:
        raise ToolError(f"{one_line(source.name, 80)} has no Bambu settings, so its plate is unknown. "
                        "Use a project saved by Bambu Studio.")
    try:
        machine = _require_presets(printer)
        _require_millimetres(source)
        converted, changes = None, []
        if machine and assemble.detect_printer_kind(settings) != printer:
            text, report = bambu_prepare.compute_quick_fix_config(source, machine=machine)
            converted, changes = text.decode("utf-8"), report["changes"]
        plan = plate_fill.Plan(source, settings=converted)
        height, reach = _require_height(plan, printer)
        layout = plan.layout(copies)
    except Exception as error:  # noqa: BLE001 - every engine failure becomes one line
        raise _engine_error(error, source.name) from None
    if layout.free < 1:
        raise ToolError(f'The part does not fit on one plate for printer "{printer}". '
                        f"Use one of: {_listed(PRINTERS)}.")
    facts = {
        "source": str(source), "max_fit": layout.free,
        "part_width_mm": round(layout.part[0], 2), "part_depth_mm": round(layout.part[1], 2),
        "part_height_mm": round(height, 2), "max_height_mm": reach,
        "gap_mm": layout.gap, "printer": printer, "printer_preset": _clip(plan.printer),
        "source_printer_preset": _clip(settings.get("printer_settings_id", "unknown printer")),
    }
    return source, plan, layout, facts, changes


def count_fit(path: str, printer: str = "source") -> dict[str, Any]:
    """How many copies of a one-object project fit on plate 1. Writes nothing."""
    return {"ok": True, **_layout(path, printer)[3]}


def _settings_reset(project: Path | str) -> int:
    """How many settings Bambu Studio would reset on opening `project`."""
    from . import bambu_checks
    audit = bambu_checks.audit_project(project, bambu_checks.DEFAULT_SYSTEM_DIR, 1)
    if audit["reverting_settings"] is None:
        raise ToolError(one_line(f"The filled project failed its check: {'; '.join(audit['errors'])}"))
    return audit["reverting_settings"]


def _fill_files(path: str, count: int, output: str) -> tuple[Path, Path]:
    """The source and the new file of a `fill` call, checked without opening either."""
    _in_range("count", count, 1, MAX_FILL_COUNT)
    return input_file(path, (".3mf",), focused=False), output_file(output, (".3mf",))


def fill(path: str, count: int, output: str, printer: str = "source") -> dict[str, Any]:
    """Write `count` copies of a one-object project on plate 1 into the new file `output`."""
    destination = _fill_files(path, count, output)[1]
    source, plan, layout, facts, changes = _layout(path, printer, count)
    if not layout.fits:
        raise ToolError(f'Only {layout.free} of {count} copies fit on one plate for printer "{printer}" '
                        f"at a {layout.gap:g} mm gap. Ask for {layout.free} or fewer.")
    doc = {"ok": True, "output": str(destination), "copies": count, **facts}
    try:
        with lt.new_file(str(destination)) as staged, _scratch_in(os.path.dirname(staged)):
            plan.write(layout, staged)
            if changes:
                if _settings_reset(staged):
                    raise ToolError(f'The project could not be changed to printer "{printer}" cleanly. '
                                    'Use printer "source".')
                doc.update(changes=_first(changes), changes_total=len(changes))
    except Exception as error:  # noqa: BLE001 - every engine failure becomes one line
        raise _engine_error(error, source.name) from None
    doc["size_bytes"] = destination.stat().st_size
    return doc


# ---- Bounded work --------------------------------------------------------------------------
# What a worker may be asked to run: the handlers that open a mesh or a project.
WORK = {"inspect": inspect, "fix": fix, "count_fit": count_fit, "fill": fill}


def _bounded(name: str, given: dict[str, Any], timeout_s: int, scratch: str | None) -> dict[str, Any]:
    try:
        return bounded.call(name, given, scratch=scratch, timeout_s=timeout_s - 5)
    except (bounded.Refused, bounded.Stopped) as error:
        raise ToolError(str(error)) from None


def _reading(name: str, timeout_s: int):
    """The handler of a read tool: `WORK[name]` in a worker, with a scratch folder of its own."""
    def handler(given: dict[str, Any]) -> dict[str, Any]:
        focused = name == "inspect"
        source = input_file(given.get("path", "focused"), INPUT_EXTENSIONS if focused else (".3mf",), focused=focused)
        try:
            scratch = tempfile.mkdtemp(prefix="fettle-")
        except OSError:
            scratch = None  # nowhere to write: reading a file does not need it
        else:
            lt._partials.add(scratch)  # the folders a stop of the server removes
        try:
            return _bounded(name, {**given, "path": str(source)}, timeout_s, scratch)
        finally:
            if scratch:
                lt._remove(scratch)
                lt._partials.discard(scratch)
    return handler


def _writing(name: str, timeout_s: int):
    """The handler of a new-file tool: `WORK[name]` in a worker that knows only a private path.

    The folder belongs to this process, so it is removed even when the worker had to be killed.
    """
    def handler(given: dict[str, Any]) -> dict[str, Any]:
        if name == "fix":
            source, destination = _fix_files(given["path"], given["output"], given.get("mode", FIX_MODES[0]),
                                             given.get("printer", PRINTERS[0]))
        else:
            source, destination = _fill_files(given["path"], given["count"], given["output"])
        with lt.new_file(str(destination)) as staged:
            try:
                doc = _bounded(name, {**given, "path": str(source), "output": staged}, timeout_s,
                               os.path.dirname(staged))
            except ToolError as error:
                raise ToolError(str(error).replace(staged, str(destination))) from None
        return {**doc, "output": str(destination)}
    return handler


# ---- The tool table -------------------------------------------------------------------------
# A model picks a tool by its description, so each says in everyday words what it is for.
_PROJECT = {"type": "string", "required": True, "description": "A Bambu .3mf project."}
_PRINTER = {"type": "string", "enum": list(PRINTERS),
            "description": "source (default) keeps the project's printer; another keeps the materials and "
                           "lists what changed."}
TOOLS = [
    lt.Tool("fettle_status",
            "Check that Fettle is ready: its version, whether its window is open, and whether Blender "
            "and Bambu Studio are installed.",
            "read", lambda given: status()),
    lt.Tool("fettle_what_is_this",
            "See which file the Fettle window last showed, with its printer and problem count, and "
            "whether it is still showing.",
            "read", lambda given: what_is_this(**given),
            {"since_revision": {"type": "integer",
                                "description": "Revision seen last; the result says if it is unchanged."}}),
    lt.Tool("fettle_inspect",
            "Measure a 3D print file: the size of each part in mm and its triangles, plus a Bambu project's "
            "printer, filaments and settings at risk.",
            "read", _reading("inspect", 60),
            {"path": {"type": "string",
                      "description": "A .3mf, .stl, .obj, .ply, .glb or .gltf file; focused (default) is "
                                     "the one open in Fettle."},
             "plate": {"type": "integer", "description": "The one plate of a project to measure and check, from 1 (default)."}},
            timeout_s=60),
    lt.Tool("fettle_fix",
            "Repair a broken 3D print file and save the result as a new file; a Bambu project can also "
            "get its outdated settings fixed.",
            "new-file", _writing("fix", 300),
            {"path": {"type": "string", "required": True, "description": "The file to repair."},
             "output": {"type": "string", "required": True,
                        "description": "New file; .3mf for a .3mf, otherwise .stl, .obj, .ply or .glb (Y is up in .glb)."},
             "mode": {"type": "string", "enum": list(FIX_MODES),
                      "description": "heal closes the mesh; presets fixes Bambu settings only; default both."},
             "printer": _PRINTER},
            timeout_s=300),
    lt.Tool("fettle_count_fit",
            "Count how many copies of a one-part Bambu project fit on one printer plate, without "
            "writing a file.",
            "read", _reading("count_fit", 60), {"path": _PROJECT, "printer": _PRINTER},
            timeout_s=60),
    lt.Tool("fettle_fill",
            "Fill one printer plate with copies of the part in a one-part Bambu project and save it "
            "as a new project.",
            "new-file", _writing("fill", 120),
            {"path": _PROJECT,
             "count": {"type": "integer", "required": True, "description": f"Copies, 1 to {MAX_FILL_COUNT}."},
             "output": {"type": "string", "required": True, "description": "New .3mf file."},
             "printer": _PRINTER},
            timeout_s=120),
]


def manifest() -> dict[str, Any]:
    """local-app.json, which announces these tools. The copy in the repository goes in the bundle."""
    launcher = ["~/.local/bin/fettle", "mcp", "--slice"]
    return lt.manifest(
        "fettle", "Fettle", SUMMARY, "custom", "open", [*launcher, "slm"], TOOLS, identity=IDENTITY,
        full=[*launcher, "full"], accepts=list(INPUT_EXTENSIONS), makes=list(FIX_OUTPUT_EXTENSIONS),
        network=["127.0.0.1:7423"],
        reads=["~/.local/bin", "~/Library/Application Support/ObjectHealer",
               "~/Library/Application Support/BambuStudio/system/BBL"],
        bundle="/Applications/Fettle.app",
    )


def serve() -> NoReturn:
    """Serve the small set on stdio. A client may point HOME at a scratch folder, so the window's
    focus file is looked up in the account's own home."""
    os.environ.setdefault(shared_attention.FOCUS_ENV_VAR,
                          str(account_home() / "Library/Application Support/ObjectHealer/ui-focus.json"))
    lt.serve(IDENTITY, __version__, TOOLS)
