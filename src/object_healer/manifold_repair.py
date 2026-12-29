"""Manifold3d-backed 2.5D-extrusion / Boolean-union fallback repair.

Used only when Blender's local bmesh topology repair fails closed (e.g. on
multiface non-manifold edges or pinched/uncapped SVG-extruded shells). Any
rebuilt mesh is still re-validated through Blender's strict closed-manifold
validation gate before it can be written.
"""
from __future__ import annotations

from collections import defaultdict
import math

from .stomata_workload import workload_lease


MISSING_DEPS = (
    "2.5D manifold fallback repair requires 'manifold3d', 'shapely', and 'numpy' "
    "in the active Python environment."
)


class ManifoldRepairError(RuntimeError):
    """Raised when the 2.5D manifold fallback cannot safely repair a mesh."""


def _import_deps():
    try:
        import manifold3d
        import numpy as np
        import shapely
        from shapely.geometry import LineString, Polygon
        from shapely.geometry.polygon import LinearRing
        from shapely.ops import polygonize, unary_union
    except ImportError as exc:
        raise ManifoldRepairError(f"{MISSING_DEPS} (missing: {exc.name})") from None
    return manifold3d, np, shapely, LineString, Polygon, LinearRing, polygonize, unary_union


def available() -> bool:
    """Return True if manifold3d, shapely, and numpy can be imported."""
    try:
        _import_deps()
    except ManifoldRepairError:
        return False
    return True


def _weld_exact(vertices, triangles, np):
    """Weld exact duplicate vertex coordinates so coincident shells connect."""
    vert_map = {}
    new_verts = []
    remap = np.empty(len(vertices), dtype=np.int64)
    for idx, coord in enumerate(vertices):
        key = (float(coord[0]), float(coord[1]), float(coord[2]))
        mapped = vert_map.get(key)
        if mapped is None:
            mapped = len(new_verts)
            vert_map[key] = mapped
            new_verts.append(key)
        remap[idx] = mapped
    new_tris = []
    seen = set()
    for a, b, c in triangles:
        ra, rb, rc = int(remap[a]), int(remap[b]), int(remap[c])
        if ra == rb or rb == rc or rc == ra:
            continue
        sig = tuple(sorted((ra, rb, rc)))
        if sig in seen:
            continue
        seen.add(sig)
        new_tris.append((ra, rb, rc))
    return np.array(new_verts, dtype=np.float64), np.array(new_tris, dtype=np.int64)


def _connected_components(triangles):
    """Partition triangle indices into edge-connected components."""
    edge_faces = defaultdict(list)
    for fi, (a, b, c) in enumerate(triangles):
        for u, v in ((a, b), (b, c), (c, a)):
            edge_faces[(u, v) if u < v else (v, u)].append(fi)
    adj = defaultdict(list)
    for faces in edge_faces.values():
        if len(faces) > 1:
            first = faces[0]
            for other in faces[1:]:
                adj[first].append(other)
                adj[other].append(first)
    unseen = set(range(len(triangles)))
    comps = []
    while unseen:
        start = next(iter(unseen))
        stack = [start]
        comp = []
        while stack:
            cur = stack.pop()
            if cur not in unseen:
                continue
            unseen.remove(cur)
            comp.append(cur)
            stack.extend(adj[cur])
        comps.append(comp)
    return comps


def _try_watertight_manifold(verts, comp_tris, manifold3d, np):
    """Return a positive-volume manifold3d.Manifold if comp_tris is watertight, else None."""
    edge_counts = defaultdict(int)
    for a, b, c in comp_tris:
        for u, v in ((a, b), (b, c), (c, a)):
            edge_counts[(int(u), int(v)) if u < v else (int(v), int(u))] += 1
    if not edge_counts or any(cnt != 2 for cnt in edge_counts.values()):
        return None
    uniq, inv = np.unique(comp_tris.ravel(), return_inverse=True)
    local_v = verts[uniq].astype(np.float32)
    local_f = inv.reshape(-1, 3).astype(np.uint32)
    man = manifold3d.Manifold(manifold3d.Mesh(vert_properties=local_v, tri_verts=local_f))
    if man.status() != manifold3d.Error.NoError or man.is_empty():
        return None
    vol = man.volume()
    if vol < 0:
        local_f = local_f[:, [0, 2, 1]]
        man = manifold3d.Manifold(manifold3d.Mesh(vert_properties=local_v, tri_verts=local_f))
        if man.status() != manifold3d.Error.NoError or man.is_empty():
            return None
        vol = man.volume()
    if vol <= 0:
        return None
    return man


def _cluster_z_levels(z_values, z_tol):
    """Cluster sorted 1D Z coordinates into distinct levels within z_tol."""
    sorted_z = sorted(float(z) for z in z_values)
    clusters = [[sorted_z[0]]]
    for z in sorted_z[1:]:
        if z - clusters[-1][-1] <= z_tol:
            clusters[-1].append(z)
        else:
            clusters.append([z])
    return [sum(c) / len(c) for c in clusters]


def _polygonize_wall_loops(pts, z_target, z_tol, LineString, polygonize, unary_union):
    """Recover 2D footprint with holes from horizontal wall segments at z_target."""
    segments = []
    seen = set()
    for tri in pts:
        for i, j in ((0, 1), (1, 2), (2, 0)):
            p, q = tri[i], tri[j]
            if abs(p[2] - z_target) <= z_tol and abs(q[2] - z_target) <= z_tol:
                a = (round(float(p[0]), 6), round(float(p[1]), 6))
                b = (round(float(q[0]), 6), round(float(q[1]), 6))
                if a == b:
                    continue
                key = (a, b) if a < b else (b, a)
                if key not in seen:
                    seen.add(key)
                    segments.append(LineString([a, b]))
    if not segments:
        return []
    faces = [poly for poly in polygonize(segments) if poly.area > 1e-10]
    if not faces:
        return []
    faces.sort(key=lambda p: p.area, reverse=True)
    # Apply even-odd containment parity so inner rings (e.g. 'O', 'A') become holes.
    result = None
    for idx, poly in enumerate(faces):
        rep = poly.representative_point()
        depth = sum(1 for outer in faces[:idx] if outer.contains(rep))
        if depth % 2 == 0:
            result = poly if result is None else result.union(poly)
        elif result is not None:
            result = result.difference(poly)
    if result is None or result.is_empty:
        return []
    if hasattr(result, "geoms"):
        return [g for g in result.geoms if g.geom_type == "Polygon" and g.area > 1e-10]
    return [result] if result.geom_type == "Polygon" and result.area > 1e-10 else []


def _extract_component_polygons(pts, z_bot, z_top, z_tol, LineString, Polygon, polygonize, unary_union, np):
    """Extract 2D Shapely polygons for one pure-vertical extruded component."""
    zvals = pts[:, :, 2]
    is_top = np.all(np.abs(zvals - z_top) <= z_tol, axis=1)
    is_bot = np.all(np.abs(zvals - z_bot) <= z_tol, axis=1)
    cap_mask = is_top | is_bot
    polys = []
    if np.any(cap_mask):
        # Prefer top caps when present, and also union bottom caps to cover
        # partial-cap damage without losing footprint area.
        for tri in pts[cap_mask]:
            p = Polygon([
                (float(tri[0, 0]), float(tri[0, 1])),
                (float(tri[1, 0]), float(tri[1, 1])),
                (float(tri[2, 0]), float(tri[2, 1])),
            ])
            if p.area > 1e-10:
                polys.append(p)
    else:
        # Uncapped vertical walls: reconstruct 2D loops from wall edges at z_top (or z_bot).
        polys = _polygonize_wall_loops(pts, z_top, z_tol, LineString, polygonize, unary_union)
        if not polys:
            polys = _polygonize_wall_loops(pts, z_bot, z_tol, LineString, polygonize, unary_union)
    return polys


def _shapely_to_cross_section(geom, manifold3d, LinearRing, np, simplify_tol):
    """Convert cleaned Shapely Polygon/MultiPolygon into a manifold3d.CrossSection."""
    geoms = list(geom.geoms) if hasattr(geom, "geoms") else [geom]
    rings = []
    for poly in geoms:
        if poly.geom_type != "Polygon" or poly.area < 1e-8:
            continue
        ext = list(poly.exterior.coords)[:-1]
        if len(ext) < 3:
            continue
        if not LinearRing(ext).is_ccw:
            ext = list(reversed(ext))
        rings.append(np.array(ext, dtype=np.float64))
        for hole in poly.interiors:
            coords = list(hole.coords)[:-1]
            if len(coords) < 3:
                continue
            if LinearRing(coords).is_ccw:
                coords = list(reversed(coords))
            rings.append(np.array(coords, dtype=np.float64))
    if not rings:
        return None
    cs = manifold3d.CrossSection(rings, manifold3d.FillRule.EvenOdd)
    if simplify_tol > 0:
        cs = cs.simplify(simplify_tol)
    return cs if not cs.is_empty() else None


def repair_mesh_payload(payload: dict, *, label: str = "mesh") -> dict:
    """Repair a mesh with broken 2.5D extruded shells via manifold3d Boolean union.

    Raises ManifoldRepairError (fail-closed) when dependencies are missing,
    when any broken component is not a pure vertical 2.5D extrusion, or when
    the rebuilt manifold is invalid.
    """
    with workload_lease(app="fettle", job="manifold-repair", est_ram_gb=2.5):
        return _repair_mesh_payload(payload, label=label)


def _repair_mesh_payload(payload: dict, *, label: str = "mesh") -> dict:
    manifold3d, np, shapely, LineString, Polygon, LinearRing, polygonize, unary_union = _import_deps()

    vertices = payload.get("vertices")
    triangles = payload.get("triangles")
    if not vertices or not triangles:
        raise ManifoldRepairError(f"{label}: empty mesh payload")

    verts, tris = _weld_exact(vertices, triangles, np)
    if len(verts) == 0 or len(tris) == 0:
        raise ManifoldRepairError(f"{label}: no valid triangles after welding")

    lo = verts.min(axis=0)
    hi = verts.max(axis=0)
    span = float(math.sqrt(sum((hi[i] - lo[i]) ** 2 for i in range(3))))
    xy_span = float(math.hypot(hi[0] - lo[0], hi[1] - lo[1]))
    z_span = float(hi[2] - lo[2])
    if span <= 0:
        raise ManifoldRepairError(f"{label}: degenerate zero-size mesh")
    z_tol = max(z_span * 1e-4, 1e-4)

    comps = _connected_components(tris)
    base_solids = []
    broken_2d = []  # (z_bot, z_top, pts)
    flat_caps = []  # (z_flat, pts)

    for comp in comps:
        comp_tris = tris[comp]
        man = _try_watertight_manifold(verts, comp_tris, manifold3d, np)
        if man is not None:
            base_solids.append(man)
            continue

        pts = verts[comp_tris]
        levels = _cluster_z_levels(pts[:, :, 2].ravel(), z_tol)
        if len(levels) == 1:
            flat_caps.append((levels[0], pts))
            continue
        if len(levels) != 2:
            raise ManifoldRepairError(
                f"{label}: broken component has {len(levels)} Z levels and is not a pure 2.5D extrusion"
            )
        z_bot, z_top = levels
        # Verify every non-degenerate triangle is horizontal at z_bot/z_top or vertical.
        v0, v1, v2 = pts[:, 0], pts[:, 1], pts[:, 2]
        normals = np.cross(v1 - v0, v2 - v0)
        lengths = np.linalg.norm(normals, axis=1)
        valid_n = lengths > 1e-12
        if np.any(valid_n):
            nz = np.abs(normals[valid_n, 2]) / lengths[valid_n]
            if np.any((nz >= 0.05) & (nz <= 0.95)):
                raise ManifoldRepairError(
                    f"{label}: broken component contains non-vertical/slanted faces; refusing 2.5D fallback"
                )
        broken_2d.append((z_bot, z_top, pts))

    if not broken_2d:
        raise ManifoldRepairError(f"{label}: no broken 2.5D extruded shells detected for fallback")

    # Cluster broken extruded components into shared (z_bot, z_top) bands.
    bands = []  # list of [z_bot, z_top, [pts, ...]]
    for z_bot, z_top, pts in broken_2d:
        matched = None
        for band in bands:
            if abs(band[0] - z_bot) <= z_tol and abs(band[1] - z_top) <= z_tol:
                matched = band
                break
        if matched is None:
            bands.append([z_bot, z_top, [pts]])
        else:
            matched[2].append(pts)

    # Attach any detached flat cap components only if their Z matches an extruded band.
    for z_flat, pts in flat_caps:
        matched = None
        for band in bands:
            if abs(band[0] - z_flat) <= z_tol or abs(band[1] - z_flat) <= z_tol:
                matched = band
                break
        if matched is None:
            raise ManifoldRepairError(
                f"{label}: detached flat component at Z={z_flat:.4f} does not match any extruded Z-band"
            )
        matched[2].append(pts)

    close_eps = min(1e-4, max(xy_span * 1e-6, 1e-6))
    simplify_2d = min(1e-3, max(xy_span * 1e-5, 1e-5))
    extruded_solids = []

    for z_bot, z_top, pts_list in bands:
        band_polys = []
        for pts in pts_list:
            band_polys.extend(
                _extract_component_polygons(
                    pts, z_bot, z_top, z_tol, LineString, Polygon, polygonize, unary_union, np
                )
            )
        if not band_polys:
            raise ManifoldRepairError(
                f"{label}: could not extract 2D footprint for extruded band Z=[{z_bot:.4f}, {z_top:.4f}]"
            )
        geom = shapely.make_valid(unary_union(band_polys))
        geom = geom.buffer(close_eps, join_style="mitre").buffer(-close_eps, join_style="mitre")
        geom = geom.simplify(simplify_2d, preserve_topology=True)
        geom = shapely.make_valid(geom)
        cs = _shapely_to_cross_section(geom, manifold3d, LinearRing, np, simplify_2d)
        if cs is None:
            raise ManifoldRepairError(
                f"{label}: cleaned 2D footprint is empty for Z=[{z_bot:.4f}, {z_top:.4f}]"
            )
        ext = manifold3d.Manifold.extrude(cs, z_top - z_bot).translate([0.0, 0.0, z_bot])
        if ext.status() != manifold3d.Error.NoError or ext.is_empty() or ext.volume() <= 0:
            raise ManifoldRepairError(
                f"{label}: manifold3d extrusion failed for Z=[{z_bot:.4f}, {z_top:.4f}] ({ext.status()})"
            )
        extruded_solids.append(ext)

    all_solids = base_solids + extruded_solids
    if len(all_solids) == 1:
        merged = all_solids[0]
    else:
        merged = manifold3d.Manifold.batch_boolean(all_solids, manifold3d.OpType.Add)
    if merged.status() != manifold3d.Error.NoError or merged.is_empty() or merged.volume() <= 0:
        raise ManifoldRepairError(f"{label}: manifold3d Boolean union failed ({merged.status()})")

    simplify_3d = min(1e-4, max(span * 1e-6, 1e-6))
    if hasattr(merged, "simplify"):
        merged = merged.simplify(simplify_3d)
    if merged.status() != manifold3d.Error.NoError or merged.is_empty() or merged.volume() <= 0:
        raise ManifoldRepairError(f"{label}: manifold3d simplify produced invalid mesh ({merged.status()})")

    out_mesh = merged.to_mesh64() if hasattr(merged, "to_mesh64") else merged.to_mesh()
    out_verts = out_mesh.vert_properties[:, :3].astype(float).tolist()
    out_tris = out_mesh.tri_verts.astype(int).tolist()
    if not out_verts or not out_tris:
        raise ManifoldRepairError(f"{label}: manifold3d output mesh is empty")

    # Sanity-check bounds against original mesh (allow small cleanup tolerance).
    out_arr = np.array(out_verts, dtype=np.float64)
    out_lo, out_hi = out_arr.min(axis=0), out_arr.max(axis=0)
    bound_tol = max(span * 1e-3, 0.05)
    if any(abs(float(a) - float(b)) > bound_tol for a, b in zip(lo, out_lo)) or any(
        abs(float(a) - float(b)) > bound_tol for a, b in zip(hi, out_hi)
    ):
        raise ManifoldRepairError(f"{label}: manifold3d fallback shifted mesh bounds beyond tolerance")

    broken_count = len(broken_2d) + len(flat_caps)
    note = (
        f"Repaired {broken_count} broken 2.5D extruded shell(s) across {len(bands)} Z-band(s) "
        f"via manifold3d re-extrusion and Boolean union with {len(base_solids)} watertight base solid(s)."
    )
    return {"vertices": out_verts, "triangles": out_tris, "notes": [note]}
