"""Fast coherent 3D, 2.5D slice-contour, and 2D silhouette preview engine for Fettle.

Supports all Fettle mesh formats (.3mf, .stl, .obj, .ply, .glb, .gltf) with
spatial vertex-grid clustering decimation (~80 ms on 1M-triangle meshes) and
vectorized NumPy rendering so every Fettle tab has a live 60 FPS preview.
NumPy is loaded lazily so Fettle still imports cleanly when numpy is absent.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET
import zipfile

from PyQt6.QtCore import QPointF, QRectF, Qt, QThread, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QIcon, QImage, QLinearGradient,
                         QPainter, QPainterPath, QPen, QPixmap, QPolygonF)
from PyQt6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget


from . import face_paint, theme

ACCENT = theme.ACCENT
STAGE_BG = theme.BG_SURFACE
STAGE_CHECK = "#14191f"
PLATE_BG = theme.BG_OBSIDIAN
PLATE_SIDE = "#0b0d10"
PLATE_BORDER = theme.BORDER_STRONG
GRID_MINOR = "#1a2028"
GRID_MAJOR = "#252e3a"
TEXT_MAIN = theme.TEXT_PRIMARY
TEXT_MUTED = theme.TEXT_MUTED
GOOD_HEX = theme.GOOD
BAD_HEX = theme.BAD

_ATTR_RE = re.compile(r'([\w:]+)="([^"]*)"')
_VERT_RE = re.compile(rb'<(?:\w+:)?vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/>')
_TRI_RE = re.compile(rb'<(?:\w+:)?triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"[^>]*/>')


def _try_numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


@dataclass
class PreviewPart:
    """One decimated mesh part ready for fast 3D/2.5D/2D rendering."""
    verts: object          # np.ndarray (N, 3) float32 or list[tuple]
    tris: object           # np.ndarray (M, 3) int32 or list[tuple]
    bounds: tuple[float, float, float, float, float, float]
    hex_color: str = "#D8DEE9"
    name: str = ""
    core_hex: str | None = None
    veneer_mm: float = 0.8
    slices_25d: list[tuple[float, object]] | None = None
    hull_2d: list[tuple[float, float]] | None = None
    # Source slot for each displayed triangle. 0 inherits and 255 is unresolved.
    paint_slots: bytes = b""


@dataclass
class PreviewScene:
    """Loaded preview scene for any supported mesh or Bambu .3mf project."""
    source: Path
    parts: list[PreviewPart] = field(default_factory=list)
    raw_vertices: int = 0
    raw_faces: int = 0
    bounds: tuple[float, float, float, float, float, float] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    bed_size: tuple[float, float] | None = None
    printer_kind: str = "other"
    printer_label: str = ""
    tower: tuple[float, float, float, float] | None = None
    primary_transform: list[float] | None = None
    resource_transforms: dict[str, list[float]] = field(default_factory=dict)
    raw_bounds: tuple[float, float, float, float, float, float] | None = None
    plates: list[dict] = field(default_factory=list)
    active_plate: int | None = None
    error: str = ""
    palette: tuple = ()
    paint_counts: Counter = field(default_factory=Counter)
    paint_sampled: bool = False
    # Only the dedicated model and paint reviews retain dense arrays. Other tabs keep
    # their existing preview memory budget.
    paint_detail: list[PreviewPart] | None = None

    @property
    def size_mm(self) -> tuple[float, float, float]:
        b = self.bounds
        return (max(0.0, b[1] - b[0]), max(0.0, b[3] - b[2]), max(0.0, b[5] - b[4]))


def _transform_point_3mf(x: float, y: float, z: float, xf: list[float] | tuple[float, ...]) -> tuple[float, float, float]:
    """Apply a 3MF 12-float row-vector affine transform to one 3D point."""
    nx = x * xf[0] + y * xf[3] + z * xf[6] + xf[9]
    ny = x * xf[1] + y * xf[4] + z * xf[7] + xf[10]
    nz = x * xf[2] + y * xf[5] + z * xf[8] + xf[11]
    return (float(nx), float(ny), float(nz))


def _valid_transform(xf) -> list[float] | None:
    if isinstance(xf, (list, tuple)) and len(xf) == 12:
        try:
            vals = [float(v) for v in xf]
        except (TypeError, ValueError):
            return None
        if all(math.isfinite(v) for v in vals):
            return vals
    return None


def _sanitize_marker_list(markers: list[dict] | None, *, limit: int = 32) -> list[dict]:
    """Validate and normalize marker dicts to JSON-safe {x, y, z, kind} (+ optional resource/transform)."""
    if not markers:
        return []
    out: list[dict] = []
    for item in markers:
        if len(out) >= limit:
            break
        if not isinstance(item, dict):
            continue
        try:
            x = float(item["x"])
            y = float(item["y"])
            z = float(item["z"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        cleaned: dict = {"x": x, "y": y, "z": z, "kind": str(item.get("kind") or "defect")}
        res = item.get("resource")
        if isinstance(res, str) and res:
            cleaned["resource"] = res
        xf = _valid_transform(item.get("transform"))
        if xf is not None:
            cleaned["transform"] = xf
        out.append(cleaned)
    return out


def extract_defect_markers(validation: dict | object | None, *, limit: int = 32) -> list[dict]:
    """Extract normalized defect markers from a HealResult or validation/resource dict."""
    if validation is None:
        return []
    if not isinstance(validation, dict) and hasattr(validation, "validation"):
        validation = getattr(validation, "validation", None)
    if not isinstance(validation, dict):
        return []
    direct = _sanitize_marker_list(validation.get("defect_markers"), limit=limit)
    if direct:
        return direct
    resources = validation.get("resources")
    if isinstance(resources, list):
        tag_resource = len(resources) > 1
        buckets: list[list[dict]] = []
        for entry in resources:
            if not isinstance(entry, dict):
                continue
            raw_list = entry.get("defect_markers")
            if not isinstance(raw_list, list) or not raw_list:
                continue
            res_name = entry.get("resource") if tag_resource else None
            bucket = _sanitize_marker_list(raw_list, limit=limit)
            if isinstance(res_name, str) and res_name:
                for m in bucket:
                    m.setdefault("resource", res_name)
            if bucket:
                buckets.append(bucket)
        merged: list[dict] = []
        pos = 0
        while buckets and len(merged) < limit:
            nxt: list[list[dict]] = []
            for b in buckets:
                if pos < len(b) and len(merged) < limit:
                    merged.append(b[pos])
                if pos + 1 < len(b):
                    nxt.append(b)
            buckets = nxt
            pos += 1
        return merged
    return []


def _point_in_bounds(x: float, y: float, z: float, bounds: tuple[float, float, float, float, float, float],
                     pad_frac: float = 0.12) -> bool:
    x0, x1, y0, y1, z0, z1 = bounds
    span = max(x1 - x0, y1 - y0, z1 - z0, 1.0)
    pad = span * pad_frac
    return (x0 - pad <= x <= x1 + pad
            and y0 - pad <= y <= y1 + pad
            and z0 - pad <= z <= z1 + pad)


def _resolve_defect_markers(markers: list[dict], scene: PreviewScene | None, *,
                            model_space: bool = False) -> list[dict]:
    """Map defect markers into scene world coordinates for rendering."""
    def _scene_xf_for(m: dict) -> list[float] | None:
        if scene is None:
            return None
        res_key = m.get("resource")
        if isinstance(res_key, str) and res_key in scene.resource_transforms:
            return scene.resource_transforms[res_key]
        return scene.primary_transform

    auto_transform_batch = False
    if not model_space and scene is not None and scene.parts and markers:
        candidates = []
        for m in markers:
            if _valid_transform(m.get("transform")) is None:
                sxf = _scene_xf_for(m)
                if sxf is not None:
                    candidates.append((float(m["x"]), float(m["y"]), float(m["z"]), sxf))
        if candidates:
            raw_in = sum(1 for x, y, z, _ in candidates if _point_in_bounds(x, y, z, scene.bounds))
            if raw_in < len(candidates):
                xf_in = sum(
                    1 for x, y, z, sxf in candidates
                    if _point_in_bounds(*_transform_point_3mf(x, y, z, sxf), scene.bounds)
                )
                if xf_in > raw_in:
                    auto_transform_batch = True

    resolved: list[dict] = []
    for m in markers:
        x, y, z = float(m["x"]), float(m["y"]), float(m["z"])
        kind = str(m.get("kind") or "defect")
        explicit_xf = _valid_transform(m.get("transform"))
        scene_xf = _scene_xf_for(m)

        rx, ry, rz = x, y, z
        if explicit_xf is not None:
            rx, ry, rz = _transform_point_3mf(x, y, z, explicit_xf)
        elif (model_space or auto_transform_batch) and scene_xf is not None:
            rx, ry, rz = _transform_point_3mf(x, y, z, scene_xf)

        resolved.append({
            "x": rx,
            "y": ry,
            "z": rz,
            "kind": kind,
            "fixed": kind.startswith("fixed_"),
        })
    return resolved


def decimate_preview(verts, tris, max_tris: int = 4200):
    return _cluster_preview(verts, tris, max_tris)[:2]


def _cluster_preview(verts, tris, max_tris):
    """Build a coherent decimated preview mesh via spatial vertex-grid clustering.

    Unlike naive ``tris[::step]`` striding (which turns high-poly meshes into
    disconnected static specks), vertex-grid clustering merges nearby vertices
    into cell centroids and collapses micro-triangles while preserving a solid,
    closed silhouette in ~80 ms for 1,000,000 triangles.
    """
    np = _try_numpy()
    if np is None:
        v_list = list(verts)
        t_list = list(tris)
        if len(t_list) <= max_tris or not t_list:
            return v_list, t_list, None
        step = max(1, len(t_list) // max_tris)
        return v_list, t_list[::step], range(0, len(t_list), step)

    V = np.asarray(verts, dtype=np.float32)
    F = np.asarray(tris, dtype=np.int32)
    if V.ndim != 2 or V.shape[0] < 3 or F.ndim != 2 or F.shape[0] == 0:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32), []
    if F.shape[0] <= max_tris:
        return np.ascontiguousarray(V, dtype=np.float32), np.ascontiguousarray(F, dtype=np.int32), None

    lo = V.min(axis=0)
    hi = V.max(axis=0)
    span = np.maximum(hi - lo, 1e-6)
    max_span = float(span.max())

    # Pick grid resolution so surface cell count produces a clean, crisp silhouette.
    best_v, best_f = None, None
    for grid in (52, 42, 34, 26):
        cell_size = max_span / float(grid)
        q = np.floor((V - lo) / cell_size).astype(np.int64)
        keys = (q[:, 0] << 40) | (q[:, 1] << 20) | q[:, 2]
        uniq_keys, inv = np.unique(keys, return_inverse=True)
        n_cells = len(uniq_keys)
        # Average original vertices per cell for smooth centroid positions
        counts = np.bincount(inv, minlength=n_cells).astype(np.float32)
        cx = np.bincount(inv, weights=V[:, 0], minlength=n_cells) / counts
        cy = np.bincount(inv, weights=V[:, 1], minlength=n_cells) / counts
        cz = np.bincount(inv, weights=V[:, 2], minlength=n_cells) / counts
        new_v = np.stack([cx, cy, cz], axis=1).astype(np.float32)

        nf = inv[F]
        keep = (nf[:, 0] != nf[:, 1]) & (nf[:, 1] != nf[:, 2]) & (nf[:, 2] != nf[:, 0])
        if not bool(np.any(keep)):
            continue
        nf = nf[keep]
        fk = F[keep]
        # Preserve original outward winding: flip any face whose clustered normal inverted
        orig_n = np.cross(V[fk[:, 1]] - V[fk[:, 0]], V[fk[:, 2]] - V[fk[:, 0]])
        new_n = np.cross(new_v[nf[:, 1]] - new_v[nf[:, 0]], new_v[nf[:, 2]] - new_v[nf[:, 0]])
        flipped = np.einsum("ij,ij->i", orig_n, new_n) < 0.0
        if bool(np.any(flipped)):
            nf = nf.copy()
            nf[flipped, 1], nf[flipped, 2] = nf[flipped, 2].copy(), nf[flipped, 1].copy()

        # Deduplicate faces with identical vertex sets while keeping consistent winding
        fs = np.sort(nf, axis=1).astype(np.uint64)
        fkeys = (fs[:, 0] << np.uint64(42)) | (fs[:, 1] << np.uint64(21)) | fs[:, 2]
        _, first_idx = np.unique(fkeys, return_index=True)
        new_f = nf[first_idx].astype(np.int32)
        best_v, best_f = new_v, new_f
        selected = np.flatnonzero(keep)[first_idx]
        if len(new_f) <= max_tris * 1.45:
            break

    if best_v is None or best_f is None or len(best_f) == 0:
        step = max(1, len(F) // max_tris)
        return V, F[::step], range(0, len(F), step)
    return np.ascontiguousarray(best_v, dtype=np.float32), np.ascontiguousarray(best_f, dtype=np.int32), selected


def compute_25d_slices(verts, tris, n_layers: int = 12) -> list[tuple[float, object]]:
    """Compute exact horizontal Z-plane cross-section segments from a preview mesh."""
    np = _try_numpy()
    if np is None:
        return []
    V = np.asarray(verts, dtype=np.float32)
    F = np.asarray(tris, dtype=np.int32)
    if len(V) < 3 or len(F) == 0:
        return []
    z0 = float(V[:, 2].min())
    z1 = float(V[:, 2].max())
    dz = z1 - z0
    if dz < 1e-4:
        return []
    v0 = V[F[:, 0]]
    v1 = V[F[:, 1]]
    v2 = V[F[:, 2]]
    zmin_f = np.minimum(np.minimum(v0[:, 2], v1[:, 2]), v2[:, 2])
    zmax_f = np.maximum(np.maximum(v0[:, 2], v1[:, 2]), v2[:, 2])

    slices: list[tuple[float, object]] = []
    for k in range(n_layers):
        frac = (k + 0.5) / float(n_layers)
        zk = z0 + dz * frac
        mask = (zmin_f < zk) & (zmax_f > zk)
        if not bool(np.any(mask)):
            continue
        p0, p1, p2 = v0[mask], v1[mask], v2[mask]
        # Intersect the 3 triangle edges with z = zk; each straddling triangle yields 2 points.
        pts_a = []
        pts_b = []
        d0 = p0[:, 2] - zk
        d1 = p1[:, 2] - zk
        d2 = p2[:, 2] - zk
        edges = ((p0, p1, d0, d1), (p1, p2, d1, d2), (p2, p0, d2, d0))
        hit_pts = np.empty((len(p0), 2, 2), dtype=np.float32)
        hit_cnt = np.zeros(len(p0), dtype=np.int32)
        for ea, eb, da, db in edges:
            cross = (da <= 0.0) != (db <= 0.0)
            idx = np.flatnonzero(cross)
            if len(idx) == 0:
                continue
            denom = da[idx] - db[idx]
            safe = np.abs(denom) > 1e-9
            idx = idx[safe]
            if len(idx) == 0:
                continue
            t = (da[idx] / (da[idx] - db[idx]))[:, None]
            xy = ea[idx, :2] + t * (eb[idx, :2] - ea[idx, :2])
            slot = hit_cnt[idx]
            valid_slot = slot < 2
            idx = idx[valid_slot]
            xy = xy[valid_slot]
            slot = slot[valid_slot]
            hit_pts[idx, slot] = xy
            hit_cnt[idx] += 1
        good = hit_cnt == 2
        if bool(np.any(good)):
            segs = hit_pts[good]  # (K, 2, 2)
            slices.append((zk, segs))
    return slices


def compute_2d_outline(verts, max_pts: int = 96) -> list[tuple[float, float]]:
    """Compute a clean 2D convex-hull outline of `(x, y)` coordinates."""
    np = _try_numpy()
    if np is not None:
        V = np.asarray(verts, dtype=np.float32)
        if len(V) < 3:
            return []
        xy = V[:, :2]
        if len(xy) > 2000:
            # Quantize to 128x128 bins first so convex hull is instantaneous
            lo = xy.min(axis=0)
            span = np.maximum(xy.max(axis=0) - lo, 1e-5)
            q = np.round((xy - lo) / span * 127.0).astype(np.int32)
            _, idx = np.unique(q[:, 0] * 256 + q[:, 1], return_index=True)
            xy = xy[idx]
        pts = sorted({(float(p[0]), float(p[1])) for p in xy.tolist()})
    else:
        if len(verts) < 3:
            return []
        step = max(1, len(verts) // 1000)
        pts = sorted({(float(p[0]), float(p[1])) for p in verts[::step]})
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    if len(hull) > max_pts:
        step = max(1, len(hull) // max_pts)
        hull = hull[::step]
    return hull


def _slot_hex(colours: list[str], slot_1based: str | int) -> str:
    try:
        idx = max(0, int(slot_1based) - 1)
    except (TypeError, ValueError):
        idx = 0
    if colours and idx < len(colours):
        c = str(colours[idx]).strip()
        if c.startswith("#") and len(c) >= 7:
            return c[:7].upper()
    return "#ED1C24" if str(slot_1based) == "3" else "#D8DEE9"


def _apply_xf_np(verts_np, xf, np):
    """Apply 3MF 12-float row-vector affine transform to (N, 3) float32 array."""
    R = np.array([
        [xf[0], xf[1], xf[2]],
        [xf[3], xf[4], xf[5]],
        [xf[6], xf[7], xf[8]],
    ], dtype=np.float32)
    t = np.array([xf[9], xf[10], xf[11]], dtype=np.float32)
    # This is always a three-component row vector. A direct contraction avoids
    # spurious floating-point warnings from some macOS matrix multiply builds.
    return np.einsum("ij,jk->ik", verts_np, R, optimize=False) + t


def _parse_3mf_block_fast(block: bytes, np):
    """Extract (V_f32, F_i32) quickly from one 3MF <object> XML byte block."""
    if np is not None:
        vs = block.find(b"<vertices")
        ve = block.find(b"</vertices>", vs) if vs >= 0 else -1
        if vs >= 0 and ve > vs:
            v_body = block[block.find(b">", vs) + 1:ve]
            v_buf, nv = _VERT_RE.subn(rb" \1 \2 \3 ", v_body)
            if nv > 0:
                arr = np.fromstring(v_buf, dtype=np.float32, sep=" ")
                if len(arr) == nv * 3:
                    V = arr.reshape(nv, 3)
                else:
                    V = np.array(
                        [(float(a), float(b), float(c)) for a, b, c in _VERT_RE.findall(v_body)],
                        dtype=np.float32,
                    )
            else:
                V = np.zeros((0, 3), dtype=np.float32)
            ts = block.find(b"<triangles", ve)
            te = block.find(b"</triangles>", ts) if ts >= 0 else -1
            if ts >= 0 and te > ts:
                t_body = block[block.find(b">", ts) + 1:te]
                t_buf, nt = _TRI_RE.subn(rb" \1 \2 \3 ", t_body)
                if nt > 0:
                    farr = np.fromstring(t_buf, dtype=np.int32, sep=" ")
                    if len(farr) == nt * 3:
                        F = farr.reshape(nt, 3)
                    else:
                        t_matches = _TRI_RE.findall(t_body)
                        F = np.fromiter(
                            (int(x) for tup in t_matches for x in tup),
                            dtype=np.int32, count=len(t_matches) * 3,
                        ).reshape(-1, 3)
                else:
                    F = np.zeros((0, 3), dtype=np.int32)
            else:
                F = np.zeros((0, 3), dtype=np.int32)
            return V, F
    verts = [(float(a), float(b), float(c)) for a, b, c in _VERT_RE.findall(block)]
    tris = [(int(a), int(b), int(c)) for a, b, c in _TRI_RE.findall(block)]
    if np is not None:
        return (
            np.asarray(verts, dtype=np.float32).reshape(-1, 3) if verts else np.zeros((0, 3), dtype=np.float32),
            np.asarray(tris, dtype=np.int32).reshape(-1, 3) if tris else np.zeros((0, 3), dtype=np.int32),
        )
    return verts, tris


def _load_stl_fast(path: Path, np):
    """Fast binary/ASCII STL loader returning (verts, tris, raw_v, raw_f)."""
    raw = path.read_bytes()
    if len(raw) >= 84:
        n_tris = struct.unpack_from("<I", raw, 80)[0]
        if len(raw) == 84 + 50 * n_tris and n_tris > 0:
            if np is not None:
                dt = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
                rec = np.frombuffer(raw, dtype=dt, count=n_tris, offset=84)
                V = rec["v"].reshape(-1, 3).copy()
                F = np.arange(n_tris * 3, dtype=np.int32).reshape(-1, 3)
                return V, F, n_tris * 3, n_tris
            verts, tris = [], []
            for idx, rec in enumerate(struct.iter_unpack("<12fH", raw[84:])):
                base = idx * 3
                verts.extend([(rec[3], rec[4], rec[5]), (rec[6], rec[7], rec[8]), (rec[9], rec[10], rec[11])])
                tris.append((base, base + 1, base + 2))
            return verts, tris, len(verts), len(tris)
    # ASCII STL
    text = raw.decode("utf-8", errors="replace")
    pts = [
        (float(m[0]), float(m[1]), float(m[2]))
        for m in re.findall(r"vertex\s+([^\s]+)\s+([^\s]+)\s+([^\s]+)", text)
    ]
    n_t = len(pts) // 3
    if np is not None:
        V = np.asarray(pts[: n_t * 3], dtype=np.float32).reshape(-1, 3)
        F = np.arange(n_t * 3, dtype=np.int32).reshape(-1, 3)
        return V, F, len(V), n_t
    return pts[: n_t * 3], [(3 * i, 3 * i + 1, 3 * i + 2) for i in range(n_t)], n_t * 3, n_t


def _load_obj_fast(path: Path, np):
    verts, tris = [], []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("v "):
                parts = line.split()
                if len(parts) >= 4:
                    verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
            elif line.startswith("f "):
                toks = line.split()[1:]
                idxs = []
                for tok in toks:
                    raw_i = int(tok.split("/")[0])
                    idxs.append(raw_i - 1 if raw_i > 0 else len(verts) + raw_i)
                for k in range(1, len(idxs) - 1):
                    tris.append((idxs[0], idxs[k], idxs[k + 1]))
    if np is not None:
        V = np.asarray(verts, dtype=np.float32).reshape(-1, 3) if verts else np.zeros((0, 3), dtype=np.float32)
        F = np.asarray(tris, dtype=np.int32).reshape(-1, 3) if tris else np.zeros((0, 3), dtype=np.int32)
        return V, F, len(verts), len(tris)
    return verts, tris, len(verts), len(tris)


def _normalize_plate_arg(plate: int | str | None) -> int | None:
    if plate is None or isinstance(plate, bool):
        return None
    try:
        return int(plate)
    except (TypeError, ValueError):
        return None


def _parse_model_settings(
    mset: str,
) -> tuple[dict[str, str], dict[str, str], list[dict], dict[int, list[tuple[str, int | None]]]]:
    """Parse object extruders/names and <plate> metadata from Metadata/model_settings.config."""
    obj_extruders: dict[str, str] = {}
    obj_names: dict[str, str] = {}
    plates_by_id: dict[int, dict] = {}
    plate_instances: dict[int, list[tuple[str, int | None]]] = {}
    if not mset or not mset.strip():
        return obj_extruders, obj_names, [], plate_instances

    try:
        root = ET.fromstring(mset)
    except ET.ParseError:
        root = None

    if root is not None:
        for obj in root.findall("object"):
            oid = obj.get("id")
            if not oid:
                continue
            for meta in obj.findall("metadata"):
                key, val = meta.get("key"), meta.get("value")
                if key == "extruder" and val and oid not in obj_extruders:
                    obj_extruders[oid] = val.strip()
                elif key == "name" and val and oid not in obj_names:
                    obj_names[oid] = val.strip()
            if oid not in obj_extruders:
                for part in obj.findall("part"):
                    for meta in part.findall("metadata"):
                        if meta.get("key") == "extruder" and meta.get("value"):
                            obj_extruders[oid] = meta.get("value").strip()
                            break
                    if oid in obj_extruders:
                        break

        for pl in root.findall("plate"):
            pid_raw = None
            pname = ""
            for meta in pl.findall("metadata"):
                key, val = meta.get("key"), meta.get("value")
                if key == "plater_id" and val is not None:
                    pid_raw = val.strip()
                elif key == "plater_name" and val is not None:
                    pname = val.strip()
            if pid_raw is None:
                continue
            try:
                pid = int(pid_raw)
            except ValueError:
                continue
            oids: list[str] = []
            seen_oids: set[str] = set()
            insts: list[tuple[str, int | None]] = []
            for mi in pl.findall("model_instance"):
                moid = None
                inst_id: int | None = None
                for meta in mi.findall("metadata"):
                    key, val = meta.get("key"), meta.get("value")
                    if key == "object_id" and val is not None:
                        moid = val.strip()
                    elif key == "instance_id" and val is not None:
                        try:
                            inst_id = int(val.strip())
                        except ValueError:
                            inst_id = None
                if moid:
                    insts.append((moid, inst_id))
                    if moid not in seen_oids:
                        seen_oids.add(moid)
                        oids.append(moid)
            plates_by_id[pid] = {"id": pid, "name": pname, "object_ids": oids}
            plate_instances[pid] = insts
    else:
        for m in re.finditer(r'<object\s+id="(\d+)"[^>]*>(.*?)</object>', mset, re.S):
            oid, obody = m.group(1), m.group(2)
            em = re.search(r'<metadata\s+key="extruder"\s+value="(\d+)"', obody)
            if em:
                obj_extruders[oid] = em.group(1)
            nm = re.search(r'<metadata\s+key="name"\s+value="([^"]*)"', obody)
            if nm:
                obj_names[oid] = nm.group(1).strip()
        for pm in re.finditer(r"<plate\b[^>]*>(.*?)</plate>", mset, re.S):
            pbody = pm.group(1)
            idm = re.search(r'<metadata\s+key="plater_id"\s+value="(\d+)"', pbody)
            if not idm:
                continue
            pid = int(idm.group(1))
            namem = re.search(r'<metadata\s+key="plater_name"\s+value="([^"]*)"', pbody)
            pname = namem.group(1).strip() if namem else ""
            oids = []
            seen_oids = set()
            insts = []
            for mim in re.finditer(r"<model_instance\b[^>]*>(.*?)</model_instance>", pbody, re.S):
                mibody = mim.group(1)
                om = re.search(r'<metadata\s+key="object_id"\s+value="([^"]+)"', mibody)
                if not om:
                    continue
                moid = om.group(1).strip()
                im = re.search(r'<metadata\s+key="instance_id"\s+value="(\d+)"', mibody)
                inst_id = int(im.group(1)) if im else None
                insts.append((moid, inst_id))
                if moid not in seen_oids:
                    seen_oids.add(moid)
                    oids.append(moid)
            plates_by_id[pid] = {"id": pid, "name": pname, "object_ids": oids}
            plate_instances[pid] = insts

    plates = [plates_by_id[k] for k in sorted(plates_by_id)]
    return obj_extruders, obj_names, plates, plate_instances


def _axis_shift_to_bed(
    lo: float,
    hi: float,
    src_bed_span: float,
    tgt_bed_span: float,
    eps: float = 0.5,
) -> float:
    """Compute a 1D translation bringing [lo, hi] onto [0, tgt_bed_span]."""
    if lo >= -eps and hi <= tgt_bed_span + eps:
        return 0.0
    center = 0.5 * (lo + hi)
    if src_bed_span > 1.0:
        grid_step = src_bed_span * 1.2
        k = round((center - 0.5 * src_bed_span) / grid_step)
        if k != 0:
            candidate = -float(k) * grid_step
            if (lo + candidate) >= -eps and (hi + candidate) <= tgt_bed_span + eps:
                return candidate
    return 0.5 * tgt_bed_span - center


def _preview_paint(block, face_count, selected):
    """Read the very same matches as the preview geometry. Never guess a split."""
    if b"paint_color" not in block:
        return b"", Counter()
    slots = bytearray()
    for match in _TRI_RE.finditer(block):
        tag = match[0]
        if b"paint_color" not in tag:
            slots.append(0)
        else:
            code = re.search(rb'\spaint_color\s*=\s*"([A-F0-9]{1,2})"', tag)
            slots.append(face_paint.SLOT.get(code[1].decode("ascii"), 255) if code else 255)
    if len(slots) != face_count or len(slots) != len(re.findall(rb"<(?:\w+:)?triangle\b", block)):
        # A nonstandard layout must never shift paint to another source face.
        return bytes([255]) * (len(selected) if selected is not None else face_count), Counter({255: face_count})
    return (bytes(slots[i] for i in selected) if selected is not None else bytes(slots)), Counter(slots)


def _load_3mf_scene(
    path: Path,
    *,
    target_printer: str | None = None,
    plate: int | None = None,
    max_tris_per_part: int = 4200,
    full_paint: bool = False,
) -> PreviewScene:
    from . import assemble as asm
    from . import plate_fill as pf

    np = _try_numpy()
    scene = PreviewScene(source=path)
    req_plate = _normalize_plate_arg(plate)
    retain = bool(full_paint and np is not None and req_plate is None and not target_printer)
    detail_cache = {}
    dense = []
    raw_limit, instance_limit = 6_000_000, 6_000_000
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if pf.MODEL not in names:
            scene.error = "3MF has no 3D/3dmodel.model"
            return scene
        root_bytes = zf.read(pf.MODEL)
        root_text = root_bytes.decode("utf-8", errors="replace")
        cfg = {}
        if pf.PSET in names:
            try:
                cfg = json.loads(zf.read(pf.PSET).decode("utf-8", errors="replace"))
            except ValueError:
                cfg = {}
        mset = zf.read(pf.MSET).decode("utf-8", errors="replace") if pf.MSET in names else ""

        src_bed: tuple[float, float] | None = None
        if cfg.get("printable_area"):
            sbox = pf.poly_box(cfg["printable_area"])
            if sbox:
                src_bed = (sbox[2] - sbox[0], sbox[3] - sbox[1])

        # Resolve target printer bed overlay
        active_cfg = dict(cfg)
        if target_printer == "a1":
            active_cfg = asm.a1_settings(cfg) if cfg else {"printer_model": "Bambu Lab A1", "printable_area": ["0x0", "256x0", "256x256", "0x256"]}
        elif target_printer == "h2c":
            active_cfg = asm.h2c_settings(cfg) if cfg else {"printer_model": "Bambu Lab H2C", "printable_area": ["0x0", "330x0", "330x320", "0x320"]}
        pkind = asm.detect_printer_kind(active_cfg)
        scene.printer_kind = pkind
        if active_cfg.get("printable_area"):
            box = pf.poly_box(active_cfg["printable_area"])
            if box:
                scene.bed_size = (box[2] - box[0], box[3] - box[1])
        scene.printer_label = str(active_cfg.get("printer_settings_id") or active_cfg.get("printer_model") or "")
        colours = list(active_cfg.get("filament_colour") or ["#D8DEE9"])
        # Show the saved project's actual face swatches, even on a different bed overlay.
        scene.palette = face_paint.palette(cfg.get("filament_colour"))

        # Extruder slot, object name, and plate lookup from model_settings.config
        obj_extruders, obj_names, parsed_plates, plate_instances = _parse_model_settings(mset)
        scene.plates = parsed_plates
        plates_by_id = {p["id"]: p for p in parsed_plates}
        filter_plate = req_plate if (req_plate is not None and req_plate in plates_by_id) else None
        scene.active_plate = filter_plate

        build_m = re.search(r"<build\b.*?</build>", root_text, re.S)
        items = [dict(_ATTR_RE.findall(t)) for t in re.findall(r"<item\b[^>]*>", build_m.group(0) if build_m else "")]
        if filter_plate is not None:
            # Disambiguate by instance_id only when an object_id appears on multiple plates
            oid_plate_count: dict[str, int] = {}
            for p_entry in parsed_plates:
                for oid_str in p_entry["object_ids"]:
                    oid_plate_count[oid_str] = oid_plate_count.get(oid_str, 0) + 1
            target_insts = set(plate_instances.get(filter_plate, []))
            target_oids = set(plates_by_id[filter_plate]["object_ids"])
            inst_counter: dict[str, int] = {}
            filtered_items = []
            for it in items:
                oid = it.get("objectid", "")
                if not oid:
                    continue
                inst_idx = inst_counter.get(oid, 0)
                inst_counter[oid] = inst_idx + 1
                if oid not in target_oids:
                    continue
                if oid_plate_count.get(oid, 1) > 1:
                    if (oid, inst_idx) in target_insts or (oid, None) in target_insts:
                        filtered_items.append(it)
                else:
                    filtered_items.append(it)
            items = filtered_items
        cache_bytes: dict[str, bytes] = {pf.MODEL: root_bytes}
        cache_mesh: dict[tuple[str, str], tuple] = {}

        def get_bytes(member: str) -> bytes:
            m_norm = member.lstrip("/")
            if m_norm not in cache_bytes:
                cache_bytes[m_norm] = zf.read(m_norm) if m_norm in names else b""
            return cache_bytes[m_norm]

        def collect_leaf_meshes(mpath: str, oid: str, xf: list[float], depth: int = 0):
            nonlocal raw_limit
            if depth > 12:
                return []
            m_norm = mpath.lstrip("/")
            raw = get_bytes(m_norm)
            if not raw:
                return []
            om = re.search(rb'<object\b[^>]*\bid="%s"[^>]*>.*?</object>' % oid.encode(), raw, re.S)
            if not om:
                return []
            block = om.group(0)
            comps = re.findall(rb"<component\b[^>]*>", block)
            if comps:
                out = []
                for tag in comps:
                    at = dict(_ATTR_RE.findall(tag.decode("utf-8", "replace")))
                    sub_xf = [float(v) for v in at.get("transform", pf.fmt(pf.IDENT)).split()]
                    if len(sub_xf) != 12:
                        sub_xf = list(pf.IDENT)
                    out.extend(collect_leaf_meshes(at.get("p:path", "/" + m_norm), at.get("objectid", ""), pf.compose(sub_xf, xf), depth + 1))
                return out
            key = (m_norm, oid)
            if key not in cache_mesh:
                V_raw, F_raw = _parse_3mf_block_fast(block, np)
                raw_v = len(V_raw)
                raw_f = len(F_raw)
                if raw_v > 0:
                    if np is not None:
                        rlo = V_raw.min(axis=0)
                        rhi = V_raw.max(axis=0)
                        raw_b = (float(rlo[0]), float(rhi[0]), float(rlo[1]), float(rhi[1]), float(rlo[2]), float(rhi[2]))
                    else:
                        rxs = [p[0] for p in V_raw]; rys = [p[1] for p in V_raw]; rzs = [p[2] for p in V_raw]
                        raw_b = (min(rxs), max(rxs), min(rys), max(rys), min(rzs), max(rzs))
                else:
                    raw_b = None
                Vd, Fd, selected = _cluster_preview(V_raw, F_raw, max_tris_per_part)
                res = f"{m_norm}, object {oid}"
                if retain and 0 < raw_f <= raw_limit and raw_v <= 3*raw_f:
                    slots, counts = _preview_paint(block, raw_f, None)
                    raw_limit -= raw_f
                    detail_cache[res] = (V_raw, F_raw, slots)
                    paint = (bytes(slots[i] for i in selected) if slots and selected is not None else slots, counts)
                else:
                    paint = _preview_paint(block, raw_f, selected)
                cache_mesh[key] = (Vd, Fd, raw_v, raw_f, raw_b, res, paint)
            return [(cache_mesh[key], xf)]

        all_bounds = []
        seen_raw_keys = set()
        for it in items:
            oid = it.get("objectid", "")
            if not oid:
                continue
            xf = [float(v) for v in it.get("transform", pf.fmt(pf.IDENT)).split()]
            if len(xf) != 12:
                xf = list(pf.IDENT)
            ext = obj_extruders.get(oid, "1")
            col_hex = _slot_hex(colours, ext)
            for part_idx, ((Vd, Fd, raw_v, raw_f, raw_b, res_label, paint), wxf) in enumerate(collect_leaf_meshes(pf.MODEL, oid, xf)):
                if len(Vd) == 0:
                    continue
                wxf_list = [float(v) for v in wxf]
                if scene.primary_transform is None:
                    scene.primary_transform = wxf_list
                    scene.raw_bounds = raw_b
                if res_label not in scene.resource_transforms:
                    scene.resource_transforms[res_label] = wxf_list
                raw_key = (oid, part_idx)
                if raw_key not in seen_raw_keys:
                    scene.raw_vertices += raw_v
                    scene.raw_faces += raw_f
                    seen_raw_keys.add(raw_key)
                if np is not None:
                    Vw = _apply_xf_np(Vd, wxf, np)
                    lo = Vw.min(axis=0)
                    hi = Vw.max(axis=0)
                    b = (float(lo[0]), float(hi[0]), float(lo[1]), float(hi[1]), float(lo[2]), float(hi[2]))
                else:
                    Vw = asm._transform_pts(Vd, wxf)
                    xs = [p[0] for p in Vw]; ys = [p[1] for p in Vw]; zs = [p[2] for p in Vw]
                    b = (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))
                if retain and res_label in detail_cache and raw_f <= instance_limit:
                    vertices, indices, full_slots = detail_cache[res_label]
                    full = _apply_xf_np(vertices, wxf, np)
                    b = tuple(float(v) for v in np.stack((full.min(0), full.max(0)), axis=1).ravel())
                    dense.append(PreviewPart(full, indices, b, col_hex, paint_slots=full_slots))
                    instance_limit -= raw_f
                elif retain:
                    retain = False
                    detail_cache.clear()
                    dense.clear()
                all_bounds.append(b)
                slots, counts = paint
                scene.paint_counts.update(counts)
                if slots and (len(slots) < raw_f or raw_f > max_tris_per_part):
                    scene.paint_sampled = True
                scene.parts.append(
                    PreviewPart(verts=Vw, tris=Fd, bounds=b, hex_color=col_hex,
                                name=obj_names.get(oid, ""), paint_slots=slots)
                )
        if retain and scene.paint_sampled and len(dense) == len(scene.parts):
            scene.paint_detail = dense
        if all_bounds:
            scene.bounds = (
                min(b[0] for b in all_bounds), max(b[1] for b in all_bounds),
                min(b[2] for b in all_bounds), max(b[3] for b in all_bounds),
                min(b[4] for b in all_bounds), max(b[5] for b in all_bounds),
            )
            if filter_plate is not None and scene.parts:
                tgt_bed = scene.bed_size or src_bed or (256.0, 256.0)
                ref_bed = src_bed or tgt_bed
                dx = _axis_shift_to_bed(scene.bounds[0], scene.bounds[1], ref_bed[0], tgt_bed[0])
                dy = _axis_shift_to_bed(scene.bounds[2], scene.bounds[3], ref_bed[1], tgt_bed[1])
                dz = -scene.bounds[4] if scene.bounds[4] < 0.0 else 0.0
                if dx != 0.0 or dy != 0.0 or dz != 0.0:
                    if np is not None:
                        shift_vec = np.array([dx, dy, dz], dtype=np.float32)
                        for part in scene.parts:
                            part.verts = part.verts + shift_vec
                            lo = part.verts.min(axis=0)
                            hi = part.verts.max(axis=0)
                            z_lo = 0.0 if (dz > 0.0 and -1e-4 < float(lo[2]) < 0.0) else float(lo[2])
                            part.bounds = (
                                float(lo[0]), float(hi[0]),
                                float(lo[1]), float(hi[1]),
                                z_lo, float(hi[2]),
                            )
                    else:
                        for part in scene.parts:
                            part.verts = [(v[0] + dx, v[1] + dy, v[2] + dz) for v in part.verts]
                            pb = part.bounds
                            z_lo = 0.0 if (dz > 0.0 and -1e-4 < pb[4] + dz < 0.0) else pb[4] + dz
                            part.bounds = (
                                pb[0] + dx, pb[1] + dx,
                                pb[2] + dy, pb[3] + dy,
                                z_lo, pb[5] + dz,
                            )
                    scene.bounds = (
                        min(p.bounds[0] for p in scene.parts), max(p.bounds[1] for p in scene.parts),
                        min(p.bounds[2] for p in scene.parts), max(p.bounds[3] for p in scene.parts),
                        min(p.bounds[4] for p in scene.parts), max(p.bounds[5] for p in scene.parts),
                    )
                    if scene.primary_transform is not None:
                        scene.primary_transform = list(scene.primary_transform)
                        scene.primary_transform[9] += dx
                        scene.primary_transform[10] += dy
                        scene.primary_transform[11] += dz
                    for rk, rxf in list(scene.resource_transforms.items()):
                        shifted_xf = list(rxf)
                        shifted_xf[9] += dx
                        shifted_xf[10] += dy
                        shifted_xf[11] += dz
                        scene.resource_transforms[rk] = shifted_xf
    return scene


def load_preview_scene(
    path: str | Path,
    *,
    target_printer: str | None = None,
    plate: int | None = None,
    max_tris: int = 4200,
    full_paint: bool = False,
    full_surface: bool = False,
) -> PreviewScene:
    """Load any Fettle-supported mesh/project file into a fast decimated PreviewScene."""
    p = Path(path)
    scene = PreviewScene(source=p)
    if not p.is_file():
        scene.error = f"File not found: {p.name}"
        return scene
    ext = p.suffix.lower()
    np = _try_numpy()
    try:
        if ext == ".3mf":
            return _load_3mf_scene(p, target_printer=target_printer, plate=plate,
                                   max_tris_per_part=max_tris, full_paint=full_paint)
        if ext == ".stl":
            V, F, rv, rf = _load_stl_fast(p, np)
        elif ext == ".obj":
            V, F, rv, rf = _load_obj_fast(p, np)
        elif ext in (".ply", ".glb", ".gltf"):
            import trimesh
            loaded = trimesh.load(str(p), force="mesh")
            if hasattr(loaded, "dump"):
                loaded = loaded.dump(concatenate=True)
            V = loaded.vertices if np is None else np.asarray(loaded.vertices, dtype=np.float32)
            F = loaded.faces if np is None else np.asarray(loaded.faces, dtype=np.int32)
            rv, rf = len(V), len(F)
        else:
            scene.error = f"Unsupported preview format: {ext}"
            return scene
    except Exception as exc:
        scene.error = f"Preview unavailable: {exc}"
        return scene

    Vd, Fd = decimate_preview(V, F, max_tris=max_tris)
    scene.raw_vertices = int(rv)
    scene.raw_faces = int(rf)
    if len(Vd) == 0:
        scene.error = "Mesh has no geometry"
        return scene
    if np is not None:
        # A preview cell's average can be well inside a pointed fin. Use all
        # source vertices for dimensions and registration, even while dragging.
        raw_points = np.asarray(V)
        lo = raw_points.min(axis=0).astype(float)
        hi = raw_points.max(axis=0).astype(float)
        scene.raw_bounds = (float(lo[0]), float(hi[0]), float(lo[1]), float(hi[1]), float(lo[2]), float(hi[2]))
        # Center XY around 0 and rest on z = 0 for clean turntable inspection
        center_xy = (lo[:2] + hi[:2]) * 0.5
        shift = np.array([-center_xy[0], -center_xy[1], -lo[2]], dtype=np.float32)
        scene.primary_transform = [
            1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0,
            float(shift[0]), float(shift[1]), float(shift[2]),
        ]
        Vd = Vd + shift
        lo2, hi2 = lo + shift, hi + shift
        b = (float(lo2[0]), float(hi2[0]), float(lo2[1]), float(hi2[1]), float(lo2[2]), float(hi2[2]))
    else:
        xs = [q[0] for q in V]; ys = [q[1] for q in V]; zs = [q[2] for q in V]
        scene.raw_bounds = (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))
        cx = (min(xs) + max(xs)) * 0.5; cy = (min(ys) + max(ys)) * 0.5; z0 = min(zs)
        scene.primary_transform = [
            1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0,
            float(-cx), float(-cy), float(-z0),
        ]
        Vd = [(q[0] - cx, q[1] - cy, q[2] - z0) for q in Vd]
        b = (min(xs) - cx, max(xs) - cx, min(ys) - cy, max(ys) - cy, 0.0, max(zs) - z0)
    scene.bounds = b
    scene.parts.append(PreviewPart(verts=Vd, tris=Fd, bounds=b, hex_color="#D8DEE9", name=p.name))
    if full_surface and np is not None:
        scene.paint_detail = [PreviewPart(raw_points+shift, F, b, name=p.name)]
        scene.paint_sampled = len(Fd) < len(F)
    return scene


def render_mesh_tris_3d(p: QPainter, cam, verts, tris, base_hex: str, *,
                        core_hex: str | None = None, veneer_mm: float = 0.8,
                        bounds: tuple | None = None, face_rgb=None, flat=False):
    """Vectorized NumPy solid-shaded 3D triangle collector returning depth-sorted draw tuples."""
    np = _try_numpy()
    draw_list: list[tuple[float, QPolygonF, QColor, QColor | None]] = []
    if len(verts) == 0 or len(tris) == 0:
        return draw_list

    base_c = QColor(base_hex)
    br, bg, bb = base_c.red(), base_c.green(), base_c.blue()

    if np is not None:
        V = np.asarray(verts, dtype=np.float32)
        F = np.asarray(tris, dtype=np.int32)
        if V.ndim != 2 or F.ndim != 2 or len(F) == 0:
            return draw_list
        # Vectorized projection matching Camera3D.project
        dx = V[:, 0] - cam.cx_bed
        dy = V[:, 1] - cam.cy_bed
        dz = V[:, 2] - cam.cz_bed
        rx = dx * cam.cy - dy * cam.sy
        ry = dx * cam.sy + dy * cam.cy
        sx = cam.ox + rx * cam.scale
        sy = cam.oy - (ry * cam.sp + dz * cam.cp) * cam.scale
        depth_v = ry * cam.cp - dz * cam.sp

        i0, i1, i2 = F[:, 0], F[:, 1], F[:, 2]
        # Only backface-cull translucent veneer shells so thin decimated solid shells have zero pinholes
        if core_hex and len(F) > 24:
            sx0, sy0 = sx[i0], sy[i0]
            sx1, sy1 = sx[i1], sy[i1]
            sx2, sy2 = sx[i2], sy[i2]
            area2 = (sx1 - sx0) * (sy2 - sy0) - (sy1 - sy0) * (sx2 - sx0)
            vis = area2 <= 0.0
            if int(np.sum(vis)) < max(6, len(F) // 16):
                vis = np.ones(len(F), dtype=bool)
        else:
            vis = np.ones(len(F), dtype=bool)

        if not bool(np.any(vis)):
            return draw_list
        vi0, vi1, vi2 = i0[vis], i1[vis], i2[vis]
        v0, v1, v2 = V[vi0], V[vi1], V[vi2]
        normals = np.cross(v1 - v0, v2 - v0)
        nlen = np.linalg.norm(normals, axis=1)
        nlen = np.where(nlen > 1e-9, nlen, 1.0)
        normals /= nlen[:, None]

        # Key + soft fill studio shading (oriented toward camera so thin shells never dark-speckle)
        view_vec = np.array([-cam.sy * cam.cp, -cam.cy * cam.cp, cam.sp], dtype=np.float32)
        facing = normals @ view_vec
        normals = np.where(facing[:, None] < 0.0, -normals, normals)
        key_dot = np.maximum(0.0, normals[:, 0] * -0.38 + normals[:, 1] * -0.46 + normals[:, 2] * 0.80)
        fill_dot = np.maximum(0.0, normals[:, 0] * 0.52 + normals[:, 1] * 0.42 + normals[:, 2] * 0.35)
        shade_k = np.clip(0.46 + 0.44 * key_dot + 0.16 * fill_dot, 0.36, 1.04)

        depths = (depth_v[vi0] + depth_v[vi1] + depth_v[vi2]) * (1.0 / 3.0)
        order = np.argsort(depths)[::-1]

        x0s = sx[vi0][order].tolist()
        y0s = sy[vi0][order].tolist()
        x1s = sx[vi1][order].tolist()
        y1s = sy[vi1][order].tolist()
        x2s = sx[vi2][order].tolist()
        y2s = sy[vi2][order].tolist()
        ds = depths[order].tolist()
        ks = shade_k[order].tolist()
        ordered_rgb = None
        if face_rgb is not None:
            ordered_rgb = np.asarray(face_rgb, dtype=np.uint8)[vis][order].tolist()

        has_core = False
        if core_hex and bounds is not None:
            bx0, bx1, by0, by1, bz0, bz1 = bounds
            bdx, bdy, bdz = max(1e-3, bx1 - bx0), max(1e-3, by1 - by0), max(1e-3, bz1 - bz0)
            has_core = min(bdx, bdy) >= max(3.2, veneer_mm * 3.5)

        if has_core:
            cx, cy, cz = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5, (bz0 + bz1) * 0.5
            scx = max(0.25, (bdx - 2.0 * veneer_mm) / bdx)
            scy = max(0.25, (bdy - 2.0 * veneer_mm) / bdy)
            scz = max(0.30, (bdz - 2.0 * min(veneer_mm, bdz * 0.28)) / bdz)
            Vc = np.empty_like(V)
            Vc[:, 0] = cx + (V[:, 0] - cx) * scx
            Vc[:, 1] = cy + (V[:, 1] - cy) * scy
            Vc[:, 2] = cz + (V[:, 2] - cz) * scz
            cdx, cdy, cdz = Vc[:, 0] - cam.cx_bed, Vc[:, 1] - cam.cy_bed, Vc[:, 2] - cam.cz_bed
            crx = cdx * cam.cy - cdy * cam.sy
            cry = cdx * cam.sy + cdy * cam.cy
            csx = cam.ox + crx * cam.scale
            csy = cam.oy - (cry * cam.sp + cdz * cam.cp) * cam.scale
            cx0s, cy0s = csx[vi0][order].tolist(), csy[vi0][order].tolist()
            cx1s, cy1s = csx[vi1][order].tolist(), csy[vi1][order].tolist()
            cx2s, cy2s = csx[vi2][order].tolist(), csy[vi2][order].tolist()
            cc = QColor("#1b1f26" if core_hex in ("#000000", "#161616") else core_hex)
            cr, cg, cb = cc.red(), cc.green(), cc.blue()
            edge_base = QColor(base_hex)
            for idx_t in range(len(ds)):
                k = ks[idx_t]
                d = ds[idx_t]
                c_poly = QPolygonF([QPointF(cx0s[idx_t], cy0s[idx_t]), QPointF(cx1s[idx_t], cy1s[idx_t]), QPointF(cx2s[idx_t], cy2s[idx_t])])
                c_col = QColor(min(255, int(cr * k)), min(255, int(cg * k)), min(255, int(cb * k)), 255)
                draw_list.append((d + 0.25, c_poly, c_col, None))
                v_poly = QPolygonF([QPointF(x0s[idx_t], y0s[idx_t]), QPointF(x1s[idx_t], y1s[idx_t]), QPointF(x2s[idx_t], y2s[idx_t])])
                v_col = QColor(min(255, int(br * k)), min(255, int(bg * k)), min(255, int(bb * k)), 125)
                draw_list.append((d - 0.25, v_poly, v_col, edge_base))
        else:
            for idx_t in range(len(ds)):
                if ordered_rgb is not None:
                    br, bg, bb = ordered_rgb[idx_t]
                k = 1.0 if flat else ks[idx_t]
                poly = QPolygonF([QPointF(x0s[idx_t], y0s[idx_t]), QPointF(x1s[idx_t], y1s[idx_t]), QPointF(x2s[idx_t], y2s[idx_t])])
                col = QColor(min(255, int(br * k)), min(255, int(bg * k)), min(255, int(bb * k)), 255)
                draw_list.append((ds[idx_t], poly, col, None))
        return draw_list

    # Pure-Python fallback when NumPy is absent
    proj = [cam.project(vx, vy, vz) for vx, vy, vz in verts]
    step = max(1, len(tris) // 1800)
    for i, (i0, i1, i2) in enumerate(tris[::step]):
        if face_rgb is not None:
            br, bg, bb = face_rgb[i * step]
        v0, v1, v2 = verts[i0], verts[i1], verts[i2]
        ux, uy, uz = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
        vx, vy, vz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        norm = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        k = 0.45 + 0.55 * abs((nx * -0.45 + ny * -0.52 + nz * 0.72) / norm)
        if flat:
            k = 1.0
        p0, p1, p2 = proj[i0], proj[i1], proj[i2]
        if len(tris) > 24 and ((p1[0] - p0[0]) * (p2[1] - p0[1]) - (p1[1] - p0[1]) * (p2[0] - p0[0])) > 0:
            continue
        poly = QPolygonF([QPointF(p0[0], p0[1]), QPointF(p1[0], p1[1]), QPointF(p2[0], p2[1])])
        col = QColor(min(255, int(br * k)), min(255, int(bg * k)), min(255, int(bb * k)), 255)
        draw_list.append(((p0[2] + p1[2] + p2[2]) / 3.0, poly, col, None))
    return draw_list


class _PreviewLoadWorker(QThread):
    loaded = pyqtSignal(int, object)

    def __init__(
        self,
        gen: int,
        path: Path,
        target_printer: str | None = None,
        plate: int | None = None,
    ):
        super().__init__()
        self._gen = gen
        self._path = path
        self._target_printer = target_printer
        self._plate = plate

    def run(self):
        scene = load_preview_scene(self._path, target_printer=self._target_printer, plate=self._plate)
        self.loaded.emit(self._gen, scene)


def _face_rgb(part, palette, mode):
    if mode == "clay":
        return None
    if not part.paint_slots and not isinstance(mode, int):
        return None
    table = {0: QColor(part.hex_color).getRgb()[:3], 255: (255, 81, 173)}
    for slot in range(1, 17):
        color = face_paint.swatch(palette, slot)
        table[slot] = QColor(color[:7]).getRgb()[:3] if color else table[255]
    dim = (61, 68, 78)
    return [dim if isinstance(mode, int) and mode != slot else table[slot]
            for slot in (part.paint_slots or bytes(len(part.tris)))]


class _PreviewCanvas(QWidget):
    """Interactive 3D / 2.5D / 2D viewport for standalone meshes and Bambu plate projects."""
    paint_mode = "shaded"
    paint_picked = pyqtSignal(int)
    _paint_hits = None
    _pick_at = None

    def __init__(self, *, plate_mode: bool = False, parent=None):
        super().__init__(parent)
        self._plate_mode = plate_mode
        self._scene: PreviewScene | None = None
        self._loading_text: str = ""
        self._status_badge: tuple[str, str] | None = None  # (text, hex_color)
        self._defect_markers: list[dict] = []
        self._defect_markers_model_space: bool = False
        self._view_mode = "3d"
        self._yaw = -34.0
        self._pitch = 26.0
        self._zoom = 1.0
        self._drag_pos = None
        self.review_paint = False
        self._detail = None
        self._override_bed: tuple[float, float] | None = None
        self._override_printer_kind: str | None = None
        self._override_printer_badge: str = ""
        self.setMinimumHeight(210)
        self.setAccessibleName("Mesh and build plate preview canvas")

    def set_view_mode(self, mode: str):
        if mode in ("3d", "2.5d", "2d"):
            if mode != "3d" and self._detail:
                self._detail.clear()
            self._view_mode = mode
            self.update()

    def reset_camera(self):
        self._yaw = -34.0
        self._pitch = 26.0
        self._zoom = 1.0
        self.update()

    def camera_state(self) -> tuple[float, float, float]:
        return (self._yaw, self._pitch, self._zoom)

    def set_camera_state(self, yaw: float, pitch: float, zoom: float) -> None:
        self._yaw = float(yaw)
        self._pitch = self._pitch_limit(float(pitch))
        self._zoom = max(0.45, min(3.5, float(zoom)))
        self.update()

    def _pitch_limit(self, angle):
        return max(-90., min(90., angle)) if self.review_paint else max(6., min(84., angle))

    def set_loading(self, text: str):
        self._loading_text = text
        self.update()

    def set_scene(self, scene: PreviewScene | None):
        self._paint_hits = None
        if self._detail:
            self._detail.clear()
        self._scene = scene
        self._loading_text = ""
        self.update()

    def set_status_badge(self, text: str | None, color: str = ACCENT):
        self._status_badge = (text, color) if text else None
        self.update()

    def set_defect_markers(self, markers: list[dict] | None, *, model_space: bool = False) -> None:
        self._defect_markers = _sanitize_marker_list(markers)
        self._defect_markers_model_space = bool(model_space) if self._defect_markers else False
        self.update()

    def clear(self) -> None:
        self._scene = None
        self._paint_hits = None
        if self._detail:
            self._detail.clear()
        self._loading_text = ""
        self._status_badge = None
        self._defect_markers = []
        self._defect_markers_model_space = False
        self.update()

    def _resolved_markers(self, scene: PreviewScene | None = None) -> list[dict]:
        if not self._defect_markers:
            return []
        target_scene = self._scene if scene is None else scene
        return _resolve_defect_markers(
            self._defect_markers,
            target_scene,
            model_space=self._defect_markers_model_space,
        )

    def set_printer_override(self, bed_size: tuple[float, float] | None, kind: str | None, badge: str = ""):
        self._override_bed = bed_size
        self._override_printer_kind = kind
        self._override_printer_badge = badge
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._view_mode in ("3d", "2.5d"):
            self._drag_pos = event.position()
            self._pick_at = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and self._view_mode in ("3d", "2.5d"):
            pos = event.position()
            if self._pick_at is not None and (pos - self._pick_at).manhattanLength() > 3:
                self._pick_at = None
            dx, dy = pos.x() - self._drag_pos.x(), pos.y() - self._drag_pos.y()
            self._drag_pos = pos
            self._yaw = (self._yaw + dx * 0.45) % 360.0
            self._pitch = self._pitch_limit(self._pitch + dy * 0.35)
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_pos is not None:
            self._drag_pos = None
            self.unsetCursor()
            if (self._pick_at is not None and self._view_mode == "3d" and self._paint_hits is not None
                    and (event.position()-self._pick_at).manhattanLength() <= 3):
                hits = self._paint_hits
                x, y = int(event.position().x()), int(event.position().y())
                if 0 <= x < hits.shape[1] and 0 <= y < hits.shape[0]:
                    slot = int(hits[y, x])
                    if 1 <= slot <= 16:
                        self.paint_picked.emit(slot)
            self._pick_at = None
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self._view_mode in ("3d", "2.5d"):
            self.reset_camera()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        if self._view_mode in ("3d", "2.5d"):
            delta = event.angleDelta().y()
            factor = 1.12 if delta > 0 else (0.89 if delta < 0 else 1.0)
            self._zoom = max(0.45, min(3.5, self._zoom * factor))
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    def _effective_bed(self) -> tuple[float, float] | None:
        if self._override_bed is not None:
            return self._override_bed
        if self._scene is not None and self._scene.bed_size is not None:
            return self._scene.bed_size
        return None

    def _effective_kind(self) -> str:
        if self._override_printer_kind is not None:
            return self._override_printer_kind
        return self._scene.printer_kind if self._scene else "other"

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        # Checkerboard stage backdrop
        p.fillRect(self.rect(), QColor(STAGE_BG))
        cell = 18
        chk = QColor(STAGE_CHECK)
        for y in range(0, self.height(), cell):
            for x in range(0, self.width(), cell):
                if (x // cell + y // cell) % 2:
                    p.fillRect(x, y, cell, cell, chk)

        if self._loading_text:
            self._paint_hits = None
            p.setPen(QColor(ACCENT))
            p.setFont(QFont(".AppleSystemUIFont", 12))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._loading_text)
            return

        scene = self._scene
        if scene is None or not scene.parts:
            msg = scene.error if (scene and scene.error) else (
                "Choose or drop a .3mf project to preview its geometry and build plate"
                if self._plate_mode
                else "Select or drop a mesh file (.3mf, .stl, .obj, .ply, .glb) to preview"
            )
            p.setPen(QColor(TEXT_MUTED))
            p.setFont(QFont(".AppleSystemUIFont", 12))
            p.drawText(self.rect().adjusted(20, 12, -20, -12),
                       Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, msg)
            return

        bed = self._effective_bed() if self._plate_mode else None
        b = scene.bounds
        sw, sd, sh = scene.size_mm
        if bed is not None:
            bed_w, bed_d = bed
            cx, cy, cz = bed_w * 0.5, bed_d * 0.5, min(max(sh, 24.0), 100.0) * 0.25
            span = max(bed_w, bed_d, 180.0) * 1.15
        else:
            cx, cy, cz = (b[0] + b[1]) * 0.5, (b[2] + b[3]) * 0.5, (b[4] + b[5]) * 0.5
            span = max(sw, sd, sh, 10.0) * 1.48

        if self._view_mode == "2d":
            self._paint_2d(p, scene, bed)
        elif self._view_mode == "2.5d":
            cam = self._make_cam(cx, cy, cz, span, self._yaw * 0.35 - 12.0, 52.0)
            self._paint_ground(p, cam, scene, bed)
            self._paint_25d_parts(p, cam, scene)
            self._paint_defect_markers_3d(p, cam, scene, drop_stem=True)
        else:
            cam = self._make_cam(cx, cy, cz, span, self._yaw, self._pitch)
            self._paint_ground(p, cam, scene, bed)
            surface = None
            if self._drag_pos is None:
                self._paint_hits = None
                if scene.paint_detail:
                    if self._detail is None:
                        from .paint_detail import PaintDetail
                        self._detail = PaintDetail(self)
                    surface = self._detail.request(scene, cam, self.width(), self.height(),
                                                   self.paint_mode, _face_rgb, _try_numpy())
                elif scene.paint_counts:
                    from .paint_surface import render
                    surface = render(scene, cam, self.width(), self.height(), self.paint_mode, _face_rgb, _try_numpy())
            if surface is not None:
                image, self._paint_hits = surface
                layer = QImage(image.data, self.width(), self.height(), image.strides[0], QImage.Format.Format_RGBA8888)
                p.drawImage(0, 0, layer)
            else:
                draw_list = []
                for part in scene.parts:
                    draw_list.extend(render_mesh_tris_3d(
                        p, cam, part.verts, part.tris,
                        "#CFD6DC" if self.paint_mode == "clay" else part.hex_color,
                        bounds=part.bounds, face_rgb=_face_rgb(part, scene.palette, self.paint_mode),
                        flat=self.paint_mode == "flat" or isinstance(self.paint_mode, int)))
                draw_list.sort(key=lambda t: t[0], reverse=True)
                for _depth, poly, fill_col, _edge in draw_list:
                    p.setPen(QPen(fill_col, 0.35))
                    p.setBrush(fill_col)
                    p.drawPolygon(poly)
                p.setBrush(Qt.BrushStyle.NoBrush)
            self._paint_defect_markers_3d(p, cam, scene, drop_stem=False)

        self._paint_hud(p, scene, bed)

    def _make_cam(self, cx: float, cy: float, cz: float, span: float, yaw_deg: float, pitch_deg: float):
        from .stage_3d import Camera3D
        cam = Camera3D(self.width(), self.height(), 100.0, 100.0, 40.0, yaw_deg, pitch_deg, self._zoom)
        cam.cx_bed = cx
        cam.cy_bed = cy
        cam.cz_bed = cz
        avail = min(max(140.0, self.width() - 56.0), max(120.0, self.height() - 72.0))
        cam.scale = (avail / max(1e-3, span)) * max(0.35, min(3.5, self._zoom))
        cam.ox = self.width() * 0.5
        cam.oy = self.height() * 0.54
        return cam

    def _paint_ground(self, p: QPainter, cam, scene: PreviewScene, bed: tuple[float, float] | None):
        if bed is not None:
            bed_w, bed_d = bed
            x0, x1, y0, y1, z0 = 0.0, bed_w, 0.0, bed_d, 0.0
            top = QPolygonF([cam.pt(x0, y0, z0), cam.pt(x1, y0, z0), cam.pt(x1, y1, z0), cam.pt(x0, y1, z0)])
            p.setPen(QPen(QColor(PLATE_BORDER), 1.4))
            p.setBrush(QColor(PLATE_BG))
            p.drawPolygon(top)
            for step, col in ((20, GRID_MINOR), (50, GRID_MAJOR)):
                p.setPen(QPen(QColor(col), 0.9))
                x_mm = step
                while x_mm < bed_w:
                    p.drawLine(cam.pt(x_mm, 0, z0), cam.pt(x_mm, bed_d, z0))
                    x_mm += step
                y_mm = step
                while y_mm < bed_d:
                    p.drawLine(cam.pt(0, y_mm, z0), cam.pt(bed_w, y_mm, z0))
                    y_mm += step
            if self._effective_kind() == "h2c" and bed_w >= 325.0:
                lz = QPolygonF([cam.pt(0, 0, 0.1), cam.pt(25, 0, 0.1), cam.pt(25, bed_d, 0.1), cam.pt(0, bed_d, 0.1)])
                p.setPen(QPen(QColor(BAD_HEX), 1.0, Qt.PenStyle.DashLine))
                p.setBrush(QColor(224, 108, 117, 34))
                p.drawPolygon(lz)
            p.setBrush(Qt.BrushStyle.NoBrush)
            return

        # Standalone turntable floor beneath the inspected mesh
        b = scene.bounds
        pad = max(b[1] - b[0], b[3] - b[2], 12.0) * 0.28
        x0, x1, y0, y1, z0 = b[0] - pad, b[1] + pad, b[2] - pad, b[3] + pad, b[4]
        floor = QPolygonF([cam.pt(x0, y0, z0), cam.pt(x1, y0, z0), cam.pt(x1, y1, z0), cam.pt(x0, y1, z0)])
        p.setPen(QPen(QColor("#3c4048"), 1.0))
        p.setBrush(QColor(24, 26, 31, 175))
        p.drawPolygon(floor)
        p.setPen(QPen(QColor(GRID_MAJOR), 0.8))
        for k in range(1, 6):
            frac = k / 6.0
            gx = x0 + (x1 - x0) * frac
            gy = y0 + (y1 - y0) * frac
            p.drawLine(cam.pt(gx, y0, z0), cam.pt(gx, y1, z0))
            p.drawLine(cam.pt(x0, gy, z0), cam.pt(x1, gy, z0))
        p.setBrush(Qt.BrushStyle.NoBrush)

    def _paint_25d_parts(self, p: QPainter, cam, scene: PreviewScene):
        for part in scene.parts:
            if part.slices_25d is None:
                part.slices_25d = compute_25d_slices(part.verts, part.tris, n_layers=14)
            col = QColor(part.hex_color)
            if part.slices_25d:
                total = len(part.slices_25d)
                for idx, (zk, segs) in enumerate(part.slices_25d):
                    alpha = 140 + int(115 * (idx + 1) / max(1, total))
                    c = QColor(col.lighter(115) if idx == total - 1 else col)
                    c.setAlpha(alpha)
                    p.setPen(QPen(c, 1.5 if idx == total - 1 else 1.15))
                    for seg in segs.tolist():
                        p.drawLine(cam.pt(seg[0][0], seg[0][1], zk), cam.pt(seg[1][0], seg[1][1], zk))
            else:
                x0, x1, y0, y1, z0, z1 = part.bounds
                for k in range(6):
                    zk = z0 + (z1 - z0) * (k / 5.0)
                    poly = QPolygonF([cam.pt(x0, y0, zk), cam.pt(x1, y0, zk), cam.pt(x1, y1, zk), cam.pt(x0, y1, zk)])
                    p.setPen(QPen(col, 1.1))
                    p.drawPolygon(poly)

    def _paint_2d(self, p: QPainter, scene: PreviewScene, bed: tuple[float, float] | None):
        margin_l, margin_t, margin_r, margin_b = 44.0, 44.0, 24.0, 38.0
        avail_w = max(80.0, self.width() - margin_l - margin_r)
        avail_h = max(80.0, self.height() - margin_t - margin_b)
        if bed is not None:
            x0, y0, x1, y1 = 0.0, 0.0, bed[0], bed[1]
        else:
            b = scene.bounds
            pad = max(b[1] - b[0], b[3] - b[2], 10.0) * 0.14
            x0, y0, x1, y1 = b[0] - pad, b[2] - pad, b[1] + pad, b[3] + pad
        span_x, span_y = max(1e-3, x1 - x0), max(1e-3, y1 - y0)
        scale = min(avail_w / span_x, avail_h / span_y)
        pw, ph = span_x * scale, span_y * scale
        ox = margin_l + (avail_w - pw) * 0.5
        oy = margin_t + (avail_h - ph) * 0.5

        def to_sc(bx: float, by: float) -> QPointF:
            return QPointF(ox + (bx - x0) * scale, oy + (y1 - by) * scale)

        plate_rect = QRectF(ox, oy, pw, ph)
        p.fillRect(plate_rect, QColor(PLATE_BG))
        if bed is not None:
            for step, col in ((25, GRID_MINOR), (50, GRID_MAJOR)):
                p.setPen(QPen(QColor(col), 0.9))
                xm = step
                while xm < bed[0]:
                    p.drawLine(to_sc(xm, 0.0), to_sc(xm, bed[1]))
                    xm += step
                ym = step
                while ym < bed[1]:
                    p.drawLine(to_sc(0.0, ym), to_sc(bed[0], ym))
                    ym += step
        p.setPen(QPen(QColor(PLATE_BORDER), 1.3))
        p.drawRect(plate_rect)
        if bed is not None and self._effective_kind() == "h2c" and bed[0] >= 325.0:
            tl, br = to_sc(0.0, bed[1]), to_sc(25.0, 0.0)
            p.fillRect(QRectF(tl, br).normalized(), QColor(224, 108, 117, 36))

        for part in scene.parts:
            if part.hull_2d is None:
                part.hull_2d = compute_2d_outline(part.verts)
            col = QColor(part.hex_color)
            fill = QColor(col)
            fill.setAlpha(185)
            p.setBrush(fill)
            p.setPen(QPen(QColor(ACCENT), 1.2))
            if part.hull_2d and len(part.hull_2d) >= 3:
                p.drawPolygon(QPolygonF([to_sc(hx, hy) for hx, hy in part.hull_2d]))
            else:
                pb = part.bounds
                p.drawRect(QRectF(to_sc(pb[0], pb[3]), to_sc(pb[1], pb[2])).normalized())
        p.setBrush(Qt.BrushStyle.NoBrush)
        self._paint_defect_markers_2d(p, scene, to_sc)

    def _paint_defect_pin(self, p: QPainter, sx: float, sy: float, *, fixed: bool):
        pin_col = QColor(GOOD_HEX if fixed else BAD_HEX)
        halo_col = QColor(16, 18, 22, 220)
        fill_col = QColor(pin_col)
        fill_col.setAlpha(52)
        center = QPointF(sx, sy)
        ring_r = 7.0
        tick_in = 4.5
        tick_out = 10.5

        p.save()
        # Dark outer contrast halo for crisp legibility over bright filaments
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(halo_col, 3.0))
        p.drawEllipse(center, ring_r, ring_r)
        for dx0, dy0, dx1, dy1 in (
            (-tick_out, 0.0, -tick_in, 0.0),
            (tick_in, 0.0, tick_out, 0.0),
            (0.0, -tick_out, 0.0, -tick_in),
            (0.0, tick_in, 0.0, tick_out),
        ):
            p.drawLine(QPointF(sx + dx0, sy + dy0), QPointF(sx + dx1, sy + dy1))

        # Colored crosshair ring + soft fill
        p.setBrush(fill_col)
        p.setPen(QPen(pin_col, 1.6))
        p.drawEllipse(center, ring_r, ring_r)
        for dx0, dy0, dx1, dy1 in (
            (-tick_out, 0.0, -tick_in, 0.0),
            (tick_in, 0.0, tick_out, 0.0),
            (0.0, -tick_out, 0.0, -tick_in),
            (0.0, tick_in, 0.0, tick_out),
        ):
            p.drawLine(QPointF(sx + dx0, sy + dy0), QPointF(sx + dx1, sy + dy1))

        # Solid center pin dot with bright core
        p.setBrush(pin_col)
        p.setPen(QPen(halo_col, 1.0))
        p.drawEllipse(center, 3.2, 3.2)
        p.setBrush(QColor("#f6fff4" if fixed else "#fff5f5"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(center, 1.15, 1.15)
        p.restore()

    def _paint_defect_markers_3d(self, p: QPainter, cam, scene: PreviewScene, *, drop_stem: bool = False):
        resolved = self._resolved_markers(scene)
        if not resolved:
            return
        projected = []
        for m in resolved:
            sx, sy, depth = cam.project(m["x"], m["y"], m["z"])
            projected.append((depth, sx, sy, m))
        projected.sort(key=lambda item: item[0], reverse=True)
        z_floor = scene.bounds[4] if scene.parts else 0.0
        for _depth, sx, sy, m in projected:
            if drop_stem and abs(m["z"] - z_floor) > 0.2:
                stem_col = QColor(GOOD_HEX if m["fixed"] else BAD_HEX)
                stem_col.setAlpha(130)
                p.save()
                p.setPen(QPen(stem_col, 1.1, Qt.PenStyle.DashLine))
                p.drawLine(cam.pt(m["x"], m["y"], z_floor), QPointF(sx, sy))
                p.restore()
            self._paint_defect_pin(p, sx, sy, fixed=m["fixed"])

    def _paint_defect_markers_2d(self, p: QPainter, scene: PreviewScene, to_sc):
        resolved = self._resolved_markers(scene)
        if not resolved:
            return
        for m in resolved:
            pt = to_sc(m["x"], m["y"])
            self._paint_defect_pin(p, pt.x(), pt.y(), fixed=m["fixed"])

    def _paint_hud(self, p: QPainter, scene: PreviewScene, bed: tuple[float, float] | None):
        sw, sd, sh = scene.size_mm
        plate_prefix = f"Plate {scene.active_plate} · " if scene.active_plate is not None else ""
        dims = f"{plate_prefix}{sw:.1f} × {sd:.1f} × {sh:.1f} mm · {scene.raw_faces:,} tris"
        if (self.review_paint or scene.paint_detail) and self._view_mode == "3d":
            if self._drag_pos is not None:
                dims += " · Orbiting"
            elif self._detail and self._detail.state:
                dims += " · " + self._detail.state
            elif scene.paint_sampled or self._paint_hits is None:
                dims += " · Simplified view"
            else:
                dims += " · All faces"
        p.save()
        font = QFont(".AppleSystemUIFont", 9, QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        p.setFont(font)

        # Top-left dimension & mesh count badge
        bw = fm.horizontalAdvance(dims) + 18.0
        r_left = QRectF(10, 8, bw, 20)
        p.setBrush(QColor(24, 26, 31, 215))
        p.setPen(QPen(QColor("#464a51"), 1.0))
        p.drawRoundedRect(r_left, 4.0, 4.0)
        p.setPen(QColor(TEXT_MAIN))
        p.drawText(r_left, Qt.AlignmentFlag.AlignCenter, dims)

        # Optional status badge next to dims
        if self._status_badge:
            st_txt, st_col = self._status_badge
            sw_b = fm.horizontalAdvance(st_txt) + 16.0
            r_st = QRectF(r_left.right() + 6, 8, sw_b, 20)
            p.setBrush(QColor(24, 26, 31, 225))
            p.setPen(QPen(QColor(st_col), 1.1))
            p.drawRoundedRect(r_st, 4.0, 4.0)
            p.setPen(QColor(st_col))
            p.drawText(r_st, Qt.AlignmentFlag.AlignCenter, st_txt)

        # Top-right printer badge (in plate mode)
        right_txt = self._override_printer_badge or (
            f"{scene.printer_label} ({int(bed[0])}×{int(bed[1])})" if (bed and scene.printer_label)
            else (f"{int(bed[0])} × {int(bed[1])} mm plate" if bed else "")
        )
        if right_txt:
            rw = fm.horizontalAdvance(right_txt) + 18.0
            r_right = QRectF(max(10.0, self.width() - rw - 10.0), 8, rw, 20)
            p.setBrush(QColor(17, 20, 23, 224))
            p.setPen(QPen(QColor(theme.BORDER_HAIRLINE), 1.0))
            p.drawRoundedRect(r_right, 4.0, 4.0)
            p.setPen(QColor(theme.ACCENT_HI))
            p.drawText(r_right, Qt.AlignmentFlag.AlignCenter, right_txt)

        # Bottom-right view hint
        hint = (
            "3D Preview · Drag to orbit · Scroll to zoom · Double-click to reset"
            if self._view_mode == "3d"
            else ("2.5D Slice Contours · Drag to orbit · Scroll to zoom"
                  if self._view_mode == "2.5d"
                  else "2D Top-Down Footprint")
        )
        hw = fm.horizontalAdvance(hint) + 18.0
        r_hint = QRectF(max(10.0, self.width() - hw - 10.0), self.height() - 26, hw, 20)
        p.setBrush(QColor(17, 20, 23, 220))
        p.setPen(QPen(QColor(theme.BORDER_HAIRLINE), 1.0))
        p.drawRoundedRect(r_hint, 4.0, 4.0)
        p.setPen(QColor(TEXT_MUTED))
        p.drawText(r_hint, Qt.AlignmentFlag.AlignCenter, hint)

        # Bottom-left defect/fixed marker count pill when non-empty
        if self._defect_markers:
            active_n = sum(1 for m in self._defect_markers if not str(m.get("kind") or "").startswith("fixed_"))
            fixed_n = len(self._defect_markers) - active_n
            if active_n and fixed_n:
                d_txt = f"● {active_n} defect{'s' if active_n != 1 else ''} · {fixed_n} fixed"
                d_col = BAD_HEX
            elif active_n:
                d_txt = f"● {active_n} defect{'s' if active_n != 1 else ''}"
                d_col = BAD_HEX
            else:
                d_txt = f"● {fixed_n} fixed"
                d_col = GOOD_HEX
            dw = fm.horizontalAdvance(d_txt) + 16.0
            dy = self.height() - 26
            if 10.0 + dw + 6.0 > r_hint.left():
                dy = self.height() - 50
            r_def = QRectF(10.0, dy, dw, 20.0)
            p.setBrush(QColor(24, 26, 31, 228))
            p.setPen(QPen(QColor(d_col), 1.1))
            p.drawRoundedRect(r_def, 4.0, 4.0)
            p.setPen(QColor(d_col))
            p.drawText(r_def, Qt.AlignmentFlag.AlignCenter, d_txt)
        p.restore()


class MeshPreviewWidget(QWidget):
    """Compact Maker Suite preview panel with 3D / 2.5D / 2D toggles and async mesh loading."""

    view_mode_changed = pyqtSignal(str)
    paint_mode_changed = pyqtSignal(object)

    def __init__(self, *, title: str = "Mesh preview", plate_mode: bool = False, parent=None):
        super().__init__(parent)
        self._plate_mode = plate_mode
        self._gen = 0
        self._workers: set[_PreviewLoadWorker] = set()
        self._preserve_camera_for_gen: dict[int, bool] = {}
        self._active_path: Path | None = None
        self._active_target_printer: str | None = None
        self._active_plate: int | None = None
        self._view_mode = "3d"

        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._title_lbl = QLabel(title, objectName="section")
        hdr.addWidget(self._title_lbl)
        self._file_lbl = QLabel("", objectName="muted")
        self._file_lbl.setTextFormat(Qt.TextFormat.PlainText)
        hdr.addWidget(self._file_lbl, 1)

        self._view_btns: dict[str, QPushButton] = {}
        for key, text, tip in (
            ("3d", "3D", "Interactive 3D solid preview"),
            ("2.5d", "2.5D", "Horizontal 2.5D cross-section slice stack"),
            ("2d", "2D", "Top-down 2D footprint"),
        ):
            btn = QPushButton(text)
            btn.setToolTip(tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=key: self.set_view_mode(k))
            self._view_btns[key] = btn
            hdr.addWidget(btn)
        col.addLayout(hdr)

        self.canvas = _PreviewCanvas(plate_mode=plate_mode, parent=self)
        col.addWidget(self.canvas, 1)
        self._paint_row = QWidget(self)
        row = QHBoxLayout(self._paint_row)
        row.setContentsMargins(0, 0, 0, 0)
        self._paint_choice = QComboBox()
        self._paint_choice.setAccessibleName("3D face paint")
        self._paint_choice.setToolTip("Click a painted face or select its slot. Click it again to restore all colors. Counts include each displayed copy.")
        row.addWidget(self._paint_choice)
        self._paint_info = QLabel("", objectName="muted")
        self._paint_info.setWordWrap(True)
        row.addWidget(self._paint_info, 1)
        col.addWidget(self._paint_row)
        self._paint_row.hide()
        self._paint_choice.currentIndexChanged.connect(self._paint_selection)
        self.canvas.paint_picked.connect(self._pick_slot)
        self._sync_buttons()

    def _pick_slot(self, slot):
        menu = self._paint_choice
        index = menu.findData(slot)
        if index >= 0:
            menu.setCurrentIndex(index if index != menu.currentIndex() else 0)

    def _paint_selection(self):
        self.canvas.paint_mode = self._paint_choice.currentData() or "shaded"
        self.canvas.update()
        self.paint_mode_changed.emit(self.canvas.paint_mode)

    def toggle_slot(self, slot):
        self.set_view_mode("3d")
        self._pick_slot(slot)

    def _paint_controls(self, scene, preserve=False):
        previous = self.canvas.paint_mode if preserve else "shaded"
        menu = self._paint_choice
        menu.blockSignals(True)
        menu.clear()
        self.canvas.paint_mode = "shaded"
        self._paint_row.hide()
        if scene and not scene.error and scene.paint_counts:
            counts = scene.paint_counts
            menu.addItem("Face colors", "shaded")
            menu.addItem("Flat colors", "flat")
            menu.addItem("Clay", "clay")
            known, unknown = 0, counts[255]
            for slot in sorted(k for k in counts if 1 <= k <= 16):
                color = face_paint.swatch(scene.palette, slot)
                if not color:
                    unknown += counts[slot]
                    continue
                known += counts[slot]
                chip = QPixmap(14, 14)
                chip.fill(QColor(color[:7]))
                menu.addItem(QIcon(chip), f"{slot}  {color}  ·  {counts[slot]:,} faces", slot)
            notes = [f"{known:,} painted faces"]
            if unknown:
                notes.append(f"{unknown:,} unresolved in pink")
            if scene.paint_detail:
                notes.append("simplified while rotating")
            elif scene.paint_sampled:
                notes.append("simplified view")
            self._paint_info.setText("  ·  ".join(notes))
            self._paint_info.setToolTip("Saved whole-face paint. Split selectors and missing swatches are unresolved. "
                                        "The view may omit small details. Check the saved project in Studio.")
            menu.setCurrentIndex(max(0, menu.findData(previous)))
            self._paint_row.setVisible(self._view_mode == "3d")
        menu.blockSignals(False)
        self._paint_selection()

    def _sync_buttons(self):
        for key, btn in self._view_btns.items():
            cls = "segOn" if key == self._view_mode else "seg"
            if btn.property("class") != cls:
                btn.setProperty("class", cls)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def set_view_mode(self, mode: str):
        if mode in ("3d", "2.5d", "2d"):
            changed = mode != self._view_mode
            self._view_mode = mode
            self.canvas.set_view_mode(mode)
            self._paint_row.setVisible(mode == "3d" and self._paint_choice.count() > 0)
            self._sync_buttons()
            if changed:
                self.view_mode_changed.emit(mode)

    def set_status_badge(self, text: str | None, color: str = ACCENT):
        self.canvas.set_status_badge(text, color)

    def set_defect_markers(self, markers: list[dict] | None, *, model_space: bool = False) -> None:
        self.canvas.set_defect_markers(markers, model_space=model_space)

    def set_printer_override(self, bed_size: tuple[float, float] | None, kind: str | None, badge: str = ""):
        self.canvas.set_printer_override(bed_size, kind, badge)

    def clear(self):
        self._gen += 1
        self._preserve_camera_for_gen.clear()
        self._active_path = None
        self._active_target_printer = None
        self._active_plate = None
        self._file_lbl.setText("")
        self._paint_controls(None)
        self.canvas.clear()

    def display_scene(self, scene, *, preserve_camera=False):
        """Show one checked snapshot without a second asynchronous disk load."""
        self._gen += 1
        self._active_path = scene.source
        self._active_target_printer = None
        self._active_plate = scene.active_plate
        self._file_lbl.setText(scene.source.name)
        self.canvas.set_scene(scene)
        self._paint_controls(scene, preserve_camera)
        if not preserve_camera:
            self.canvas.reset_camera()

    def set_plate_filter(
        self,
        plate: int | None,
        *,
        preserve_camera: bool = False,
        sync: bool = False,
    ):
        norm_plate = _normalize_plate_arg(plate)
        self._active_plate = norm_plate
        if self._active_path is not None:
            self.load_file(
                self._active_path,
                target_printer=self._active_target_printer,
                plate=norm_plate,
                preserve_camera=preserve_camera,
                sync=sync,
            )

    def load_file(
        self,
        path: str | Path | None,
        *,
        target_printer: str | None = None,
        plate: int | None = None,
        preserve_camera: bool = False,
        sync: bool = False,
    ):
        if not path:
            self.clear()
            return
        p = Path(path)
        norm_plate = _normalize_plate_arg(plate)
        self._active_path = p
        self._active_target_printer = target_printer
        self._active_plate = norm_plate
        self._file_lbl.setText(p.name)
        self._gen += 1
        gen = self._gen
        is_small = False
        try:
            is_small = p.is_file() and p.stat().st_size < 262_144
        except OSError:
            is_small = False
        if sync or is_small:
            scene = load_preview_scene(p, target_printer=target_printer, plate=norm_plate)
            if gen == self._gen:
                self.canvas.set_scene(scene)
                self._paint_controls(scene, preserve_camera)
                if not preserve_camera:
                    self.canvas.reset_camera()
            return
        self._preserve_camera_for_gen[gen] = bool(preserve_camera)
        self._paint_row.hide()
        self.canvas.set_loading(f"Loading preview for {p.name}…")
        worker = _PreviewLoadWorker(gen, p, target_printer, norm_plate)
        worker.loaded.connect(self._on_loaded)
        worker.finished.connect(lambda w=worker: self._workers.discard(w))
        worker.finished.connect(worker.deleteLater)
        self._workers.add(worker)
        worker.start()

    def closeEvent(self, event):
        self._gen += 1
        if self.canvas._detail:
            self.canvas._detail.clear()
        self._preserve_camera_for_gen.clear()
        for w in list(self._workers):
            if w.isRunning():
                w.wait(500)
        super().closeEvent(event)

    def _on_loaded(self, gen: int, scene: PreviewScene):
        preserve_cam = self._preserve_camera_for_gen.pop(gen, False)
        if gen != self._gen:
            return
        self.canvas.set_scene(scene)
        self._paint_controls(scene, preserve_cam)
        if not preserve_cam:
            self.canvas.reset_camera()
