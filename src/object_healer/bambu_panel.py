"""Prepare a saved Bambu project with Fettle's native slicer workflow."""
from datetime import datetime
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PyQt6.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from . import bambu_checks, bambu_prepare, bambu_profiles, blender, orient, plate_fill, theme
from .bambu_profiles import preset_name
from .mesh_preview import MeshPreviewWidget

ORIENT_MODE_BUTTONS: tuple[tuple[str, str], ...] = (
    ("keep", "Keep"),
    ("auto", "Auto"),
    ("strength", "Strength"),
    ("resolution", "Resolution"),
    ("balanced", "Balanced"),
)
ORIENT_FACE_CHOICES: tuple[tuple[str, str], ...] = tuple(
    (face, orient.FACE_LABELS.get(face, face)) for face in orient.BED_FACES
)

FUNCTIONAL_OVERRIDES: dict[str, str] = {
    "enable_support": "1",
    "support_type": "tree(auto)",
    "support_style": "tree_hybrid",
    "sparse_infill_pattern": "gyroid",
    "wall_loops": "3",
}
TREE_HYBRID_OVERRIDES: dict[str, str] = {
    "enable_support": "1",
    "support_type": "tree(auto)",
    "support_style": "tree_hybrid",
}
LIGHT_DECORATIVE_OVERRIDES: dict[str, str] = {
    "enable_support": "1",
    "support_type": "tree(auto)",
    "support_style": "tree_hybrid",
    "sparse_infill_pattern": "lightning",
    "wall_loops": "2",
}
NORMAL_SUPPORT_OVERRIDES: dict[str, str] = {
    "enable_support": "1",
    "support_type": "normal(auto)",
}
_HIGH_IMPACT_PROCESS_KEYS: tuple[str, ...] = (
    "support_interface_filament",
    "support_top_z_distance",
    "support_bottom_z_distance",
    "support_style",
    "support_type",
    "support_threshold_angle",
    "enable_support",
    "sparse_infill_pattern",
    "sparse_infill_density",
    "wall_loops",
    "layer_height",
    "brim_type",
    "raft_layers",
)
_MACHINE_SLUG_RE = re.compile(
    r"(?:bambu\s+lab\s+)?([a-z0-9]+(?:\s+mini)?)\s+(\d+)\.(\d+)\s*nozzle",
    re.IGNORECASE,
)
_SAFE_TAG_RE = re.compile(r"[^a-z0-9]+")
CHROMOPHORE_APP = Path("/Applications/Chromophore.app")
ZERONINE_APP = Path("/Applications/ZeroNine.app")
ZERONINE_CLI = Path.home() / ".local" / "bin" / "zeronine"
WATCH_INTERVAL_MS = 2500


def _load_shared_attention():
    try:
        from . import shared_attention
        return shared_attention
    except Exception:
        return None


def _child_env() -> dict[str, str]:
    try:
        from . import stomata_workload
        cleaner = getattr(stomata_workload, "clean_subprocess_env", None)
        if callable(cleaner):
            return cleaner()
    except Exception:
        pass
    return dict(os.environ)


def _file_signature(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    sa = _load_shared_attention()
    if sa is not None and hasattr(sa, "file_signature"):
        try:
            return sa.file_signature(path)
        except Exception:
            pass
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _app_supports_extension(app_path: Path, ext: str) -> bool:
    """Return True if app_path bundle exists and declares support for ext (or is a test fixture without Info.plist)."""
    bundle = Path(app_path)
    if not bundle.is_dir():
        return False
    sa = _load_shared_attention()
    if sa is not None and hasattr(sa, "app_supports_extension"):
        try:
            return bool(sa.app_supports_extension(bundle, ext))
        except Exception:
            pass
    plist = bundle / "Contents" / "Info.plist"
    target = ext.lower().lstrip(".")
    if not plist.is_file():
        return target == "3mf"
    try:
        data = plistlib.loads(plist.read_bytes())
    except Exception:
        return False
    for entry in data.get("CFBundleDocumentTypes") or []:
        if not isinstance(entry, dict):
            continue
        exts = [str(e).lower().lstrip(".") for e in (entry.get("CFBundleTypeExtensions") or [])]
        if "*" in exts or target in exts:
            return True
        utis = {str(u).lower() for u in (entry.get("LSItemContentTypes") or [])}
        if utis & {"public.data", "public.item", "public.content"}:
            return True
        if target == "3mf" and any("3mf" in u for u in utis):
            return True
    return False


def _find_zeronine_cli() -> Path | None:
    if ZERONINE_CLI.is_file():
        return ZERONINE_CLI
    found = shutil.which("zeronine")
    return Path(found) if found else None


def _format_mm2_delta(value: float) -> str:
    if abs(value) < 0.05:
        return "0"
    if abs(value) < 10.0:
        return f"{value:+.1f}"
    return f"{value:+.0f}"


def _concise_orient_reason(reason: str) -> str:
    """Shorten orient.py's verbose reason for 1-line readout while preserving its plain-English cue."""
    text = " ".join(str(reason or "").split())
    if not text:
        return ""
    if "; " in text and "part(s) rotated" in text:
        text = text.split("; ", 1)[1]
    if "bed " in text and "oh " in text:
        oh_idx = text.find("oh ")
        open_idx = text.rfind("(", 0, oh_idx)
        semi = text.find("; ", oh_idx)
        if open_idx >= 0 and semi > open_idx:
            depth = 0
            close_idx = -1
            for i in range(open_idx, len(text)):
                ch = text[i]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        close_idx = i
                        break
            if close_idx > semi:
                cue = text[semi + 2:close_idx].strip()
                if cue:
                    text = cue
    if text.startswith("filename indicates "):
        text = text[len("filename indicates "):]
    if len(text) > 54:
        text = text[:51].rstrip() + "…"
    return text


def _format_orient_readout(analysis: dict) -> str:
    """Build a crisp 1-line readout showing mode, bed face, mm² deltas, and plain-English reason."""
    req = str(analysis.get("requested_mode") or "keep").lower()
    resolved = str(analysis.get("resolved_mode") or req).capitalize()
    face = str(analysis.get("selected_face") or "auto")
    face_txt = orient.FACE_LABELS.get(face, face.upper()) if face else "Keep"
    bed_delta = float(analysis.get("bed_contact_delta_mm2", 0.0) or 0.0)
    ovh_delta = float(analysis.get("overhang_delta_mm2", 0.0) or 0.0)
    reason = _concise_orient_reason(str(analysis.get("reason") or ""))
    head = f"Auto → {resolved}" if req == "auto" else resolved
    deltas = f"bed {_format_mm2_delta(bed_delta)} / ovh {_format_mm2_delta(ovh_delta)} mm²"
    parts = [f"{head} · {face_txt}", deltas]
    if reason:
        parts.append(reason)
    return " · ".join(parts)


def _format_orient_tooltip(analysis: dict) -> str:
    req = str(analysis.get("requested_mode") or "keep").lower()
    resolved = str(analysis.get("resolved_mode") or req)
    face = str(analysis.get("selected_face") or "auto")
    face_txt = orient.FACE_LABELS.get(face, face)
    cur_bed = float(analysis.get("current_bed_contact_mm2", 0.0) or 0.0)
    new_bed = float(analysis.get("bed_contact_mm2", 0.0) or 0.0)
    cur_ovh = float(analysis.get("current_overhang_area_mm2", 0.0) or 0.0)
    new_ovh = float(analysis.get("overhang_area_mm2", 0.0) or 0.0)
    rotated = int(analysis.get("rotated_objects", 0) or 0)
    skipped = int(analysis.get("skipped_objects", 0) or 0)
    reason = str(analysis.get("reason") or "").strip()
    lines = [
        f"Mode: {req} → {resolved} · Face: {face_txt}",
        f"Bed contact: {cur_bed:.1f} → {new_bed:.1f} mm² ({new_bed - cur_bed:+.1f})",
        f"Overhang area: {cur_ovh:.1f} → {new_ovh:.1f} mm² ({new_ovh - cur_ovh:+.1f})",
        f"Objects: {rotated} rotated, {skipped} kept",
    ]
    if reason:
        lines.append(f"Reason: {reason}")
    return "\n".join(lines)


def _format_orient_report_line(orient_report: dict) -> str:
    req = str(orient_report.get("requested_mode") or "keep").lower()
    resolved = str(orient_report.get("resolved_mode") or req)
    face = str(orient_report.get("selected_face") or "auto")
    face_txt = orient.FACE_LABELS.get(face, face)
    bed_delta = float(orient_report.get("bed_contact_delta_mm2", 0.0) or 0.0)
    ovh_delta = float(orient_report.get("overhang_delta_mm2", 0.0) or 0.0)
    rotated = int(orient_report.get("rotated_objects", 0) or 0)
    skipped = int(orient_report.get("skipped_objects", 0) or 0)
    reason = " ".join(str(orient_report.get("reason") or "").split())
    tail = f" — {reason}" if reason else ""
    return (
        f"Orientation: {req} → {resolved} · {face_txt} · "
        f"bed {_format_mm2_delta(bed_delta)} mm² · ovh {_format_mm2_delta(ovh_delta)} mm² · "
        f"{rotated} rotated, {skipped} kept{tail}"
    )


def _format_duration(seconds: int) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_delta_duration(base_seconds: int, cand_seconds: int) -> str:
    diff = int(round(cand_seconds)) - int(round(base_seconds))
    if diff == 0:
        pct = " (0%)" if base_seconds > 0 else ""
        return f"0s{pct}"
    sign = "+" if diff > 0 else "-"
    pct_part = ""
    if base_seconds > 0:
        pct = int(round((diff / base_seconds) * 100))
        pct_str = f"{pct:+d}%" if pct != 0 else "0%"
        pct_part = f" ({pct_str})"
    return f"{sign}{_format_duration(abs(diff))}{pct_part}"


def _format_delta_grams(base_grams: float, cand_grams: float) -> str:
    diff = float(cand_grams) - float(base_grams)
    if abs(diff) < 1e-9:
        pct = " (0%)" if base_grams > 0 else ""
        return f"0 g{pct}"
    sign = "+" if diff > 0 else "-"
    pct_part = ""
    if base_grams > 0:
        pct = int(round((diff / base_grams) * 100))
        pct_str = f"{pct:+d}%" if pct != 0 else "0%"
        pct_part = f" ({pct_str})"
    return f"{sign}{abs(diff):.1f} g{pct_part}"


def _format_nozzles(used_nozzles: list[dict]) -> str:
    parts = []
    for tool in used_nozzles or []:
        if isinstance(tool, dict) and tool.get("nozzle_mm") is not None:
            head = str(tool.get("head") or "nozzle")
            parts.append(f"{head} {float(tool['nozzle_mm']):g} mm")
    return ", ".join(parts) if parts else "unspecified"


def _compare_prepared(baseline: dict, candidate: dict) -> dict:
    base_sec = int(baseline.get("prediction_seconds", 0))
    cand_sec = int(candidate.get("prediction_seconds", 0))
    base_g = float(baseline.get("weight_grams", 0.0))
    cand_g = float(candidate.get("weight_grams", 0.0))
    reverts = int(candidate.get("reverting_settings", 0))
    base_nozzles = baseline.get("used_nozzles") or []
    cand_nozzles = candidate.get("used_nozzles") or []
    nozzle_match = base_nozzles == cand_nozzles
    base_nozzle_txt = _format_nozzles(base_nozzles)
    cand_nozzle_txt = _format_nozzles(cand_nozzles)
    if nozzle_match:
        nozzle_txt = f"nozzle/head match ({cand_nozzle_txt})"
    else:
        nozzle_txt = f"nozzle/head changed ({base_nozzle_txt} → {cand_nozzle_txt})"
    delta_time = _format_delta_duration(base_sec, cand_sec)
    delta_grams = _format_delta_grams(base_g, cand_g)
    reverts_txt = f"{reverts} reverts"
    base_time = _format_duration(base_sec)
    cand_time = _format_duration(cand_sec)
    base_g_txt = f"{base_g:g} g"
    cand_g_txt = f"{cand_g:g} g"
    return {
        "delta_seconds": cand_sec - base_sec,
        "delta_grams": round(cand_g - base_g, 4),
        "delta_time_text": delta_time,
        "delta_grams_text": delta_grams,
        "reverts": reverts,
        "reverts_text": reverts_txt,
        "nozzle_match": nozzle_match,
        "nozzle_text": nozzle_txt,
        "base_summary": f"{base_time} · {base_g_txt}",
        "cand_summary": f"{cand_time} · {cand_g_txt}",
        "delta_line": f"Δ time {delta_time} · Δ grams {delta_grams} · {reverts_txt} · {nozzle_txt}",
        "report_lines": [
            "",
            "Baseline vs. Candidate",
            f"  Baseline:  {base_time} · {base_g_txt} · {base_nozzle_txt}",
            f"  Candidate: {cand_time} · {cand_g_txt} · {cand_nozzle_txt}",
            f"  Delta:     Δ time {delta_time} · Δ grams {delta_grams} · {reverts_txt} · {nozzle_txt}",
        ],
    }


def _inspect_source(source, system_dir, plate):
    with ZipFile(source) as archive:
        config = json.loads(archive.read("Metadata/project_settings.config"))
    try:
        audit = bambu_checks.audit_project(source, system_dir, plate=plate)
    except Exception as exc:
        audit = {"gui_parity_passed": False, "errors": [str(exc)], "reverts": []}
    return config, audit


def _presets(config):
    slots = config.get("filament_settings_id") or []
    if not isinstance(slots, list):
        raise ValueError("Expected a Bambu filament preset list in the saved project.")
    names = [config.get("print_settings_id"), *slots, config.get("printer_settings_id")]
    names = [preset_name(config, slot, name) for slot, name in enumerate(names)]
    materials = set(names[1:-1])
    return names[-1] or "", names[0] or "", materials.pop() if len(materials) == 1 else ""


def _overrides(text):
    values = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value or key in values:
            raise ValueError(f"Use one unique key=value per line. Check {line!r}.")
        values[key] = value
    return values


def _escape_button_text(text: str) -> str:
    return str(text or "").replace("&", "&&")


def _short_printer_name(name: str) -> str:
    s = " ".join(str(name or "").split())
    if s.startswith("Bambu Lab "):
        s = s[len("Bambu Lab "):]
    if s.endswith(" nozzle"):
        s = s[:-len(" nozzle")]
    return s


def _short_process_name(name: str) -> str:
    s = " ".join(str(name or "").split())
    if " @BBL " in s:
        s = s.split(" @BBL ", 1)[0].strip()
    elif " @" in s:
        s = s.split(" @", 1)[0].strip()
    return s


def _short_filament_name(name: str) -> str:
    s = " ".join(str(name or "").split())
    if " @BBL " in s:
        s = s.split(" @BBL ", 1)[0].strip()
    elif " @" in s:
        s = s.split(" @", 1)[0].strip()
    return s


def _machine_slug(machine: str) -> str:
    m = _MACHINE_SLUG_RE.search(str(machine or ""))
    if not m:
        return ""
    model = _SAFE_TAG_RE.sub("_", m.group(1).strip().lower()).strip("_")
    return f"{model}_{m.group(2)}{m.group(3)}"


def _next_available_path(path: Path) -> Path:
    """Return path or an auto-numbered sibling (_2, _3, …) that does not yet exist."""
    candidate = Path(path)
    if not (candidate.exists() or candidate.is_symlink()):
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix or ".3mf"
    m = re.match(r"^(.*)_(\d+)$", stem)
    if m and int(m.group(2)) >= 2:
        root, n = m.group(1), int(m.group(2)) + 1
    else:
        root, n = stem, 2
    out = candidate.with_name(f"{root}_{n}{suffix}")
    while out.exists() or out.is_symlink():
        n += 1
        out = candidate.with_name(f"{root}_{n}{suffix}")
    return out


def _destination(source, *, machine: str = "", mode: str = "", plate: int | None = None, tags=()):
    src = Path(source)
    has_meta = bool(machine or mode or plate is not None or tags)
    if not has_meta:
        base = src.stem + "_prepared"
    else:
        parts: list[str] = []
        m_slug = _machine_slug(machine)
        if m_slug:
            parts.append(m_slug)
        for raw_tag in (tags or ()):
            clean = _SAFE_TAG_RE.sub("_", str(raw_tag or "").strip().lower()).strip("_")
            if clean and clean not in parts:
                parts.append(clean)
        if plate is not None and int(plate) >= 1:
            parts.append(f"p{int(plate)}")
        mode_slug = _SAFE_TAG_RE.sub("_", str(mode or "").strip().lower()).strip("_") or "prepared"
        parts.append(mode_slug)
        base = "_".join([src.stem, *parts])
    output = src.with_name(base + ".3mf")
    n = 2
    while output.exists() or output.is_symlink():
        output = src.with_name(f"{base}_{n}.3mf")
        n += 1
    return output


def _load_project_plates(source: Path) -> list[dict]:
    """Read plate metadata for a 3MF via bambu_prepare.list_project_plates with a safe XML fallback."""
    helper = getattr(bambu_prepare, "list_project_plates", None)
    if callable(helper):
        try:
            plates = helper(source)
            if isinstance(plates, list) and plates:
                return plates
        except Exception:
            pass
    try:
        with ZipFile(source) as zf:
            if "Metadata/model_settings.config" not in zf.namelist():
                return [{"id": 1, "name": "", "object_ids": [], "object_names": []}]
            root = ET.fromstring(zf.read("Metadata/model_settings.config"))
    except Exception:
        return [{"id": 1, "name": "", "object_ids": [], "object_names": []}]
    obj_names: dict[str, str] = {}
    for obj in root.findall("object"):
        oid = obj.get("id") or ""
        name = next((m.get("value") or "" for m in obj.findall("metadata") if m.get("key") == "name"), "")
        if oid:
            obj_names[oid] = name
    plates: list[dict] = []
    for pl in root.findall("plate"):
        meta = {m.get("key"): (m.get("value") or "") for m in pl.findall("metadata")}
        try:
            pid = int(meta.get("plater_id") or 1)
        except ValueError:
            continue
        oids: list[str] = []
        for inst in pl.findall("model_instance"):
            oid = next((m.get("value") or "" for m in inst.findall("metadata") if m.get("key") == "object_id"), "")
            if oid and oid not in oids:
                oids.append(oid)
        plates.append({
            "id": pid,
            "name": " ".join(meta.get("plater_name", "").split()),
            "object_ids": oids,
            "object_names": [obj_names.get(oid, f"object_{oid}") for oid in oids],
        })
    plates.sort(key=lambda p: int(p["id"]))
    return plates or [{"id": 1, "name": "", "object_ids": [], "object_names": []}]


def _format_plate_label(plate_info: dict) -> str:
    pid = int(plate_info.get("id") or 1)
    name = " ".join(str(plate_info.get("name") or "").split())
    oids = plate_info.get("object_ids") or []
    count = len(oids)
    part_txt = f" ({count} part{'s' if count != 1 else ''})" if count else ""
    if name:
        return f"Plate {pid} · {name}{part_txt}"
    return f"Plate {pid}{part_txt}"


def _extract_source_process_diff_keys(config: dict | None) -> list[str]:
    if not isinstance(config, dict):
        return []
    diff = config.get("different_settings_to_system")
    if not isinstance(diff, list) or not diff:
        return []
    raw = str(diff[0] or "")
    keys = [k.strip() for k in raw.split(";") if k.strip()]
    prio = {k: i for i, k in enumerate(_HIGH_IMPACT_PROCESS_KEYS)}
    return sorted(dict.fromkeys(keys), key=lambda k: (prio.get(k, len(prio)), k))


def _matching_override_chip(overrides: dict[str, str]) -> str | None:
    if not overrides:
        return None
    if all(overrides.get(k) == v for k, v in FUNCTIONAL_OVERRIDES.items()):
        return "Functional"
    if all(overrides.get(k) == v for k, v in LIGHT_DECORATIVE_OVERRIDES.items()):
        return "Light Decorative"
    if all(overrides.get(k) == v for k, v in TREE_HYBRID_OVERRIDES.items()):
        return "Tree Hybrid"
    if (
        all(overrides.get(k) == v for k, v in NORMAL_SUPPORT_OVERRIDES.items())
        and overrides.get("support_style") != "tree_hybrid"
    ):
        return "Normal"
    return None


def _describe_process_overrides(overrides: dict[str, str]) -> tuple[list[str], list[str]]:
    if not overrides:
        return [], []
    desc: list[str] = []
    warns: list[str] = []
    used: set[str] = set()
    if overrides.get("enable_support") == "1":
        used.add("enable_support")
        stype = overrides.get("support_type", "")
        sstyle = overrides.get("support_style", "")
        if stype == "tree(auto)" and sstyle == "tree_hybrid":
            desc.append("tree_hybrid supports")
            used.update(("support_type", "support_style"))
        elif stype == "normal(auto)":
            desc.append("normal auto supports")
            used.add("support_type")
        elif stype:
            desc.append(f"{stype} supports")
            used.add("support_type")
        else:
            desc.append("supports on")
    elif overrides.get("enable_support") == "0":
        desc.append("supports off")
        used.add("enable_support")
    if "sparse_infill_pattern" in overrides:
        pat = overrides["sparse_infill_pattern"]
        used.add("sparse_infill_pattern")
        if pat.lower() == "lightning":
            desc.append("lightning infill (hollow/decorative)")
            warns.append("Lightning infill is hollow/decorative — use Functional (gyroid, 3 walls) for mechanical parts.")
        else:
            desc.append(f"{pat} infill")
    if "sparse_infill_density" in overrides:
        desc.append(f"{overrides['sparse_infill_density']} infill")
        used.add("sparse_infill_density")
    if "wall_loops" in overrides:
        desc.append(f"{overrides['wall_loops']} walls")
        used.add("wall_loops")
    if "layer_height" in overrides:
        desc.append(f"{overrides['layer_height']} mm layers")
        used.add("layer_height")
    for k, v in overrides.items():
        if k not in used:
            desc.append(f"{k}={v}")
    return desc, warns


def _format_height_mm(val: float) -> str:
    return f"{val:.0f}" if abs(val) >= 10.0 else f"{val:.1f}"


def _build_planned_changes(
    *,
    source_presets: dict[str, str],
    source_config: dict | None,
    selected_machine: str,
    selected_process: str,
    selected_filament: str,
    process_overrides: dict[str, str],
    material_overrides: dict[str, str],
    overrides_error: str,
    plate: int,
    plate_count: int,
    orient_mode: str,
    orient_all_plates: bool,
    orient_analysis: dict | None,
    heal_mesh: bool,
) -> dict:
    lines: list[str] = []
    warns: list[str] = []
    short_bits: list[str] = []
    src_m = source_presets.get("machine", "")
    src_p = source_presets.get("process", "")
    src_f = source_presets.get("filament", "")
    slots = (source_config or {}).get("filament_settings_id") or []
    slot_count = len(slots) if isinstance(slots, list) else 0

    if selected_machine and src_m and selected_machine != src_m:
        m_line = f"Printer: {_short_printer_name(src_m)} → {_short_printer_name(selected_machine)}"
        if not selected_filament and slot_count > 1:
            m_line += f" ({slot_count} filament slots auto-remapped)"
        lines.append(m_line)
        short_bits.append(_short_printer_name(selected_machine))
    elif selected_machine and not src_m:
        lines.append(f"Printer: {_short_printer_name(selected_machine)}")
        short_bits.append(_short_printer_name(selected_machine))

    proc_changed = bool(selected_process and src_p and selected_process != src_p)
    if proc_changed:
        lines.append(f"Process: {_short_process_name(src_p)} → {_short_process_name(selected_process)}")
        short_bits.append(_short_process_name(selected_process))
        diff_keys = _extract_source_process_diff_keys(source_config)
        cleared = [k for k in diff_keys if k not in process_overrides]
        if cleared:
            preview_keys = ", ".join(cleared[:3])
            more = ", …" if len(cleared) > 3 else ""
            warns.append(
                f"Changing process clears {len(cleared)} custom source override"
                f"{'s' if len(cleared) != 1 else ''} (incl. {preview_keys}{more})."
            )

    if selected_filament and selected_filament != src_f:
        scope_f = f"all {slot_count} slots" if slot_count > 1 else "slot 1"
        lines.append(f"Material ({scope_f}): {_short_filament_name(selected_filament)}")

    if overrides_error:
        warns.append(f"Override syntax error: {overrides_error}")
    else:
        if process_overrides:
            chip = _matching_override_chip(process_overrides)
            ov_desc, ov_warns = _describe_process_overrides(process_overrides)
            prefix = f"Overrides ({chip})" if chip else "Overrides"
            lines.append(f"{prefix}: {', '.join(ov_desc)}")
            warns.extend(ov_warns)
            short_bits.append(chip or f"{len(process_overrides)} overrides")
        if material_overrides:
            mat_desc = ", ".join(f"{k}={v}" for k, v in material_overrides.items())
            lines.append(f"Material overrides: {mat_desc}")

    scope_lbl = "All plates" if orient_all_plates else (f"Plate {plate} only" if plate_count > 1 else f"Plate {plate}")
    if orient_mode != "keep":
        resolved = str((orient_analysis or {}).get("resolved_mode") or orient_mode).capitalize()
        objs = (orient_analysis or {}).get("objects") or []
        rotated_parts: list[str] = []
        tall_warn = False
        for obj in objs:
            if not isinstance(obj, dict) or obj.get("skipped"):
                continue
            face = str(obj.get("selected_face") or "-z").lower()
            if face in ("-z", "keep", ""):
                continue
            name = str(obj.get("name") or f"object_{obj.get('object_id', '?')}")
            cur_m = obj.get("current_metrics") or {}
            sel_m = obj.get("selected_metrics") or {}
            if "height_mm" in cur_m and "height_mm" in sel_m:
                ch, nh = float(cur_m["height_mm"]), float(sel_m["height_mm"])
                rotated_parts.append(f"{name}: {_format_height_mm(ch)} → {_format_height_mm(nh)} mm")
                if nh > ch * 1.6 and (nh - ch) > 40.0:
                    tall_warn = True
            else:
                rotated_parts.append(f"{name} ({orient.FACE_LABELS.get(face, face)})")
        if rotated_parts:
            shown = ", ".join(rotated_parts[:3])
            extra = f" (+{len(rotated_parts) - 3} more)" if len(rotated_parts) > 3 else ""
            lines.append(f"Orientation ({scope_lbl} · {resolved}): {shown}{extra}")
            short_bits.append(f"orient {resolved.lower()}")
            if tall_warn:
                warns.append("Orientation stands a part significantly taller — inspect Preview before slicing.")
        elif orient_analysis is not None:
            rot_n = int(orient_analysis.get("rotated_objects", 0) or 0)
            if rot_n > 0:
                lines.append(f"Orientation ({scope_lbl} · {resolved}): {rot_n} part(s) rotated")
                short_bits.append(f"orient {resolved.lower()}")
            else:
                lines.append(f"Orientation ({scope_lbl} · {resolved}): keep as saved (0 parts rotated)")
        else:
            lines.append(f"Orientation ({scope_lbl} · {resolved}): ready to analyze")
    elif lines:
        lines.append("Orientation: Keep as saved")

    if heal_mesh:
        lines.append("Mesh heal: Blender manifold check & repair (Quick Fix)")
        short_bits.append("mesh heal")

    has_changes = bool(lines or warns)
    if not has_changes:
        lines = ["No preset, override, or orientation changes queued."]
        tone = "clean"
        badge = "No changes"
    elif warns:
        tone = "warn"
        badge = f"{len(warns)} warning{'s' if len(warns) != 1 else ''}"
    else:
        tone = "active"
        n_chg = sum(1 for ln in lines if not ln.startswith("Orientation: Keep as saved"))
        badge = f"{n_chg} change{'s' if n_chg != 1 else ''}"
    return {
        "lines": lines,
        "warnings": warns,
        "has_changes": has_changes,
        "tone": tone,
        "badge": badge,
        "short_summary": " · ".join(short_bits) if short_bits else "Preset refresh",
    }


class _Work(QThread):
    def __init__(self, run_job, parent):
        super().__init__(parent)
        self.run_job = run_job
        self.result = None
        self.error = ""

    def run(self):
        try:
            self.result = self.run_job()
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


def _ordered_machines(names):
    priority = list(bambu_profiles.A1_MACHINES) + list(bambu_profiles.H2C_MACHINES)
    seen = set()
    ordered = []
    for name in priority:
        if name in names and name not in seen:
            ordered.append(name)
            seen.add(name)
    for name in sorted(names):
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    return ordered


def _format_setting_value(value) -> str:
    """Format a Bambu setting value concisely without flooding the report with raw G-code."""
    if isinstance(value, list):
        if len(value) == 1:
            value = value[0]
        else:
            joined = ", ".join(_format_setting_value(v) for v in value[:4])
            return f"[{joined}{', …' if len(value) > 4 else ''}]"
    s = str(value)
    if "\n" in s or len(s) > 88:
        lines = s.count("\n") + 1
        first = s.splitlines()[0].strip()[:44]
        return f"({lines} lines, {len(s):,} chars: {first}…)" if first else f"({lines} lines, {len(s):,} chars)"
    return s


def _bed_dimensions_label(area, height=""):
    box = plate_fill.poly_box(area or [])
    if not box:
        return ""
    w, d = box[2] - box[0], box[3] - box[1]
    dims = f"{w:g}×{d:g}"
    if height:
        try:
            dims += f"×{float(height):g}"
        except ValueError:
            pass
    return f"{dims} mm"


def _set_combo_items(combo: QComboBox, items: list[str], keep_text: str | None = None):
    edit = combo.lineEdit()
    text = edit.text() if keep_text is None else keep_text
    combo.blockSignals(True)
    edit.blockSignals(True)
    combo.clear()
    combo.addItems(items)
    idx = combo.findText(text) if text else -1
    combo.setCurrentIndex(idx)
    if idx < 0:
        edit.setText(text)
    completer = QCompleter(items, combo)
    completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    completer.setFilterMode(Qt.MatchFlag.MatchContains)
    combo.setCompleter(completer)
    edit.blockSignals(False)
    combo.blockSignals(False)


class BambuPanel(QWidget):
    ui_focus_changed = pyqtSignal(dict)
    worker_state_changed = pyqtSignal(bool, str)

    def __init__(self, system_dir=None, on_send_to_fill=None, on_send_to_heal=None):
        super().__init__()
        self.system_dir = Path(system_dir or bambu_checks.DEFAULT_SYSTEM_DIR)
        self._on_send_to_fill = on_send_to_fill
        self._on_send_to_heal = on_send_to_heal
        self.source = None
        self.worker = None
        self._output = None
        self._profile_cache = {}
        self._machine_info = None
        self._all_machines = []
        self._all_processes = []
        self._all_filaments = []
        self._baseline: dict | None = None
        self._last_prepared: dict | None = None
        self._source_sig: tuple[int, int] | None = None
        self._pending_source_sig: tuple[int, int] | None = None
        self._focus_status: str = "idle"
        self._last_revert_count: int | None = None
        self._source_config: dict | None = None
        self._source_presets: dict[str, str] = {"machine": "", "process": "", "filament": ""}
        self._project_plates: list[dict] = []
        self._syncing_plate: bool = False
        self.orient_mode: str = "keep"
        self._orient_all_plates: bool = False
        self._orient_analysis: dict | None = None
        self._orient_analysis_cache: dict[tuple, dict] = {}
        self._custom_destination: bool = False
        self._last_auto_dest: str = ""
        self._last_written_output: Path | None = None
        self._pending_dest_was_auto: bool = True
        self._pending_plan_summary: str = ""
        self._preview_source_mode: str = "source"
        self._session_outputs: list[dict] = []
        self._selected_output_index: int | None = None
        self._session_output_btns: list[QPushButton] = []
        self._active_override_chip: str | None = None
        self._planned_state: dict = {}
        self._watch_timer = QTimer(self)
        self._watch_timer.setInterval(WATCH_INTERVAL_MS)
        self._watch_timer.timeout.connect(self.check_source_changed)
        self.setAcceptDrops(True)
        self._make_form()

    def _fallback_names(self, kind: str) -> list[str]:
        folder = self.system_dir / kind
        if not folder.is_dir():
            return []
        return sorted(
            p.stem for p in folder.glob("*.json")
            if " template " not in p.stem and not p.stem.startswith("fdm_")
        )

    def _make_form(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        split = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(split, 1)

        self.inputs = QWidget(objectName="inspector")
        left = QVBoxLayout(self.inputs)
        left.setContentsMargins(20, 14, 20, 14)
        left.setSpacing(8)

        src_hdr = QHBoxLayout()
        src_hdr.addWidget(QLabel("SOURCE PROJECT", objectName="section"))
        src_hdr.addStretch()
        latest = QPushButton("Latest from Bambu")
        latest.setObjectName("clear")
        latest.setCursor(Qt.CursorShape.PointingHandCursor)
        latest.clicked.connect(self.use_latest)
        src_hdr.addWidget(latest)
        left.addLayout(src_hdr)

        src_card = QFrame()
        src_card.setObjectName("card")
        src_layout = QVBoxLayout(src_card)
        src_layout.setContentsMargins(12, 10, 12, 10)
        src_layout.setSpacing(8)
        self.source_name = QLabel("Choose or drop a saved Bambu .3mf project.")
        self.source_name.setTextFormat(Qt.TextFormat.PlainText)
        self.source_name.setWordWrap(True)
        src_layout.addWidget(self.source_name)
        choose = QPushButton("Choose 3MF…")
        choose.setCursor(Qt.CursorShape.PointingHandCursor)
        choose.clicked.connect(self.choose)
        src_layout.addWidget(choose)
        left.addWidget(src_card)

        left.addWidget(QLabel("TARGET PRESETS", objectName="section"))

        # Quick first-class Bambu Lab A1 & H2C nozzle buttons
        self.quick_machine_btns: dict[str, QPushButton] = {}
        self._all_machines = _ordered_machines(
            bambu_profiles.list_machines(self.system_dir, cache=self._profile_cache)
        )
        self._all_processes = self._fallback_names("process")
        self._all_filaments = self._fallback_names("filament")
        installed_set = set(self._all_machines)

        for label_prefix, nozzles, builder in (
            ("A1", bambu_profiles.A1_NOZZLES, bambu_profiles.a1_machine_name),
            ("H2C", bambu_profiles.H2C_NOZZLES, bambu_profiles.h2c_machine_name),
        ):
            row = QHBoxLayout()
            row.setSpacing(5)
            for size in nozzles:
                machine_name = builder(size)
                btn = QPushButton(f"{label_prefix} {size}")
                btn.setProperty("class", "chip")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setToolTip(f"Select {machine_name}")
                if installed_set and machine_name not in installed_set:
                    btn.setEnabled(False)
                btn.clicked.connect(partial(self.select_machine, machine_name))
                self.quick_machine_btns[machine_name] = btn
                row.addWidget(btn)
            left.addLayout(row)

        self.machine_badge = QLabel("Select a Bambu Lab A1 or H2C printer preset.", objectName="muted")
        self.machine_badge.setWordWrap(True)
        left.addWidget(self.machine_badge)

        form = QFormLayout()
        form.setSpacing(7)
        self.preset_combos: dict[str, QComboBox] = {}
        self.preset_fields: dict[str, QLineEdit] = {}
        initial_lists = {
            "machine": self._all_machines,
            "process": self._all_processes,
            "filament": self._all_filaments,
        }
        placeholders = {
            "machine": "Installed printer preset",
            "process": "Compatible process preset",
            "filament": "Blank keeps per-slot presets",
        }
        for kind, label in (("machine", "Printer"), ("process", "Process"), ("filament", "Material")):
            combo = QComboBox()
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(18)
            field = combo.lineEdit()
            field.setPlaceholderText(placeholders[kind])
            _set_combo_items(combo, initial_lists[kind], keep_text="")
            self.preset_combos[kind] = combo
            self.preset_fields[kind] = field
            form.addRow(label, combo)
        self.preset_combos["machine"].activated.connect(self._on_machine_activated)
        self.preset_fields["machine"].editingFinished.connect(self._on_machine_edited)
        self.preset_combos["process"].activated.connect(self._on_secondary_preset_changed)
        self.preset_fields["process"].editingFinished.connect(lambda: self._on_secondary_preset_changed(0))
        self.preset_combos["filament"].activated.connect(self._on_secondary_preset_changed)
        self.preset_fields["filament"].editingFinished.connect(lambda: self._on_secondary_preset_changed(0))
        left.addLayout(form)

        note = QLabel(
            "Changing a preset uses its system defaults. Leave material blank to preserve each slot "
            "(auto-remapped when nozzle or printer changes), or pick one for every slot.",
            objectName="muted",
        )
        note.setWordWrap(True)
        left.addWidget(note)

        left.addWidget(QLabel("PLATE & ROUTING", objectName="section"))
        routing = QFormLayout()
        routing.setSpacing(7)
        self.plate_combo = QComboBox()
        self.plate_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.plate_combo.setMinimumContentsLength(16)
        self.plate_combo.addItem("Plate 1", 1)
        self.plate_combo.currentIndexChanged.connect(self._on_plate_combo_changed)
        self.plate = QSpinBox(self.inputs)
        self.plate.setRange(1, 999)
        self.plate.setVisible(False)
        self.plate.valueChanged.connect(self._on_plate_spin_changed)
        routing.addRow("Plate", self.plate_combo)
        self.head = QComboBox()
        self.head.addItem("Choose expected head", None)
        self.head.addItem("Single nozzle", "single")
        self.head.addItem("Right (H2C)", "right")
        self.head.addItem("Left (H2C)", "left")
        self.head.addItem("Both (H2C)", "both")
        routing.addRow("Head", self.head)
        self.nozzle = QLineEdit()
        self.nozzle.setPlaceholderText("Diameter in mm")
        self.head.currentIndexChanged.connect(self._diameter_hint)
        routing.addRow("Nozzle (mm)", self.nozzle)
        left.addLayout(routing)

        self.plate_hint = QLabel("Scopes preview, slice verification, and 'This plate' orientation.", objectName="muted")
        self.plate_hint.setWordWrap(True)
        left.addWidget(self.plate_hint)

        self.head_hint = QLabel("", objectName="muted")
        self.head_hint.setWordWrap(True)
        left.addWidget(self.head_hint)

        self.process_edits = QPlainTextEdit()
        self.material_edits = QPlainTextEdit()
        left.addWidget(QLabel("Process overrides"))
        self.override_chips: dict[str, QPushButton] = {}
        chip_rows = (
            (
                ("Functional", "Strong mechanical parts: tree_hybrid supports, gyroid infill, 3 walls",
                 dict(FUNCTIONAL_OVERRIDES)),
                ("Light Decorative", "Hollow decorative print: tree_hybrid supports, lightning infill, 2 walls",
                 dict(LIGHT_DECORATIVE_OVERRIDES)),
                ("Tree Hybrid", "Upgrade tight low-layer overhangs to tree_hybrid supports",
                 dict(TREE_HYBRID_OVERRIDES)),
            ),
            (
                ("Normal", "Switch to normal automatic supports", dict(NORMAL_SUPPORT_OVERRIDES)),
                ("Clear", "Clear process overrides", None),
            ),
        )
        for row_specs in chip_rows:
            chip_row = QHBoxLayout()
            chip_row.setSpacing(4)
            for chip_lbl, chip_tip, chip_vals in row_specs:
                chip = QPushButton(chip_lbl)
                chip.setProperty("class", "chip")
                chip.setToolTip(chip_tip)
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(partial(self._apply_support_preset, chip_vals))
                self.override_chips[chip_lbl] = chip
                chip_row.addWidget(chip)
            chip_row.addStretch()
            left.addLayout(chip_row)
        self.process_edits.setPlaceholderText("One key=value per line, e.g. layer_height=0.30")
        self.process_edits.setFixedHeight(58)
        self.process_edits.textChanged.connect(self._on_overrides_changed)
        left.addWidget(self.process_edits)

        left.addWidget(QLabel("Material overrides"))
        self.material_edits.setPlaceholderText("One key=value per line, e.g. filament_bridge_speed=65")
        self.material_edits.setFixedHeight(50)
        self.material_edits.textChanged.connect(self._on_overrides_changed)
        left.addWidget(self.material_edits)
        left.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.inputs)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(368)
        scroll.setMaximumWidth(440)
        split.addWidget(scroll)

        stage = QWidget()
        right = QVBoxLayout(stage)
        right.setContentsMargins(18, 8, 18, 8)
        right.setSpacing(5)

        self.reload_banner = QFrame()
        self.reload_banner.setObjectName("reloadBanner")
        rb_row = QHBoxLayout(self.reload_banner)
        rb_row.setContentsMargins(10, 6, 10, 6)
        rb_row.setSpacing(8)
        self.reload_banner_label = QLabel("Project changed on disk — reload to inspect latest")
        self.reload_banner_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reload_banner_label.setStyleSheet(
            f"color: {theme.ACCENT_HI}; font-size: 12px; font-weight: 600; border: none;"
        )
        rb_row.addWidget(self.reload_banner_label, 1)
        self.reload_btn = QPushButton("Reload (⌘R)")
        self.reload_btn.setProperty("class", "pillWarn")
        self.reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reload_btn.clicked.connect(self.reload_source)
        rb_row.addWidget(self.reload_btn)
        self.reload_banner.setVisible(False)
        right.addWidget(self.reload_banner)

        out_hdr = QHBoxLayout()
        out_hdr.setSpacing(8)
        out_hdr.addWidget(QLabel("OUTPUT PROJECT", objectName="section"))
        self.dest_hint = QLabel(
            "Auto-named by action (_quickfix / _sliced)",
            objectName="muted",
        )
        self.dest_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.dest_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
        out_hdr.addWidget(self.dest_hint, 1)
        self.last_output_label = QLabel("", objectName="muted")
        self.last_output_label.setTextFormat(Qt.TextFormat.PlainText)
        self.last_output_label.setStyleSheet(f"color: {theme.GOOD}; font-size: 11px; font-weight: 600;")
        self.last_output_label.setVisible(False)
        out_hdr.addWidget(self.last_output_label)
        right.addLayout(out_hdr)

        output_row = QHBoxLayout()
        self.destination = QLineEdit()
        self.destination.setPlaceholderText("Next .3mf output path (auto-named from settings)")
        self.destination.textEdited.connect(self._on_destination_edited)
        output_row.addWidget(self.destination, 1)
        self.save_as = QPushButton("Save as…")
        self.save_as.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_as.clicked.connect(self.choose_destination)
        output_row.addWidget(self.save_as)
        right.addLayout(output_row)

        self.planned_strip = QFrame()
        self.planned_strip.setObjectName("plannedStrip")
        ps_col = QVBoxLayout(self.planned_strip)
        ps_col.setContentsMargins(10, 6, 10, 6)
        ps_col.setSpacing(3)
        ps_hdr = QHBoxLayout()
        ps_hdr.setSpacing(6)
        ps_title = QLabel("PLANNED CHANGES", objectName="section")
        ps_title.setStyleSheet("border: none;")
        ps_hdr.addWidget(ps_title)
        ps_hdr.addStretch()
        self.planned_badge = QLabel("No changes")
        self.planned_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.planned_badge.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; font-weight: 600; border: none;")
        ps_hdr.addWidget(self.planned_badge)
        ps_col.addLayout(ps_hdr)
        self.planned_label = QLabel("No preset, override, or orientation changes queued.")
        self.planned_label.setTextFormat(Qt.TextFormat.PlainText)
        self.planned_label.setWordWrap(True)
        self.planned_label.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 11.5px; border: none;")
        ps_col.addWidget(self.planned_label)
        self.planned_warn_label = QLabel("")
        self.planned_warn_label.setTextFormat(Qt.TextFormat.PlainText)
        self.planned_warn_label.setWordWrap(True)
        self.planned_warn_label.setStyleSheet(
            f"color: {theme.ACCENT_HI}; font-size: 11.5px; font-weight: 600; border: none;"
        )
        self.planned_warn_label.setVisible(False)
        ps_col.addWidget(self.planned_warn_label)
        self.planned_strip.setVisible(False)
        right.addWidget(self.planned_strip)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.audit_btn = QPushButton("Check settings")
        self.audit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.audit_btn.clicked.connect(self.inspect)
        actions.addWidget(self.audit_btn)
        self.quick_fix_btn = QPushButton("Quick Fix (<5s) · Patch Only", objectName="quickFix")
        self.quick_fix_btn.setToolTip(
            "Fast local patch (<5s, no Bambu Studio slice): refreshes stale templates (0 reverts), "
            "applies preset/override/orientation changes, and optionally heals mesh geometry."
        )
        self.quick_fix_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.quick_fix_btn.clicked.connect(self.quick_fix)
        actions.addWidget(self.quick_fix_btn)
        self.build_btn = QPushButton("Prepare && Slice (Verify Plate)", objectName="go")
        self.build_btn.setToolTip(
            "Full verification: exports via Bambu Studio CLI, cold-slices the selected plate for time/grams, "
            "and verifies nozzle and startup G-code."
        )
        self.build_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.build_btn.clicked.connect(self.prepare)
        actions.addWidget(self.build_btn)
        right.addLayout(actions)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(10)
        self.heal_mesh_chk = QCheckBox("Also heal mesh during Quick Fix")
        self.heal_mesh_chk.setToolTip("Also heal mesh geometry during Quick Fix (checks & fixes self-intersections)")
        self.heal_mesh_chk.setChecked(False)
        self.heal_mesh_chk.toggled.connect(lambda _v: self._refresh_planned_changes())
        meta_row.addWidget(self.heal_mesh_chk)
        self.action_help = QLabel(
            "Quick Fix: local patch (<5s, no slice) · Prepare & Slice: Bambu CLI export & plate verify",
            objectName="muted",
        )
        self.action_help.setTextFormat(Qt.TextFormat.PlainText)
        self.action_help.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
        meta_row.addWidget(self.action_help, 1)
        right.addLayout(meta_row)

        orient_box = QFrame()
        orient_box.setObjectName("orientStrip")
        ob_col = QVBoxLayout(orient_box)
        ob_col.setContentsMargins(10, 4, 10, 4)
        ob_col.setSpacing(3)
        orient_row = QHBoxLayout()
        orient_row.setSpacing(4)
        orient_lbl = QLabel("ORIENTATION", objectName="section")
        orient_lbl.setStyleSheet("border: none; margin-right: 4px;")
        orient_row.addWidget(orient_lbl)
        self.orient_mode_btns: dict[str, QPushButton] = {}
        for mode_key, mode_lbl in ORIENT_MODE_BUTTONS:
            btn = QPushButton(mode_lbl)
            btn.setProperty("class", "chipOn" if mode_key == self.orient_mode else "chip")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(
                "Keep existing saved orientation (no rotation)"
                if mode_key == "keep"
                else f"Orient parts with {mode_lbl} policy when running Quick Fix or Prepare & Slice"
            )
            btn.clicked.connect(partial(self.select_orient_mode, mode_key))
            self.orient_mode_btns[mode_key] = btn
            orient_row.addWidget(btn)
        scope_sep = QLabel("·")
        scope_sep.setStyleSheet(f"color: {theme.TEXT_MUTED}; border: none; margin: 0 2px;")
        orient_row.addWidget(scope_sep)
        self.orient_scope_btns: dict[str, QPushButton] = {}
        for scope_key, scope_lbl, scope_tip in (
            ("plate", "This plate", "Orient only the selected plate"),
            ("all", "All plates", "Orient parts across every plate in the project"),
        ):
            sbtn = QPushButton(scope_lbl)
            sbtn.setProperty("class", "chipOn" if (scope_key == "plate") else "chip")
            sbtn.setCursor(Qt.CursorShape.PointingHandCursor)
            sbtn.setToolTip(scope_tip)
            sbtn.clicked.connect(partial(self.select_orient_scope, scope_key == "all"))
            self.orient_scope_btns[scope_key] = sbtn
            orient_row.addWidget(sbtn)
        orient_row.addStretch()
        tie_lbl = QLabel("Tie-break")
        tie_lbl.setStyleSheet(f"font-size: 11px; color: {theme.TEXT_SECONDARY}; border: none; margin-left: 4px;")
        orient_row.addWidget(tie_lbl)
        self.orient_face_combo = QComboBox()
        self.orient_face_combo.setMinimumWidth(110)
        self.orient_face_combo.setStyleSheet("padding: 3px 6px; font-size: 11px;")
        self.orient_face_combo.setToolTip(
            "Preferred bed-contact face when top orientations tie (e.g. -X for anatomical left)"
        )
        for face_key, face_lbl in ORIENT_FACE_CHOICES:
            self.orient_face_combo.addItem(face_lbl, face_key)
        self.orient_face_combo.currentIndexChanged.connect(self._on_orient_face_changed)
        orient_row.addWidget(self.orient_face_combo)
        ob_col.addLayout(orient_row)

        self.orient_readout = QLabel("Kept as saved — no rotation.")
        self.orient_readout.setObjectName("orientReadout")
        self.orient_readout.setTextFormat(Qt.TextFormat.PlainText)
        self.orient_readout.setWordWrap(False)
        self.orient_readout.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; border: none;")
        ob_col.addWidget(self.orient_readout)
        right.addWidget(orient_box)

        vsplit = QSplitter(Qt.Orientation.Vertical)
        preview_box = QWidget()
        prev_col = QVBoxLayout(preview_box)
        prev_col.setContentsMargins(0, 0, 0, 0)
        prev_col.setSpacing(4)
        prev_bar = QHBoxLayout()
        prev_bar.setSpacing(6)
        self.preview_source_btn = QPushButton("Source")
        self.preview_source_btn.setProperty("class", "segOn")
        self.preview_source_btn.setStyleSheet("padding: 2px 9px; font-size: 11px;")
        self.preview_source_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_source_btn.setToolTip("Preview the original loaded source project")
        self.preview_source_btn.clicked.connect(lambda: self.set_preview_source("source", preserve_camera=True))
        prev_bar.addWidget(self.preview_source_btn)
        self.preview_prepared_btn = QPushButton("Prepared")
        self.preview_prepared_btn.setProperty("class", "seg")
        self.preview_prepared_btn.setStyleSheet("padding: 2px 9px; font-size: 11px;")
        self.preview_prepared_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_prepared_btn.setToolTip("Preview the selected generated output file (preserves camera angle)")
        self.preview_prepared_btn.setEnabled(False)
        self.preview_prepared_btn.clicked.connect(lambda: self.set_preview_source("prepared", preserve_camera=True))
        prev_bar.addWidget(self.preview_prepared_btn)
        self.preview_plate_label = QLabel("", objectName="muted")
        self.preview_plate_label.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_plate_label.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 11px;")
        prev_bar.addWidget(self.preview_plate_label, 1)
        prev_col.addLayout(prev_bar)

        self.preview = MeshPreviewWidget(title="PROJECT & PLATE PREVIEW", plate_mode=True)
        self.preview.canvas.setMinimumHeight(140)
        self.preview.setMinimumHeight(180)
        self.preview.view_mode_changed.connect(lambda _m: self._emit_ui_focus())
        prev_col.addWidget(self.preview, 1)
        vsplit.addWidget(preview_box)

        report_box = QWidget()
        rep_col = QVBoxLayout(report_box)
        rep_col.setContentsMargins(0, 4, 0, 0)
        rep_col.setSpacing(4)

        self.session_outputs_strip = QFrame()
        self.session_outputs_strip.setObjectName("sessionStrip")
        so_col = QVBoxLayout(self.session_outputs_strip)
        so_col.setContentsMargins(8, 4, 8, 4)
        so_col.setSpacing(3)
        so_hdr = QHBoxLayout()
        so_hdr.setSpacing(6)
        so_title = QLabel("SESSION OUTPUTS", objectName="section")
        so_title.setStyleSheet("border: none;")
        so_hdr.addWidget(so_title)
        self.session_outputs_count = QLabel("0 files")
        self.session_outputs_count.setTextFormat(Qt.TextFormat.PlainText)
        self.session_outputs_count.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; border: none;")
        so_hdr.addWidget(self.session_outputs_count)
        so_hdr.addStretch()
        so_hint = QLabel("Click any run to inspect its report & 3D preview")
        so_hint.setTextFormat(Qt.TextFormat.PlainText)
        so_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; border: none;")
        so_hdr.addWidget(so_hint)
        so_col.addLayout(so_hdr)
        self.session_outputs_list_widget = QWidget()
        self.session_outputs_list_widget.setStyleSheet("background: transparent;")
        self.session_outputs_layout = QVBoxLayout(self.session_outputs_list_widget)
        self.session_outputs_layout.setContentsMargins(0, 0, 0, 0)
        self.session_outputs_layout.setSpacing(2)
        self.session_outputs_scroll = QScrollArea()
        self.session_outputs_scroll.setWidgetResizable(True)
        self.session_outputs_scroll.setWidget(self.session_outputs_list_widget)
        self.session_outputs_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_outputs_scroll.setFixedHeight(28)
        so_col.addWidget(self.session_outputs_scroll)
        self.session_outputs_strip.setVisible(False)
        rep_col.addWidget(self.session_outputs_strip)

        self.compare_strip = QFrame()
        self.compare_strip.setObjectName("compareStrip")
        cs_col = QVBoxLayout(self.compare_strip)
        cs_col.setContentsMargins(10, 5, 10, 5)
        cs_col.setSpacing(2)
        cs_hdr = QHBoxLayout()
        cs_hdr.setSpacing(6)
        self.compare_title = QLabel("BASELINE", objectName="section")
        self.compare_title.setStyleSheet("border: none;")
        cs_hdr.addWidget(self.compare_title)
        cs_hdr.addStretch()
        self.pin_baseline_btn = QPushButton("Pin baseline")
        self.pin_baseline_btn.setProperty("class", "chip")
        self.pin_baseline_btn.setToolTip("Pin the latest Prepare & Slice result as the new baseline")
        self.pin_baseline_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_baseline_btn.clicked.connect(self.pin_baseline)
        self.pin_baseline_btn.setEnabled(False)
        cs_hdr.addWidget(self.pin_baseline_btn)
        self.clear_baseline_btn = QPushButton("Clear baseline")
        self.clear_baseline_btn.setProperty("class", "chip")
        self.clear_baseline_btn.setToolTip("Clear the pinned baseline comparison")
        self.clear_baseline_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_baseline_btn.clicked.connect(self.clear_baseline)
        self.clear_baseline_btn.setEnabled(False)
        cs_hdr.addWidget(self.clear_baseline_btn)
        cs_col.addLayout(cs_hdr)
        self.compare_label = QLabel("")
        self.compare_label.setTextFormat(Qt.TextFormat.PlainText)
        self.compare_label.setWordWrap(True)
        self.compare_label.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 12px; border: none;")
        cs_col.addWidget(self.compare_label)
        self.compare_strip.setVisible(False)
        rep_col.addWidget(self.compare_strip)

        rep_col.addWidget(QLabel("VERIFICATION RESULTS", objectName="section"))
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setMinimumHeight(56)
        self.report.setPlaceholderText("Choose or drop a .3mf project to preview it and check its saved settings.")
        rep_col.addWidget(self.report, 1)
        vsplit.addWidget(report_box)
        vsplit.setSizes([250, 195])
        vsplit.setStretchFactor(0, 3)
        vsplit.setStretchFactor(1, 2)
        right.addWidget(vsplit, 1)
        out_actions = QHBoxLayout()
        out_actions.setSpacing(6)
        self.open_btn = QPushButton("Open in Bambu Studio")
        self.open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_btn.clicked.connect(self.open_result)
        self.open_btn.setEnabled(False)
        out_actions.addWidget(self.open_btn, 1)
        self.chromophore_btn = QPushButton("Chromophore")
        self.chromophore_btn.setToolTip("Open active .3mf in Chromophore")
        self.chromophore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chromophore_btn.clicked.connect(self.open_in_chromophore)
        self.chromophore_btn.setVisible(False)
        self.chromophore_btn.setEnabled(False)
        out_actions.addWidget(self.chromophore_btn)
        self.zeronine_btn = QPushButton("ZeroNine")
        self.zeronine_btn.setToolTip("Open active .3mf in ZeroNine")
        self.zeronine_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.zeronine_btn.clicked.connect(self.open_in_zeronine)
        self.zeronine_btn.setVisible(False)
        self.zeronine_btn.setEnabled(False)
        out_actions.addWidget(self.zeronine_btn)
        self.reveal_btn = QPushButton("Reveal in Finder")
        self.reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reveal_btn.clicked.connect(self.reveal_active)
        self.reveal_btn.setEnabled(False)
        out_actions.addWidget(self.reveal_btn)
        self.send_heal_btn = QPushButton("Heal mesh")
        self.send_heal_btn.setToolTip("Send active .3mf to the Heal mesh tab")
        self.send_heal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_heal_btn.clicked.connect(self._send_to_heal)
        self.send_heal_btn.setVisible(self._on_send_to_heal is not None)
        self.send_heal_btn.setEnabled(False)
        out_actions.addWidget(self.send_heal_btn)
        self.send_fill_btn = QPushButton("Fill plate")
        self.send_fill_btn.setToolTip("Send active .3mf to the Fill plate tab")
        self.send_fill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_fill_btn.clicked.connect(self._send_to_fill)
        self.send_fill_btn.setVisible(self._on_send_to_fill is not None)
        self.send_fill_btn.setEnabled(False)
        out_actions.addWidget(self.send_fill_btn)
        right.addLayout(out_actions)
        split.addWidget(stage)
        split.setSizes([396, 724])
        split.setStretchFactor(1, 1)
        self._enable_inputs()

    def dragEnterEvent(self, event):
        if not self.worker and any(u.toLocalFile().lower().endswith(".3mf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.worker:
            return
        for u in event.mimeData().urls():
            if u.toLocalFile().lower().endswith(".3mf"):
                self.load(Path(u.toLocalFile()))
                break

    def _set_head_options_enabled(self, allowed: set[str] | None):
        model = self.head.model()
        for row in range(self.head.count()):
            data = self.head.itemData(row)
            item = model.item(row) if hasattr(model, "item") else None
            if item is None:
                continue
            if data is None:
                item.setEnabled(allowed is None or len(allowed) != 1)
            else:
                item.setEnabled(allowed is None or data in allowed)

    def _update_quick_chips(self, machine_name: str):
        for name, btn in self.quick_machine_btns.items():
            cls = "chipOn" if name == machine_name else "chip"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def _resolve_machine_info(self, machine_name: str):
        name = (machine_name or "").strip()
        if not name:
            return None
        try:
            return bambu_profiles.machine_info(self.system_dir, name, cache=self._profile_cache)
        except (OSError, ValueError, KeyError):
            return None

    def select_machine(self, machine_name: str):
        """Select an installed machine preset and adapt process, filament, head, and nozzle controls."""
        self.preset_fields["machine"].setText(machine_name)
        idx = self.preset_combos["machine"].findText(machine_name)
        if idx >= 0:
            self.preset_combos["machine"].blockSignals(True)
            self.preset_combos["machine"].setCurrentIndex(idx)
            self.preset_combos["machine"].blockSignals(False)
        self._sync_machine_context(auto_fill_defaults=True)

    def _on_machine_activated(self, _index: int):
        self._sync_machine_context(auto_fill_defaults=True)

    def _on_machine_edited(self):
        self._sync_machine_context(auto_fill_defaults=True)

    def _on_secondary_preset_changed(self, _index: int):
        if self.orient_mode == "auto":
            self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._refresh_auto_destination()
        self._emit_ui_focus("preset_selected")

    def _populate_plate_combo(self, plates: list[dict], target_plate: int = 1):
        self._project_plates = list(plates) if plates else [{"id": 1, "name": "", "object_ids": [], "object_names": []}]
        self._syncing_plate = True
        try:
            self.plate_combo.blockSignals(True)
            self.plate_combo.clear()
            for pl in self._project_plates:
                self.plate_combo.addItem(_format_plate_label(pl), int(pl.get("id") or 1))
            idx = self.plate_combo.findData(int(target_plate))
            if idx < 0:
                self.plate_combo.addItem(f"Plate {int(target_plate)}", int(target_plate))
                idx = self.plate_combo.findData(int(target_plate))
            self.plate_combo.setCurrentIndex(idx)
            self.plate_combo.blockSignals(False)
            self.plate.blockSignals(True)
            self.plate.setValue(int(target_plate))
            self.plate.blockSignals(False)
        finally:
            self._syncing_plate = False
        n_plates = len(self._project_plates)
        if n_plates > 1:
            self.plate_hint.setText(
                f"{n_plates} plates in project · scopes Preview, Slice verification & 'This plate' orientation."
            )
        else:
            self.plate_hint.setText("Scopes preview, slice verification, and 'This plate' orientation.")
        self._update_preview_plate_label()

    def _on_plate_combo_changed(self, _index: int):
        if self._syncing_plate:
            return
        data = self.plate_combo.currentData()
        if data is None:
            return
        self._syncing_plate = True
        try:
            self.plate.setValue(int(data))
        finally:
            self._syncing_plate = False
        self._on_plate_changed()

    def _on_plate_spin_changed(self, val: int):
        if self._syncing_plate:
            return
        self._syncing_plate = True
        try:
            idx = self.plate_combo.findData(int(val))
            if idx < 0:
                self.plate_combo.addItem(f"Plate {int(val)}", int(val))
                idx = self.plate_combo.findData(int(val))
            self.plate_combo.setCurrentIndex(idx)
        finally:
            self._syncing_plate = False
        self._on_plate_changed()

    def _on_plate_changed(self):
        self._update_preview_plate_label()
        self._sync_preview_plate(preserve_camera=False)
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._refresh_auto_destination()
        if self.source is not None:
            self._emit_ui_focus("plate_selected")

    def _current_plate_label(self) -> str:
        idx = self.plate_combo.currentIndex()
        if idx >= 0:
            return self.plate_combo.itemText(idx)
        return f"Plate {self.plate.value()}"

    def _update_preview_plate_label(self):
        if self.source is None:
            self.preview_plate_label.setText("")
            return
        self.preview_plate_label.setText(self._current_plate_label())

    def selected_orient_mode(self) -> str:
        return self.orient_mode

    def selected_orient_all_plates(self) -> bool:
        return bool(self._orient_all_plates)

    def selected_prefer_bed_face(self) -> str:
        data = self.orient_face_combo.currentData()
        return str(data) if data in orient.BED_FACES else "auto"

    def _update_orient_chips(self):
        for mode_key, btn in self.orient_mode_btns.items():
            cls = "chipOn" if mode_key == self.orient_mode else "chip"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def _update_orient_scope_chips(self):
        active_key = "all" if self._orient_all_plates else "plate"
        for scope_key, btn in self.orient_scope_btns.items():
            cls = "chipOn" if scope_key == active_key else "chip"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def select_orient_scope(self, all_plates: bool):
        self._orient_all_plates = bool(all_plates)
        self._update_orient_scope_chips()
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._refresh_auto_destination()
        self._emit_ui_focus("orient_selected")

    def select_orient_mode(self, mode: str):
        norm = str(mode or "keep").strip().lower()
        if norm not in orient.ORIENT_MODES:
            raise ValueError(f"Unsupported orientation mode: {mode!r}")
        self.orient_mode = norm
        self._update_orient_chips()
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._refresh_auto_destination()
        self._emit_ui_focus("orient_selected")

    def _on_orient_face_changed(self, _index: int):
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._emit_ui_focus("orient_selected")

    def _refresh_orient_readout(self):
        mode = self.orient_mode
        if mode == "keep":
            self._orient_analysis = None
            self.orient_readout.setText("Kept as saved — no rotation.")
            self.orient_readout.setToolTip("Existing saved orientation will be preserved.")
            self.orient_readout.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; border: none;")
            return
        if self.source is None or not self.source.exists():
            self._orient_analysis = None
            face_lbl = orient.FACE_LABELS.get(self.selected_prefer_bed_face(), "Auto")
            self.orient_readout.setText(f"{mode.capitalize()} · Tie-break: {face_lbl} — load a project to preview.")
            self.orient_readout.setToolTip("")
            self.orient_readout.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; border: none;")
            return
        face = self.selected_prefer_bed_face()
        process_name = self.preset_fields["process"].text().strip()
        plate_arg = None if self._orient_all_plates else self.plate.value()
        sig = _file_signature(self.source)
        cache_key = (str(self.source), sig, plate_arg, process_name, mode, face)
        analysis = self._orient_analysis_cache.get(cache_key)
        if analysis is None:
            try:
                analysis = orient.analyze_project_orientation(
                    self.source, mode=mode, prefer_bed_face=face,
                    process_name=process_name, plate=plate_arg,
                )
            except Exception as exc:
                self._orient_analysis = None
                self.orient_readout.setText(f"Orientation preview unavailable: {exc}")
                self.orient_readout.setToolTip(str(exc))
                self.orient_readout.setStyleSheet(f"color: {theme.BAD}; font-size: 11px; border: none;")
                return
            self._orient_analysis_cache[cache_key] = analysis
        self._orient_analysis = analysis
        scope_tag = "All plates" if self._orient_all_plates else f"Plate {self.plate.value()}"
        self.orient_readout.setText(f"{scope_tag} · {_format_orient_readout(analysis)}")
        self.orient_readout.setToolTip(_format_orient_tooltip(analysis))
        self.orient_readout.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 11px; border: none;")

    def instrument_snapshot(self) -> dict:
        machine = self.preset_fields["machine"].text().strip()
        nozzle_txt = self.nozzle.text().strip()
        head_data = self.head.currentData()
        head_tag = {"left": "L", "right": "R", "both": "L+R", "single": "S"}.get(str(head_data or ""), "")
        if "H2C" in machine:
            label = "H2C"
            tone = "warn"
        elif "A1" in machine:
            label = "A1"
            tone = "warn"
        elif machine:
            label = machine.replace("Bambu Lab ", "")[:14]
            tone = "muted"
        else:
            label = "—"
            tone = "muted"
        detail_parts = []
        if nozzle_txt:
            detail_parts.append(f"{nozzle_txt} mm")
        if head_tag:
            detail_parts.append(head_tag)
        detail = " ".join(detail_parts)
        ams_slots = None
        ams_colours: list[str] = []
        if self.source is not None and self.source.is_file():
            try:
                with ZipFile(self.source) as zf:
                    if "Metadata/project_settings.config" in zf.namelist():
                        cfg = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
                        cols = cfg.get("filament_colour") or []
                        if isinstance(cols, list) and cols:
                            ams_slots = len(cols)
                            ams_colours = [str(c) if str(c).startswith("#") else f"#{c}" for c in cols[:6]]
            except Exception:
                pass
        reverts = self._last_revert_count
        if self.source is None:
            h_text, h_tone = "No project loaded", "muted"
        elif reverts is None:
            h_text, h_tone = "Unchecked", "muted"
        elif reverts == 0:
            h_text, h_tone = "0 reverts", "good"
        else:
            h_text, h_tone = f"{reverts} revert{'s' if reverts != 1 else ''}", "warn"
        view_mode = str(getattr(self.preview, "_view_mode", "3d")).upper()
        busy = self.worker is not None
        return {
            "printer_label": label,
            "printer_detail": detail,
            "printer_tone": tone,
            "ams_slots": ams_slots,
            "ams_colours": ams_colours,
            "ams_warn": bool("A1" in machine and isinstance(ams_slots, int) and ams_slots > 4),
            "health_label": "SETTINGS",
            "health_text": h_text,
            "health_tone": h_tone,
            "active_defects": None,
            "fixed_defects": None,
            "view_mode": view_mode,
            "worker_active": busy,
            "worker_label": "Slicing…" if busy else "Idle",
        }

    def focus_state(self) -> dict:
        return {
            "active_tab": "prepare",
            "selected_path": str(self.source) if self.source is not None else None,
            "output_path": str(self._output) if self._output is not None else None,
            "target_printer": self.preset_fields["machine"].text().strip() or None,
            "status": self._focus_status,
            "revert_count": self._last_revert_count,
            "view_mode": getattr(self.preview, "_view_mode", None),
            "orient_mode": self.orient_mode,
            "prefer_bed_face": self.selected_prefer_bed_face(),
        }

    def _emit_ui_focus(self, status: str | None = None):
        if status is not None:
            self._focus_status = status
        self.ui_focus_changed.emit(self.focus_state())

    def _sync_machine_context(
        self, *, auto_fill_defaults: bool = False, config: dict | None = None, emit_focus: bool = True,
    ):
        machine_name = self.preset_fields["machine"].text().strip()
        self._update_quick_chips(machine_name)
        info = self._resolve_machine_info(machine_name)
        self._machine_info = info

        if info is not None:
            procs = bambu_profiles.compatible_processes(self.system_dir, machine_name, cache=self._profile_cache)
            fils = bambu_profiles.compatible_filaments(self.system_dir, machine_name, cache=self._profile_cache)
        else:
            procs = self._all_processes
            fils = self._all_filaments

        cur_proc = self.preset_fields["process"].text().strip()
        if auto_fill_defaults and info is not None:
            if (not cur_proc) or (procs and cur_proc not in procs):
                default_proc = info.get("default_print_profile") or (procs[0] if procs else "")
                if default_proc:
                    cur_proc = default_proc
        _set_combo_items(self.preset_combos["process"], procs, keep_text=cur_proc)

        cur_fil = self.preset_fields["filament"].text().strip()
        if auto_fill_defaults and info is not None and cur_fil and fils and cur_fil not in fils:
            try:
                cur_fil = bambu_profiles.remap_filament_preset(
                    self.system_dir, cur_fil, machine_name, cache=self._profile_cache
                )
            except (OSError, ValueError):
                cur_fil = ""
        _set_combo_items(self.preset_combos["filament"], fils, keep_text=cur_fil)

        if info is not None:
            dims = _bed_dimensions_label(info.get("printable_area"), info.get("printable_height"))
            model_lbl = info.get("printer_model") or machine_name
            diameters = info.get("nozzle_diameters") or []
            if not info["is_dual_head"] and info.get("default_head") == "single":
                d_str = f"{diameters[0]:g} mm" if diameters else ""
                parts = [p for p in (model_lbl, dims, "Single nozzle", d_str) if p]
                self.machine_badge.setText(" · ".join(parts))
                self.machine_badge.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 12px;")
                self._set_head_options_enabled({"single"})
                self.head.setCurrentIndex(self.head.findData("single"))
                self.head.setToolTip("Single-nozzle printer: all filaments route through the single hotend.")
                self.head_hint.setText("Single-nozzle printer — head is automatically set to Single.")
                if diameters and (auto_fill_defaults or not self.nozzle.text().strip()):
                    self.nozzle.setText(f"{diameters[0]:g}")
            elif info["is_dual_head"]:
                d_str = " / ".join(f"{d:g} mm" for d in diameters) if diameters else ""
                parts = [p for p in (model_lbl, dims, f"Dual head ({d_str})" if d_str else "Dual head") if p]
                self.machine_badge.setText(" · ".join(parts))
                self.machine_badge.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 12px;")
                self._set_head_options_enabled({"right", "left", "both"})
                if self.head.currentData() == "single":
                    self.head.setCurrentIndex(0)
                self.head.setToolTip("Dual-head printer: choose Left, Right, or Both heads for this plate.")
                self.head_hint.setText("Dual-head printer — choose Right, Left, or Both heads.")
                if auto_fill_defaults and diameters and len(set(diameters)) == 1:
                    self.nozzle.setText(f"{diameters[0]:g}")
            else:
                self.machine_badge.setText(" · ".join(p for p in (model_lbl, dims) if p))
                self.machine_badge.setStyleSheet("")
                self._set_head_options_enabled(None)
                self.head_hint.setText("")
        else:
            physical = (config or {}).get("physical_extruder_map")
            if isinstance(physical, list) and [str(v) for v in physical] == ["0"]:
                self._set_head_options_enabled({"single"})
                self.head.setCurrentIndex(self.head.findData("single"))
                self.machine_badge.setText(f"{machine_name} · Single nozzle")
                self.machine_badge.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 12px;")
                self.head_hint.setText("Single-nozzle project — head set to Single.")
            else:
                self._set_head_options_enabled(None)
                if machine_name:
                    self.machine_badge.setText(f"{machine_name} (custom or unindexed preset)")
                else:
                    self.machine_badge.setText("Select a Bambu Lab A1 or H2C printer preset.")
                self.machine_badge.setStyleSheet("")
                self.head_hint.setText("")
        self._diameter_hint()
        # Keep the 3D/2.5D/2D build-plate preview synced with the selected printer preset
        if info is not None and info.get("printable_area"):
            box = plate_fill.poly_box(info["printable_area"])
            bed = (box[2] - box[0], box[3] - box[1]) if box else None
            kind = "h2c" if "H2C" in machine_name.upper() else ("a1" if "A1" in machine_name.upper() else "other")
            badge = f"{machine_name} ({int(bed[0])}×{int(bed[1])})" if bed else machine_name
            self.preview.set_printer_override(bed, kind, badge)
        else:
            self.preview.set_printer_override(None, None, "")
        if emit_focus:
            if self.orient_mode == "auto" and self.source is not None:
                self._refresh_orient_readout()
            self._refresh_planned_changes()
            self._refresh_auto_destination()
            self._emit_ui_focus("preset_selected")

    def _sync_override_chips(self):
        try:
            parsed = _overrides(self.process_edits.toPlainText())
        except ValueError:
            parsed = {}
        matched = _matching_override_chip(parsed)
        self._active_override_chip = matched
        for lbl, btn in self.override_chips.items():
            cls = "chipOn" if (matched is not None and lbl == matched) else "chip"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def _on_overrides_changed(self):
        self._sync_override_chips()
        self._refresh_planned_changes()
        self._refresh_auto_destination()

    def _apply_support_preset(self, values: dict[str, str] | None):
        if values is None:
            self.process_edits.clear()
            self._emit_ui_focus("preset_selected")
            return
        try:
            cur = _overrides(self.process_edits.toPlainText())
        except ValueError:
            cur = {}
        prev_chip = self._active_override_chip
        if "sparse_infill_pattern" not in values and prev_chip in ("Functional", "Light Decorative"):
            prev_map = FUNCTIONAL_OVERRIDES if prev_chip == "Functional" else LIGHT_DECORATIVE_OVERRIDES
            for k in ("sparse_infill_pattern", "wall_loops"):
                if cur.get(k) == prev_map.get(k):
                    cur.pop(k, None)
        cur.update(values)
        if values.get("support_type") == "normal(auto)":
            cur.pop("support_style", None)
        self.process_edits.setPlainText("\n".join(f"{k}={v}" for k, v in cur.items()))
        self._emit_ui_focus("preset_selected")

    def _refresh_planned_changes(self):
        if self.source is None or self._source_config is None:
            self.planned_strip.setVisible(False)
            self._planned_state = {}
            return
        err = ""
        proc_ov: dict[str, str] = {}
        mat_ov: dict[str, str] = {}
        try:
            proc_ov = _overrides(self.process_edits.toPlainText())
            mat_ov = _overrides(self.material_edits.toPlainText())
        except ValueError as exc:
            err = str(exc)
        state = _build_planned_changes(
            source_presets=self._source_presets,
            source_config=self._source_config,
            selected_machine=self.preset_fields["machine"].text().strip(),
            selected_process=self.preset_fields["process"].text().strip(),
            selected_filament=self.preset_fields["filament"].text().strip(),
            process_overrides=proc_ov,
            material_overrides=mat_ov,
            overrides_error=err,
            plate=self.plate.value(),
            plate_count=max(1, len(self._project_plates)),
            orient_mode=self.orient_mode,
            orient_all_plates=self._orient_all_plates,
            orient_analysis=self._orient_analysis,
            heal_mesh=self.heal_mesh_chk.isChecked(),
        )
        self._planned_state = state
        self.planned_strip.setVisible(True)
        self.planned_label.setText("\n".join(f"• {ln}" for ln in state["lines"]) if state["has_changes"] else state["lines"][0])
        self.planned_badge.setText(state["badge"])
        tone = state["tone"]
        if tone == "warn":
            self.planned_badge.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 11px; font-weight: 600; border: none;")
        elif tone == "active":
            self.planned_badge.setStyleSheet(f"color: {theme.GOOD}; font-size: 11px; font-weight: 600; border: none;")
        else:
            self.planned_badge.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; font-weight: 600; border: none;")
        if self.planned_strip.property("tone") != tone:
            self.planned_strip.setProperty("tone", tone)
            self.planned_strip.style().unpolish(self.planned_strip)
            self.planned_strip.style().polish(self.planned_strip)
        warns = state["warnings"]
        if warns:
            self.planned_warn_label.setText("\n".join(f"⚠ {w}" for w in warns))
            self.planned_warn_label.setVisible(True)
        else:
            self.planned_warn_label.setText("")
            self.planned_warn_label.setVisible(False)

    def _on_destination_edited(self, _text: str):
        self._custom_destination = True
        self.dest_hint.setText("Custom output path")

    def _destination_tags(self) -> tuple[str, ...]:
        tags: list[str] = []
        if self._active_override_chip == "Functional":
            tags.append("functional")
        elif self._active_override_chip == "Light Decorative":
            tags.append("light")
        if self.orient_mode != "keep":
            tags.append(self.orient_mode)
        return tuple(tags)

    def _compute_default_destination(self, mode: str = "prepared") -> Path | None:
        if self.source is None:
            return None
        machine = self.preset_fields["machine"].text().strip()
        tags = self._destination_tags()
        plate_num = self.plate.value()
        multi = len(self._project_plates) > 1 or plate_num > 1
        if mode == "sliced":
            plate_arg = plate_num if multi else None
        elif mode == "quickfix":
            plate_arg = plate_num if (multi and self.orient_mode != "keep" and not self._orient_all_plates) else None
        else:
            plate_arg = plate_num if multi else None
        return _destination(self.source, machine=machine, mode=mode, plate=plate_arg, tags=tags)

    def _is_auto_destination(self) -> bool:
        cur = self.destination.text().strip()
        return (not self._custom_destination) and bool(self._last_auto_dest) and (cur == self._last_auto_dest)

    def _set_auto_destination(self, path: Path | None, *, note: str = ""):
        if path is None:
            return
        self._last_auto_dest = str(path)
        self.destination.setText(str(path))
        self.dest_hint.setText(note or "Auto-named by action (_quickfix / _sliced)")

    def _refresh_auto_destination(self):
        if self.source is None or not self._is_auto_destination():
            return
        self._set_auto_destination(self._compute_default_destination(mode="prepared"))

    def _resolve_action_destination(self, mode: str) -> tuple[Path, bool]:
        dest_text = self.destination.text().strip()
        if not dest_text:
            raise ValueError("Choose a new .3mf output path.")
        if self._is_auto_destination():
            auto_path = self._compute_default_destination(mode=mode)
            if auto_path is not None:
                return auto_path, True
        return Path(dest_text).expanduser(), False

    def _advance_destination_after_write(self, written_path: Path, was_auto: bool):
        self._last_written_output = written_path
        self.last_output_label.setText(f"Last written: {written_path.name}")
        self.last_output_label.setToolTip(str(written_path))
        self.last_output_label.setVisible(True)
        if was_auto and self.source is not None:
            nxt = self._compute_default_destination(mode="prepared")
            self._set_auto_destination(nxt, note="Next auto-named (_quickfix / _sliced)")
        else:
            nxt = _next_available_path(written_path)
            self.destination.setText(str(nxt))
            if nxt != written_path:
                self.dest_hint.setText(f"Next custom path → {nxt.name}")

    def _is_previewable_3mf(self, path: Path | None) -> bool:
        if path is None:
            return False
        try:
            p = Path(path)
            if not p.is_file() or p.stat().st_size < 32:
                return False
            with ZipFile(p) as zf:
                return any(name.lower().endswith(".model") for name in zf.namelist())
        except Exception:
            return False

    def _load_preview(self, path: Path | None, *, plate: int | None = None, preserve_camera: bool = False):
        if path is None:
            self.preview.clear()
            return
        self.preview.load_file(path, plate=plate, preserve_camera=preserve_camera)

    def _sync_preview_plate(self, *, preserve_camera: bool = False):
        if self.source is None:
            return
        plate_num = self.plate.value()
        self.preview.set_plate_filter(plate_num, preserve_camera=preserve_camera)

    def _update_preview_toggle_buttons(self):
        has_output = self._output is not None
        self.preview_source_btn.setEnabled(self.source is not None and self.worker is None)
        self.preview_prepared_btn.setEnabled(has_output and self.worker is None)
        for key, btn in (("source", self.preview_source_btn), ("prepared", self.preview_prepared_btn)):
            cls = "segOn" if self._preview_source_mode == key else "seg"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        self._update_preview_plate_label()

    def set_preview_source(self, mode: str, *, preserve_camera: bool = True):
        norm = "prepared" if str(mode).lower() == "prepared" else "source"
        if norm == "prepared" and self._output is None:
            norm = "source"
        self._preview_source_mode = norm
        self._update_preview_toggle_buttons()
        plate_num = self.plate.value()
        if norm == "prepared" and self._output is not None:
            if self._is_previewable_3mf(self._output):
                self._load_preview(self._output, plate=plate_num, preserve_camera=preserve_camera)
        elif self.source is not None and self.source.exists():
            self._load_preview(self.source, plate=plate_num, preserve_camera=preserve_camera)

    def _record_session_output(
        self,
        *,
        output: Path,
        kind: str,
        kind_label: str,
        plate: int,
        machine: str,
        process: str,
        summary: str,
        report_text: str,
        reverting_settings: int,
        badge_text: str,
        badge_color: str,
        prediction_seconds: int | None = None,
        weight_grams: float | None = None,
    ):
        entry = {
            "index": len(self._session_outputs) + 1,
            "path": Path(output),
            "filename": Path(output).name,
            "kind": kind,
            "kind_label": kind_label,
            "timestamp": datetime.now().strftime("%H:%M:%S"),
            "plate": int(plate),
            "machine": machine,
            "process": process,
            "summary": summary,
            "prediction_seconds": prediction_seconds,
            "weight_grams": weight_grams,
            "reverting_settings": int(reverting_settings),
            "report_text": report_text,
            "badge_text": badge_text,
            "badge_color": badge_color,
        }
        self._session_outputs.append(entry)
        self._selected_output_index = len(self._session_outputs) - 1
        self._rebuild_session_outputs_ui()

    def _rebuild_session_outputs_ui(self):
        while self.session_outputs_layout.count():
            item = self.session_outputs_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._session_output_btns = []
        if not self._session_outputs:
            self.session_outputs_strip.setVisible(False)
            self.session_outputs_count.setText("0 files")
            return
        self.session_outputs_strip.setVisible(True)
        n = len(self._session_outputs)
        self.session_outputs_count.setText(f"{n} file{'s' if n != 1 else ''}")
        self.session_outputs_scroll.setFixedHeight(min(56, max(26, n * 26 + 2)))
        for idx, entry in enumerate(self._session_outputs):
            bits = [f"#{entry['index']}", entry["kind_label"], entry["timestamp"], entry["filename"]]
            meta_bits = []
            if entry.get("summary"):
                meta_bits.append(entry["summary"])
            if entry.get("prediction_seconds") is not None and entry.get("weight_grams") is not None:
                meta_bits.append(
                    f"P{entry['plate']} · {_format_duration(int(entry['prediction_seconds']))} · {float(entry['weight_grams']):g} g"
                )
            meta_bits.append(f"{entry['reverting_settings']} reverts")
            label = " · ".join(bits) + "  —  " + " · ".join(meta_bits)
            btn = QPushButton(_escape_button_text(label))
            btn.setProperty("class", "sessionRowOn" if idx == self._selected_output_index else "sessionRow")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"{entry['path']}\n{entry['kind_label']} at {entry['timestamp']} — click to inspect")
            btn.clicked.connect(partial(self.select_session_output, idx))
            self.session_outputs_layout.addWidget(btn)
            self._session_output_btns.append(btn)

    def select_session_output(self, index: int):
        if not (0 <= index < len(self._session_outputs)):
            return
        self._selected_output_index = index
        entry = self._session_outputs[index]
        self._output = entry["path"]
        self.report.setPlainText(entry["report_text"])
        self.last_output_label.setText(f"Viewing #{entry['index']}: {entry['filename']}")
        self.last_output_label.setToolTip(str(entry["path"]))
        self.last_output_label.setVisible(True)
        self.preview.set_status_badge(entry["badge_text"], entry["badge_color"])
        for i, btn in enumerate(self._session_output_btns):
            cls = "sessionRowOn" if i == index else "sessionRow"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        self.set_preview_source("prepared", preserve_camera=True)
        self._last_revert_count = entry["reverting_settings"]
        self._enable_inputs()
        self._emit_ui_focus("quick_fixed" if entry["kind"] == "quick_fix" else "prepared")

    def _diameter_hint(self):
        if self.head.currentData() == "both":
            self.nozzle.setPlaceholderText("Leave blank to report both sizes")
        elif self._machine_info and not self._machine_info.get("is_dual_head") and self._machine_info.get("nozzle_diameters"):
            self.nozzle.setPlaceholderText(f"Auto ({self._machine_info['nozzle_diameters'][0]:g} mm)")
        else:
            self.nozzle.setPlaceholderText("Diameter in mm")

    def _enable_inputs(self):
        idle = self.worker is None
        active = self.active_file()
        has_file = active is not None
        ext = active.suffix.lower() if active is not None else ".3mf"
        self.inputs.setEnabled(idle)
        self.destination.setEnabled(idle)
        self.save_as.setEnabled(idle and self.source is not None)
        self.audit_btn.setEnabled(idle and self.source is not None)
        self.quick_fix_btn.setEnabled(idle and self.source is not None)
        self.build_btn.setEnabled(idle and self.source is not None)
        self.heal_mesh_chk.setEnabled(idle)
        self.reload_btn.setEnabled(idle and self.source is not None)
        self.pin_baseline_btn.setEnabled(
            idle and self._last_prepared is not None and self._last_prepared != self._baseline
        )
        self.clear_baseline_btn.setEnabled(idle and self._baseline is not None)
        self.open_btn.setEnabled(idle and self._output is not None)
        self.reveal_btn.setEnabled(idle and has_file)
        self.send_heal_btn.setEnabled(idle and has_file)
        self.send_fill_btn.setEnabled(idle and has_file)
        for sbtn in self.orient_scope_btns.values():
            sbtn.setEnabled(idle)
        for obtn in self.orient_mode_btns.values():
            obtn.setEnabled(idle)
        self.orient_face_combo.setEnabled(idle)
        self._update_preview_toggle_buttons()

        chromo_exists = CHROMOPHORE_APP.is_dir()
        chromo_ok = chromo_exists and _app_supports_extension(CHROMOPHORE_APP, ext)
        self.chromophore_btn.setVisible(chromo_exists)
        self.chromophore_btn.setEnabled(idle and has_file and chromo_ok)
        self.chromophore_btn.setToolTip(
            "Open active .3mf in Chromophore"
            if chromo_ok or not chromo_exists
            else f"Chromophore.app does not declare {ext} support in Info.plist"
        )

        zn_exists = ZERONINE_APP.is_dir()
        zn_plist_ok = zn_exists and _app_supports_extension(ZERONINE_APP, ext)
        zn_cli = _find_zeronine_cli() if (zn_exists and not zn_plist_ok) else None
        zn_cli_ok = zn_cli is not None and ext in (".3mf", ".stl")
        zn_ok = zn_plist_ok or zn_cli_ok
        self.zeronine_btn.setVisible(zn_exists)
        self.zeronine_btn.setEnabled(idle and has_file and zn_ok)
        if zn_plist_ok:
            self.zeronine_btn.setToolTip("Open active .3mf in ZeroNine")
        elif zn_cli_ok:
            self.zeronine_btn.setToolTip("Open active .3mf in ZeroNine via zeronine CLI")
        elif zn_exists:
            self.zeronine_btn.setToolTip(f"ZeroNine.app does not declare {ext} support in Info.plist")

    def active_file(self) -> Path | None:
        for candidate in (self._output, self.source):
            if candidate is not None and Path(candidate).exists():
                return Path(candidate)
        return None

    def open_in_chromophore(self) -> bool:
        target = self.active_file()
        if target is None or not CHROMOPHORE_APP.is_dir():
            return False
        if not _app_supports_extension(CHROMOPHORE_APP, target.suffix or ".3mf"):
            return False
        try:
            subprocess.Popen(["open", "-a", str(CHROMOPHORE_APP), str(target)], env=_child_env())
            return True
        except OSError as exc:
            self.report.appendPlainText(f"Could not open Chromophore. {exc}")
            return False

    def open_in_zeronine(self) -> bool:
        target = self.active_file()
        if target is None or not ZERONINE_APP.is_dir():
            return False
        ext = (target.suffix or ".3mf").lower()
        if _app_supports_extension(ZERONINE_APP, ext):
            cmd = ["open", "-a", str(ZERONINE_APP), str(target)]
        else:
            cli = _find_zeronine_cli()
            if cli is None or ext not in (".3mf", ".stl"):
                return False
            cmd = [str(cli), "open", str(target)]
        try:
            subprocess.Popen(cmd, env=_child_env())
            return True
        except OSError as exc:
            self.report.appendPlainText(f"Could not open ZeroNine. {exc}")
            return False

    def closeEvent(self, event):
        self._watch_timer.stop()
        super().closeEvent(event)

    def _start_watch_timer(self):
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        if not self._watch_timer.isActive():
            self._watch_timer.start()

    def check_source_changed(self) -> bool:
        if self.source is None or self._source_sig is None or self.worker is not None:
            return False
        cur = _file_signature(self.source)
        if cur is None:
            return False
        sa = _load_shared_attention()
        if sa is not None and hasattr(sa, "file_changed"):
            try:
                changed = bool(sa.file_changed(self.source, self._source_sig))
            except Exception:
                changed = cur != self._source_sig
        else:
            changed = cur != self._source_sig
        self.reload_banner.setVisible(changed)
        return changed

    def reload_source(self) -> bool:
        if self.worker is not None or self.source is None:
            return False
        if not self.source.exists():
            self.report.setPlainText("Source project no longer exists on disk.")
            return False
        self.load(self.source, preserve_overrides=True)
        return True

    def _snapshot_prepared(self, result: dict) -> dict:
        used_nozzles = [
            {"head": str(t.get("head", "")), "nozzle_mm": float(t["nozzle_mm"])}
            for t in (result.get("used_nozzles") or [])
            if isinstance(t, dict) and t.get("nozzle_mm") is not None
        ]
        return {
            "source": str(self.source) if self.source is not None else "",
            "output": str(result.get("output", "")),
            "plate": int(result.get("plate", self.plate.value())),
            "machine": str(result.get("machine") or self.preset_fields["machine"].text().strip()),
            "process": str(result.get("process") or self.preset_fields["process"].text().strip()),
            "prediction_seconds": int(result.get("prediction_seconds", 0)),
            "weight_grams": float(result.get("weight_grams", 0.0)),
            "reverting_settings": int(result.get("reverting_settings", 0)),
            "startup_checked": bool(result.get("startup_checked", False)),
            "used_nozzles": used_nozzles,
        }

    def pin_baseline(self):
        if self._last_prepared is not None:
            self._baseline = dict(self._last_prepared)
            self._refresh_compare_strip()
            self._enable_inputs()

    def clear_baseline(self):
        self._baseline = None
        self._refresh_compare_strip()
        self._enable_inputs()

    def _refresh_compare_strip(self, cmp: dict | None = None):
        if self._baseline is None:
            self.compare_strip.setVisible(False)
            self.compare_label.setText("")
            return
        self.compare_strip.setVisible(True)
        if cmp is None:
            self.compare_title.setText("BASELINE PINNED")
            base_time = _format_duration(int(self._baseline.get("prediction_seconds", 0)))
            base_g = f"{float(self._baseline.get('weight_grams', 0.0)):g} g"
            base_rev = int(self._baseline.get("reverting_settings", 0))
            base_noz = _format_nozzles(self._baseline.get("used_nozzles") or [])
            self.compare_label.setText(
                f"Baseline: {base_time} · {base_g} · {base_rev} reverts · {base_noz}\n"
                "Run Prepare & Slice again (e.g. Light Decorative) to compare."
            )
            self.compare_strip.setStyleSheet(
                f"QFrame#compareStrip {{ background: {theme.BG_CARD}; border: 1px solid {theme.BORDER_HAIRLINE}; border-radius: 6px; }}"
            )
            self.compare_label.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 12px; border: none;")
            return
        self.compare_title.setText("BASELINE VS CANDIDATE")
        self.compare_label.setText(
            f"Base {cmp['base_summary']}  →  Cand {cmp['cand_summary']}\n{cmp['delta_line']}"
        )
        if cmp["reverts"] == 0 and cmp["nozzle_match"] and (cmp["delta_seconds"] < 0 or cmp["delta_grams"] < 0):
            self.compare_strip.setStyleSheet(
                f"QFrame#compareStrip {{ background: {theme.GOOD_BG}; border: 1px solid {theme.GOOD_BORDER}; border-radius: 6px; }}"
            )
            self.compare_label.setStyleSheet(f"color: {theme.GOOD_HI}; font-size: 12px; border: none;")
        elif cmp["reverts"] > 0 or not cmp["nozzle_match"]:
            self.compare_strip.setStyleSheet(
                f"QFrame#compareStrip {{ background: {theme.ACCENT_BG}; border: 1px solid {theme.ACCENT_BORDER}; border-radius: 6px; }}"
            )
            self.compare_label.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 12px; border: none;")
        else:
            self.compare_strip.setStyleSheet(
                f"QFrame#compareStrip {{ background: {theme.BG_CARD}; border: 1px solid {theme.BORDER_HAIRLINE}; border-radius: 6px; }}"
            )
            self.compare_label.setStyleSheet(f"color: {theme.TEXT_PRIMARY}; font-size: 12px; border: none;")

    def reveal_active(self):
        target = self.active_file()
        if target is None:
            return
        if sys.platform == "darwin" and target.is_file():
            try:
                subprocess.Popen(["open", "-R", str(target)])
                return
            except OSError:
                pass
        folder = target.parent if target.is_file() else target
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _send_to_heal(self):
        target = self.active_file()
        if target is not None and self._on_send_to_heal is not None:
            self._on_send_to_heal(target)

    def _send_to_fill(self):
        target = self.active_file()
        if target is not None and self._on_send_to_fill is not None:
            self._on_send_to_fill(target)

    def choose(self):
        if not self.worker:
            name, _ = QFileDialog.getOpenFileName(self, "Choose a saved project", "", "Bambu project (*.3mf)")
            if name:
                self.load(Path(name))

    def use_latest(self):
        if not self.worker:
            project = plate_fill.recent_project()
            if project:
                self.load(project)
            else:
                self.report.setPlainText("No recent saved Bambu project was found.")

    def choose_destination(self):
        name, _ = QFileDialog.getSaveFileName(self, "Save prepared project", self.destination.text(),
                                               "Bambu project (*.3mf)")
        if name:
            self._custom_destination = True
            self.destination.setText(name)
            self.dest_hint.setText("Custom output path")

    def load(self, source, *, preserve_overrides: bool = False):
        if self.worker:
            return
        new_source = Path(source).absolute()
        same_source = self.source is not None and self.source == new_source
        self.source = new_source
        self.source_name.setText(str(self.source))
        self._output = None
        self._machine_info = None
        self._source_config = None
        self._source_presets = {"machine": "", "process": "", "filament": ""}
        self._source_sig = None
        self._pending_source_sig = _file_signature(self.source)
        self.reload_banner.setVisible(False)
        self._preview_source_mode = "source"
        if not same_source:
            self._baseline = None
            self._last_prepared = None
            self._orient_analysis_cache.clear()
            self._orient_analysis = None
            self._custom_destination = False
            self._last_written_output = None
            self.last_output_label.setVisible(False)
            self._session_outputs = []
            self._selected_output_index = None
            self._rebuild_session_outputs_ui()
            self._refresh_compare_strip()
        plates = _load_project_plates(self.source)
        target_plate = self.plate.value() if (same_source and preserve_overrides) else int(plates[0]["id"])
        self._populate_plate_combo(plates, target_plate=target_plate)
        if not same_source or not self._custom_destination:
            self._set_auto_destination(_destination(self.source))
        for kind, field in self.preset_fields.items():
            combo = self.preset_combos[kind]
            combo.blockSignals(True)
            combo.setCurrentIndex(-1)
            field.clear()
            combo.blockSignals(False)
        self._update_quick_chips("")
        self._set_head_options_enabled(None)
        self.machine_badge.setText("Inspecting project presets…")
        self.machine_badge.setStyleSheet("")
        self.head_hint.setText("")
        if not preserve_overrides:
            self.process_edits.clear()
            self.material_edits.clear()
            self.head.setCurrentIndex(0)
            self.nozzle.clear()
            if not same_source:
                self.orient_mode = "keep"
                self._orient_all_plates = False
                self._update_orient_chips()
                self._update_orient_scope_chips()
                idx = self.orient_face_combo.findData("auto")
                if idx >= 0:
                    self.orient_face_combo.blockSignals(True)
                    self.orient_face_combo.setCurrentIndex(idx)
                    self.orient_face_combo.blockSignals(False)
        self._sync_override_chips()
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        plate_num = self.plate.value()
        self._update_preview_toggle_buttons()
        self.preview.set_status_badge("INSPECTING…", theme.ACCENT)
        self._load_preview(self.source, plate=plate_num, preserve_camera=False)
        self._last_revert_count = None
        self._emit_ui_focus("loading")
        self._run(partial(_inspect_source, self.source, self.system_dir, plate_num),
                  self._loaded, "Reading project and checking saved settings…")

    def _loaded(self, result):
        config, audit = result
        self._source_config = config
        loaded_presets = dict(zip(("machine", "process", "filament"), _presets(config)))
        self._source_presets = dict(loaded_presets)
        self._source_sig = self._pending_source_sig or _file_signature(self.source)
        self.reload_banner.setVisible(False)
        self._start_watch_timer()
        for key, value in loaded_presets.items():
            combo = self.preset_combos[key]
            combo.blockSignals(True)
            idx = combo.findText(value) if value else -1
            combo.setCurrentIndex(idx)
            if idx < 0:
                self.preset_fields[key].setText(value)
            combo.blockSignals(False)
        sizes = config.get("nozzle_diameter") or []
        if isinstance(sizes, list) and len(set(sizes)) == 1:
            self.nozzle.setText(str(sizes[0]))
        self._sync_machine_context(auto_fill_defaults=False, config=config, emit_focus=False)
        mapping = set(config.get("filament_map") or [])
        if "H2C" in self.preset_fields["machine"].text() and config.get("filament_map_mode") == "Manual":
            if mapping in ({"1"}, {"2"}):
                self.head.setCurrentIndex(self.head.findData("right" if mapping == {"2"} else "left"))
        self._sync_override_chips()
        self._refresh_orient_readout()
        self._refresh_planned_changes()
        self._refresh_auto_destination()
        self._show_audit(audit)

    def inspect(self):
        if self.source and not self.worker:
            self._run(partial(bambu_checks.audit_project, self.source, self.system_dir, plate=self.plate.value()),
                      self._show_audit, "Checking saved settings against installed presets…")

    def _show_audit(self, audit):
        reverts = audit.get("reverts", [])
        errors = audit.get("errors", [])
        if audit.get("gui_parity_passed"):
            heading = "Saved settings check passed (0 reverting settings)."
            self.preview.set_status_badge("SETTINGS OK", theme.GOOD)
            focus_status = "settings_ok"
        else:
            heading = (
                f"Saved settings need attention ({len(reverts)} reverting setting(s)). "
                "Click Quick Fix (<5s) to refresh templates & fix overhangs."
            )
            badge = f"{len(reverts)} REVERTS" if reverts else "CHECK NEEDED"
            self.preview.set_status_badge(badge, theme.ACCENT if reverts else theme.BAD)
            focus_status = "reverts_detected" if reverts else "check_needed"
        lines = [self.source.name, heading, *errors]
        for item in reverts:
            old_s = _format_setting_value(item["project"])
            new_s = _format_setting_value(item["gui_will_use"])
            lines.append(f"{item['preset']} · {item['key']}  {old_s} → {new_s}")
        lines.extend(audit.get("notes", []))
        self.report.setPlainText("\n".join(lines))
        self._last_revert_count = len(reverts)
        self._emit_ui_focus(focus_status)

    def quick_fix(self):
        """Fast (<5s) fix for stale templates, overhangs, printer switch, and optional mesh heal."""
        if self.worker or self.source is None:
            return
        self._output = None
        try:
            presets = {kind: field.text().strip() for kind, field in self.preset_fields.items()}
            machine = presets["machine"] or None
            process = presets["process"] or None
            filament = presets["filament"] or None
            head = self.head.currentData()
            out_path, was_auto = self._resolve_action_destination("quickfix")
            proc_ov = _overrides(self.process_edits.toPlainText())
            fil_ov = _overrides(self.material_edits.toPlainText())
            plate = self.plate.value()
            orient_mode = self.selected_orient_mode()
            orient_all_plates = self.selected_orient_all_plates()
            prefer_bed_face = self.selected_prefer_bed_face()
            also_heal = self.heal_mesh_chk.isChecked()
            self._pending_dest_was_auto = was_auto
            self._pending_plan_summary = self._planned_state.get("short_summary") or ""
            if also_heal:
                blender_bin = blender.find_blender()
                def _run_heal_and_fix():
                    import tempfile
                    import time
                    t0 = time.perf_counter()
                    with tempfile.TemporaryDirectory(prefix="fettle-heal-orient-") as td:
                        heal_target = Path(td) / out_path.name if orient_mode != "keep" else out_path
                        res = blender.heal_file(
                            self.source, heal_target, blender=blender_bin, fix_bambu=True,
                            bambu_machine=machine, bambu_process=process, bambu_filament=filament,
                            bambu_head=head, bambu_plate=plate,
                            bambu_process_overrides=proc_ov, bambu_filament_overrides=fil_ov,
                            bambu_system_dir=self.system_dir,
                        )
                        if not res.ok:
                            raise ValueError(res.reason or "Mesh healing failed")
                        orient_report = None
                        final_out = res.output
                        if orient_mode != "keep":
                            orient_report = orient.orient_3mf(
                                res.output, out_path, mode=orient_mode,
                                prefer_bed_face=prefer_bed_face,
                                process_name=process or "",
                                plate=None if orient_all_plates else plate,
                            )
                            final_out = out_path
                    payload = {
                        "output": str(final_out), "plate": plate, "machine": machine or "",
                        "process": process or "", "reverting_settings": 0, "sliced_verified": False,
                        "mesh_healed": True, "vertices": res.vertices, "faces": res.faces,
                        "changes": list(res.notes), "elapsed_seconds": round(time.perf_counter() - t0, 2),
                    }
                    if orient_report is not None:
                        payload["orientation"] = orient_report
                    return payload
                job = _run_heal_and_fix
                msg = "Healing mesh geometry and applying Bambu preset & overhang fixes…"
            else:
                job = partial(
                    bambu_prepare.quick_fix_project, self.source, out_path,
                    machine=machine, process=process, filament=filament, head=head, plate=plate,
                    process_overrides=proc_ov, filament_overrides=fil_ov, system_dir=self.system_dir,
                    orient_mode=orient_mode, prefer_bed_face=prefer_bed_face,
                    orient_all_plates=orient_all_plates,
                )
                msg = "Refreshing Bambu presets, fixing overhangs, and verifying 0 reverts…"
        except (ValueError, blender.BlenderNotFound) as exc:
            self.report.setPlainText(str(exc))
            self._enable_inputs()
            return
        self._run(job, self._quick_fixed, msg, failure_heading="Quick Fix stopped.")

    def _quick_fixed(self, result):
        output = Path(result["output"])
        elapsed = result.get("elapsed_seconds", 0.0)
        reverts = int(result.get("reverting_settings", 0))
        lines = [
            str(output),
            f"Quick Fix completed in {elapsed:.2f} s · Settings predicted to revert on reopen: {reverts}",
        ]
        if result.get("machine"):
            lines.append(f"Printer: {result['machine']}")
        if result.get("process"):
            lines.append(f"Process: {result['process']}")
        if result.get("mesh_healed"):
            lines.append(f"Mesh certified closed manifold: {result.get('vertices', 0):,}v · {result.get('faces', 0):,}f")
        orient_report = result.get("orientation")
        if isinstance(orient_report, dict) and str(orient_report.get("requested_mode", "keep")).lower() != "keep":
            lines.append(_format_orient_report_line(orient_report))
        changes = result.get("changes") or []
        if changes:
            lines.extend(["", "Changes applied:"])
            lines.extend(f"  • {c}" for c in changes)
        lines.extend([
            "",
            "Ready to open in Bambu Studio. Use 'Prepare & Slice' whenever you also want "
            "a full CLI slice estimate and startup G-code inspection.",
        ])
        report_text = "\n".join(lines)
        self.report.setPlainText(report_text)
        self._output = output
        badge = f"FIXED IN {elapsed:.1f}s · {reverts} REVERTS"
        self.preview.set_status_badge(badge, theme.GOOD if reverts == 0 else theme.ACCENT)
        self._advance_destination_after_write(output, self._pending_dest_was_auto)
        summary = self._pending_plan_summary or _short_printer_name(result.get("machine") or "") or "Preset patch"
        self._record_session_output(
            output=output,
            kind="quick_fix",
            kind_label="Quick Fix",
            plate=int(result.get("plate", self.plate.value())),
            machine=str(result.get("machine") or self.preset_fields["machine"].text().strip()),
            process=str(result.get("process") or self.preset_fields["process"].text().strip()),
            summary=summary,
            report_text=report_text,
            reverting_settings=reverts,
            badge_text=badge,
            badge_color=theme.GOOD if reverts == 0 else theme.ACCENT,
        )
        self.set_preview_source("prepared", preserve_camera=True)
        self._last_revert_count = reverts
        self._emit_ui_focus("quick_fixed")

    def prepare(self):
        if self.worker or self.source is None:
            return
        self._output = None
        try:
            presets = {kind: field.text().strip() for kind, field in self.preset_fields.items()}
            if not presets["machine"] or not presets["process"]:
                raise ValueError("Choose a printer and process preset.")
            presets["filament"] = presets["filament"] or None
            info = self._resolve_machine_info(presets["machine"])
            is_single = bool(info and not info["is_dual_head"] and info.get("default_head") == "single")
            head = self.head.currentData()
            size = self.nozzle.text().strip()
            if is_single:
                head = head or "single"
                if head != "single":
                    raise ValueError(f"{presets['machine']} is a single-nozzle printer; use Single nozzle.")
                if not size and info.get("nozzle_diameters"):
                    size = f"{info['nozzle_diameters'][0]:g}"
            else:
                if not head:
                    raise ValueError("Choose the physical head or heads you expect this plate to use.")
                if not size and head != "both":
                    raise ValueError("Enter the expected nozzle diameter for this head.")
            out_path, was_auto = self._resolve_action_destination("sliced")
            orient_all_plates = self.selected_orient_all_plates()
            self._pending_dest_was_auto = was_auto
            self._pending_plan_summary = self._planned_state.get("short_summary") or ""
            job = partial(
                bambu_prepare.prepare_project, self.source, out_path,
                **presets, head=head, nozzle=float(size) if size else None, plate=self.plate.value(),
                process_overrides=_overrides(self.process_edits.toPlainText()),
                filament_overrides=_overrides(self.material_edits.toPlainText()), system_dir=self.system_dir,
                orient_mode=self.selected_orient_mode(), prefer_bed_face=self.selected_prefer_bed_face(),
                orient_all_plates=orient_all_plates,
            )
        except ValueError as exc:
            self.report.setPlainText(str(exc))
            self._enable_inputs()
            return
        self._run(job, self._prepared, "Building the editable project and slicing the selected plate…",
                  failure_heading="Preparation stopped.")

    def _prepared(self, result):
        output = Path(result["output"])
        total_seconds = int(result["prediction_seconds"])
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        reverts = int(result.get("reverting_settings", 0))
        lines = [
            str(output),
            f"Plate {result['plate']} · Bambu CLI estimate {hours}h {minutes}m {seconds}s · "
            f"{result['weight_grams']:g} g",
            f"Settings predicted to revert on reopen: {reverts}",
            f"Machine startup check: {'passed' if result['startup_checked'] else 'unconfirmed'}",
        ]
        if result.get("machine"):
            lines.insert(1, f"Printer: {result['machine']}")
        orient_report = result.get("orientation")
        if isinstance(orient_report, dict) and str(orient_report.get("requested_mode", "keep")).lower() != "keep":
            lines.append(_format_orient_report_line(orient_report))
        for tool in result["used_nozzles"]:
            lines.append(f"Sliced nozzle: {tool['head']} · {tool['nozzle_mm']:g} mm")
        for message in result.get("native_warnings", []):
            lines.append(f"Bambu Studio advisory: {message}")
        changes = result.get("preset_changes", [])
        if changes:
            lines.extend(["", "Changed presets"])
            for change in changes:
                lines.append(f"Slot {change['slot']} · {change['previous_preset']} → {change['selected_preset']}")
                if change['previous_override_keys']:
                    lines.append("Previous overrides cleared: " + ", ".join(change['previous_override_keys']))
        snap = self._snapshot_prepared(result)
        self._last_prepared = snap
        if self._baseline is None or self._baseline.get("source") != snap["source"]:
            self._baseline = snap
            self._refresh_compare_strip()
        else:
            cmp = _compare_prepared(self._baseline, snap)
            lines.extend(cmp["report_lines"])
            self._refresh_compare_strip(cmp)
        lines += ["", "Open the prepared project in Bambu Studio. Slice this plate again and compare "
                  "the time, material, and intended features in Preview. Confirm the printer, fitted "
                  "nozzle, bed surface, and loaded AMS slot before printing."]
        report_text = "\n".join(lines)
        self.report.setPlainText(report_text)
        self._output = output
        self._advance_destination_after_write(output, self._pending_dest_was_auto)
        badge = "PREPARED & SLICED"
        self.preview.set_status_badge(badge, theme.GOOD if reverts == 0 else theme.ACCENT)
        summary = self._pending_plan_summary or _short_printer_name(result.get("machine") or "") or "Sliced"
        self._record_session_output(
            output=output,
            kind="prepare_slice",
            kind_label="Sliced",
            plate=int(result.get("plate", self.plate.value())),
            machine=str(result.get("machine") or self.preset_fields["machine"].text().strip()),
            process=str(result.get("process") or self.preset_fields["process"].text().strip()),
            summary=summary,
            report_text=report_text,
            reverting_settings=reverts,
            badge_text=badge,
            badge_color=theme.GOOD if reverts == 0 else theme.ACCENT,
            prediction_seconds=total_seconds,
            weight_grams=float(result["weight_grams"]),
        )
        self.set_preview_source("prepared", preserve_camera=True)
        self._last_revert_count = reverts
        self._emit_ui_focus("prepared")

    def _run(self, job, callback, progress, failure_heading="Source inspection failed."):
        self._failure_heading = failure_heading
        self._output = None
        self.report.setPlainText(progress)
        self._on_complete = callback
        self.worker = _Work(job, self)
        self.worker.finished.connect(self._finished)
        self._enable_inputs()
        short = "Working…"
        if "slicing" in progress.lower():
            short = "Slicing…"
        elif "quick" in failure_heading.lower() or "refreshing" in progress.lower() or "healing" in progress.lower():
            short = "Quick Fix…"
        elif "reading" in progress.lower() or "checking" in progress.lower():
            short = "Inspecting…"
        self.worker_state_changed.emit(True, short)
        self.worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        try:
            if worker.error:
                self.report.setPlainText(f"{self._failure_heading}\n{worker.error}")
                self._emit_ui_focus("error")
            else:
                self._on_complete(worker.result)
        except (KeyError, TypeError, ValueError) as exc:
            self.report.setPlainText(f"Could not read the project report. {exc}")
            self._emit_ui_focus("error")
        finally:
            worker.deleteLater()
            self._enable_inputs()
            self.worker_state_changed.emit(False, "")

    def open_result(self):
        if self._output is not None:
            try:
                plate_fill.open_in_bambu(self._output)
            except Exception as exc:
                self.report.appendPlainText(f"Could not open Bambu Studio. {exc}")
