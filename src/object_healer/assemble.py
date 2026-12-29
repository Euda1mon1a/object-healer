"""Assemble multi-object Bambu 3MF projects into one multi-part object, or pack onto plate 1.

Supports two workflows for multi-object / multi-plate 3MF files:
1. `assemble` (single multi-part object): merges separate 3MF objects into one `<object>`
   with multiple `<component>`s and per-part `extruder` colors in `Metadata/model_settings.config`
   (matching CAD offsets, stacking split stepped tiers, omitting redundant loose alignment pegs,
   and seating laid-flat socket/tenon sign parts upright into their top socket).
2. `one-plate` (pack all objects on plate 1): keeps each object in its flat printable orientation
   (`z_min = 0`) and packs every build item from all plates onto plate 1 clear of the prime tower.
"""
from __future__ import annotations

import html
import json
import math
import re
import shutil
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import core_veneer as cv
from . import plate_fill as pf
from .bambu_profiles import DEFAULT_SYSTEM_DIR
from .stomata_workload import workload_lease

RX_POS90 = [1.0, 0, 0, 0, 0, 1.0, 0, -1.0, 0, 0, 0, 0]  # (x, y, z) -> (x, -z, y), det = +1
PEG_NAME = re.compile(r"\b(peg|dowel|alignment\s+pin)\b", re.I)


@dataclass
class SubPart:
    part_id: str
    model_path: str
    name: str
    extruder: str
    face_count: int
    verts: list[tuple[float, float, float]]
    comp_xf: list[float]
    source_offset: tuple[float, float, float]
    parent_oid: str
    parent_xf: list[float]
    tris: list[tuple[int, int, int]] = field(default_factory=list)

    @property
    def local_bounds(self):
        xs = [p[0] for p in self.verts]
        ys = [p[1] for p in self.verts]
        zs = [p[2] for p in self.verts]
        return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))

    @property
    def local_span(self):
        b = self.local_bounds
        return (b[1] - b[0], b[3] - b[2], b[5] - b[4])


@dataclass
class MultiLayout:
    mode: str
    count: int
    part_count: int
    omitted_pegs: int
    gap: float
    part: tuple          # footprint (width, depth) in mm
    height: float        # Z height in mm
    area: tuple          # usable (x0, y0, x1, y1)
    free: int            # copies (or items) that fit on plate 1
    tower: tuple | None
    xfs: list = field(default_factory=list)       # for mode='assemble': build item xfs
    comp_xfs: list = field(default_factory=list)  # for mode='assemble': (SubPart, 12-float xf)
    packed: list = field(default_factory=list)    # for mode='one-plate': (oid, name, xf)
    h2c: bool = False
    base_extruder: str | None = None
    core_extruder: str | None = None
    veneer_mm: float = 0.8
    printer: str = "source"
    ams_slots: int = 0

    @property
    def fits(self):
        if self.mode == "one-plate":
            return len(self.packed) >= self.count and self.count > 0
        return len(self.xfs) >= self.count and self.count > 0

    def summary(self):
        w, d = self.part
        peg_note = f" ({self.omitted_pegs} loose peg(s) omitted)" if self.omitted_pegs else ""
        tags = []
        if self.printer == "a1":
            tags.append("A1 256x256")
        elif self.h2c:
            tags.append("H2C 330x320")
        if self.printer == "a1" and self.ams_slots > A1_AMS_LITE_SLOTS:
            tags.append(f"AMS Lite {self.ams_slots}/{A1_AMS_LITE_SLOTS} slots")
        if self.base_extruder:
            tags.append(f"base slot {self.base_extruder}")
        if self.core_extruder:
            tags.append(f"core slot {self.core_extruder} ({self.veneer_mm:g}mm veneer)")
        tag_str = f" [{' · '.join(tags)}]" if tags else ""
        if self.mode == "one-plate":
            head = f"{self.part_count} objects ({w:.1f} x {d:.1f} mm packed, {self.gap:g} mm gap){tag_str}: "
            if self.fits:
                return head + "all fit on plate 1"
            return head + f"only {len(self.packed)} of {self.count} fit on plate 1"
        head = (f"Assembled {self.part_count} parts{peg_note} -> "
                f"{w:.1f} x {d:.1f} x {self.height:.1f} mm, {self.gap:g} mm gap{tag_str}: ")
        if self.fits:
            return head + f"{self.count} placed, room for {self.free} on plate 1"
        return head + f"only {self.free} fit on plate 1, not {self.count}"


BBL_SYSTEM = DEFAULT_SYSTEM_DIR
PRINTER_TARGETS = ("source", "h2c", "a1")
A1_AMS_LITE_SLOTS = 4
A1_PRESET_DEFAULTS = {
    "0.2": (
        "Bambu Lab A1 0.2 nozzle",
        "0.10mm Standard @BBL A1 0.2 nozzle",
        "Bambu PLA Basic @BBL A1 0.2 nozzle",
    ),
    "0.4": (
        "Bambu Lab A1 0.4 nozzle",
        "0.20mm Standard @BBL A1",
        "Bambu PLA Basic @BBL A1",
    ),
    "0.6": (
        "Bambu Lab A1 0.6 nozzle",
        "0.30mm Standard @BBL A1 0.6 nozzle",
        "Bambu PLA Basic @BBL A1",
    ),
    "0.8": (
        "Bambu Lab A1 0.8 nozzle",
        "0.40mm Standard @BBL A1 0.8 nozzle",
        "Bambu PLA Basic @BBL A1",
    ),
}
_TREE_SUPPORT_DEFAULTS = {
    "enable_support": "1",
    "support_type": "tree(auto)",
    "support_on_build_plate_only": "1",
    "support_critical_regions_only": "1",
    "support_remove_small_overhang": "1",
}
_A1_MINI_RE = re.compile(r"\b(a1[\s_-]*mini|a1m)\b", re.I)
_A1_RE = re.compile(r"\ba1\b", re.I)
_H2C_RE = re.compile(r"\bh2c\b", re.I)


def detect_printer_kind(cfg: dict | None) -> str:
    """Classify a Bambu project_settings dict as 'h2c', 'a1', or 'other'.

    Explicitly excludes Bambu Lab A1 mini (A1M, 180x180) from 'a1' (256x256).
    """
    if not isinstance(cfg, dict):
        return "other"
    model = str(cfg.get("printer_model") or "")
    pid = str(cfg.get("printer_settings_id") or "")
    text = f"{model} {pid}".strip()
    if not text:
        text = str(cfg.get("print_settings_id") or "")
    if _H2C_RE.search(text):
        return "h2c"
    if _A1_MINI_RE.search(text):
        return "other"
    if _A1_RE.search(text):
        return "a1"
    return "other"


def normalize_printer_target(printer: str | None = None, *, h2c: bool = False) -> str:
    """Resolve `(printer, h2c)` into a canonical target in `PRINTER_TARGETS`."""
    if printer is not None:
        val = str(printer).strip().lower()
        if val not in PRINTER_TARGETS:
            raise ValueError(
                f"Unsupported printer target {printer!r}; expected one of {', '.join(PRINTER_TARGETS)}."
            )
        if h2c and val == "a1":
            raise ValueError("Conflicting printer options: cannot combine h2c=True with printer='a1'.")
        if val == "source" and h2c:
            return "h2c"
        return val
    return "h2c" if h2c else "source"


def _normalize_a1_nozzle(nozzle: str | float = "0.4") -> str:
    raw = str(nozzle).strip()
    try:
        key = f"{float(raw):.1f}"
    except ValueError:
        key = raw
    if key not in A1_PRESET_DEFAULTS:
        raise ValueError(
            f"Unsupported Bambu Lab A1 nozzle {nozzle!r}; expected one of {', '.join(A1_PRESET_DEFAULTS)}."
        )
    return key


def _clamp_a1_wipe_tower(cfg: dict) -> None:
    """Ensure wipe_tower_x/y sit inside A1's 256x256 bed when not explicitly positioned."""
    width = float(cfg.get("prime_tower_width", 35))
    try:
        wx = float((cfg.get("wipe_tower_x") or [15.0])[0])
        wy = float((cfg.get("wipe_tower_y") or [218.0])[0])
    except (TypeError, ValueError, IndexError):
        wx, wy = -1.0, -1.0
    if not (0.0 <= wx and wx + width <= 256.0 and 0.0 <= wy and wy + width <= 256.0):
        cfg["wipe_tower_x"] = ["15.000"]
        cfg["wipe_tower_y"] = ["%.3f" % max(3.0, 253.0 - width)]


def _load_bbl_chain(subdir: str, name: str, root: Path = BBL_SYSTEM) -> dict:
    p = root / subdir / f"{name}.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    base = {}
    if data.get("inherits"):
        base.update(_load_bbl_chain(subdir, data["inherits"], root))
    for inc in data.get("include") or []:
        base.update(_load_bbl_chain(subdir, inc, root))
    skip = {"type", "name", "from", "setting_id", "instantiation", "inherits", "include",
            "description", "compatible_printers", "compatible_printers_condition", "filament_id"}
    for k, v in data.items():
        if k not in skip:
            base[k] = v
    return base


def h2c_settings(cfg: dict) -> dict:
    """Upgrade a Bambu Studio project_settings dict to Bambu Lab H2C 0.4 nozzle."""
    out = dict(cfg)
    cols = list(out.get("filament_colour") or ["#FFFFFF"])
    n_fil = len(cols)
    for k, v in {**_load_bbl_chain("machine", "Bambu Lab H2C 0.4 nozzle"),
                 **_load_bbl_chain("process", "0.20mm Standard @BBL H2C")}.items():
        out[k] = [str(x) for x in v] if isinstance(v, list) else str(v)
    for k, v in _load_bbl_chain("filament", "Bambu PLA Basic @BBL H2C").items():
        if k == "filament_colour":
            continue
        vals = [str(x) for x in v] if isinstance(v, list) else [str(v)]
        out[k] = vals * n_fil
    for drop in ("filament_id", "filament_contact_safe", "filament_emission_safe",
                 "filament_ingredients_safe", "filament_long_retractions_when_ec",
                 "filament_retraction_distances_when_ec", "deretract_speed_extruder_change",
                 "extruder_clearance_radius", "extruder_height_gap", "adaptive_layer_height",
                 "layer_time_smoothing", "layer_time_smoothing_threshold"):
        out.pop(drop, None)
    mat = ["0" if i == j else "150" for _ in range(2) for i in range(n_fil) for j in range(n_fil)]
    out.update({
        "printer_model": "Bambu Lab H2C",
        "printer_settings_id": "Bambu Lab H2C 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL H2C",
        "print_compatible_printers": ["Bambu Lab H2C 0.4 nozzle"],
        "printable_area": ["0x0", "330x0", "330x320", "0x320"],
        "extruder_printable_area": ["0x0,325x0,325x320,0x320", "25x0,330x0,330x320,25x320"],
        "printable_height": "325",
        "prime_tower_width": "60",
        "curr_bed_type": "Textured PEI Plate",
        "best_object_pos": "0.3,0.5",
        "default_wipe_tower_pos": "0.644,0.977",
        "enable_long_retraction_when_cut": "2",
        "extruder_ams_count": ["1#1|4#0", "1#0|4#2"],
        "extruder_nozzle_count": ["1", "6"],
        "extruder_nozzle_diameter": ["0.4", "0.6", "0.4", "0.4", "0.4", "0.4", "0.2"],
        "extruder_nozzle_slot": ["0", "1", "2", "3", "4", "5", "6"],
        "extruder_nozzle_stats": ["Standard#1", "Standard#4"],
        "extruder_nozzle_stats_new": ["Standard#1", "Standard#4"],
        "extruder_nozzle_volume_type": ["Standard"] * 7,
        "flush_multiplier": ["1", "1"],
        "flush_multiplier_fast": ["1.2", "1.2"],
        "flush_volumes_matrix": mat,
        "filament_colour": cols,
        "filament_settings_id": ["Bambu PLA Basic @BBL H2C"] * n_fil,
        "filament_type": ["PLA"] * n_fil,
        "filament_vendor": ["Bambu Lab"] * n_fil,
        "filament_diameter_map": ["0.4"] * n_fil,
        "filament_self_index": [str(i) for i in range(1, n_fil + 1) for _ in range(3)],
        **_TREE_SUPPORT_DEFAULTS,
    })
    return out


def a1_settings(cfg: dict, nozzle: str = "0.4") -> dict:
    """Convert a Bambu Studio project_settings dict to Bambu Lab A1 (256x256x256, single nozzle)."""
    nz = _normalize_a1_nozzle(nozzle)
    machine_id, process_id, filament_id = A1_PRESET_DEFAULTS[nz]
    out = dict(cfg)
    cols = list(out.get("filament_colour") or ["#FFFFFF"])
    n_fil = len(cols)
    for k, v in {**_load_bbl_chain("machine", machine_id),
                 **_load_bbl_chain("process", process_id)}.items():
        out[k] = [str(x) for x in v] if isinstance(v, list) else str(v)
    for k, v in _load_bbl_chain("filament", filament_id).items():
        if k == "filament_colour":
            continue
        vals = [str(x) for x in v] if isinstance(v, list) else [str(v)]
        out[k] = vals * n_fil
    for drop in (
        "filament_id", "filament_contact_safe", "filament_emission_safe",
        "filament_ingredients_safe", "filament_long_retractions_when_ec",
        "filament_retraction_distances_when_ec", "deretract_speed_extruder_change",
        "extruder_nozzle_stats_new", "farthest_point_timelapse",
        "unprintable_filament_types", "filament_diameter_map",
        "adaptive_layer_height", "layer_time_smoothing", "layer_time_smoothing_threshold",
    ):
        out.pop(drop, None)
    mat = ["0" if i == j else "280" for i in range(n_fil) for j in range(n_fil)]
    out.update({
        "printer_model": "Bambu Lab A1",
        "printer_variant": nz,
        "printer_settings_id": machine_id,
        "print_settings_id": process_id,
        "print_compatible_printers": [machine_id],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "printable_height": "256",
        "bed_exclude_area": [],
        "extruder_printable_area": [],
        "extruder_printable_height": [],
        "head_wrap_detect_zone": ["226x224", "256x224", "256x256", "226x256"],
        "physical_extruder_map": ["0"],
        "single_extruder_multi_material": "1",
        "master_extruder_id": "1",
        "ams_nozzle_idx": ["0"],
        "nozzle_diameter": [nz],
        "nozzle_volume_type": ["Standard"],
        "extruder_max_nozzle_count": ["1"],
        "extruder_nozzle_count": ["1"],
        "extruder_nozzle_diameter": [nz],
        "extruder_nozzle_volume_type": ["Standard"],
        "extruder_colour": ["#018001"],
        "extruder_offset": ["0x0"],
        "extruder_variant_list": ["Direct Drive Standard"],
        "printer_extruder_id": ["1"],
        "printer_extruder_variant": ["Direct Drive Standard"],
        "print_extruder_id": ["1"],
        "print_extruder_variant": ["Direct Drive Standard"],
        "extruder_ams_count": [],
        "extruder_nozzle_slot": [],
        "extruder_nozzle_stats": [],
        "enable_prime_tower": "1" if n_fil >= 2 else str(out.get("enable_prime_tower", "0")),
        "prime_tower_width": "35",
        "prime_tower_brim_width": "3",
        "curr_bed_type": "Textured PEI Plate",
        "best_object_pos": "0.5,0.5",
        "default_wipe_tower_pos": "0,1",
        "flush_multiplier": ["1"],
        "flush_multiplier_fast": ["1.2"],
        "flush_volumes_matrix": mat,
        "flush_volumes_vector": ["140"] * (2 * n_fil),
        "filament_colour": cols,
        "filament_settings_id": [filament_id] * n_fil,
        "filament_type": ["PLA"] * n_fil,
        "filament_vendor": ["Bambu Lab"] * n_fil,
        "filament_self_index": [str(i) for i in range(1, n_fil + 1)],
        "filament_extruder_variant": ["Direct Drive Standard"] * n_fil,
        "filament_extruder_compatibility": ["0"] * n_fil,
        "filament_nozzle_map": ["0"] * n_fil,
        "filament_map": ["1"] * n_fil,
        "filament_map_mode": "Auto For Flush",
        "inherits_group": [""] * (n_fil + 2),
        "different_settings_to_system": [""] * (n_fil + 2),
        "from": "project",
        "version": str(out.get("version") or "02.09.02.62"),
    })
    _clamp_a1_wipe_tower(out)
    return out


def printer_settings(cfg: dict, printer: str | None) -> dict:
    """Convert `cfg` to target printer preset ('h2c', 'a1', or 'source'/None)."""
    target = normalize_printer_target(printer)
    if target == "h2c":
        return h2c_settings(cfg)
    if target == "a1":
        return a1_settings(cfg)
    return dict(cfg)


def fit_a1_ams_lite(cfg: dict, used_slots: set[int]) -> dict:
    """Trim unused trailing filament slots above 4 (AMS Lite) when every used slot is <= 4.

    If any referenced part or core slot exceeds 4, all filament slots are preserved so no
    extruder index breaks in Bambu Studio.
    """
    cols = list(cfg.get("filament_colour") or ["#FFFFFF"])
    max_used = max(used_slots, default=1)
    if len(cols) <= A1_AMS_LITE_SLOTS or max_used > A1_AMS_LITE_SLOTS:
        return cfg
    nozzle = str(cfg.get("printer_variant") or (cfg.get("nozzle_diameter") or ["0.4"])[0])
    trimmed = a1_settings({**cfg, "filament_colour": cols[:A1_AMS_LITE_SLOTS]}, nozzle=nozzle)
    for keep_key in ("enable_support", "support_type", "support_on_build_plate_only",
                     "support_critical_regions_only", "support_remove_small_overhang",
                     "flush_into_infill", "wipe_tower_x", "wipe_tower_y"):
        if keep_key in cfg:
            trimmed[keep_key] = cfg[keep_key]
    return trimmed


def _used_extruder_slots_multi(
    subparts: list[SubPart],
    comp_xfs: list[tuple[SubPart, list[float]]],
    base_extruder: str | None,
    colours: list[str],
    core_extruder: str | None = None,
) -> set[int]:
    slots: set[int] = set()
    for sp in subparts:
        ext = resolve_part_extruder(sp, comp_xfs, base_extruder, colours)
        try:
            iv = int(str(ext))
            if iv >= 1:
                slots.add(iv)
        except ValueError:
            pass
    if core_extruder:
        try:
            iv = int(str(core_extruder))
            if iv >= 1:
                slots.add(iv)
        except ValueError:
            pass
    return slots or {1}


def _transform_pts(verts, xf):
    return [
        (x * xf[0] + y * xf[3] + z * xf[6] + xf[9],
         x * xf[1] + y * xf[4] + z * xf[7] + xf[10],
         x * xf[2] + y * xf[5] + z * xf[8] + xf[11])
        for x, y, z in verts
    ]


def _find_top_socket(verts):
    """Detect a rectangular socket opening on the top face with a recessed flat floor."""
    if verts is None or len(verts) == 0:
        return None
    zs = [v[2] for v in verts]
    z_min, z_max = min(zs), max(zs)
    mid_z = sorted({round(z, 3) for z in zs if z_min + 4.5 < z < z_max - 3.0})
    for zf in mid_z:
        pts = [(x, y) for x, y, z in verts if abs(z - zf) < 0.05]
        xs = sorted({round(x, 3) for x, _ in pts})
        ys = sorted({round(y, 3) for _, y in pts})
        if len(xs) == 2 and len(ys) == 2:
            w, d = xs[1] - xs[0], ys[1] - ys[0]
            if 2.0 < w < 25.0 and 2.0 < d < 25.0:
                return ((xs[0] + xs[1]) / 2.0, (ys[0] + ys[1]) / 2.0, zf, w, d)
    return None


def _compute_assembled_components(subparts: list[SubPart]) -> tuple[list[tuple[SubPart, list[float]]], int]:
    """Compute 3D component transforms that assemble separate parts into one multi-part object."""
    has_tiers = sum(1 for p in subparts if p.local_span[0] > 80.0 and not PEG_NAME.search(p.name)) >= 2
    omitted = 0
    kept: list[SubPart] = []
    for p in subparts:
        if has_tiers and PEG_NAME.search(p.name):
            omitted += 1
            continue
        kept.append(p)
    if not kept:
        kept, omitted = list(subparts), 0

    first_oid = kept[0].parent_oid
    base_group = [p for p in kept if p.parent_oid == first_oid]
    others = [p for p in kept if p.parent_oid != first_oid]
    out: list[tuple[SubPart, list[float]]] = []

    max_w = max(p.local_span[0] for p in kept)
    tiers = [p for p in kept if abs(p.local_span[0] - max_w) < 1.0 and max_w > 80.0]
    if len(tiers) >= 2:
        tiers.sort(key=lambda p: -p.local_span[1])  # deepest Y tier on bottom
        x_center = max_w / 2.0
        base_b = tiers[0].local_bounds
        base_y = (base_b[3] - base_b[2]) / 2.0 - 4.0 if abs(base_b[3] - 89.0) < 1.0 else (base_b[3] - base_b[2]) / 2.0
        y_back = base_y + base_b[3]
        z_cursor = 0.0
        for t in tiers:
            tb = t.local_bounds
            tz = z_cursor - tb[4]
            ty = y_back - tb[3]
            out.append((t, [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0, x_center, ty, tz]))
            z_cursor += tb[5] - tb[4]
        tier_ids = {id(t) for t in tiers}
        remaining = [p for p in kept if id(p) not in tier_ids]
    elif len(base_group) > 1:
        for p in base_group:
            out.append((p, list(p.comp_xf)))
        remaining = others
    else:
        remaining = list(kept)

    # Check if an assembled tier has a top socket for laid-flat sign parts (pole -> block -> topper)
    socket_info = None
    for p, xf in out:
        s = _find_top_socket(p.verts)
        if s is not None:
            sx, sy, sz_floor, sw, sd = s
            socket_info = (xf[9] + sx, xf[10] + sy, xf[11] + sz_floor, sw, sd)
            break

    if socket_info is not None and remaining:
        sx, sy, sz_floor, sw, sd = socket_info
        # Identify pole (slender along Y, tenon width/thickness matching socket sw x sd)
        poles = [p for p in remaining if p.local_span[1] > p.local_span[0] * 3.0 and p.local_span[2] <= sd + 1.0]
        if poles:
            pole = poles[0]
            pb = pole.local_bounds
            tz_pole = sz_floor - pb[2]
            out.append((pole, RX_POS90[:9] + [sx, sy, tz_pole]))
            z_pole_top = tz_pole + pb[3]
            rem2 = [p for p in remaining if p is not pole]
            # Identify sign block (has bottom socket matching pole and top slots) vs topper
            blocks = [p for p in rem2 if p.local_span[1] < 25.0 and p.local_span[0] > 30.0]
            if blocks:
                block = blocks[0]
                bb = block.local_bounds
                inner = [v[1] for v in block.verts if abs(v[0]) < sw / 2.0 + 0.3 and abs(v[2]) < sd / 2.0 + 0.3 and v[1] < bb[3] - 1.0]
                y_ceil = max(inner) if inner else 1.0
                tz_block = z_pole_top - y_ceil
                out.append((block, RX_POS90[:9] + [sx, sy, tz_block]))
                slot_pts = [(v[0], v[1]) for v in block.verts if bb[2] + 1.0 < v[1] < bb[3] - 1.0 and abs(v[0]) > 15.0]
                slot_fy = min(y for _, y in slot_pts) if slot_pts else 1.3
                slot_cx = (min(x for x, _ in slot_pts) + max(x for x, _ in slot_pts)) / 2.0 if slot_pts else 0.0
                for topper in [p for p in rem2 if p is not block]:
                    tb = topper.local_bounds
                    tz_top = tz_block + slot_fy - tb[2]
                    out.append((topper, RX_POS90[:9] + [sx + slot_cx, sy, tz_top]))
                remaining = []

    # Fallback for any remaining parts: use CAD source_offset if non-zero, else build transform
    for p in remaining:
        ox, oy, oz = p.source_offset
        if abs(ox) > 1e-3 or abs(oy) > 1e-3:
            xf = p.comp_xf[:9] + [ox, oy, oz]
        else:
            xf = pf.compose(p.comp_xf, p.parent_xf)
        out.append((p, xf))

    return out, omitted


class MultiPlan:
    """Read a single- or multi-object 3MF project and plan 3D assembly or 1-plate packing."""

    def __init__(self, path, settings=None, out_dir=None, out_stem=None):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            if sum(i.file_size for i in z.infolist()) > pf.MAX_ARCHIVE:
                raise pf.FillError(f"The 3mf unpacks to more than {pf.MAX_ARCHIVE >> 30} GB.")
            cache = {}
            self.model = pf._read(z, pf.MODEL, cache).decode("utf-8")
            self.mset = pf._read(z, pf.MSET, cache).decode("utf-8")
            self.cfg = json.loads(
                settings if settings is not None else pf._read(z, pf.PSET, cache).decode("utf-8")
            )
            if "printable_area" not in self.cfg:
                raise pf.FillError("The project settings have no printable_area.")
            build = re.search(r"<build\b.*?</build>", self.model, re.S)
            raw_items = [
                dict(pf.ATTR.findall(t))
                for t in re.findall(r"<item\b[^>]*>", build.group(0) if build else "")
            ]
            if not raw_items:
                raise pf.FillError("The project has no build items.")
            self.subparts: list[SubPart] = []
            self.build_items: list[tuple[str, str, list[float], list[tuple[float, float, float]]]] = []
            budget = {"points": 0, "visits": 0}
            for it in raw_items:
                oid = pf.object_id(it.get("objectid", ""))
                ixf = [float(v) for v in it.get("transform", pf.fmt(pf.IDENT)).split()]
                if len(ixf) != 12:
                    raise pf.FillError("A build item transform in the 3mf is malformed.")
                lin = ixf[:9] + [0.0, 0.0, 0.0]
                obj_name, obj_ext, part_meta = self._parse_object_meta(oid)
                pts = []
                for comp_path, comp_oid, comp_xf in self._object_components(oid):
                    c_verts = pf._points(z, comp_oid, comp_path, pf.IDENT, cache, budget=budget)
                    c_tris = pf._triangles(z, comp_oid, comp_path, cache)
                    pts.extend(_transform_pts(c_verts, pf.compose(comp_xf, lin)))
                    pmeta = part_meta.get(comp_oid, {})
                    pname = pmeta.get("name") or obj_name
                    pext = pmeta.get("extruder") or obj_ext or "1"
                    pfc = int(pmeta.get("face_count") or len(c_tris) or 0)
                    soff = (
                        float(pmeta.get("source_offset_x") or 0.0),
                        float(pmeta.get("source_offset_y") or 0.0),
                        float(pmeta.get("source_offset_z") or 0.0),
                    )
                    self.subparts.append(
                        SubPart(comp_oid, comp_path.lstrip("/"), pname, pext, pfc,
                                c_verts, comp_xf, soff, oid, ixf, c_tris)
                    )
                if not pts:
                    raise pf.FillError(f"Object {oid} has no mesh.")
                self.build_items.append((oid, obj_name, ixf, pts))
        self.object_count = len({oid for oid, _, _, _ in self.build_items})
        self.part_count = len(self.subparts)
        self.name = (
            self.build_items[0][1]
            if self.object_count == 1 and self.part_count == 1
            else f"{self.object_count} objects ({self.part_count} parts)"
        )
        self.printer = self.cfg.get("printer_settings_id", "unknown printer")
        self.out_dir = Path(out_dir) if out_dir else self.path.parent
        self.out_stem = out_stem or self.path.stem
        self._comp_xfs, self._omitted_pegs = _compute_assembled_components(self.subparts)
        self._assembled_pts = []
        for sp, xf in self._comp_xfs:
            self._assembled_pts.extend(_transform_pts(sp.verts, xf))

    def _object_components(self, oid: str) -> list[tuple[str, str, list[float]]]:
        m = re.search(r'<object\b[^>]*\bid="%s"[^>]*>.*?</object>' % oid, self.model, re.S)
        if not m:
            raise pf.FillError(f"object {oid} is missing from {pf.MODEL}")
        block = m.group(0)
        comps = []
        for tag in re.findall(r"<component\b[^>]*>", block):
            at = dict(pf.ATTR.findall(tag))
            sub = [float(v) for v in at.get("transform", pf.fmt(pf.IDENT)).split()]
            if len(sub) != 12:
                raise pf.FillError("A component transform in the 3mf is malformed.")
            comps.append((at.get("p:path", "/" + pf.MODEL), pf.object_id(at.get("objectid", "")), sub))
        if not comps:
            comps.append(("/" + pf.MODEL, oid, list(pf.IDENT)))
        return comps

    def _parse_object_meta(self, oid: str) -> tuple[str, str, dict[str, dict[str, str]]]:
        m = re.search(r'<object id="%s">(.*?)</object>' % oid, self.mset, re.S)
        if not m:
            return (f"object {oid}", "1", {})
        block = m.group(1)
        head = block.split("<part", 1)[0]
        kv = dict(re.findall(r'<metadata key="([^"]+)" value="([^"]*)"', head))
        name = html.unescape(kv.get("name", f"object {oid}"))
        ext = kv.get("extruder", "1")
        parts: dict[str, dict[str, str]] = {}
        for pm in re.finditer(r'<part id="(\d+)"[^>]*>(.*?)</part>', block, re.S):
            pid, pbody = pm.group(1), pm.group(2)
            pkv = dict(re.findall(r'<metadata key="([^"]+)" value="([^"]*)"', pbody))
            if "name" in pkv:
                pkv["name"] = html.unescape(pkv["name"])
            fcm = re.search(r'face_count="(\d+)"', pbody)
            if fcm:
                pkv["face_count"] = fcm.group(1)
            parts[pid] = pkv
        return (name, ext, parts)

    @property
    def bed(self) -> tuple[float, float, float, float]:
        """Full source build-plate bounding box (x0, y0, x1, y1) in mm."""
        return pf.poly_box(self.cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])

    def bed_for(self, h2c=False, *, printer: str | None = None) -> tuple[float, float, float, float]:
        """Full build-plate bounding box (x0, y0, x1, y1) in mm for target `printer`."""
        cfg = self._active_cfg(h2c, printer=printer)
        return pf.poly_box(cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])

    def _active_cfg(self, h2c=False, *, printer: str | None = None) -> dict:
        target = normalize_printer_target(printer, h2c=h2c)
        if target == "h2c":
            if detect_printer_kind(self.cfg) != "h2c":
                return h2c_settings(self.cfg)
            out = dict(self.cfg)
            out.update(_TREE_SUPPORT_DEFAULTS)
            return out
        if target == "a1":
            if detect_printer_kind(self.cfg) != "a1":
                return a1_settings(self.cfg)
            return dict(self.cfg)
        return self.cfg

    def usable_area(self, any_nozzle=False, edge=3.0, h2c=False, *, printer: str | None = None):
        cfg = self._active_cfg(h2c, printer=printer)
        area = pf.poly_box(cfg["printable_area"])
        if not any_nozzle:
            for reach in cfg.get("extruder_printable_area") or []:
                r = pf.poly_box(reach)
                if r:
                    area = (max(area[0], r[0]), max(area[1], r[1]), min(area[2], r[2]), min(area[3], r[3]))
        return (area[0] + edge, area[1] + edge, area[2] - edge, area[3] - edge)

    def tower_rect(self, area, mode="corner", depth=None, h2c=False, *, printer: str | None = None):
        target = normalize_printer_target(printer, h2c=h2c)
        cfg = self._active_cfg(h2c, printer=printer)
        return pf._compute_tower_rect(cfg, area, mode=mode, depth=depth, promoted=(target != "source"))

    def layout(self, mode="assemble", count=1, gap=4.0, rotate=0.0, edge=3.0,
               tower="corner", tower_depth=None, any_nozzle=False,
               h2c=False, base_extruder: str | None = None,
               core_extruder: str | None = None, veneer_mm: float = 0.8,
               *, printer: str | None = None) -> MultiLayout:
        target = normalize_printer_target(printer, h2c=h2c)
        cfg = self._active_cfg(h2c, printer=printer)
        raw_area = pf.poly_box(cfg["printable_area"])
        area = self.usable_area(any_nozzle, edge, h2c=h2c, printer=printer)
        blocked = []
        excl = pf.poly_box(cfg.get("bed_exclude_area") or [])
        if excl and excl[2] > excl[0] and excl[3] > excl[1]:
            blocked.append(excl)
        trect = self.tower_rect(area, tower, tower_depth, h2c=h2c, printer=printer)
        if trect:
            blocked.append(trect)

        if mode == "one-plate":
            lay = self._layout_one_plate(gap, rotate, area, raw_area, blocked, trect)
        else:
            lay = self._layout_assemble(count, gap, rotate, area, raw_area, blocked, trect)
        lay.printer = target
        lay.h2c = False if target == "a1" else (
            target == "h2c" or detect_printer_kind(self.cfg) == "h2c"
        )
        lay.base_extruder = str(base_extruder) if base_extruder else None
        if core_extruder:
            lay.core_extruder = cv.resolve_core_slot(cfg.get("filament_colour"), str(core_extruder))
        lay.veneer_mm = float(veneer_mm)
        colours = list(cfg.get("filament_colour") or [])
        active_sps = [sp for sp, _ in lay.comp_xfs] if lay.mode != "one-plate" else self.subparts
        used_slots = _used_extruder_slots_multi(
            active_sps, self._comp_xfs, lay.base_extruder, colours, lay.core_extruder
        )
        if target == "a1" and len(colours) > A1_AMS_LITE_SLOTS and max(used_slots, default=1) <= A1_AMS_LITE_SLOTS:
            lay.ams_slots = A1_AMS_LITE_SLOTS
        else:
            lay.ams_slots = len(colours)
        return lay

    def _layout_assemble(self, count, gap, rotate, area, raw_area, blocked, trect) -> MultiLayout:
        if count < 1:
            raise pf.FillError("Ask for at least one copy.")
        best_lay = None
        for deg in (rotate, (rotate - 90.0) % 360.0):
            c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
            xs = [x * c - y * s for x, y, _ in self._assembled_pts]
            ys = [x * s + y * c for x, y, _ in self._assembled_pts]
            zs = [z for _, _, z in self._assembled_pts]
            b = (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))
            w, d, h = b[1] - b[0], b[3] - b[2], b[5] - b[4]
            eff_x0 = area[0] if w <= area[2] - area[0] else raw_area[0] + max(0.0, (raw_area[2] - raw_area[0] - w) / 2.0)
            eff_x1 = area[2] if w <= area[2] - area[0] else raw_area[2] - max(0.0, (raw_area[2] - raw_area[0] - w) / 2.0)
            eff_y0 = area[1] if d <= area[3] - area[1] else raw_area[1] + max(0.0, (raw_area[3] - raw_area[1] - d) / 2.0)
            eff_y1 = area[3] if d <= area[3] - area[1] else raw_area[3] - max(0.0, (raw_area[3] - raw_area[1] - d) / 2.0)
            # When the prime tower sits at the back, prefer centering single large parts in the clear front zone
            front_y1 = (min(eff_y1, trect[1] - gap - 10.0)
                        if (trect and count == 1 and trect[1] - gap - 10.0 >= eff_y0 + d)
                        else eff_y1)
            W, H = eff_x1 - eff_x0, front_y1 - eff_y0
            px, py = w + gap, d + gap
            cols = int((W - w + 1e-6) // px) + 1 if W + 1e-6 >= w else 0
            rows = int((H - d + 1e-6) // py) + 1 if H + 1e-6 >= d else 0
            x0 = eff_x0 + (W - (cols - 1) * px) / 2.0
            y0 = eff_y0 + (H - (rows - 1) * py) / 2.0
            mx, my = (eff_x0 + eff_x1) / 2.0, (eff_y0 + front_y1) / 2.0
            cells = []
            for j in range(rows):
                for i in range(cols):
                    cx, cy = x0 + i * px, y0 + j * py
                    rect = (cx - w / 2.0, cy - d / 2.0, cx + w / 2.0, cy + d / 2.0)
                    if any(pf.hits(rect, r, gap) for r in blocked):
                        continue
                    cells.append((round(max(abs(cx - mx) / max(W, 1.0), abs(cy - my) / max(H, 1.0)), 6), cy, cx))
            # If the part clears the tower by hugging eff_x0 / eff_y0 when centered grid hits tower:
            if not cells and cols >= 1 and rows >= 1:
                for cx in (eff_x0 + w / 2.0, eff_x1 - w / 2.0):
                    for cy in (eff_y0 + d / 2.0, eff_y1 - d / 2.0):
                        rect = (cx - w / 2.0, cy - d / 2.0, cx + w / 2.0, cy + d / 2.0)
                        if not any(pf.hits(rect, r, gap) for r in blocked):
                            cells.append((0.0, cy, cx))
                            break
                    if cells:
                        break
            cells.sort()
            lin = pf.rot_z(deg) if deg % 360.0 else list(pf.IDENT)
            xfs = [
                lin[:9] + [cx - (b[0] + b[1]) / 2.0, cy - (b[2] + b[3]) / 2.0, -b[4]]
                for _, cy, cx in cells[:count]
            ]
            lay = MultiLayout(
                "assemble", count, len(self._comp_xfs), self._omitted_pegs, gap,
                (w, d), h, area, len(cells), trect, xfs=xfs, comp_xfs=self._comp_xfs
            )
            if best_lay is None or (lay.fits and not best_lay.fits) or len(cells) > best_lay.free:
                best_lay = lay
            if best_lay.fits and deg == rotate:
                break
        return best_lay

    def _layout_one_plate(self, gap, rotate, area, raw_area, blocked, trect) -> MultiLayout:
        entries = []
        for idx, (oid, name, ixf, pts) in enumerate(self.build_items):
            lin0 = pf.compose(ixf[:9] + [0.0, 0.0, 0.0], pf.rot_z(rotate)) if rotate else ixf[:9] + [0.0, 0.0, 0.0]
            rpts0 = _transform_pts(pts, pf.rot_z(rotate)) if rotate else pts
            xs0, ys0, zs0 = [p[0] for p in rpts0], [p[1] for p in rpts0], [p[2] for p in rpts0]
            b0 = (min(xs0), max(xs0), min(ys0), max(ys0), min(zs0), max(zs0))
            lin90 = pf.compose(lin0, pf.rot_z(90.0))
            rpts90 = _transform_pts(rpts0, pf.rot_z(90.0))
            xs90, ys90 = [p[0] for p in rpts90], [p[1] for p in rpts90]
            b90 = (min(xs90), max(xs90), min(ys90), max(ys90), b0[4], b0[5])
            entries.append((idx, oid, name, (lin0, b0), (lin90, b90)))

        placed_rects: list[tuple[float, float, float, float]] = []
        packed_by_idx: dict[int, tuple[str, str, list[float], tuple[float, float, float, float]]] = {}
        for idx, oid, name, opt0, opt90 in sorted(
            entries, key=lambda e: -((e[3][1][1] - e[3][1][0]) * (e[3][1][3] - e[3][1][2]))
        ):
            best = None
            for turn_pen, (lin, b) in ((0, opt0), (1, opt90)):
                w, d = b[1] - b[0], b[3] - b[2]
                xmin = area[0] if w <= area[2] - area[0] else raw_area[0] + max(0.0, (raw_area[2] - raw_area[0] - w) / 2.0)
                xmax = area[2] if w <= area[2] - area[0] else raw_area[2] - max(0.0, (raw_area[2] - raw_area[0] - w) / 2.0)
                ymin = area[1] if d <= area[3] - area[1] else raw_area[1] + max(0.0, (raw_area[3] - raw_area[1] - d) / 2.0)
                ymax = area[3] if d <= area[3] - area[1] else raw_area[3] - max(0.0, (raw_area[3] - raw_area[1] - d) / 2.0)
                if w > xmax - xmin + 1e-6 or d > ymax - ymin + 1e-6:
                    continue
                cand_x = sorted({xmin} | {r[2] + gap for r in placed_rects + blocked})
                cand_y = sorted({ymin} | {r[3] + gap for r in placed_rects + blocked})
                for x in cand_x:
                    for y in cand_y:
                        if x < xmin - 1e-6 or x + w > xmax + 1e-6 or y < ymin - 1e-6 or y + d > ymax + 1e-6:
                            continue
                        rect = (x, y, x + w, y + d)
                        if any(pf.hits(rect, r, gap - 1e-6) for r in placed_rects + blocked):
                            continue
                        cx, cy = x + w / 2.0, y + d / 2.0
                        xf = lin[:9] + [cx - (b[0] + b[1]) / 2.0, cy - (b[2] + b[3]) / 2.0, -b[4]]
                        score = (round(y, 3), round(x, 3), turn_pen, rect, xf)
                        if best is None or score < best:
                            best = score
            if best is not None:
                _, _, _, rect, xf = best
                placed_rects.append(rect)
                packed_by_idx[idx] = (oid, name, xf, rect)

        packed = [packed_by_idx[i][:3] for i in sorted(packed_by_idx)]
        if placed_rects:
            pw = max(r[2] for r in placed_rects) - min(r[0] for r in placed_rects)
            pd = max(r[3] for r in placed_rects) - min(r[1] for r in placed_rects)
        else:
            pw, pd = 0.0, 0.0
        max_h = max((p.local_span[2] for p in self.subparts), default=0.0)
        return MultiLayout(
            "one-plate", len(self.build_items), len(self.build_items), 0, gap,
            (pw, pd), max_h, area, len(packed), trect, packed=packed
        )

    def default_output(self, mode="assemble", count=1):
        suffix = f"_assembled_x{count}" if (mode == "assemble" and count > 1) else (
            "_assembled" if mode == "assemble" else "_one_plate"
        )
        stem = re.sub(r"_(assembled(_x\d+)?|one_plate|x\d+)(-\d+)?$", "", self.out_stem)
        out, n = self.out_dir / f"{stem}{suffix}.3mf", 2
        while out.exists():
            out, n = self.out_dir / f"{stem}{suffix}-{n}.3mf", n + 1
        return out

    def write(self, layout: MultiLayout, out=None, force=False):
        out = Path(out or self.default_output(layout.mode, layout.count)).expanduser()
        if not layout.fits:
            raise pf.FillError(layout.summary())
        if out.exists() and out.resolve() == self.path.resolve():
            raise pf.FillError("The output would overwrite the source.")
        if out.exists() and not force:
            raise pf.FillError(f"{out.name} already exists.")
        with workload_lease(app="fettle", job="assemble", est_ram_gb=2.5):
            return self._write_assembled(layout, out)

    def _write_assembled(self, layout: MultiLayout, out: Path):
        target = normalize_printer_target(getattr(layout, "printer", None), h2c=layout.h2c)
        cfg = dict(self._active_cfg(layout.h2c, printer=getattr(layout, "printer", None)))
        colours = list(cfg.get("filament_colour") or [])
        active_sps = [sp for sp, _ in layout.comp_xfs] if layout.mode != "one-plate" else self.subparts
        if target == "a1":
            used_slots = _used_extruder_slots_multi(
                active_sps, self._comp_xfs, layout.base_extruder, colours, layout.core_extruder
            )
            cfg = fit_a1_ams_lite(cfg, used_slots)
        for key in ("wipe_tower_x", "wipe_tower_y"):
            if isinstance(cfg.get(key), list) and cfg[key]:
                cfg[key] = cfg[key][:1]
        if layout.tower:
            cfg["wipe_tower_x"] = ["%.3f" % layout.tower[0]]
            cfg["wipe_tower_y"] = ["%.3f" % layout.tower[1]]
        elif detect_printer_kind(cfg) == "a1":
            _clamp_a1_wipe_tower(cfg)
        if layout.core_extruder:
            cfg["flush_into_infill"] = "1"

        core_models: dict[str, str] = {}
        core_by_part: dict[str, cv.CorePart] = {}
        if layout.core_extruder:
            targets = [
                (sp.model_path, sp.part_id, sp.name,
                 resolve_part_extruder(sp, self._comp_xfs, layout.base_extruder, colours))
                for sp in active_sps
            ]
            with zipfile.ZipFile(self.path) as z_in:
                core_models, core_by_part = cv.build_core_parts(
                    z_in, targets, layout.core_extruder, veneer_xy=layout.veneer_mm
                )

        base_model_txt = core_models.get(pf.MODEL, self.model)
        if layout.mode == "one-plate":
            new_model = _write_packed_model(base_model_txt, layout.packed, self.subparts, core_by_part)
            new_mset = _write_packed_settings(
                self.mset, layout.packed, layout.base_extruder, colours,
                subparts=self.subparts, comp_xfs=self._comp_xfs, core_by_part=core_by_part
            )
        else:
            main_oid = self.build_items[0][0]
            new_model = _write_assembled_model(
                base_model_txt, main_oid, layout.comp_xfs, layout.xfs, core_by_part
            )
            new_mset = _write_assembled_settings(
                self.mset, main_oid, layout.comp_xfs, layout.xfs,
                layout.base_extruder, colours, core_by_part=core_by_part
            )

        replaced = {**core_models, pf.MODEL: new_model, pf.MSET: new_mset, pf.PSET: json.dumps(cfg, indent=4)}
        tmp = out.with_name(out.name + ".part")
        with zipfile.ZipFile(self.path) as z, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as o:
            names = set(z.namelist())
            for info in z.infolist():
                m = pf.EXTRA_PLATE.match(info.filename)
                if m and int(m.group(1)) > 1:
                    continue
                data = replaced.get(info.filename)
                if data is not None:
                    o.writestr(info.filename, data, zipfile.ZIP_DEFLATED)
                    continue
                out_info = zipfile.ZipInfo(info.filename, info.date_time)
                out_info.compress_type = zipfile.ZIP_DEFLATED
                with z.open(info) as src, o.open(out_info, "w") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
            if pf.PSET not in names:
                o.writestr(pf.PSET, replaced[pf.PSET], zipfile.ZIP_DEFLATED)
        tmp.replace(out)
        return out


BASE_NAME = re.compile(r"\b(lower|middle|upper|section|tier|base)\b", re.I)
SIGN_NAME = re.compile(r"\b(pole|sign\s+block|arches|arch|topper|flag)\b", re.I)


def _is_base_part(sp: SubPart, comp_xfs: list[tuple[SubPart, list[float]]]) -> bool:
    max_w = max((p.local_span[0] for p, _ in comp_xfs), default=0.0)
    if max_w > 80.0 and abs(sp.local_span[0] - max_w) < 1.0:
        return True
    if SIGN_NAME.search(sp.name):
        return False
    return bool(BASE_NAME.search(sp.name))


def _hex_rgb(c: str) -> tuple[int, int, int] | None:
    s = str(c).strip().lstrip("#")
    if len(s) >= 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            return None
    return None


def find_color_slots(colours: list[str]) -> dict[str, str]:
    """Identify 1-based slot numbers for red, black, and gold/yellow in filament_colour."""
    if len(colours) < 3:
        return {}
    slots: dict[str, str] = {}
    for idx, c in enumerate(colours):
        rgb = _hex_rgb(c)
        if not rgb:
            continue
        r, g, b = rgb
        slot = str(idx + 1)
        if "red" not in slots and r > 165 and r > g * 2.1 and r > b * 2.1:
            slots["red"] = slot
        elif "black" not in slots and max(r, g, b) < 50:
            slots["black"] = slot
        elif "gold" not in slots and r > 200 and g > 155 and b < 90:
            slots["gold"] = slot
    return slots


def resolve_part_extruder(
    sp: SubPart, comp_xfs: list[tuple[SubPart, list[float]]],
    base_extruder: str | None = None, colours: list[str] | None = None
) -> str:
    slots = find_color_slots(colours or [])
    if base_extruder and _is_base_part(sp, comp_xfs):
        return slots.get("red", str(base_extruder))
    if len(colours or []) > 4 and slots:
        low = sp.name.lower()
        if "sign block" in low or "red sign" in low:
            return slots.get("red", sp.extruder)
        if "pole" in low:
            return slots.get("black", sp.extruder)
        if "arch" in low or "gold" in low:
            return slots.get("gold", sp.extruder)
    return sp.extruder


def _write_assembled_model(
    text: str, main_oid: str, comp_xfs: list[tuple[SubPart, list[float]]],
    xfs: list[list[float]], core_by_part: dict[str, cv.CorePart] | None = None
) -> str:
    with_uuid = "xmlns:p=" in text
    comps = []
    for sp, cxf in comp_xfs:
        uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
        comps.append(
            f'    <component p:path="/{sp.model_path.lstrip("/")}" objectid="{sp.part_id}"'
            f'{uid} transform="{pf.fmt(cxf)}"/>'
        )
        cp = (core_by_part or {}).get(sp.part_id)
        if cp is not None:
            cuid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
            comps.append(
                f'    <component p:path="/{cp.model_path.lstrip("/")}" objectid="{cp.core_id}"'
                f'{cuid} transform="{pf.fmt(cxf)}"/>'
            )
    obj_uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    obj_xml = (
        f'  <object id="{main_oid}"{obj_uid} type="model">\n'
        f'   <components>\n' + "\n".join(comps) + '\n   </components>\n  </object>'
    )
    res_m = re.search(r"(<resources>\n?)(.*?)([ \t]*</resources>)", text, re.S)
    if not res_m:
        raise pf.FillError("The 3mf has no <resources> block.")
    text = text[:res_m.start(2)] + obj_xml + "\n" + text[res_m.end(2):]
    return pf._rewrite_model(text, main_oid, xfs)


def _write_assembled_settings(
    text: str, main_oid: str, comp_xfs: list[tuple[SubPart, list[float]]],
    xfs: list[list[float]], base_extruder: str | None = None, colours: list[str] | None = None,
    core_by_part: dict[str, cv.CorePart] | None = None
) -> str:
    total_faces = sum(sp.face_count for sp, _ in comp_xfs) + sum(
        cp.face_count for cp in (core_by_part or {}).values()
    )
    parts_xml = []
    for sp, _ in comp_xfs:
        ename = html.escape(sp.name, quote=True)
        ext = resolve_part_extruder(sp, comp_xfs, base_extruder, colours)
        fc_line = (
            f'      <mesh_stat face_count="{sp.face_count}" edges_fixed="0" '
            f'degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
            if sp.face_count else ""
        )
        parts_xml.append(
            f'    <part id="{sp.part_id}" subtype="normal_part">\n'
            f'      <metadata key="name" value="{ename}"/>\n'
            f'      <metadata key="extruder" value="{ext}"/>\n'
            f'{fc_line}'
            f'    </part>'
        )
        cp = (core_by_part or {}).get(sp.part_id)
        if cp is not None:
            parts_xml.append(cv.core_part_xml(cp))
    slots = find_color_slots(colours or [])
    obj_ext = slots.get("red", str(base_extruder)) if base_extruder else "1"
    obj_block = (
        f'  <object id="{main_oid}">\n'
        f'    <metadata key="name" value="assemble_1"/>\n'
        f'    <metadata key="extruder" value="{obj_ext}"/>\n'
        + (f'    <metadata face_count="{total_faces}"/>\n' if total_faces else "")
        + "\n".join(parts_xml) + "\n  </object>\n"
    )
    # Remove old <object> blocks and insert the unified one before the first <plate>
    text = re.sub(r"[ \t]*<object id=\"\d+\">.*?</object>\n?", "", text, flags=re.S)
    plate_m = re.search(r"[ \t]*<plate>", text)
    if not plate_m:
        raise pf.FillError("The project has no plate in model_settings.config.")
    text = text[:plate_m.start()] + obj_block + text[plate_m.start():]
    # Clean <assemble> to only reference main_oid
    text = re.sub(r"[ \t]*<assemble_item\b[^>]*/>\n?", "", text)
    return pf._rewrite_settings(text, main_oid, xfs)


def _write_packed_model(
    text: str, packed: list[tuple[str, str, list[float]]],
    subparts: list[SubPart] | None = None,
    core_by_part: dict[str, cv.CorePart] | None = None
) -> str:
    with_uuid = "xmlns:p=" in text
    if core_by_part and subparts:
        for sp in subparts:
            cp = core_by_part.get(sp.part_id)
            if cp is None:
                continue
            uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
            comp_line = (
                f'\n    <component p:path="/{cp.model_path.lstrip("/")}" objectid="{cp.core_id}"'
                f'{uid} transform="{pf.fmt(sp.comp_xf)}"/>'
            )
            text = re.sub(
                rf'(<object\b[^>]*\bid="{re.escape(sp.parent_oid)}"[^>]*>\s*<components>.*?)'
                rf'(\n[ \t]*</components>)',
                lambda m, cl=comp_line: m.group(1) + cl + m.group(2),
                text, flags=re.S, count=1
            )
    m = re.search(r"<build\b[^>]*>.*?</build>", text, re.S)
    head = re.match(r"<build\b[^>]*>", m.group(0)).group(0)
    items = []
    for oid, _, xf in packed:
        uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
        items.append(f'\n  <item objectid="{oid}"{uid} transform="{pf.fmt(xf)}" printable="1" />')
    return text[:m.start()] + head + "".join(items) + "\n </build>" + text[m.end():]


def _write_packed_settings(
    text: str, packed: list[tuple[str, str, list[float]]],
    base_extruder: str | None = None, colours: list[str] | None = None,
    subparts: list[SubPart] | None = None,
    comp_xfs: list[tuple[SubPart, list[float]]] | None = None,
    core_by_part: dict[str, cv.CorePart] | None = None
) -> str:
    sp_by_pid = {sp.part_id: sp for sp in (subparts or [])}
    cxfs = comp_xfs or []
    slots = find_color_slots(colours or [])
    red_slot = slots.get("red", str(base_extruder)) if base_extruder else None

    def _recolor_part(m):
        pid, block = m.group(1), m.group(0)
        sp = sp_by_pid.get(pid)
        ext = None
        if sp is not None:
            ext = resolve_part_extruder(sp, cxfs, base_extruder, colours)
        elif red_slot:
            nm = re.search(r'<metadata key="name" value="([^"]*)"', block)
            pname = nm.group(1) if nm else ""
            if BASE_NAME.search(pname) and not SIGN_NAME.search(pname):
                ext = red_slot
        if ext:
            if '<metadata key="extruder"' in block:
                block = re.sub(r'(<metadata key="extruder" value=")[^"]*(")', rf"\g<1>{ext}\2", block)
            else:
                block = re.sub(
                    r'(<metadata key="name" value="[^"]*"/>)',
                    rf'\1\n      <metadata key="extruder" value="{ext}"/>',
                    block, count=1
                )
        cp = (core_by_part or {}).get(pid)
        if cp is not None:
            block = block + "\n" + cv.core_part_xml(cp)
        return block

    text = re.sub(r'<part id="(\d+)"[^>]*>.*?</part>', _recolor_part, text, flags=re.S)
    if subparts and len(colours or []) > 4 and slots:
        for sp in subparts:
            ext = resolve_part_extruder(sp, cxfs, base_extruder, colours)
            text = re.sub(
                rf'(<object id="{re.escape(sp.parent_oid)}">\s*<metadata key="name"[^\n]*\n\s*<metadata key="extruder" value=")[^"]*(")',
                rf"\g<1>{ext}\2", text
            )
    plates = list(re.finditer(r"[ \t]*<plate>.*?</plate>\n?", text, re.S))
    if not plates:
        raise pf.FillError("The project has no plate in model_settings.config.")
    first = plates[0].group(0)
    ids = [int(v) for v in re.findall(r'key="identify_id" value="(\d+)"', first)] or [100]
    base_id = min(ids)
    counts: dict[str, int] = {}
    inst_lines = []
    asm_lines = []
    for idx, (oid, _, xf) in enumerate(packed):
        inst_id = counts.get(oid, 0)
        counts[oid] = inst_id + 1
        inst_lines.append(
            f'    <model_instance>\n      <metadata key="object_id" value="{oid}"/>\n'
            f'      <metadata key="instance_id" value="{inst_id}"/>\n'
            f'      <metadata key="identify_id" value="{base_id + idx}"/>\n    </model_instance>\n'
        )
        asm_lines.append(
            f'   <assemble_item object_id="{oid}" instance_id="{inst_id}" '
            f'transform="{pf.fmt(xf)}" offset="0 0 0" />\n'
        )
    body = re.sub(r"[ \t]*<model_instance>.*?</model_instance>\n?", "", first, flags=re.S)
    body = re.sub(r"([ \t]*</plate>)", lambda m: "".join(inst_lines) + m.group(1), body, count=1)
    for k in range(len(plates) - 1, -1, -1):
        text = text[:plates[k].start()] + (body if k == 0 else "") + text[plates[k].end():]
    asm = re.search(r"(<assemble>\n?)(.*?)([ \t]*</assemble>)", text, re.S)
    if asm:
        text = text[:asm.start(2)] + "".join(asm_lines) + text[asm.end(2):]
    return text
