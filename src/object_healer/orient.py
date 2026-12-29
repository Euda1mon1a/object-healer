"""Fast, deterministic, pure-NumPy auto-orientation engine for Fettle.

Evaluates the 6 axis-aligned bed orientations using proper right-handed 3x3
rotation matrices (det = +1, never mirrors), scores printability for
Strength / Resolution / Balanced / Auto / Keep modes, supports deterministic
tie-break face selection, and safely writes rotated .3mf or .stl copies
without mutating inputs or invoking Blender.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import struct
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional dependency when running without numpy
    np = None  # type: ignore[assignment]

ORIENT_MODES: tuple[str, ...] = ("keep", "auto", "strength", "resolution", "balanced")
BED_FACES: tuple[str, ...] = ("auto", "-x", "+x", "-y", "+y", "-z", "+z")
FACE_ORDER: tuple[str, ...] = ("-z", "-x", "+x", "-y", "+y", "+z")
FACE_LABELS: dict[str, str] = {
    "auto": "Auto",
    "-x": "-X (Left)",
    "+x": "+X (Right)",
    "-y": "-Y (Front)",
    "+y": "+Y (Back)",
    "-z": "-Z (Bottom)",
    "+z": "+Z (Top)",
}

# Proper right-handed 3x3 rotation matrices (det = +1). Each maps the named
# original face normal onto world -Z (down on the build plate).
_ROTATION_TUPLES: dict[str, tuple[tuple[float, float, float], ...]] = {
    "-z": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    "+z": ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, -1.0)),
    "-x": ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)),
    "+x": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (-1.0, 0.0, 0.0)),
    "-y": ((1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
    "+y": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)),
}
CANDIDATE_ROTATIONS: dict[str, Any] = {
    face: (np.array(rows, dtype=np.float64) if np is not None else [list(r) for r in rows])
    for face, rows in _ROTATION_TUPLES.items()
}

_TIE_TOLERANCE = 0.5
_BED_DOT_THRESHOLD = 0.99
_BED_Z_TOL_MM = 0.05
_OVERHANG_COS = float(math.cos(math.radians(45.0)))  # 0.70710678...


def _require_numpy():
    if np is None:
        raise ImportError("Auto-orientation requires the optional 'numpy' dependency")
    return np
_SETTINGS_PATH = "Metadata/project_settings.config"
_MODEL_SETTINGS_PATH = "Metadata/model_settings.config"

_STRENGTH_TOKENS = frozenset({
    "cleat", "dock", "hook", "bracket", "mount", "clamp", "hinge", "jig",
    "clip", "latch", "brace", "hanger", "rack", "holder", "adapter", "flange",
    "collar", "lever", "wrench", "tool", "pegboard", "hackwall", "gridfinity",
    "functional", "structural", "arm", "stand",
})
_RESOLUTION_TOKENS = frozenset({
    "figurine", "miniature", "mini", "bust", "statue", "ornament", "sculpt",
    "sculpture", "toy", "character", "dragon", "animal", "vase", "relief",
    "lithophane", "art", "decor", "decorative", "trophy", "mask", "helmet",
    "avatar", "chibi", "gargoyle", "golem",
})
_FASTENER_TOKENS = frozenset({
    "pin", "bolt", "nut", "washer", "screw", "dowel", "peg", "shim",
    "spacer", "rivet", "clip_pin",
})
_STRENGTH_PRESET_TERMS = ("balanced strength", "strength", "functional", "strong", "heavy duty", "engineering")
_RESOLUTION_PRESET_TERMS = ("high quality", "extra fine", "ultra fine", "fine", "detail", "decorative")


def _normalize_mode(mode: str | None) -> str:
    m = (mode or "auto").strip().lower()
    if m not in ORIENT_MODES:
        raise ValueError(f"Unsupported orientation mode {mode!r}; expected one of {ORIENT_MODES}")
    return m


def _normalize_prefer_face(prefer_bed_face: str | None) -> str:
    f = (prefer_bed_face or "auto").strip().lower()
    if f not in BED_FACES:
        raise ValueError(f"Unsupported prefer_bed_face {prefer_bed_face!r}; expected one of {BED_FACES}")
    return f


def _tokenize(text: str) -> set[str]:
    return {tok for tok in re.split(r"[^a-z0-9]+", (text or "").lower()) if tok}


def _compute_organic_score(tris: np.ndarray) -> float:
    """Fraction of triangle area that is non-axis-aligned (curved/organic)."""
    if len(tris) == 0:
        return 0.0
    cr = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    da = np.linalg.norm(cr, axis=1)
    valid = da > 1e-12
    if not np.any(valid):
        return 0.0
    n = cr[valid] / da[valid, None]
    area = 0.5 * da[valid]
    total = float(area.sum())
    if total <= 1e-12:
        return 0.0
    max_axis = np.max(np.abs(n), axis=1)
    return float(area[max_axis < 0.94].sum() / total)


def _metrics_for_rotation(tris: np.ndarray, face: str, R: np.ndarray) -> dict[str, Any]:
    """Compute geometric printability metrics for one candidate orientation."""
    rt = tris @ R.T
    z_min = float(rt[:, :, 2].min())
    rt[:, :, 2] = rt[:, :, 2] - z_min

    flat = rt.reshape(-1, 3)
    mn = flat.min(axis=0)
    mx = flat.max(axis=0)
    size = mx - mn
    dx, dy, dz = float(size[0]), float(size[1]), float(size[2])

    cr = np.cross(rt[:, 1] - rt[:, 0], rt[:, 2] - rt[:, 0])
    da = np.linalg.norm(cr, axis=1)
    valid = da > 1e-12
    area = np.zeros(len(tris), dtype=np.float64)
    area[valid] = 0.5 * da[valid]
    nz = np.zeros(len(tris), dtype=np.float64)
    nz[valid] = cr[valid, 2] / da[valid]
    total_area = float(area[valid].sum())

    tri_zmin = rt[:, :, 2].min(axis=1)
    tri_zmax = rt[:, :, 2].max(axis=1)
    tri_zc = rt[:, :, 2].mean(axis=1)

    flat_bed = valid & (nz < -_BED_DOT_THRESHOLD) & (tri_zmax <= _BED_Z_TOL_MM)
    bed_contact_mm2 = float(area[flat_bed].sum())

    overhang = valid & (~flat_bed) & (nz < -_OVERHANG_COS) & (tri_zmin > _BED_Z_TOL_MM)
    overhang_area_mm2 = float(area[overhang].sum())
    support_height_proxy = float((area[overhang] * tri_zc[overhang]).sum())

    # Footprint stability ratio: min XY span of bed contact / height
    bed_verts = flat[flat[:, 2] <= _BED_Z_TOL_MM]
    if len(bed_verts) < 3:
        bed_verts = flat[flat[:, 2] <= 0.5]
    if len(bed_verts) >= 2 and dz > 1e-6:
        bspan = bed_verts[:, :2].max(axis=0) - bed_verts[:, :2].min(axis=0)
        stability_ratio = float(min(bspan[0], bspan[1]) / dz)
    else:
        stability_ratio = 0.0

    # Layer strength score (0..100): favors broad bed anchor, XY continuity,
    # low slender height aspect, and low cantilevered overhang fraction.
    if total_area > 1e-12:
        bed_anchor = min(1.0, bed_contact_mm2 / max(total_area * 0.08, 1.0))
        oh_frac = min(1.0, overhang_area_mm2 / total_area)
        xy_plate = float(area[valid & (np.abs(nz) > _OVERHANG_COS)].sum() / total_area)
        aspect = dz / max(max(dx, dy), 1e-6)
        aspect_score = 1.0 / (1.0 + max(0.0, aspect - 0.5))
        # Detect tall thin protruding arms/hooks above a narrower base
        z_norm = tri_zc / max(dz, 1e-6)
        high_oh = float(area[overhang & (z_norm > 0.35)].sum() / total_area)
        layer_strength = 100.0 * (
            0.40 * bed_anchor
            + 0.25 * aspect_score
            + 0.15 * xy_plate
            + 0.12 * (1.0 - min(1.0, oh_frac * 2.0))
            + 0.08 * (1.0 - min(1.0, high_oh * 4.0))
        )
    else:
        layer_strength = 0.0

    # Resolution score (0..100): minimizes Z-staircase on shallow upward/detail
    # slopes and penalizes overhang scars on visible surfaces.
    if total_area > 1e-12:
        shallow_mask = valid & (np.abs(nz) > 0.35) & (np.abs(nz) < 0.985)
        stair_penalty = float((area[shallow_mask] * (np.abs(nz[shallow_mask]) ** 2)).sum() / total_area)
        oh_frac = min(1.0, overhang_area_mm2 / total_area)
        top_oh_penalty = float(area[overhang & (tri_zc > 0.5 * dz)].sum() / total_area)
        resolution_score = 100.0 * (
            0.45 * (1.0 - min(1.0, stair_penalty * 1.4))
            + 0.35 * (1.0 - min(1.0, oh_frac * 2.2))
            + 0.20 * (1.0 - min(1.0, top_oh_penalty * 3.0))
        )
    else:
        resolution_score = 0.0

    return {
        "face": face,
        "bed_contact_mm2": round(bed_contact_mm2, 2),
        "total_area_mm2": round(total_area, 2),
        "overhang_area_mm2": round(overhang_area_mm2, 2),
        "support_height_proxy": round(support_height_proxy, 1),
        "height_mm": round(dz, 2),
        "size_mm": [round(dx, 2), round(dy, 2), round(dz, 2)],
        "stability_ratio": round(stability_ratio, 3),
        "layer_strength_score": round(layer_strength, 2),
        "resolution_score": round(resolution_score, 2),
    }


def detect_intent(
    filename: str = "",
    process_name: str = "",
    metrics_by_face: dict[str, dict[str, Any]] | None = None,
    organic_score: float = 0.0,
) -> tuple[str, str]:
    """Infer print intent ('strength' | 'resolution' | 'balanced') with reason."""
    tokens = _tokenize(Path(filename).stem if filename else "")
    proc = (process_name or "").strip().lower()

    str_hits = sorted(tokens & _STRENGTH_TOKENS)
    res_hits = sorted(tokens & _RESOLUTION_TOKENS)
    if str_hits and not res_hits:
        return "strength", f"filename indicates functional part ({', '.join(str_hits[:3])})"
    if res_hits and not str_hits:
        return "resolution", f"filename indicates detail/organic model ({', '.join(res_hits[:3])})"

    if any(term in proc for term in _STRENGTH_PRESET_TERMS):
        return "strength", f"process preset prioritizes strength ({process_name})"
    if any(term in proc for term in _RESOLUTION_PRESET_TERMS):
        return "resolution", f"process preset prioritizes detail ({process_name})"

    if metrics_by_face and "-z" in metrics_by_face:
        cur = metrics_by_face["-z"]
        max_bed = max(m["bed_contact_mm2"] for m in metrics_by_face.values())
        total_area = float(cur.get("total_area_mm2") or 0.0)
        min_bed = max(100.0, total_area * 0.03)
        if max_bed >= min_bed and cur["bed_contact_mm2"] < 0.15 * max_bed and cur["overhang_area_mm2"] > 0.35 * max_bed:
            return "strength", (
                f"low current bed contact ({cur['bed_contact_mm2']:.0f} mm² vs {max_bed:.0f} mm² on side) "
                "with elevated overhangs"
            )

    if organic_score >= 0.60:
        return "resolution", f"high organic curvature ({organic_score * 100:.0f}% non-orthogonal surface)"

    return "balanced", "no strong functional or organic cue; using balanced bed contact and overhangs"


def _score_mode(metrics_by_face: dict[str, dict[str, Any]], mode: str) -> dict[str, float]:
    vals = list(metrics_by_face.values())
    max_bed = max(m["bed_contact_mm2"] for m in vals)
    total_area = max((float(m.get("total_area_mm2") or 0.0) for m in vals), default=0.0)
    max_fp = max((float(m["size_mm"][0]) * float(m["size_mm"][1]) for m in vals), default=0.0)
    # Require bed contact to be meaningful relative to the mesh surface area and
    # bounding XY footprint so a tiny end-cap cannot normalize to bed_n = 1.0 and
    # tip a flat curved part into a tall unstable tower.
    bed_ref = max(max_bed, total_area * 0.08, max_fp * 0.15, 1.0)
    max_oh = max(m["overhang_area_mm2"] for m in vals) or 1.0
    max_hp = max(m["support_height_proxy"] for m in vals) or 1.0
    max_h = max(m["height_mm"] for m in vals) or 1.0
    any_bed = max_bed > 0.0
    any_oh = max(m["overhang_area_mm2"] for m in vals) > 0.0

    scores: dict[str, float] = {}
    for face, m in metrics_by_face.items():
        bed_n = (m["bed_contact_mm2"] / bed_ref) if any_bed else 0.0
        oh_n = (m["overhang_area_mm2"] / max_oh) if any_oh else 0.0
        hp_n = (m["support_height_proxy"] / max_hp) if any_oh else 0.0
        h_n = m["height_mm"] / max_h
        stab_n = min(m["stability_ratio"], 3.0) / 3.0
        str_n = m["layer_strength_score"] / 100.0
        res_n = m["resolution_score"] / 100.0

        if mode == "strength":
            s = (
                34.0 * bed_n
                + 26.0 * str_n
                + 16.0 * (1.0 - oh_n)
                + 12.0 * (1.0 - hp_n)
                + 8.0 * stab_n
                + 4.0 * (1.0 - h_n)
            )
        elif mode == "resolution":
            s = (
                38.0 * res_n
                + 24.0 * (1.0 - oh_n)
                + 16.0 * (1.0 - hp_n)
                + 14.0 * bed_n
                + 8.0 * stab_n
            )
        else:  # balanced
            s = (
                26.0 * bed_n
                + 20.0 * (1.0 - oh_n)
                + 16.0 * (1.0 - hp_n)
                + 14.0 * str_n
                + 10.0 * res_n
                + 8.0 * stab_n
                + 6.0 * (1.0 - h_n)
            )
        scores[face] = round(float(s), 3)
    return scores


def score_orientations(
    triangles: np.ndarray,
    *,
    mode: str = "auto",
    prefer_bed_face: str = "auto",
    filename: str = "",
    process_name: str = "",
) -> dict[str, Any]:
    """Evaluate all 6 proper right-handed bed orientations for a triangle mesh."""
    _require_numpy()
    req_mode = _normalize_mode(mode)
    pref = _normalize_prefer_face(prefer_bed_face)
    tris = np.asarray(triangles, dtype=np.float64)
    if tris.ndim != 3 or tris.shape[1:] != (3, 3) or len(tris) == 0:
        raise ValueError("Expected non-empty triangles array of shape (N, 3, 3)")

    metrics_by_face: dict[str, dict[str, Any]] = {}
    for face in FACE_ORDER:
        metrics_by_face[face] = _metrics_for_rotation(tris, face, CANDIDATE_ROTATIONS[face])

    current = dict(metrics_by_face["-z"])
    if req_mode == "keep":
        chosen_face = "-z"
        resolved_mode = "keep"
        reason = "keeping original orientation"
        tied_faces = ["-z"]
        tie_break_applied = False
        candidates = {f: {**m, "score": 0.0} for f, m in metrics_by_face.items()}
    else:
        organic = _compute_organic_score(tris)
        if req_mode == "auto":
            resolved_mode, intent_reason = detect_intent(
                filename=filename,
                process_name=process_name,
                metrics_by_face=metrics_by_face,
                organic_score=organic,
            )
        else:
            resolved_mode = req_mode
            intent_reason = f"explicit {resolved_mode} mode"

        scores = _score_mode(metrics_by_face, resolved_mode)
        candidates = {f: {**metrics_by_face[f], "score": scores[f]} for f in FACE_ORDER}
        best_score = max(scores.values())
        tied_faces = [f for f in FACE_ORDER if best_score - scores[f] <= _TIE_TOLERANCE]

        tie_break_applied = False
        if pref != "auto" and pref in tied_faces:
            chosen_face = pref
            tie_break_applied = len(tied_faces) > 1
        else:
            chosen_face = tied_faces[0]

        tie_note = ""
        if len(tied_faces) > 1:
            tied_str = "/".join(f.upper() for f in tied_faces)
            if tie_break_applied:
                tie_note = f"; tie ({tied_str}) broken by {FACE_LABELS[chosen_face]}"
            else:
                tie_note = f"; tied {tied_str}, chose {FACE_LABELS[chosen_face]}"
        sel_m = metrics_by_face[chosen_face]
        if chosen_face == "-z":
            reason = f"{resolved_mode}: kept {FACE_LABELS['-z']} ({intent_reason}){tie_note}"
        else:
            reason = (
                f"{resolved_mode}: {FACE_LABELS[chosen_face]} down "
                f"(bed {current['bed_contact_mm2']:.0f}→{sel_m['bed_contact_mm2']:.0f} mm², "
                f"oh {current['overhang_area_mm2']:.0f}→{sel_m['overhang_area_mm2']:.0f} mm²; "
                f"{intent_reason}){tie_note}"
            )

    R = CANDIDATE_ROTATIONS[chosen_face]
    selected = dict(candidates[chosen_face])
    return {
        "requested_mode": req_mode,
        "resolved_mode": resolved_mode,
        "reason": reason,
        "prefer_bed_face": pref,
        "selected_face": chosen_face,
        "rotation_matrix": [[float(x) for x in row] for row in R],
        "det": round(float(np.linalg.det(R)), 6),
        "tied_faces": tied_faces,
        "tie_break_applied": tie_break_applied,
        "current_metrics": {**current, "score": candidates["-z"]["score"]},
        "selected_metrics": selected,
        "bed_contact_delta_mm2": round(selected["bed_contact_mm2"] - current["bed_contact_mm2"], 2),
        "overhang_delta_mm2": round(selected["overhang_area_mm2"] - current["overhang_area_mm2"], 2),
        "candidates": candidates,
    }


def _is_flat_fastener(name: str, metrics_by_face: dict[str, dict[str, Any]]) -> tuple[bool, str]:
    tokens = _tokenize(name)
    hit = sorted(tokens & _FASTENER_TOKENS)
    cur = metrics_by_face["-z"]
    max_bed = max(m["bed_contact_mm2"] for m in metrics_by_face.values())
    if hit and max_bed > 0 and cur["bed_contact_mm2"] >= 0.65 * max_bed:
        return True, f"flat fastener ({hit[0]}) already seated on bed"
    dx, dy, dz = cur["size_mm"]
    max_xy = max(dx, dy)
    if (
        max(dx, dy, dz) <= 30.0
        and dz <= max_xy * 0.75
        and cur["bed_contact_mm2"] > 20.0
        and max_bed > 0
        and cur["bed_contact_mm2"] >= 0.90 * max_bed
    ):
        return True, "small flat part already optimally seated on bed"
    return False, ""


def _read_stl_triangles(path: Path) -> np.ndarray:
    data = path.read_bytes()
    if len(data) >= 84:
        tri_count = struct.unpack_from("<I", data, 80)[0]
        if 84 + tri_count * 50 == len(data) and tri_count > 0:
            dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
            arr = np.frombuffer(data, dtype=dt, count=tri_count, offset=84)
            return arr["v"].astype(np.float64, copy=True)
    # ASCII STL fallback
    verts: list[list[float]] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.startswith("vertex "):
            parts = s.split()
            if len(parts) >= 4:
                verts.append([float(parts[1]), float(parts[2]), float(parts[3])])
    if len(verts) < 3 or len(verts) % 3 != 0:
        raise ValueError(f"Unsupported or corrupt STL file: {path}")
    return np.asarray(verts, dtype=np.float64).reshape(-1, 3, 3)


def _write_binary_stl(path: Path, tris: np.ndarray, header: str = "Fettle auto-orient") -> None:
    arr = np.asarray(tris, dtype=np.float32)
    e1 = arr[:, 1] - arr[:, 0]
    e2 = arr[:, 2] - arr[:, 0]
    cr = np.cross(e1, e2)
    norms = np.linalg.norm(cr, axis=1, keepdims=True)
    safe = np.where(norms > 1e-12, norms, 1.0)
    normals = np.where(norms > 1e-12, cr / safe, 0.0).astype(np.float32)

    dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    out = np.empty(len(arr), dtype=dt)
    out["n"] = normals
    out["v"] = arr
    out["attr"] = 0

    hdr = header.encode("ascii", errors="replace")[:80].ljust(80, b" ")
    with path.open("wb") as fh:
        fh.write(hdr)
        fh.write(struct.pack("<I", len(arr)))
        fh.write(out.tobytes())


def _read_obj_triangles(path: Path) -> np.ndarray:
    verts: list[list[float]] = []
    tris: list[list[list[float]]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if s.startswith("v "):
            parts = s.split()
            if len(parts) >= 4:
                verts.append([float(parts[1]), float(parts[2]), float(parts[3])])
        elif s.startswith("f "):
            idxs: list[int] = []
            for tok in s.split()[1:]:
                idx_s = tok.split("/", 1)[0]
                if not idx_s:
                    continue
                i = int(idx_s)
                idxs.append(i - 1 if i > 0 else len(verts) + i)
            for k in range(1, len(idxs) - 1):
                tris.append([verts[idxs[0]], verts[idxs[k]], verts[idxs[k + 1]]])
    if not tris:
        raise ValueError(f"No triangles found in OBJ file: {path}")
    return np.asarray(tris, dtype=np.float64)


def _parse_3mf_transform(attr: str | None) -> tuple[np.ndarray, np.ndarray]:
    if not attr:
        return np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64)
    vals = [float(v) for v in attr.split()]
    if len(vals) != 12:
        return np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64)
    M = np.array(vals[:9], dtype=np.float64).reshape(3, 3)
    t = np.array(vals[9:12], dtype=np.float64)
    return M, t


def _format_3mf_transform(M: np.ndarray, t: np.ndarray) -> str:
    def _fmt(v: float) -> str:
        if abs(v) < 1e-10:
            return "0"
        return f"{v:.8g}"
    return " ".join(_fmt(float(x)) for x in (*M.reshape(9), *t))


def _load_model_mesh(xml_bytes: bytes, object_id: str | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Return (vertices (V,3), triangle_indices (T,3)) from a 3MF .model XML."""
    root = ET.fromstring(xml_bytes)
    target_mesh = None
    for obj in root.iter():
        if obj.tag.rsplit("}", 1)[-1] != "object":
            continue
        if object_id is None or obj.get("id") == str(object_id):
            for child in obj:
                if child.tag.rsplit("}", 1)[-1] == "mesh":
                    target_mesh = child
                    break
            if target_mesh is not None:
                break
    if target_mesh is None:
        return np.zeros((0, 3), dtype=np.float64), np.zeros((0, 3), dtype=np.int64)
    verts = []
    tris = []
    for child in target_mesh:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "vertices":
            for v in child:
                verts.append((float(v.get("x", "0")), float(v.get("y", "0")), float(v.get("z", "0"))))
        elif tag == "triangles":
            for tr in child:
                tris.append((int(tr.get("v1", "0")), int(tr.get("v2", "0")), int(tr.get("v3", "0"))))
    if not verts or not tris:
        return np.zeros((0, 3), dtype=np.float64), np.zeros((0, 3), dtype=np.int64)
    return np.asarray(verts, dtype=np.float64), np.asarray(tris, dtype=np.int64)


_PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
_VERTEX_TAG_RE = re.compile(rb"<vertex\b[^>]*/>|<vertex\b[^>]*></vertex>")
_COORD_ATTR_RE = re.compile(rb'\b([xyz])="[^"]*"')


def _extract_3mf_objects(zf: zipfile.ZipFile, plate: int | None = 1) -> tuple[str, list[dict[str, Any]]]:
    """Read Bambu 3MF object metadata, process preset name, and build items.

    Pass plate=None to include objects from all plates in the project.
    """
    names_in_zip = set(zf.namelist())
    process_name = ""
    if _SETTINGS_PATH in names_in_zip:
        try:
            cfg = json.loads(zf.read(_SETTINGS_PATH).decode("utf-8", errors="replace"))
            process_name = str(cfg.get("print_settings_id") or "")
        except (ValueError, KeyError):
            process_name = ""

    obj_names: dict[str, str] = {}
    obj_plates: dict[str, int] = {}
    plate_obj_ids: set[str] | None = None
    if _MODEL_SETTINGS_PATH in names_in_zip:
        ms_root = ET.fromstring(zf.read(_MODEL_SETTINGS_PATH))
        for obj in ms_root.findall("object"):
            oid = obj.get("id")
            if not oid:
                continue
            for meta in obj.findall("metadata"):
                if meta.get("key") == "name" and meta.get("value"):
                    obj_names[oid] = str(meta.get("value"))
                    break
        for pl in ms_root.findall("plate"):
            pid = None
            for meta in pl.findall("metadata"):
                if meta.get("key") == "plater_id":
                    pid = meta.get("value")
                    break
            ids = set()
            for mi in pl.findall("model_instance"):
                for meta in mi.findall("metadata"):
                    if meta.get("key") == "object_id" and meta.get("value"):
                        oid_val = str(meta.get("value"))
                        ids.add(oid_val)
                        if pid is not None and pid.isdigit() and oid_val not in obj_plates:
                            obj_plates[oid_val] = int(pid)
            if plate is not None and pid == str(plate):
                plate_obj_ids = ids

    main_xml = zf.read("3D/3dmodel.model")
    root = ET.fromstring(main_xml)

    # Map resource object_id -> list of component descriptors (path, mesh_object_id, comp_transform)
    resources: dict[str, list[dict[str, Any]]] = {}
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "object":
            continue
        oid = el.get("id")
        if not oid:
            continue
        comps: list[dict[str, Any]] = []
        for child in el:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag == "components":
                for comp in child:
                    if comp.tag.rsplit("}", 1)[-1] != "component":
                        continue
                    cpath = (comp.get(f"{{{_PROD_NS}}}path") or comp.get("path") or "3D/3dmodel.model").lstrip("/")
                    cid = comp.get("objectid") or oid
                    M, t = _parse_3mf_transform(comp.get("transform"))
                    comps.append({"path": cpath, "mesh_id": cid, "M": M, "t": t})
            elif ctag == "mesh":
                comps.append({"path": "3D/3dmodel.model", "mesh_id": oid,
                              "M": np.eye(3, dtype=np.float64), "t": np.zeros(3, dtype=np.float64)})
        if comps:
            resources[oid] = comps

    # Build items (keep first item transform per object_id for orientation scoring)
    items: list[dict[str, Any]] = []
    seen_order: list[str] = []
    item_transforms: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "item":
            continue
        oid = el.get("objectid")
        if not oid or oid not in resources:
            continue
        if plate_obj_ids is not None and oid not in plate_obj_ids:
            continue
        M, t = _parse_3mf_transform(el.get("transform"))
        if oid not in item_transforms:
            seen_order.append(oid)
            item_transforms[oid] = []
        item_transforms[oid].append((M, t))

    if not seen_order:
        for oid in resources:
            if plate_obj_ids is None or oid in plate_obj_ids:
                seen_order.append(oid)
                item_transforms[oid] = [(np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64))]

    mesh_cache: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
    for oid in seen_order:
        comps = resources[oid]
        item_M, item_t = item_transforms[oid][0]
        world_tris_list = []
        for comp in comps:
            key = (comp["path"], comp["mesh_id"])
            if key not in mesh_cache:
                if key[0] not in names_in_zip:
                    mesh_cache[key] = (np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64))
                else:
                    mesh_cache[key] = _load_model_mesh(zf.read(key[0]), key[1])
            verts, tris = mesh_cache[key]
            if len(verts) == 0 or len(tris) == 0:
                continue
            v_obj = verts @ comp["M"] + comp["t"]
            v_world = v_obj @ item_M + item_t
            world_tris_list.append(v_world[tris])
        if not world_tris_list:
            continue
        world_tris = np.concatenate(world_tris_list, axis=0)
        first_M = item_transforms[oid][0][0]
        mixed_rot = any(not np.allclose(M, first_M, atol=1e-6) for M, _ in item_transforms[oid][1:])
        items.append({
            "object_id": oid,
            "name": obj_names.get(oid, f"object_{oid}"),
            "plate": obj_plates.get(oid),
            "components": comps,
            "item_M": item_M,
            "item_t": item_t,
            "has_mixed_item_rotations": mixed_rot,
            "triangles": world_tris,
        })
    return process_name, items


def _splice_rotated_vertices(
    xml_bytes: bytes,
    new_verts_by_id: dict[str, np.ndarray],
) -> bytes:
    """Replace only x/y/z coordinates on <vertex> elements for selected objects."""
    obj_re = re.compile(rb'(<object\b[^>]*\bid="([^"]+)"[^>]*>.*?</object>)', re.DOTALL)

    def _replace_obj(match: re.Match[bytes]) -> bytes:
        block = match.group(1)
        oid = match.group(2).decode("utf-8", errors="replace")
        if oid not in new_verts_by_id:
            return block
        verts = new_verts_by_id[oid]
        idx = [0]

        def _replace_vert(vm: re.Match[bytes]) -> bytes:
            i = idx[0]
            idx[0] += 1
            if i >= len(verts):
                return vm.group(0)
            vx, vy, vz = verts[i]
            coords = {b"x": f"{vx:.7g}".encode("ascii"),
                      b"y": f"{vy:.7g}".encode("ascii"),
                      b"z": f"{vz:.7g}".encode("ascii")}
            return _COORD_ATTR_RE.sub(lambda am: am.group(1) + b'="' + coords[am.group(1)] + b'"', vm.group(0))

        return _VERTEX_TAG_RE.sub(_replace_vert, block)

    return obj_re.sub(_replace_obj, xml_bytes)


def _update_3dmodel_transforms(
    main_xml: bytes,
    new_item_tz: dict[str, tuple[np.ndarray, float, np.ndarray]],
    new_comp_transforms: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]],
) -> bytes:
    """Update transform attributes on <item> and <component> entries in place.

    Preserves each <item>'s own (tx, ty) so multi-instance grids stay spread
    apart while resetting linear matrix M and setting tz = half_h for z_min = 0.
    """
    item_re = re.compile(rb"<item\b[^>]*/>|<item\b[^>]*></item>")
    oid_re = re.compile(rb'\bobjectid="([^"]+)"')
    tf_re = re.compile(rb'\btransform="[^"]*"')

    def _patch_item(m: re.Match[bytes]) -> bytes:
        tag = m.group(0)
        om = oid_re.search(tag)
        if not om:
            return tag
        oid = om.group(1).decode("utf-8", errors="replace")
        if oid not in new_item_tz:
            return tag
        M_new, tz_new, xy_shift = new_item_tz[oid]
        tfm = tf_re.search(tag)
        if tfm:
            raw = tfm.group(0).split(b'"', 2)[1].decode("ascii", errors="replace")
            _, old_t = _parse_3mf_transform(raw)
        else:
            old_t = np.zeros(3, dtype=np.float64)
        t_new = np.array([old_t[0] + xy_shift[0], old_t[1] + xy_shift[1], tz_new], dtype=np.float64)
        tf_str = _format_3mf_transform(M_new, t_new).encode("ascii")
        if tfm:
            return tf_re.sub(b'transform="' + tf_str + b'"', tag, count=1)
        if tag.endswith(b"/>"):
            return tag[:-2] + b' transform="' + tf_str + b'"/>'
        return tag

    patched = item_re.sub(_patch_item, main_xml)
    if not new_comp_transforms:
        return patched

    obj_re = re.compile(rb'(<object\b[^>]*\bid="([^"]+)"[^>]*>.*?</object>)', re.DOTALL)
    comp_re = re.compile(rb"<component\b[^>]*/>|<component\b[^>]*></component>")

    def _patch_obj(m: re.Match[bytes]) -> bytes:
        block = m.group(1)
        parent_id = m.group(2).decode("utf-8", errors="replace")

        def _patch_comp(cm: re.Match[bytes]) -> bytes:
            tag = cm.group(0)
            om = oid_re.search(tag)
            if not om:
                return tag
            cid = om.group(1).decode("utf-8", errors="replace")
            key = (parent_id, cid)
            if key not in new_comp_transforms:
                return tag
            tf_str = _format_3mf_transform(*new_comp_transforms[key]).encode("ascii")
            if tf_re.search(tag):
                return tf_re.sub(b'transform="' + tf_str + b'"', tag, count=1)
            if tag.endswith(b"/>"):
                return tag[:-2] + b' transform="' + tf_str + b'"/>'
            return tag

        return comp_re.sub(_patch_comp, block)

    return obj_re.sub(_patch_obj, patched)


def _update_model_settings_offsets(ms_bytes: bytes, new_offsets: dict[str, tuple[float, float, float]]) -> bytes:
    """Refresh source_offset_z metadata for rotated objects in model_settings.config."""
    if not new_offsets:
        return ms_bytes
    root = ET.fromstring(ms_bytes)
    changed = False
    for obj in root.findall("object"):
        oid = obj.get("id")
        if oid not in new_offsets:
            continue
        ox, oy, oz = new_offsets[oid]
        for part in obj.findall("part"):
            for meta in part.findall("metadata"):
                key = meta.get("key")
                if key == "source_offset_x":
                    meta.set("value", f"{ox:.6g}")
                    changed = True
                elif key == "source_offset_y":
                    meta.set("value", f"{oy:.6g}")
                    changed = True
                elif key == "source_offset_z":
                    meta.set("value", f"{oz:.6g}")
                    changed = True
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) if changed else ms_bytes


def analyze_project_orientation(
    path: str | Path,
    *,
    mode: str = "auto",
    prefer_bed_face: str = "auto",
    process_name: str = "",
    plate: int | None = 1,
    skip_flat_fasteners: bool = True,
) -> dict[str, Any]:
    """Analyze orientation of a .3mf, .stl, or .obj without modifying it.

    Pass plate=None on a .3mf to analyze objects across all plates.
    """
    _require_numpy()
    t0 = time.perf_counter()
    req_mode = _normalize_mode(mode)
    pref = _normalize_prefer_face(prefer_bed_face)
    if plate is not None and (not isinstance(plate, int) or isinstance(plate, bool) or plate < 1):
        raise ValueError("Plate must be a positive integer or None")
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"File not found: {src}")

    ext = src.suffix.lower()
    entries: list[dict[str, Any]] = []
    detected_proc = process_name

    if ext == ".3mf":
        with zipfile.ZipFile(src) as zf:
            z_proc, items = _extract_3mf_objects(zf, plate=plate)
            if not detected_proc:
                detected_proc = z_proc
        for item in items:
            raw_score = score_orientations(
                item["triangles"],
                mode=req_mode,
                prefer_bed_face=pref,
                filename=item["name"],
                process_name=detected_proc,
            )
            skip, skip_reason = (False, "")
            if skip_flat_fasteners and req_mode != "keep":
                skip, skip_reason = _is_flat_fastener(item["name"], raw_score["candidates"])
            if skip:
                cur = raw_score["current_metrics"]
                entries.append({
                    "object_id": item["object_id"],
                    "name": item["name"],
                    "plate": item.get("plate"),
                    "skipped": True,
                    "skip_reason": skip_reason,
                    "requested_mode": req_mode,
                    "resolved_mode": "keep",
                    "selected_face": "-z",
                    "reason": f"skipped: {skip_reason}",
                    "tied_faces": ["-z"],
                    "tie_break_applied": False,
                    "det": 1.0,
                    "bed_contact_mm2": cur["bed_contact_mm2"],
                    "overhang_area_mm2": cur["overhang_area_mm2"],
                    "bed_contact_delta_mm2": 0.0,
                    "overhang_delta_mm2": 0.0,
                    "current_metrics": cur,
                    "selected_metrics": cur,
                    "candidates": raw_score["candidates"],
                })
            else:
                entries.append({
                    "object_id": item["object_id"],
                    "name": item["name"],
                    "plate": item.get("plate"),
                    "skipped": False,
                    "skip_reason": "",
                    **raw_score,
                    "bed_contact_mm2": raw_score["selected_metrics"]["bed_contact_mm2"],
                    "overhang_area_mm2": raw_score["selected_metrics"]["overhang_area_mm2"],
                })
    elif ext == ".stl":
        tris = _read_stl_triangles(src)
        raw_score = score_orientations(
            tris, mode=req_mode, prefer_bed_face=pref,
            filename=src.name, process_name=detected_proc,
        )
        entries.append({
            "object_id": "1",
            "name": src.stem,
            "skipped": False,
            "skip_reason": "",
            **raw_score,
            "bed_contact_mm2": raw_score["selected_metrics"]["bed_contact_mm2"],
            "overhang_area_mm2": raw_score["selected_metrics"]["overhang_area_mm2"],
        })
    elif ext == ".obj":
        tris = _read_obj_triangles(src)
        raw_score = score_orientations(
            tris, mode=req_mode, prefer_bed_face=pref,
            filename=src.name, process_name=detected_proc,
        )
        entries.append({
            "object_id": "1",
            "name": src.stem,
            "skipped": False,
            "skip_reason": "",
            **raw_score,
            "bed_contact_mm2": raw_score["selected_metrics"]["bed_contact_mm2"],
            "overhang_area_mm2": raw_score["selected_metrics"]["overhang_area_mm2"],
        })
    else:
        raise ValueError(f"Unsupported format for orientation: {ext} (expected .3mf, .stl, or .obj)")

    active = [e for e in entries if not e["skipped"]]
    skipped = [e for e in entries if e["skipped"]]
    rotated = [e for e in active if e["selected_face"] != "-z"]
    if active:
        rep = active[0]
        resolved_mode = rep["resolved_mode"]
        selected_face = rep["selected_face"]
        reason = rep["reason"]
        if len(active) > 1:
            reason = f"{len(rotated)}/{len(active)} part(s) rotated; {rep['name']}: {rep['reason']}"
        bed_sum = round(sum(e["bed_contact_mm2"] for e in active), 2)
        cur_bed_sum = round(sum(e["current_metrics"]["bed_contact_mm2"] for e in active), 2)
        oh_sum = round(sum(e["overhang_area_mm2"] for e in active), 2)
        cur_oh_sum = round(sum(e["current_metrics"]["overhang_area_mm2"] for e in active), 2)
    else:
        resolved_mode = "keep"
        selected_face = "-z"
        reason = "all objects skipped (flat fasteners already seated on bed)" if skipped else "no mesh objects found"
        bed_sum = cur_bed_sum = oh_sum = cur_oh_sum = 0.0

    return {
        "path": str(src),
        "plate": plate,
        "requested_mode": req_mode,
        "resolved_mode": resolved_mode,
        "selected_face": selected_face,
        "reason": reason,
        "prefer_bed_face": pref,
        "process_name": detected_proc,
        "bed_contact_mm2": bed_sum,
        "current_bed_contact_mm2": cur_bed_sum,
        "bed_contact_delta_mm2": round(bed_sum - cur_bed_sum, 2),
        "overhang_area_mm2": oh_sum,
        "current_overhang_area_mm2": cur_oh_sum,
        "overhang_delta_mm2": round(oh_sum - cur_oh_sum, 2),
        "rotated_objects": len(rotated),
        "skipped_objects": len(skipped),
        "objects": entries,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
    }


def orient_stl(
    source: str | Path,
    output: str | Path,
    *,
    mode: str = "auto",
    prefer_bed_face: str = "auto",
    process_name: str = "",
) -> dict[str, Any]:
    """Rotate an STL into a NEW output file (det = +1, z_min = 0, XY centered)."""
    _require_numpy()
    src = Path(source).expanduser().resolve()
    dst = Path(output).expanduser().absolute()
    if os.path.lexists(dst):
        raise FileExistsError(f"Refusing to overwrite existing file: {dst}")
    if not dst.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {dst.parent}")

    tris = _read_stl_triangles(src)
    report = score_orientations(
        tris, mode=mode, prefer_bed_face=prefer_bed_face,
        filename=src.name, process_name=process_name,
    )
    R = np.asarray(report["rotation_matrix"], dtype=np.float64)
    orig_xy = 0.5 * (tris.reshape(-1, 3)[:, :2].min(axis=0) + tris.reshape(-1, 3)[:, :2].max(axis=0))
    rt = tris @ R.T
    flat = rt.reshape(-1, 3)
    new_xy = 0.5 * (flat[:, :2].min(axis=0) + flat[:, :2].max(axis=0))
    rt[:, :, 0] += orig_xy[0] - new_xy[0]
    rt[:, :, 1] += orig_xy[1] - new_xy[1]
    rt[:, :, 2] -= flat[:, 2].min()

    with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".fettle-orient-", suffix=".stl", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        _write_binary_stl(tmp_path, rt, header=f"Fettle orient {report['selected_face']} ({report['resolved_mode']})")
        os.link(tmp_path, dst)
    finally:
        tmp_path.unlink(missing_ok=True)
    return {**report, "source": str(src), "output": str(dst)}


def orient_3mf(
    source: str | Path,
    output: str | Path,
    *,
    mode: str = "auto",
    prefer_bed_face: str = "auto",
    process_name: str = "",
    plate: int | None = 1,
    skip_flat_fasteners: bool = True,
) -> dict[str, Any]:
    """Rotate object mesh(es) in a .3mf safely into a NEW output file.

    Never mutates the source archive. Preserves triangle attributes (including
    paint_color), filament mappings, and project/model settings. Strips any
    stale cached .gcode/.gcode.md5 entries when geometry rotates. Pass
    plate=None to orient objects across all plates.
    """
    _require_numpy()
    src = Path(source).expanduser().resolve()
    dst = Path(output).expanduser().absolute()
    if dst.suffix.lower() != ".3mf" or dst.name.lower().endswith(".gcode.3mf"):
        raise ValueError("Choose an editable .3mf output name")
    if os.path.lexists(dst):
        raise FileExistsError(f"Refusing to overwrite existing file: {dst}")
    if not dst.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {dst.parent}")

    report = analyze_project_orientation(
        src, mode=mode, prefer_bed_face=prefer_bed_face,
        process_name=process_name, plate=plate,
        skip_flat_fasteners=skip_flat_fasteners,
    )
    by_oid = {e["object_id"]: e for e in report["objects"]}

    with zipfile.ZipFile(src) as zf:
        _, items = _extract_3mf_objects(zf, plate=plate)
        verts_to_patch: dict[str, dict[str, np.ndarray]] = {}
        new_item_tfs: dict[str, tuple[np.ndarray, float, np.ndarray]] = {}
        new_comp_tfs: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
        new_offsets: dict[str, tuple[float, float, float]] = {}

        for item in items:
            oid = item["object_id"]
            entry = by_oid.get(oid)
            if not entry or entry["skipped"] or entry["selected_face"] == "-z":
                continue
            if item.get("has_mixed_item_rotations"):
                raise ValueError(
                    f"Object {oid!r} ({item['name']}) has multiple build instances with differing "
                    "rotations; refusing to mutate shared mesh vertices and un-rotate sibling instances"
                )
            R = CANDIDATE_ROTATIONS[entry["selected_face"]]
            item_M, item_t = item["item_M"], item["item_t"]
            # Original world XY center so object stays centered where it was
            wflat = item["triangles"].reshape(-1, 3)
            orig_w_xy = 0.5 * (wflat[:, :2].min(axis=0) + wflat[:, :2].max(axis=0))

            # Collect all component vertices in world space, rotate by R, center at local origin
            comp_world_verts: list[tuple[dict[str, Any], np.ndarray]] = []
            all_rot_verts = []
            for comp in item["components"]:
                cpath, cid = comp["path"], comp["mesh_id"]
                verts, _ = _load_model_mesh(zf.read(cpath), cid)
                if len(verts) == 0:
                    continue
                v_world = verts @ comp["M"] + comp["t"]
                v_world = v_world @ item_M + item_t
                v_rot = v_world @ R.T
                comp_world_verts.append((comp, v_rot))
                all_rot_verts.append(v_rot)
            if not all_rot_verts:
                continue
            stacked = np.concatenate(all_rot_verts, axis=0)
            bmin = stacked.min(axis=0)
            bmax = stacked.max(axis=0)
            bcenter = 0.5 * (bmin + bmax)
            half_h = float(0.5 * (bmax[2] - bmin[2]))

            for comp, v_rot in comp_world_verts:
                cpath, cid = comp["path"], comp["mesh_id"]
                v_local = v_rot - bcenter
                verts_to_patch.setdefault(cpath, {})[cid] = v_local
                new_comp_tfs[(oid, cid)] = (np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64))

            xy_shift = orig_w_xy - item_t[:2]
            if np.linalg.norm(xy_shift) < 1e-4:
                xy_shift = np.zeros(2, dtype=np.float64)
            new_item_tfs[oid] = (np.eye(3, dtype=np.float64), half_h, xy_shift)
            new_offsets[oid] = (0.0, 0.0, half_h)

        rotated_any = bool(new_item_tfs)
        with tempfile.TemporaryDirectory(prefix="fettle-orient3mf-") as tmp:
            staged = Path(tmp) / "oriented.3mf"
            with zipfile.ZipFile(staged, "w", compresslevel=1) as dst_z:
                dst_z.comment = zf.comment
                for info in zf.infolist():
                    name = info.filename
                    if rotated_any and name.lower().endswith((".gcode", ".gcode.md5")):
                        continue
                    data = zf.read(info)
                    if name in verts_to_patch:
                        data = _splice_rotated_vertices(data, verts_to_patch[name])
                    if name == "3D/3dmodel.model" and rotated_any:
                        data = _update_3dmodel_transforms(data, new_item_tfs, new_comp_tfs)
                    elif name == _MODEL_SETTINGS_PATH and rotated_any:
                        data = _update_model_settings_offsets(data, new_offsets)
                    out_info = zipfile.ZipInfo(info.filename, info.date_time)
                    out_info.compress_type = info.compress_type
                    dst_z.writestr(out_info, data)
            with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".fettle-orient-", delete=False) as tf:
                tmp_link = Path(tf.name)
            try:
                with staged.open("rb") as sf, tmp_link.open("wb") as df:
                    shutil.copyfileobj(sf, df, 1 << 20)
                os.link(tmp_link, dst)
            finally:
                tmp_link.unlink(missing_ok=True)

    return {**report, "source": str(src), "output": str(dst)}
