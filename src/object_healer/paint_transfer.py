"""Spatial and height-range Bambu paint_color transfer for repaired 3MF meshes.

Used only when the caller explicitly opts in via ``reproject_paint=True`` on
``three_mf.repair(...)``. Default 3MF repair remains strict exact-provenance
only and refuses subdivided paint strings or topology-breaking remeshes.
"""
from collections import Counter
from dataclasses import dataclass
import math
import re

import numpy as np


WHOLE_TRIANGLE_CODES = frozenset(
    {"4", "8"} | {f"{nibble}C" for nibble in "0123456789ABCDEF"}
)
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")


@dataclass(frozen=True)
class ZBand:
    """One height-separated whole-triangle paint band."""
    color: str | None
    z_centroid_min: float
    z_centroid_max: float
    z_vert_min: float
    z_vert_max: float
    count: int


@dataclass(frozen=True)
class ZBandPlan:
    """Ordered Z bands and upper-exclusive cut thresholds between adjacent bands."""
    bands: tuple[ZBand, ...]
    thresholds: tuple[float, ...]
    merged_base_slot1: bool = False


def is_whole_triangle_paint(code: str | None) -> bool:
    """Return True if *code* is unpainted (None/'') or a valid whole-triangle Bambu hex code."""
    if code is None or code == "":
        return True
    if not isinstance(code, str):
        return False
    return code.upper() in WHOLE_TRIANGLE_CODES


def normalize_whole_paint(code: str | None) -> str | None:
    """Normalize a whole-triangle paint_color to None (base) or uppercase Bambu hex."""
    if code is None or code == "":
        return None
    if not isinstance(code, str):
        raise ValueError(f"invalid paint_color type: {type(code).__name__}")
    upper = code.upper()
    if upper not in WHOLE_TRIANGLE_CODES:
        raise ValueError(f"not a whole-triangle Bambu paint_color: {code!r}")
    return upper


def decode_bambu_paint(hex_str: str | None) -> Counter:
    """Decode a Bambu/PrusaSlicer TriangleSelector hex paint_color into leaf slot counts.

    Each nibble is read right-to-left, LSB-first. Every tree node starts with a
    2-bit ``split_sides`` count:
      - 0 (leaf): 2-bit state (0=base/None, 1='4', 2='8', 3=extended + 4-bit nibble -> '<N>C')
      - 1..3 (split): 2-bit ``special_side`` followed by ``split_sides + 1`` child nodes.
    """
    if hex_str is None or hex_str == "":
        return Counter({None: 1})
    text = hex_str.strip()
    if not text or not _HEX_RE.fullmatch(text):
        raise ValueError(f"invalid Bambu paint_color hex string: {hex_str!r}")
    bits: list[int] = []
    for ch in reversed(text):
        val = int(ch, 16)
        bits.append(val & 1)
        bits.append((val >> 1) & 1)
        bits.append((val >> 2) & 1)
        bits.append((val >> 3) & 1)

    pos = 0
    total = len(bits)

    def read_bits(count: int) -> int:
        nonlocal pos
        if pos + count > total:
            raise ValueError(f"truncated Bambu paint_color bitstring: {hex_str!r}")
        out = 0
        for shift in range(count):
            out |= bits[pos + shift] << shift
        pos += count
        return out

    counts: Counter = Counter()

    def parse_node() -> None:
        split_sides = read_bits(2)
        if split_sides == 0:
            state = read_bits(2)
            if state == 0:
                counts[None] += 1
            elif state == 1:
                counts["4"] += 1
            elif state == 2:
                counts["8"] += 1
            else:
                ext = read_bits(4)
                counts[f"{ext:X}C"] += 1
        else:
            _special_side = read_bits(2)
            for _ in range(split_sides + 1):
                parse_node()

    parse_node()
    if not counts:
        raise ValueError(f"empty Bambu paint_color tree: {hex_str!r}")
    return counts


def dominant_slot_from_paint(code: str | None) -> str | None:
    """Reduce any valid Bambu paint_color (whole or subdivided) to one whole-triangle slot."""
    if is_whole_triangle_paint(code):
        return normalize_whole_paint(code)
    counts = decode_bambu_paint(code)
    # Deterministic tie-break: highest leaf count, then painted over unpainted, then code order.
    return max(
        counts.items(),
        key=lambda item: (item[1], item[0] is not None, item[0] or ""),
    )[0]


def _triangle_centroids_and_z_bounds(vertices, triangles):
    verts = np.asarray(vertices, dtype=np.float64)
    tris = np.asarray(triangles, dtype=np.int64)
    tri_verts = verts[tris]  # (F, 3, 3)
    centroids = tri_verts.mean(axis=1)  # (F, 3)
    z_coords = tri_verts[:, :, 2]  # (F, 3)
    z_min = z_coords.min(axis=1)
    z_max = z_coords.max(axis=1)
    return centroids, z_min, z_max


def _build_z_bands(
    z_centroids: np.ndarray,
    z_vmin: np.ndarray,
    z_vmax: np.ndarray,
    whole_colors: list[str | None],
    whole_indices: np.ndarray,
    z_tol: float,
    *,
    merge_base_slot1: bool = False,
) -> ZBandPlan | None:
    grouped: dict[str | None, list[int]] = {}
    base_counts = Counter()
    for idx, color in zip(whole_indices.tolist(), whole_colors):
        key = color
        if merge_base_slot1 and color in (None, "4"):
            base_counts[color] += 1
            key = "__BASE__"
        grouped.setdefault(key, []).append(idx)

    if len(grouped) < 2:
        return None

    base_winner = None
    if merge_base_slot1 and "__BASE__" in grouped:
        # Prefer unpainted (None) on ties so base extruder stays clean.
        base_winner = None if base_counts[None] >= base_counts["4"] else "4"

    bands: list[ZBand] = []
    for key, idxs in grouped.items():
        arr = np.asarray(idxs, dtype=np.int64)
        color = base_winner if key == "__BASE__" else key
        zc = z_centroids[arr]
        bands.append(
            ZBand(
                color=color,
                z_centroid_min=float(zc.min()),
                z_centroid_max=float(zc.max()),
                z_vert_min=float(z_vmin[arr].min()),
                z_vert_max=float(z_vmax[arr].max()),
                count=len(idxs),
            )
        )

    bands.sort(key=lambda b: (b.z_centroid_min, b.z_centroid_max, b.z_vert_min))

    thresholds: list[float] = []
    for lower, upper in zip(bands, bands[1:]):
        # Consecutive bands must not overlap in centroid Z beyond z_tol.
        if lower.z_centroid_max > upper.z_centroid_min + z_tol:
            return None
        # Reject coplanar bands sitting at the exact same Z (e.g. a 2D logo on one plane).
        if (
            abs(lower.z_centroid_min - upper.z_centroid_min) <= z_tol
            and abs(lower.z_centroid_max - upper.z_centroid_max) <= z_tol
        ):
            return None

        # If upper band is a raised plateau/relief cleanly above lower band's top vertex Z
        # (like Bambu Height Range Paint on raised text), place the cut just above
        # lower.z_vert_max so vertical relief walls above lower.z_vert_max get the upper color.
        vert_gap = upper.z_vert_min - lower.z_vert_max
        if vert_gap > z_tol:
            eps = min(max(z_tol, 1e-3), 0.05 * vert_gap)
            threshold = lower.z_vert_max + eps
        else:
            threshold = 0.5 * (lower.z_centroid_max + upper.z_centroid_min)
        thresholds.append(threshold)

    return ZBandPlan(
        bands=tuple(bands),
        thresholds=tuple(thresholds),
        merged_base_slot1=merge_base_slot1,
    )


def detect_z_bands(source_vertices, source_triangles, source_paint_colors) -> ZBandPlan | None:
    """Detect clean Z-separated whole-triangle paint bands on a source mesh.

    Returns a ``ZBandPlan`` when 2+ whole-triangle colors occupy non-overlapping
    Z ranges; otherwise returns ``None`` so the caller uses spatial fallback.
    """
    if not source_triangles or not source_vertices:
        return None
    centroids, z_vmin, z_vmax = _triangle_centroids_and_z_bounds(
        source_vertices, source_triangles
    )
    z_centroids = centroids[:, 2]
    z_span = float(z_vmax.max() - z_vmin.min())
    z_tol = max(z_span * 1e-4, 1e-4)

    whole_indices: list[int] = []
    whole_colors: list[str | None] = []
    for idx, pc in enumerate(source_paint_colors):
        if is_whole_triangle_paint(pc):
            whole_indices.append(idx)
            whole_colors.append(normalize_whole_paint(pc))

    if len(whole_indices) < 2:
        return None

    whole_idx_arr = np.asarray(whole_indices, dtype=np.int64)
    plan = _build_z_bands(
        z_centroids, z_vmin, z_vmax, whole_colors, whole_idx_arr, z_tol, merge_base_slot1=False
    )
    if plan is not None:
        return plan

    # If unpainted (None) and slot-1 ('4') overlap on the same base Z range,
    # try treating them as a unified base band and re-checking Z separation.
    if None in whole_colors and "4" in whole_colors:
        return _build_z_bands(
            z_centroids, z_vmin, z_vmax, whole_colors, whole_idx_arr, z_tol, merge_base_slot1=True
        )
    return None


def apply_z_bands(target_vertices, target_triangles, plan: ZBandPlan) -> list[str | None]:
    """Assign whole-triangle paint colors to target triangles using a ZBandPlan."""
    centroids, _, _ = _triangle_centroids_and_z_bounds(target_vertices, target_triangles)
    z_centroids = centroids[:, 2]
    thresholds = np.asarray(plan.thresholds, dtype=np.float64)
    band_ids = np.searchsorted(thresholds, z_centroids, side="left")
    band_colors = [band.color for band in plan.bands]
    return [band_colors[int(bid)] for bid in band_ids]


def _nearest_centroid_indices(src_centroids: np.ndarray, dst_centroids: np.ndarray) -> np.ndarray:
    """Return index of the nearest source centroid for each target centroid."""
    n_src = len(src_centroids)
    n_dst = len(dst_centroids)
    if n_src == 0 or n_dst == 0:
        return np.empty(0, dtype=np.int64)

    # Use scipy cKDTree when available and the problem is large enough to benefit.
    if n_src * n_dst > 2_000_000:
        try:
            from scipy.spatial import cKDTree  # type: ignore

            tree = cKDTree(src_centroids)
            _, indices = tree.query(dst_centroids, workers=1)
            return np.asarray(indices, dtype=np.int64)
        except Exception:
            pass

    # Pure-numpy memory-bounded chunked squared Euclidean distance.
    # Keep each chunk matrix around <= 16 MB (chunk * n_src * 8 bytes).
    chunk_size = max(1, min(n_dst, 2_000_000 // max(1, n_src)))
    src_sq = np.einsum("ij,ij->i", src_centroids, src_centroids)  # (M,)
    result = np.empty(n_dst, dtype=np.int64)
    for start in range(0, n_dst, chunk_size):
        end = min(start + chunk_size, n_dst)
        chunk = dst_centroids[start:end]  # (C, 3)
        dst_sq = np.einsum("ij,ij->i", chunk, chunk)[:, None]  # (C, 1)
        # ||a - b||^2 = ||a||^2 + ||b||^2 - 2 a.b
        dists_sq = dst_sq + src_sq[None, :] - 2.0 * (chunk @ src_centroids.T)
        result[start:end] = np.argmin(dists_sq, axis=1)
    return result


def transfer_nearest_face(
    source_vertices,
    source_triangles,
    source_paint_colors,
    target_vertices,
    target_triangles,
) -> tuple[list[str | None], dict]:
    """Transfer whole-triangle paint via nearest-source-face centroid spatial lookup."""
    src_centroids, _, _ = _triangle_centroids_and_z_bounds(source_vertices, source_triangles)
    dst_centroids, _, _ = _triangle_centroids_and_z_bounds(target_vertices, target_triangles)

    resolved_colors: list[str | None] = []
    valid_indices: list[int] = []
    subdivided_decoded = 0
    subdivided_skipped = 0

    for idx, pc in enumerate(source_paint_colors):
        if is_whole_triangle_paint(pc):
            resolved_colors.append(normalize_whole_paint(pc))
            valid_indices.append(idx)
        else:
            try:
                resolved_colors.append(dominant_slot_from_paint(pc))
                valid_indices.append(idx)
                subdivided_decoded += 1
            except ValueError:
                subdivided_skipped += 1

    if not valid_indices:
        return [None] * len(target_triangles), {
            "subdivided_decoded": 0,
            "subdivided_skipped": subdivided_skipped,
        }

    if len(valid_indices) == len(source_triangles):
        query_centroids = src_centroids
        query_colors = resolved_colors
    else:
        idx_arr = np.asarray(valid_indices, dtype=np.int64)
        query_centroids = src_centroids[idx_arr]
        query_colors = resolved_colors

    nearest = _nearest_centroid_indices(query_centroids, dst_centroids)
    mapped = [query_colors[int(i)] for i in nearest]
    return mapped, {
        "subdivided_decoded": subdivided_decoded,
        "subdivided_skipped": subdivided_skipped,
    }


def reproject_triangle_paint(
    source_vertices,
    source_triangles,
    source_paint_colors,
    target_vertices,
    target_triangles,
) -> tuple[list[dict[str, str]], list[str]]:
    """Reproject Bambu paint_color from source mesh onto repaired target mesh.

    Returns ``(mapped_attrs, notes)`` where ``mapped_attrs`` has one dict per
    target triangle (``{}`` for unpainted base extruder or
    ``{"paint_color": code}`` for a valid Bambu whole-triangle hex code).
    """
    if len(source_paint_colors) != len(source_triangles):
        raise ValueError("source_paint_colors length does not match source_triangles")

    plan = detect_z_bands(source_vertices, source_triangles, source_paint_colors)
    if plan is not None:
        colors = apply_z_bands(target_vertices, target_triangles, plan)
        counts = Counter(colors)
        band_desc = ", ".join(
            f"{b.color or 'base'}[z={b.z_vert_min:.3g}..{b.z_vert_max:.3g}]"
            for b in plan.bands
        )
        cut_desc = ", ".join(f"{t:.4g}" for t in plan.thresholds)
        summary_counts = ", ".join(
            f"{k or 'base'}={v}" for k, v in sorted(counts.items(), key=lambda kv: (kv[0] is not None, kv[0] or ""))
        )
        notes = [
            f"Reprojected Bambu paint_color via Z-band height classification "
            f"(bands: {band_desc}; thresholds: [{cut_desc}]; assigned: {summary_counts})."
        ]
    else:
        colors, stats = transfer_nearest_face(
            source_vertices,
            source_triangles,
            source_paint_colors,
            target_vertices,
            target_triangles,
        )
        counts = Counter(colors)
        summary_counts = ", ".join(
            f"{k or 'base'}={v}" for k, v in sorted(counts.items(), key=lambda kv: (kv[0] is not None, kv[0] or ""))
        )
        notes = [
            f"Reprojected Bambu paint_color via nearest-source-face centroid lookup "
            f"(decoded {stats['subdivided_decoded']} subdivided source triangle(s); "
            f"assigned: {summary_counts})."
        ]

    mapped_attrs: list[dict[str, str]] = []
    for color in colors:
        if color is None:
            mapped_attrs.append({})
        else:
            code = normalize_whole_paint(color)
            assert code is not None
            mapped_attrs.append({"paint_color": code})
    return mapped_attrs, notes
