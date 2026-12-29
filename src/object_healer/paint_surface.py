"""Resolve visible paint at pixel centers in the same orthographic camera as Fettle.

The general painter sorts by triangle center. On two thin parallel faces an
oblique back triangle can cover a front one. Use depth at each pixel instead
for a settled painted view. The interactive renderer still handles dragging,
very large views and installations without NumPy.
"""
from __future__ import annotations


def _spans(points, w, h, np):
    # Split each triangle at its middle vertex. The long edge and one of the
    # short edges define a half-open row. Interpolate depth on both edges.
    order = np.argsort(points[:, :, 1], axis=1)
    low, mid, high = np.take_along_axis(points, order[:, :, None], axis=1).transpose(1, 0, 2)

    def first(values, end):
        return np.ceil((values - .5).clip(0, end)).astype(np.int32)

    start, end = first(low[:, 1], h), first(high[:, 1], h)
    lengths = end - start
    total = int(lengths.sum())
    if total > 500_000:
        return None
    indices = np.repeat(np.arange(len(low), dtype=np.int32), lengths)
    y = start[indices] + np.arange(total, dtype=np.int32) - (lengths.cumsum(dtype=np.int32)-lengths)[indices]
    yc = y + .5
    short = yc < mid[indices, 1]

    def edge(a, b):
        fraction = (yc - a[:, 1]) / (b[:, 1] - a[:, 1])
        return a[:, 0] + fraction*(b[:, 0]-a[:, 0]), a[:, 2] + fraction*(b[:, 2]-a[:, 2])

    a, b, c = low[indices], mid[indices], high[indices]
    x0, z0 = edge(a, c)
    x1, z1 = edge(np.where(short[:, None], a, b), np.where(short[:, None], b, c))
    left = first(np.minimum(x0, x1), w)
    right = first(np.maximum(x0, x1), w)
    ok = (right > left) & (x1 != x0)
    dz = (z1[ok]-z0[ok]) / (x1[ok]-x0[ok])
    return indices[ok], y[ok]*w + left[ok], right[ok]-left[ok], z0[ok]+(left[ok]+.5-x0[ok])*dz, dz


def _batches(parts, np, stop):
    # Carry the same slot for every source face. Keep only a bounded number
    # of corners alive per raster batch, even at the Maquette face limit.
    from types import SimpleNamespace
    for part in parts:
        n = len(part.tris)
        if not n:
            continue
        if n <= 8192:
            yield part
            continue
        vertices = np.asarray(part.verts)
        for i in range(0, n, 8192):
            if stop is not None and stop.is_set():
                return
            f = np.asarray(part.tris[i:i+8192], dtype=np.int32)
            yield SimpleNamespace(verts=vertices[f].reshape(-1,3), tris=np.arange(f.size, dtype=np.int32).reshape(-1,3),
                                  paint_slots=part.paint_slots[i:i+8192], hex_color=part.hex_color)


def render(scene, cam, w, h, mode, face_rgb, np, *, detail=False, stop=None):
    """Return paired RGBA and slot images. Never publish a partial paint map."""
    parts = scene.paint_detail if detail else scene.parts
    if (np is None or not 0 < w*h <= 3_000_000 or not parts
            or sum(len(p.tris) for p in parts) > (6_000_000 if detail else 75_000)):
        return None
    image = np.zeros((w*h, 4), dtype=np.uint8)
    hits = np.zeros(w*h, dtype=np.uint8)
    depth = np.full(w*h, np.inf, dtype=np.float64)
    budget = (20_000_000 if detail else 8_000_000)
    for part in _batches(parts, np, stop):
        if stop is not None and stop.is_set():
            return None
        verts = np.asarray(part.verts, dtype=np.float64)
        faces = np.asarray(part.tris, dtype=np.int32)
        dx, dy, dz = (verts - [cam.cx_bed, cam.cy_bed, cam.cz_bed]).T
        rx = dx*cam.cy - dy*cam.sy
        ry = dx*cam.sy + dy*cam.cy
        projected = np.column_stack([cam.ox + rx*cam.scale, cam.oy - (ry*cam.sp+dz*cam.cp)*cam.scale,
                                     ry*cam.cp - dz*cam.sp])
        if not np.isfinite(projected).all():
            return None
        spans = _spans(projected[faces], w, h, np)
        if spans is None:
            return None
        triangle, first, lengths, z, slope = spans
        budget -= int(lengths.sum())
        if budget < 0:
            return None
        if not len(lengths):
            continue
        slots = np.frombuffer(part.paint_slots or bytes(len(faces)), dtype=np.uint8)
        if len(slots) != len(faces):
            return None
        rgb = face_rgb(part, scene.palette, mode)
        if rgb is None:
            from PyQt6.QtGui import QColor
            color = QColor("#CFD6DC" if mode == "clay" else part.hex_color).getRgb()[:3]
            rgb = np.broadcast_to(color, (len(faces), 3))
        rgb = np.asarray(rgb, dtype=np.float64)
        if mode in ("clay", "shaded"):
            a, b, c = verts[faces].transpose(1, 0, 2)
            normal = np.cross(b-a, c-a)
            normal /= np.maximum(np.linalg.norm(normal, axis=1), 1.e-12)[:, None]
            facing = normal @ [-cam.sy*cam.cp, -cam.cy*cam.cp, cam.sp]
            normal[facing < 0] *= -1
            key = np.maximum(0, normal @ [-.38, -.46, .8])
            fill = np.maximum(0, normal @ [.52, .42, .35])
            rgb = rgb * (.46+.44*key+.16*fill).clip(.36, 1.04)[:, None]
        rgb = rgb.clip(0, 255).astype(np.uint8)
        # Bound temporary pixel lists even when many parallel surfaces overlap.
        stops = lengths.cumsum(dtype=np.int32)
        lo = 0
        while lo < len(stops):
            base = int(stops[lo-1]) if lo else 0
            hi = max(lo+1, int(np.searchsorted(stops, base+220_000, side="right")))
            row = np.repeat(np.arange(lo, hi, dtype=np.int32), lengths[lo:hi])
            x = np.arange(base, int(stops[hi-1]), dtype=np.int32) - (stops[row]-lengths[row])
            pixel = first[row]+x
            d = z[row]+slope[row]*x
            np.minimum.at(depth, pixel, d)
            visible = d == depth[pixel]
            target, face = pixel[visible], triangle[row[visible]]
            image[target, :3] = rgb[face]
            image[target, 3] = 255
            hits[target] = slots[face]
            lo = hi
    if stop is not None and stop.is_set():
        return None
    return image.reshape(h, w, 4), hits.reshape(h, w)
