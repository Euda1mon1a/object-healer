"""Fettle tools over stdio and the command line.

The compact catalog uses small_set and local_tools. The full catalog also
offers plate filling, slicing and offscreen previews. Heavy modules load on use.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, BinaryIO, Literal

from . import __version__, local_model, local_tools, shared_attention, stomata_workload

McpSliceMode = Literal["full", "slm"]

_MAX_MCP_FRAME_BYTES = 2 * 1024 * 1024
_MAX_MCP_HEADERS = 16
_MAX_MCP_HEADER_LINE_BYTES = 1024
_MCP_CONTENT_LENGTH_RE = re.compile(rb"^[0-9]{1,9}$")
SLM_SCHEMA_BYTE_BUDGET = local_tools.LIST_BYTES

# The full slice. `call_tool` below holds its handlers; `fettle tool` uses the same ones.
MCP_BASE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "fettle_status",
        "description": "Check Fettle, Blender, Bambu, Stomata, UI focus & local model.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {"verify_model": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
    },
    {
        "name": "fettle_what_is_this",
        "description": "Read live Fettle GUI focus (tab, file, printer, defects).",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {"since_revision": {"type": "integer", "minimum": 0}},
            "additionalProperties": False,
        },
    },
    {
        "name": "fettle_inspect",
        "description": "Inspect mesh/3MF (or 'focused') size, tris & Bambu reverts.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "focused"},
                "plate": {"type": "integer", "default": 1, "minimum": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fettle_fix",
        "description": "Heal mesh and/or fix Bambu presets (path or 'focused') to new file.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "focused"},
                "output": {"type": "string"},
                "heal_mesh": {"type": "boolean", "default": True},
                "fix_bambu": {"type": "boolean", "default": True},
                "printer": {"type": "string", "enum": ["source", "a1", "h2c"], "default": "source"},
                "nozzle": {"type": "number"},
            },
            "additionalProperties": False,
        },
    },
]

MCP_FULL_EXTRA_TOOLS: list[dict[str, Any]] = [
    {
        "name": "fettle_fill_plate",
        "description": "Plan (dry_run) or write N copies on Plate 1 for source, A1, or H2C.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "count": {"type": "integer", "minimum": 1, "default": 1},
                "output": {"type": "string"},
                "gap": {"type": "number", "default": 4.0},
                "rotate": {"type": "number", "default": 0.0},
                "printer": {"type": "string", "enum": ["source", "a1", "h2c"], "default": "source"},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fettle_prepare_bambu",
        "description": "Export editable 3MF and cold-slice via Bambu Studio CLI for verified time, grams and nozzle.",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "output": {"type": "string"},
                "printer": {"type": "string", "enum": ["source", "a1", "h2c"], "default": "source"},
                "nozzle": {"type": "number"},
                "head": {"type": "string", "enum": ["single", "left", "right", "both"]},
                "plate": {"type": "integer", "default": 1, "minimum": 1},
                "process_overrides": {"type": "object"},
                "orient_mode": {"type": "string", "enum": ["keep", "auto", "strength", "resolution", "balanced"], "default": "keep"},
                "prefer_bed_face": {"type": "string", "enum": ["auto", "-x", "+x", "-y", "+y", "-z", "+z"], "default": "auto"},
            },
            "required": ["path", "output"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fettle_preview_render",
        "description": "Render a 3D, 2.5D, or 2D PNG preview of a mesh or 3MF to a private 0600 file path.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "view": {"type": "string", "enum": ["3d", "2.5d", "2d"], "default": "3d"},
                "plate_mode": {"type": "boolean", "default": True},
                "printer": {"type": "string", "enum": ["source", "a1", "h2c"], "default": "source"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


def normalize_mcp_slice(slice_mode: str | None = "full") -> McpSliceMode:
    cleaned = (slice_mode or "full").strip().lower()
    if cleaned not in {"full", "slm"}:
        raise ValueError(f"Unsupported MCP slice {slice_mode!r}; expected 'full' or 'slm'.")
    return "slm" if cleaned == "slm" else "full"


def get_mcp_tools(slice_mode: str = "full") -> list[dict[str, Any]]:
    if normalize_mcp_slice(slice_mode) == "slm":
        from . import small_set
        return [tool.entry() for tool in small_set.TOOLS]
    return list(MCP_BASE_TOOLS) + list(MCP_FULL_EXTRA_TOOLS)


def slm_schema_bytes() -> int:
    return len(json.dumps({"tools": get_mcp_tools("slm")}, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _compact_setting(value: Any) -> str:
    if isinstance(value, list):
        if len(value) == 1:
            value = value[0]
        else:
            joined = ", ".join(_compact_setting(v) for v in value[:3])
            return f"[{joined}{', …' if len(value) > 3 else ''}]"
    s = str(value)
    if "\n" in s or len(s) > 72:
        return f"({s.count(chr(10)) + 1} lines, {len(s):,} chars)"
    return s


def _resolve_target_machine(printer: str, nozzle: float | None, source_cfg: dict | None = None):
    from . import bambu_profiles
    p = (printer or "source").strip().lower()
    if p == "a1":
        return bambu_profiles.a1_machine_name(nozzle if nozzle is not None else "0.4")
    if p == "h2c":
        return bambu_profiles.h2c_machine_name(nozzle if nozzle is not None else "0.4")
    if source_cfg and source_cfg.get("printer_settings_id"):
        return str(source_cfg["printer_settings_id"])
    return None


def _default_fix_output(src: Path, *, suffix: str = "_fixed") -> Path:
    out = src.with_name(f"{src.stem}{suffix}{src.suffix}")
    n = 2
    while out.exists() or out.is_symlink():
        out = src.with_name(f"{src.stem}{suffix}_{n}{src.suffix}")
        n += 1
    return out


def _resolve_input_path(path: str | None) -> Path:
    if path is None or str(path).strip().lower() in ("", "focused"):
        return shared_attention.resolve_focused_file()
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"File not found: {src}")
    return src


def tool_what_is_this(*, since_revision: int | None = None) -> dict[str, Any]:
    doc = shared_attention.read_ui_focus(since_revision=since_revision)
    return {"ok": True, **doc}


def bundle_root() -> Path | None:
    """The Fettle.app this code runs inside, or None for a source checkout or a wheel."""
    for parent in Path(__file__).resolve().parents:
        if parent.suffix == ".app" and (parent / "Contents" / "Info.plist").is_file():
            return parent
    return None


def bundle_revision(bundle: Path | None) -> str | None:
    """The commit the running bundle was built from, read from its own receipt."""
    if bundle is None:
        return None
    try:
        receipt = json.loads((bundle / "Contents" / "Resources" / "bundle-receipt.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    commit = receipt.get("source_commit") if isinstance(receipt, dict) else None
    return commit[:12] if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None


def _bridge_probes(budget_s: float = 1.2) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ask the loopback bridge about Stomata and the model default together, inside one budget.

    Status has to answer within two seconds even when the bridge accepts and then stalls, so
    the two reads run side by side and a late one is reported as timed out.
    """
    import threading
    import time
    found: dict[str, dict[str, Any]] = {}
    jobs = {
        "stomata": lambda: stomata_workload.probe_status(timeout=0.6),
        "model": lambda: local_model.resolve_model_default(verify_health=False, timeout=1.0),
    }

    def _run(name: str) -> None:
        found[name] = jobs[name]()

    threads = [threading.Thread(target=_run, args=(name,), name=f"fettle-status-{name}", daemon=True)
               for name in jobs]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + budget_s
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    stomata = found.get("stomata") or {"reachable": False, "active_count": 0, "detail": "Timed out"}
    model_info = found.get("model") or {
        "reachable": False, "app": local_model.APP_ID, "source": "", "selection": None,
        "health_verified": False, "router_url": "", "error": "The local model bridge did not answer in time",
    }
    return stomata, model_info


def tool_status(*, verify_model: bool = False) -> dict[str, Any]:
    from . import bambu_prepare, bambu_profiles, blender, small_set
    try:
        blender_path = str(blender.find_blender())
    except blender.BlenderNotFound:
        blender_path = ""
    bambu_app = "/Applications/BambuStudio.app" if Path("/Applications/BambuStudio.app").is_dir() else (
        str(bambu_prepare.BAMBU_STUDIO) if bambu_prepare.BAMBU_STUDIO.is_file() else ""
    )
    if verify_model:
        # Asked for by name (full slice and `fettle tool status --verify-model`): this also reads
        # the model backend's /health, so it keeps its longer, one-after-another timeouts.
        stomata = stomata_workload.probe_status(timeout=0.6)
        model_info = local_model.resolve_model_default(verify_health=True, timeout=1.5)
    else:
        stomata, model_info = _bridge_probes()
    sel = model_info.get("selection") or {}
    focus = shared_attention.read_ui_focus()
    ui_focus: dict[str, Any] = {
        "present": bool(focus.get("present")),
        "live": bool(focus.get("present")) and small_set.focus_is_live(focus),
        "revision": int(focus.get("revision") or 0),
    }
    if ui_focus["present"]:
        ui_focus.update({
            "active_tab": focus.get("active_tab"),
            "selected_path": focus.get("selected_path"),
            "output_path": focus.get("output_path"),
            "target_printer": focus.get("target_printer"),
            "updated_at": focus.get("updated_at"),
        })
    bundle = bundle_root()
    return {
        "ok": True,
        "app": "Fettle",
        "version": __version__,
        "revision": bundle_revision(bundle),
        "bundle": str(bundle) if bundle else None,
        "app_installed": Path("/Applications/Fettle.app").is_dir(),
        "window_open": small_set.window_open(focus),
        "blender": blender_path or None,
        "bambu_studio": bambu_app or None,
        "bambu_presets": (bambu_profiles.DEFAULT_SYSTEM_DIR / "machine").is_dir(),
        "stomata": {"reachable": stomata["reachable"], "active_count": stomata["active_count"], "detail": stomata["detail"]},
        "local_model": {
            "reachable": model_info["reachable"],
            "app": model_info["app"],
            "source": model_info["source"],
            "id": sel.get("id"),
            "label": sel.get("label"),
            "model": sel.get("model"),
            "revision": str(sel.get("revision") or "")[:12] or None,
            "health_verified": model_info["health_verified"],
            "router_url": model_info["router_url"],
            "error": model_info["error"] or None,
        },
        "ui_focus": ui_focus,
        "mcp_slm_bytes": slm_schema_bytes(),
    }


def tool_inspect(path: str | None = "focused", *, plate: int = 1, geometry: bool = True) -> dict[str, Any]:
    """`geometry=False` leaves out the preview-grade size, for a caller that measures exactly."""
    src = _resolve_input_path(path)
    ext = src.suffix.lower()
    result: dict[str, Any] = {
        "ok": True,
        "path": str(src),
        "format": ext.lstrip("."),
        "size_bytes": src.stat().st_size,
    }
    if ext == ".3mf":
        from . import assemble as asm, bambu_checks, plate_fill as pf
        with zipfile.ZipFile(src) as zf:
            names = set(zf.namelist())
            result["has_bambu_settings"] = "Metadata/project_settings.config" in names
            if result["has_bambu_settings"]:
                cfg = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
                result["printer"] = cfg.get("printer_settings_id")
                result["printer_kind"] = asm.detect_printer_kind(cfg)
                result["process"] = cfg.get("print_settings_id")
                result["filaments"] = cfg.get("filament_settings_id") or []
                result["support_enabled"] = str(cfg.get("enable_support", "0")) == "1"
                result["support_type"] = cfg.get("support_type")
                result["support_style"] = cfg.get("support_style")
        if result.get("has_bambu_settings"):
            aud = bambu_checks.audit_project(src, bambu_checks.DEFAULT_SYSTEM_DIR, plate=int(plate))
            reverts = [
                {
                    "preset": r["preset"], "key": r["key"],
                    "project": _compact_setting(r["project"]),
                    "gui_will_use": _compact_setting(r["gui_will_use"]),
                }
                for r in (aud.get("reverts") or [])[:16]
            ]
            result["bambu_audit"] = {
                "gui_parity_passed": bool(aud.get("gui_parity_passed")),
                "reverting_settings": aud.get("reverting_settings"),
                "errors": aud.get("errors") or [],
                "reverts": reverts,
            }
        if not geometry:
            return result
        # Fast bounding-box & triangle count via mesh_preview loader (no PyQt6 needed!)
        try:
            from . import mesh_preview as mp
            scene = mp.load_preview_scene(src, max_tris=600)
            if not scene.error:
                w, d, h = scene.size_mm
                result["geometry"] = {
                    "vertices": scene.raw_vertices,
                    "faces": scene.raw_faces,
                    "size_mm": [round(w, 2), round(d, 2), round(h, 2)],
                    "parts": len(scene.parts),
                }
        except Exception:
            pass
    elif geometry:
        from . import mesh_preview as mp
        scene = mp.load_preview_scene(src, max_tris=600)
        if scene.error:
            raise ValueError(scene.error)
        w, d, h = scene.size_mm
        result["geometry"] = {
            "vertices": scene.raw_vertices,
            "faces": scene.raw_faces,
            "size_mm": [round(w, 2), round(d, 2), round(h, 2)],
        }
    return result


def tool_fix(
    path: str | None = "focused",
    *,
    output: str | None = None,
    heal_mesh: bool = True,
    fix_bambu: bool = True,
    printer: str = "source",
    nozzle: float | None = None,
) -> dict[str, Any]:
    import time
    t0 = time.perf_counter()
    src = _resolve_input_path(path)
    dst = Path(output).expanduser().absolute() if output else _default_fix_output(src)
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"Refusing to overwrite existing file: {dst}")

    ext = src.suffix.lower()
    target_machine = _resolve_target_machine(printer, nozzle) if printer != "source" else None
    if heal_mesh:
        from . import blender
        b = blender.find_blender()
        res = blender.heal_file(
            str(src), str(dst), blender=b,
            fix_bambu=(bool(fix_bambu) and ext == ".3mf"),
            bambu_machine=target_machine,
        )
        if not res.ok:
            raise RuntimeError(res.reason or "Mesh repair failed")
        return {
            "ok": True,
            "mode": "heal_and_fix" if (fix_bambu and ext == ".3mf") else "heal",
            "source": str(src),
            "output": str(res.output),
            "vertices": res.vertices,
            "faces": res.faces,
            "notes": list(res.notes or []),
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
        }
    if ext != ".3mf":
        raise ValueError("Preset quick-fix requires a .3mf file (set heal_mesh=true for raw meshes).")
    from . import bambu_prepare
    qf = bambu_prepare.quick_fix_project(src, dst, machine=target_machine)
    return {
        "ok": True,
        "mode": "quick_fix",
        "source": str(src),
        "output": qf["output"],
        "machine": qf["machine"],
        "process": qf["process"],
        "reverting_settings": qf["reverting_settings"],
        "changes": qf["changes"],
        "elapsed_seconds": qf["elapsed_seconds"],
    }


def tool_fill_plate(
    path: str,
    *,
    count: int = 1,
    output: str | None = None,
    gap: float = 4.0,
    rotate: float = 0.0,
    printer: str = "source",
    dry_run: bool = True,
) -> dict[str, Any]:
    from . import plate_fill as pf
    src = Path(path).expanduser().resolve()
    plan = pf.Plan(src)
    lay = plan.layout(int(count), gap=float(gap), rotate=float(rotate), printer=printer)
    resp: dict[str, Any] = {
        "ok": bool(lay.fits),
        "source": str(src),
        "fits": bool(lay.fits),
        "requested": int(count),
        "placed": len(lay.xfs),
        "max_fit": lay.free,
        "part_mm": [round(lay.part[0], 2), round(lay.part[1], 2)],
        "printer": lay.printer,
        "summary": lay.summary(),
        "dry_run": bool(dry_run),
    }
    if not dry_run:
        if not lay.fits:
            raise ValueError(lay.summary())
        dst = Path(output).expanduser().absolute() if output else plan.default_output(int(count))
        out = plan.write(lay, dst)
        resp["output"] = str(out)
    return resp


def tool_prepare_bambu(
    path: str,
    output: str,
    *,
    printer: str = "source",
    nozzle: float | None = None,
    head: str | None = None,
    plate: int = 1,
    process_overrides: dict[str, str] | None = None,
    orient_mode: str = "keep",
    prefer_bed_face: str = "auto",
) -> dict[str, Any]:
    from . import bambu_prepare, bambu_profiles
    src = Path(path).expanduser().resolve()
    dst = Path(output).expanduser().absolute()
    cfg = bambu_prepare._settings(src)
    machine = _resolve_target_machine(printer, nozzle, source_cfg=cfg)
    info = bambu_profiles.machine_info(bambu_prepare.DEFAULT_SYSTEM_DIR, machine)
    process = cfg.get("print_settings_id")
    if machine != cfg.get("printer_settings_id"):
        compat = bambu_profiles.compatible_processes(bambu_prepare.DEFAULT_SYSTEM_DIR, machine)
        if compat and process not in compat:
            process = info.get("default_print_profile") or compat[0]
    eff_head = head
    if eff_head is None:
        eff_head = "single" if info["heads"] == ["single"] else "right"
    eff_nozzle = nozzle
    if eff_nozzle is None and info.get("nozzle_diameters"):
        eff_nozzle = float(info["nozzle_diameters"][0])
    rep = bambu_prepare.prepare_project(
        src, dst, machine=machine, process=process, head=eff_head, nozzle=eff_nozzle,
        plate=int(plate), process_overrides=process_overrides or {},
        orient_mode=orient_mode, prefer_bed_face=prefer_bed_face,
    )
    out = {
        "ok": True,
        "output": rep["output"],
        "plate": rep["plate"],
        "machine": machine,
        "process": process,
        "prediction_seconds": rep["prediction_seconds"],
        "weight_grams": rep["weight_grams"],
        "reverting_settings": rep["reverting_settings"],
        "startup_checked": rep["startup_checked"],
        "used_nozzles": rep.get("used_nozzles") or [],
    }
    if "orientation" in rep:
        out["orientation"] = rep["orientation"]
    return out


def tool_preview_render(
    path: str,
    *,
    view: str = "3d",
    plate_mode: bool = True,
    printer: str = "source",
) -> dict[str, Any]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from . import mesh_preview as mp

    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"File not found: {src}")
    app = QApplication.instance() or QApplication([])
    widget = mp.MeshPreviewWidget(title=src.name, plate_mode=bool(plate_mode))
    widget.resize(720, 480)
    target = None if printer == "source" else printer
    widget.load_file(src, target_printer=target, sync=True)
    widget.set_view_mode(view if view in ("3d", "2.5d", "2d") else "3d")
    app.processEvents()
    fd, out_path = tempfile.mkstemp(prefix="fettle-preview-", suffix=".png")
    os.close(fd)
    os.chmod(out_path, 0o600)
    pm = widget.grab()
    ok = pm.save(out_path, "PNG")
    scene = widget.canvas._scene
    widget.close()
    if not ok:
        raise RuntimeError("Failed to save rendered preview PNG")
    return {
        "ok": True,
        "source": str(src),
        "view": view,
        "png_path": out_path,
        "size_mm": [round(x, 2) for x in scene.size_mm] if scene else None,
        "faces": scene.raw_faces if scene else 0,
    }


def call_tool(tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    params = dict(args or {})
    if tool_name == "fettle_status":
        return tool_status(verify_model=bool(params.get("verify_model", False)))
    if tool_name == "fettle_what_is_this":
        since = params.get("since_revision")
        return tool_what_is_this(since_revision=int(since) if since is not None else None)
    if tool_name == "fettle_inspect":
        return tool_inspect(params.get("path", "focused"), plate=int(params.get("plate", 1)))
    if tool_name == "fettle_fix":
        return tool_fix(
            params.get("path", "focused"),
            output=params.get("output"),
            heal_mesh=bool(params.get("heal_mesh", True)),
            fix_bambu=bool(params.get("fix_bambu", True)),
            printer=str(params.get("printer", "source")),
            nozzle=float(params["nozzle"]) if params.get("nozzle") is not None else None,
        )
    if tool_name == "fettle_fill_plate":
        return tool_fill_plate(
            str(params["path"]),
            count=int(params.get("count", 1)),
            output=params.get("output"),
            gap=float(params.get("gap", 4.0)),
            rotate=float(params.get("rotate", 0.0)),
            printer=str(params.get("printer", "source")),
            dry_run=bool(params.get("dry_run", True)),
        )
    if tool_name == "fettle_prepare_bambu":
        return tool_prepare_bambu(
            str(params["path"]),
            str(params["output"]),
            printer=str(params.get("printer", "source")),
            nozzle=float(params["nozzle"]) if params.get("nozzle") is not None else None,
            head=params.get("head"),
            plate=int(params.get("plate", 1)),
            process_overrides=params.get("process_overrides"),
            orient_mode=str(params.get("orient_mode", "keep")),
            prefer_bed_face=str(params.get("prefer_bed_face", "auto")),
        )
    if tool_name == "fettle_preview_render":
        return tool_preview_render(
            str(params["path"]),
            view=str(params.get("view", "3d")),
            plate_mode=bool(params.get("plate_mode", True)),
            printer=str(params.get("printer", "source")),
        )
    raise ValueError(f"Unknown tool: {tool_name}")


def dispatch_mcp_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method = str(msg.get("method") or "")
    req_id = msg.get("id")
    if req_id is None and method.startswith("notifications/"):
        return None
    tools = get_mcp_tools("full")
    allowed = {t["name"] for t in tools}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fettle-mcp-full", "version": __version__},
                "instructions": (
                    "Fettle local 3D-print repair & Bambu Studio workbench. "
                    "Never overwrites inputs; writes new files only and never sends prints to printers."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    tool_name = str(params.get("name") or "")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if tool_name not in allowed:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Tool {tool_name!r} unavailable in 'full' slice."},
        }
    try:
        doc = call_tool(tool_name, args)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(doc, indent=2)}], "isError": not bool(doc.get("ok", True))},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}], "isError": True},
        }


def _write_mcp_frame(out_stream: BinaryIO, payload: dict[str, Any], *, use_headers: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if use_headers:
        out_stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
        out_stream.write(encoded)
    else:
        out_stream.write(encoded + b"\n")
    out_stream.flush()


def serve_mcp_stdio(
    *,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """Serve the full slice. ``small_set.serve`` serves the small one."""
    inp = in_stream or sys.stdin.buffer
    out = out_stream or sys.stdout.buffer
    while True:
        raw_line = inp.readline(_MAX_MCP_FRAME_BYTES + 1)
        if not raw_line:
            break
        stripped = raw_line.strip()
        if not stripped:
            continue
        use_headers = stripped.lower().startswith(b"content-length:")
        if use_headers:
            raw_len = stripped.split(b":", 1)[1].strip()
            if not _MCP_CONTENT_LENGTH_RE.fullmatch(raw_len):
                _write_mcp_frame(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Content-Length"}}, use_headers=True)
                continue
            length = int(raw_len)
            if length <= 0 or length > _MAX_MCP_FRAME_BYTES:
                _write_mcp_frame(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Frame out of bounds"}}, use_headers=True)
                break
            hdr_count = 0
            while hdr_count < _MAX_MCP_HEADERS:
                hdr = inp.readline(_MAX_MCP_HEADER_LINE_BYTES + 1)
                hdr_count += 1
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            payload_bytes = inp.read(length)
            if not payload_bytes or len(payload_bytes) < length:
                break
        else:
            if len(stripped) > _MAX_MCP_FRAME_BYTES:
                _write_mcp_frame(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Frame too large"}}, use_headers=False)
                continue
            payload_bytes = stripped

        try:
            msg = json.loads(payload_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _write_mcp_frame(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, use_headers=use_headers)
            continue
        resp = dispatch_mcp_request(msg)
        if resp is not None:
            _write_mcp_frame(out, resp, use_headers=use_headers)
    return 0


def client_config_snippet() -> dict[str, Any]:
    cmd = str(Path.home() / ".local/bin/fettle")
    return {
        "slm_schema_bytes": slm_schema_bytes(),
        "slm_budget_bytes": SLM_SCHEMA_BYTE_BUDGET,
        "codex_toml": f'[mcp_servers.fettle]\ntool_timeout_sec = 330\ncommand = "{cmd}"\nargs = ["mcp", "--slice", "full"]\n',
        "antigravity_json": {"fettle": {"command": cmd, "args": ["mcp", "--slice", "full"]}},
        "local_slm_mcp": {"command": cmd, "args": ["mcp", "--slice", "slm"]},
        "shell_cli": f"{cmd} tool focus  |  {cmd} tool inspect MODEL.3mf  |  {cmd} tool fix MODEL.3mf",
    }
