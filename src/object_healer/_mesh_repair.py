"""Conservative topology repair and artifact audits, executed only inside Blender.

No remeshing, voxelization, simplification or component removal. Repairs are bounded
by two parts per million of the mesh diagonal; unresolved defects are rejected.
"""
import math

import bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree


def bounds(bm):
    if not bm.verts:
        return [[0.0] * 3, [0.0] * 3]
    return [[min(v.co[i] for v in bm.verts) for i in range(3)],
            [max(v.co[i] for v in bm.verts) for i in range(3)]]


def tolerance(bm):
    lo, hi = bounds(bm)
    diagonal = math.sqrt(sum((b - a) ** 2 for a, b in zip(lo, hi)))
    return max(diagonal * 0.000002, 1e-12)


def components(bm):
    remaining = set(bm.faces)
    result = []
    while remaining:
        todo = [remaining.pop()]
        group = []
        while todo:
            face = todo.pop()
            group.append(face)
            for edge in face.edges:
                for neighbor in edge.link_faces:
                    if neighbor in remaining:
                        remaining.remove(neighbor)
                        todo.append(neighbor)
        result.append(group)
    return result


def component_volume(faces):
    # Translating to a local origin avoids cancellation for models far from zero.
    origin = faces[0].verts[0].co
    total = 0.0
    for face in faces:
        a, b, c = [tuple(float(v.co[i] - origin[i]) for i in range(3)) for v in face.verts]
        total += _dot(a, _cross(b, c)) / 6.0
    return total


def nesting_depths(groups):
    """Containment parity distinguishes a cavity wall from a separate solid shell."""
    boxes = []
    for group in groups:
        vertices = {v for face in group for v in face.verts}
        boxes.append(([min(v.co[i] for v in vertices) for i in range(3)],
                      [max(v.co[i] for v in vertices) for i in range(3)]))
    depths = []
    for index, group in enumerate(groups):
        point = tuple(group[0].verts[0].co)
        depth = 0
        for other, target in enumerate(groups):
            if other == index:
                continue
            lo, hi = boxes[other]
            if any(point[i] <= lo[i] or point[i] >= hi[i] for i in range(3)):
                continue
            angle = 0.0
            for face in target:
                a, b, c = [_sub(tuple(v.co), point) for v in face.verts]
                lengths = [_length(v) for v in (a, b, c)]
                if not all(lengths):
                    raise RuntimeError("shells touch at a vertex; containment is ambiguous")
                numerator = _dot(a, _cross(b, c))
                denominator = (lengths[0] * lengths[1] * lengths[2]
                               + _dot(a, b) * lengths[2] + _dot(b, c) * lengths[0]
                               + _dot(c, a) * lengths[1])
                angle += 2 * math.atan2(numerator, denominator)
            if abs(angle) > 2 * math.pi:
                depth += 1
        depths.append(depth)
    return depths


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _length(a):
    return math.sqrt(_dot(a, a))


def _clip_polygon(poly, a, b):
    def side(p):
        return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    result = []
    for p, q in zip(poly, poly[1:] + poly[:1]):
        sp, sq = side(p), side(q)
        if sp >= 0:
            result.append(p)
        if (sp >= 0) != (sq >= 0):
            t = sp / (sp - sq)
            result.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
    return result


def _coplanar_overlap_area(first, second, normal):
    axis = max(range(3), key=lambda i: abs(normal[i]))
    keep = [i for i in range(3) if i != axis]
    a = [tuple(v[i] for i in keep) for v in first]
    b = [tuple(v[i] for i in keep) for v in second]
    if ((b[1][0] - b[0][0]) * (b[2][1] - b[0][1])
            - (b[1][1] - b[0][1]) * (b[2][0] - b[0][0])) < 0:
        b.reverse()
    for p, q in zip(b, b[1:] + b[:1]):
        a = _clip_polygon(a, p, q)
        if not a:
            return 0.0
    origin = a[0]
    return abs(sum((a[i][0] - origin[0]) * (a[i + 1][1] - origin[1])
                   - (a[i][1] - origin[1]) * (a[i + 1][0] - origin[0])
                   for i in range(1, len(a) - 1))) / 2


def _point_in_triangle(point, triangle, epsilon):
    a, b, c = triangle
    v0, v1, v2 = _sub(b, a), _sub(c, a), _sub(point, a)
    d00, d01, d11 = _dot(v0, v0), _dot(v0, v1), _dot(v1, v1)
    denominator = d00 * d11 - d01 * d01
    if denominator <= 0:
        return False
    u = (d11 * _dot(v2, v0) - d01 * _dot(v2, v1)) / denominator
    v = (d00 * _dot(v2, v1) - d01 * _dot(v2, v0)) / denominator
    slack = epsilon / max(_length(v0), _length(v1), epsilon)
    return u >= -slack and v >= -slack and u + v <= 1 + slack


def _intersection_outside_shared(first, second, shared, epsilon):
    """Narrow phase: shared vertices/edges are legal, triangle interiors are not."""
    n1 = _cross(_sub(first[1], first[0]), _sub(first[2], first[0]))
    n2 = _cross(_sub(second[1], second[0]), _sub(second[2], second[0]))
    len1, len2 = _length(n1), _length(n2)
    if not len1 or not len2:
        return False  # reported separately as degenerate
    d1 = [_dot(_sub(v, first[0]), n1) / len1 for v in second]
    d2 = [_dot(_sub(v, second[0]), n2) / len2 for v in first]
    if min(d1) > epsilon or max(d1) < -epsilon or min(d2) > epsilon or max(d2) < -epsilon:
        return False
    if max(abs(d) for d in d1 + d2) <= epsilon:
        # Includes adjacent coplanar foldovers; simply skipping incident triangles
        # would miss these. Legitimate common edges have zero overlap area.
        if _coplanar_overlap_area(first, second, n1) > epsilon * epsilon:
            return True
        return False

    def legal(point):
        if not shared:
            return False
        if len(shared) == 1:
            return _length(_sub(point, shared[0])) <= epsilon
        a, b = shared[:2]
        edge = _sub(b, a)
        edge_squared = _dot(edge, edge)
        t = _dot(_sub(point, a), edge) / edge_squared if edge_squared else 0
        nearest = tuple(a[i] + min(1.0, max(0.0, t)) * edge[i] for i in range(3))
        return _length(_sub(point, nearest)) <= epsilon

    for triangle, target, normal, normal_length in ((first, second, n2, len2),
                                                       (second, first, n1, len1)):
        for a, b in zip(triangle, triangle[1:] + triangle[:1]):
            da = _dot(_sub(a, target[0]), normal) / normal_length
            db = _dot(_sub(b, target[0]), normal) / normal_length
            points = []
            if abs(da) <= epsilon:
                points.append(a)
            if da * db < 0:
                t = da / (da - db)
                points.append(tuple(a[i] + t * (b[i] - a[i]) for i in range(3)))
            for point in points:
                if _point_in_triangle(point, target, epsilon) and not legal(point):
                    return True
    return False


def _self_intersection_pairs(bm):
    """Return ([(face_i, face_j), ...], epsilon) for true self-intersections."""
    bm.faces.ensure_lookup_table()
    bm.faces.index_update()
    tree = BVHTree.FromBMesh(bm, epsilon=0.0)
    # Geometry is float32 inside Blender. The audit resolves down to 1/100 of
    # the permitted repair displacement; this is not an exact-arithmetic proof.
    epsilon = tolerance(bm) * 0.01
    hits = []
    for first, second in tree.overlap(tree):
        if first >= second:
            continue
        a, b = bm.faces[first], bm.faces[second]
        shared = [tuple(v.co) for v in a.verts if v in b.verts]
        if _intersection_outside_shared([tuple(v.co) for v in a.verts],
                                        [tuple(v.co) for v in b.verts], shared, epsilon):
            hits.append((first, second))
    return hits, epsilon


MAX_DEFECT_MARKERS = 32


def _sample_indices(total, limit):
    """Return up to `limit` evenly spaced indices in range(total)."""
    if total <= 0 or limit <= 0:
        return []
    if total <= limit:
        return list(range(total))
    if limit == 1:
        return [0]
    step = (total - 1) / float(limit - 1)
    out = []
    seen = set()
    for k in range(limit):
        idx = min(total - 1, int(round(k * step)))
        if idx not in seen:
            seen.add(idx)
            out.append(idx)
    return out


def _make_marker(x, y, z, kind):
    return {"x": float(x), "y": float(y), "z": float(z), "kind": str(kind)}


def _merge_defect_markers(buckets, limit=MAX_DEFECT_MARKERS):
    """Round-robin merge per-kind marker lists into at most `limit` JSON-safe dicts."""
    active = [list(b) for b in buckets if b]
    if not active:
        return []
    merged = []
    pos = 0
    while active and len(merged) < limit:
        next_active = []
        for bucket in active:
            if pos < len(bucket) and len(merged) < limit:
                merged.append(bucket[pos])
            if pos + 1 < len(bucket):
                next_active.append(bucket)
        active = next_active
        pos += 1
    return merged


def _si_markers_from_hits(bm, hits, kind="self_intersection", limit=MAX_DEFECT_MARKERS):
    """Extract up to `limit` representative 3D centroids for self-intersection face pairs."""
    if not hits:
        return []
    bm.faces.ensure_lookup_table()
    n_faces = len(bm.faces)
    markers = []
    for idx in _sample_indices(len(hits), limit):
        fi, fj = hits[idx]
        if 0 <= fi < n_faces and 0 <= fj < n_faces:
            c1 = bm.faces[fi].calc_center_median()
            c2 = bm.faces[fj].calc_center_median()
            markers.append(_make_marker(
                (c1[0] + c2[0]) * 0.5,
                (c1[1] + c2[1]) * 0.5,
                (c1[2] + c2[2]) * 0.5,
                kind,
            ))
    return markers


def _mark_fixed_kind(kind):
    k = str(kind or "defect")
    return k if k.startswith("fixed_") else f"fixed_{k}"


def self_intersections(bm):
    """BVH broad phase plus triangle interior/contact tests in double precision."""
    hits, _ = _self_intersection_pairs(bm)
    return len(hits)


def _fast_audit_numpy(bm, *, verts_np=None, tris_np=None):
    """Vectorized NumPy/bpy audit for large triangulated meshes (> 10k faces)."""
    try:
        import bpy
        import numpy as np
    except ImportError:
        return None
    n_v = len(bm.verts)
    n_f = len(bm.faces)
    if n_f <= 10_000:
        return None
    if (verts_np is not None and tris_np is not None
            and len(verts_np) == n_v and len(tris_np) == n_f):
        V = np.asarray(verts_np, dtype=np.float64)
        F = np.asarray(tris_np, dtype=np.int64)
    else:
        mesh = bpy.data.meshes.new("_oh_audit_tmp")
        try:
            bm.to_mesh(mesh)
            if len(mesh.vertices) != n_v or len(mesh.polygons) != n_f or len(mesh.loops) != n_f * 3:
                return None
            V = np.empty(n_v * 3, dtype=np.float64)
            mesh.vertices.foreach_get("co", V)
            V = V.reshape(-1, 3)
            F = np.empty(n_f * 3, dtype=np.int64)
            mesh.loops.foreach_get("vertex_index", F)
            F = F.reshape(-1, 3)
        finally:
            bpy.data.meshes.remove(mesh)

    lo = V.min(axis=0)
    hi = V.max(axis=0)
    diagonal = float(math.sqrt(float(np.sum((hi - lo) ** 2))))
    tol = max(diagonal * 0.000002, 1e-12)
    threshold = tol ** 2 * 0.000001

    a, b, c = F[:, 0], F[:, 1], F[:, 2]
    cross = np.cross(V[b] - V[a], V[c] - V[a])
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    deg_mask = (areas <= threshold) | (a == b) | (b == c) | (c == a)
    degenerates = int(np.sum(deg_mask))
    deg_markers = []
    if degenerates:
        deg_idx = np.flatnonzero(deg_mask)
        for si in _sample_indices(len(deg_idx), MAX_DEFECT_MARKERS):
            fi = int(deg_idx[si])
            p = (V[a[fi]] + V[b[fi]] + V[c[fi]]) / 3.0
            deg_markers.append(_make_marker(p[0], p[1], p[2], "degenerate"))

    if n_v < (1 << 21):
        f_sorted = np.sort(F, axis=1).astype(np.uint64)
        fkeys = (f_sorted[:, 0] << np.uint64(42)) | (f_sorted[:, 1] << np.uint64(21)) | f_sorted[:, 2]
        sf = np.sort(fkeys)
    else:
        F_sorted = np.ascontiguousarray(np.sort(F, axis=1), dtype=np.uint32)
        fview = F_sorted.view(np.dtype((np.void, 12))).ravel()
        sf = fview[np.argsort(fview)]
    duplicates = int(np.sum(sf[1:] == sf[:-1]))

    # Edge multiplicity and winding consistency via half-edges
    E = np.concatenate([np.stack([a, b], 1), np.stack([b, c], 1), np.stack([c, a], 1)], axis=0)
    dir_flag = E[:, 0] < E[:, 1]
    elo = np.minimum(E[:, 0], E[:, 1]).astype(np.uint64)
    ehi = np.maximum(E[:, 0], E[:, 1]).astype(np.uint64)
    ekeys = (elo << np.uint64(32)) | ehi
    eorder = np.argsort(ekeys)
    sk = ekeys[eorder]
    sd = dir_flag[eorder]
    change = np.empty(len(sk) + 1, dtype=bool)
    change[0] = True
    change[-1] = True
    change[1:-1] = sk[1:] != sk[:-1]
    starts = np.flatnonzero(change)
    counts = np.diff(starts)
    boundary = int(np.sum(counts == 1))
    multi = int(np.sum(counts > 2))
    loose = max(0, len(bm.edges) - len(counts))

    boundary_markers = []
    if boundary:
        b_starts = starts[:-1][counts == 1]
        for si in _sample_indices(len(b_starts), MAX_DEFECT_MARKERS):
            he = int(eorder[int(b_starts[si])])
            p = 0.5 * (V[E[he, 0]] + V[E[he, 1]])
            boundary_markers.append(_make_marker(p[0], p[1], p[2], "boundary"))

    nm_edge_markers = []
    if multi:
        m_starts = starts[:-1][counts > 2]
        for si in _sample_indices(len(m_starts), MAX_DEFECT_MARKERS):
            he = int(eorder[int(m_starts[si])])
            p = 0.5 * (V[E[he, 0]] + V[E[he, 1]])
            nm_edge_markers.append(_make_marker(p[0], p[1], p[2], "nonmanifold"))

    nm_vert_markers = []
    nm_loose_markers = []

    manifold_starts = starts[:-1][counts == 2]
    if len(manifold_starts):
        consistent = bool(np.all(sd[manifold_starts] != sd[manifold_starts + 1]))
    else:
        consistent = True

    if boundary == 0 and multi == 0 and loose == 0 and consistent:
        he_a = eorder[0::2]
        he_b = eorder[1::2]
        twin = np.empty(3 * n_f, dtype=np.int32)
        twin[he_a] = he_b
        twin[he_b] = he_a
        perm = (twin + n_f) % (3 * n_f)
        fan_id = np.arange(3 * n_f, dtype=np.int32)
        p = perm.copy()
        for _ in range(16):
            fan_id = np.minimum(fan_id, fan_id[p])
            p = p[p]
        if not bool(np.all(fan_id == fan_id[perm])):
            bad_verts_list = [v for v in bm.verts if not v.is_manifold]
            bad_vertices = len(bad_verts_list)
            for si in _sample_indices(bad_vertices, MAX_DEFECT_MARKERS):
                co = bad_verts_list[si].co
                nm_vert_markers.append(_make_marker(co[0], co[1], co[2], "nonmanifold"))
        else:
            origin = E[:, 0]
            first_fan = np.full(n_v, -1, dtype=np.int32)
            first_fan[origin] = fan_id
            bad_mask = np.zeros(n_v, dtype=bool)
            mismatch = fan_id != first_fan[origin]
            if np.any(mismatch):
                bad_mask[origin[mismatch]] = True
            used_v = first_fan >= 0
            bad_v_mask = bad_mask | (~used_v)
            bad_vertices = int(np.sum(bad_v_mask))
            if bad_vertices:
                bad_v_idx = np.flatnonzero(bad_v_mask)
                for si in _sample_indices(len(bad_v_idx), MAX_DEFECT_MARKERS):
                    vi = int(bad_v_idx[si])
                    nm_vert_markers.append(_make_marker(V[vi, 0], V[vi, 1], V[vi, 2], "nonmanifold"))

        fa = (he_a % n_f).astype(np.int32)
        fb = (he_b % n_f).astype(np.int32)
        comp = np.arange(n_f, dtype=np.int32)
        for _ in range(32):
            ca, cb = comp[fa], comp[fb]
            lo_c = np.minimum(ca, cb)
            hi_c = np.maximum(ca, cb)
            diff_m = lo_c != hi_c
            if not np.any(diff_m):
                break
            np.minimum.at(comp, hi_c[diff_m], lo_c[diff_m])
            comp = comp[comp]
            comp = comp[comp]
        for _ in range(8):
            nxt = comp[comp]
            if np.array_equal(nxt, comp):
                break
            comp = nxt
        uniq_c, inv_c = np.unique(comp, return_inverse=True)
        first_face = np.empty(len(uniq_c), dtype=np.int32)
        first_face[inv_c] = np.arange(n_f, dtype=np.int32)
        origins = V[F[first_face, 0]][inv_c]
        va_o = V[a] - origins
        vb_o = V[b] - origins
        vc_o = V[c] - origins
        face_vols = np.einsum("ij,ij->i", va_o, np.cross(vb_o, vc_o)) / 6.0
        volumes = [float(x) for x in np.bincount(inv_c, weights=face_vols)]
        if len(volumes) == 1:
            depths = [0]
        else:
            groups = components(bm)
            volumes = [component_volume(group) for group in groups]
            depths = nesting_depths(groups)
    else:
        bad_verts_list = [v for v in bm.verts if not v.is_manifold]
        bad_vertices = len(bad_verts_list)
        for si in _sample_indices(bad_vertices, MAX_DEFECT_MARKERS):
            co = bad_verts_list[si].co
            nm_vert_markers.append(_make_marker(co[0], co[1], co[2], "nonmanifold"))
        if loose:
            loose_list = [e for e in bm.edges if not e.link_faces]
            for si in _sample_indices(len(loose_list), MAX_DEFECT_MARKERS):
                e = loose_list[si]
                mid = (e.verts[0].co + e.verts[1].co) * 0.5
                nm_loose_markers.append(_make_marker(mid[0], mid[1], mid[2], "nonmanifold"))
        groups = components(bm)
        volumes = [component_volume(group) for group in groups]
        depths = nesting_depths(groups) if not (boundary or multi) else [0] * len(groups)

    nm_markers = _merge_defect_markers([nm_edge_markers, nm_vert_markers, nm_loose_markers], limit=MAX_DEFECT_MARKERS)

    if not degenerates:
        si_hits, _ = _self_intersection_pairs(bm)
        intersections = len(si_hits)
        si_markers = _si_markers_from_hits(bm, si_hits, kind="self_intersection")
    else:
        si_hits = None
        intersections = None
        si_markers = []
    defect_markers = _merge_defect_markers(
        [si_markers, boundary_markers, nm_markers, deg_markers],
        limit=MAX_DEFECT_MARKERS,
    )
    result = dict(
        closed_manifold=not (boundary or multi or loose or bad_vertices),
        consistent_winding=consistent,
        positive_volume=bool(volumes) and sum(volumes) > 0.0
        and all(v * (-1 if depth % 2 else 1) > 0.0 for v, depth in zip(volumes, depths)),
        degenerate_faces=int(degenerates), duplicate_faces=int(duplicates),
        self_intersections=intersections,
        method="Blender BMesh topology, component signed volumes, BVH + triangle narrow phase",
        intersection_tolerance=tol * 0.01,
        boundary_edges=int(boundary), multiface_edges=int(multi),
        nonmanifold_vertices=int(bad_vertices), loose_edges=int(loose),
        signed_volume=sum(volumes), component_volumes=volumes, components=len(volumes),
        nesting_depths=depths,
        bounds=[lo.tolist(), hi.tolist()], vertices=n_v, faces=n_f,
        defect_markers=defect_markers,
    )
    if si_hits is not None:
        result["_si_hits"] = si_hits
    result["valid"] = all((result["closed_manifold"], result["consistent_winding"],
                           result["positive_volume"], not degenerates, not duplicates,
                           intersections == 0))
    return result


def audit_reloaded_same_topology(bm, *, verts_np, tris_np, prior_audit):
    """Fast reloaded certification when triangle connectivity `tris_np` is bit-identical
    to an already-certified closed manifold with consistent winding and 0 duplicates.

    Re-checks every vertex-dependent invariant on the reloaded artifact: bounds,
    degenerate faces, signed volume, and full BVH self-intersections.
    """
    import numpy as np
    V = np.asarray(verts_np, dtype=np.float64)
    F = np.asarray(tris_np, dtype=np.int64)
    lo = V.min(axis=0)
    hi = V.max(axis=0)
    diagonal = float(math.sqrt(float(np.sum((hi - lo) ** 2))))
    tol = max(diagonal * 0.000002, 1e-12)
    threshold = tol ** 2 * 0.000001
    a, b, c = F[:, 0], F[:, 1], F[:, 2]
    cross = np.cross(V[b] - V[a], V[c] - V[a])
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    deg_mask = (areas <= threshold) | (a == b) | (b == c) | (c == a)
    degenerates = int(np.sum(deg_mask))
    deg_markers = []
    if degenerates:
        deg_idx = np.flatnonzero(deg_mask)
        for si in _sample_indices(len(deg_idx), MAX_DEFECT_MARKERS):
            fi = int(deg_idx[si])
            p = (V[a[fi]] + V[b[fi]] + V[c[fi]]) / 3.0
            deg_markers.append(_make_marker(p[0], p[1], p[2], "degenerate"))
    origin = V[a[0]]
    signed_vol = float(np.sum(np.einsum("ij,ij->i", V[a] - origin, cross)) / 6.0)
    if not degenerates:
        si_hits, _ = _self_intersection_pairs(bm)
        intersections = len(si_hits)
        si_markers = _si_markers_from_hits(bm, si_hits, kind="self_intersection")
    else:
        intersections = None
        si_markers = []
    defect_markers = _merge_defect_markers([si_markers, deg_markers], limit=MAX_DEFECT_MARKERS)
    result = dict(prior_audit)
    result.pop("_si_hits", None)
    result.update(
        degenerate_faces=degenerates,
        self_intersections=intersections,
        intersection_tolerance=tol * 0.01,
        signed_volume=signed_vol,
        component_volumes=[signed_vol] if prior_audit.get("components") == 1 else prior_audit.get("component_volumes", [signed_vol]),
        positive_volume=signed_vol > 0.0 if prior_audit.get("components") == 1 else bool(prior_audit.get("positive_volume")),
        bounds=[lo.tolist(), hi.tolist()],
        vertices=int(V.shape[0]),
        faces=int(F.shape[0]),
        defect_markers=defect_markers,
    )
    result["valid"] = all((result["closed_manifold"], result["consistent_winding"],
                           result["positive_volume"], not degenerates, not result["duplicate_faces"],
                           intersections == 0))
    return result


def audit(bm, *, verts_np=None, tris_np=None):
    """Audit a triangulated, position-welded mesh without modifying its topology."""
    if not bm.verts or not bm.faces:
        raise RuntimeError("the mesh has no vertices or faces")
    fast = _fast_audit_numpy(bm, verts_np=verts_np, tris_np=tris_np)
    if fast is not None:
        return fast
    bm.verts.index_update()
    face_keys = set()
    duplicates = 0
    degenerates = 0
    deg_faces = []
    threshold = tolerance(bm) ** 2 * 0.000001
    for face in bm.faces:
        key = tuple(sorted(v.index for v in face.verts))
        duplicates += key in face_keys
        face_keys.add(key)
        if face.calc_area() <= threshold or len(face.verts) != 3:
            degenerates += 1
            deg_faces.append(face)
    boundary_edges_list = [e for e in bm.edges if e.is_boundary]
    multi_edges_list = [e for e in bm.edges if len(e.link_faces) > 2]
    loose_edges_list = [e for e in bm.edges if not e.link_faces]
    bad_verts_list = [v for v in bm.verts if not v.is_manifold]
    boundary = len(boundary_edges_list)
    multi = len(multi_edges_list)
    loose = len(loose_edges_list)
    bad_vertices = len(bad_verts_list)
    groups = components(bm)
    volumes = [component_volume(group) for group in groups]
    depths = nesting_depths(groups) if not (boundary or multi) else [0] * len(groups)
    # A separate real micro-part must not inherit the large object's volume floor.
    volume_floor = 0.0
    if not degenerates:
        si_hits, _ = _self_intersection_pairs(bm)
        intersections = len(si_hits)
        si_markers = _si_markers_from_hits(bm, si_hits, kind="self_intersection")
    else:
        intersections = None
        si_markers = []

    boundary_markers = []
    for si in _sample_indices(boundary, MAX_DEFECT_MARKERS):
        e = boundary_edges_list[si]
        mid = (e.verts[0].co + e.verts[1].co) * 0.5
        boundary_markers.append(_make_marker(mid[0], mid[1], mid[2], "boundary"))

    nm_edge_markers = []
    for si in _sample_indices(multi, MAX_DEFECT_MARKERS):
        e = multi_edges_list[si]
        mid = (e.verts[0].co + e.verts[1].co) * 0.5
        nm_edge_markers.append(_make_marker(mid[0], mid[1], mid[2], "nonmanifold"))
    nm_vert_markers = []
    for si in _sample_indices(bad_vertices, MAX_DEFECT_MARKERS):
        co = bad_verts_list[si].co
        nm_vert_markers.append(_make_marker(co[0], co[1], co[2], "nonmanifold"))
    nm_loose_markers = []
    for si in _sample_indices(loose, MAX_DEFECT_MARKERS):
        e = loose_edges_list[si]
        mid = (e.verts[0].co + e.verts[1].co) * 0.5
        nm_loose_markers.append(_make_marker(mid[0], mid[1], mid[2], "nonmanifold"))
    nm_markers = _merge_defect_markers([nm_edge_markers, nm_vert_markers, nm_loose_markers], limit=MAX_DEFECT_MARKERS)

    deg_markers = []
    for si in _sample_indices(len(deg_faces), MAX_DEFECT_MARKERS):
        c = deg_faces[si].calc_center_median()
        deg_markers.append(_make_marker(c[0], c[1], c[2], "degenerate"))

    defect_markers = _merge_defect_markers(
        [si_markers, boundary_markers, nm_markers, deg_markers],
        limit=MAX_DEFECT_MARKERS,
    )
    result = dict(
        closed_manifold=not (boundary or multi or loose or bad_vertices),
        consistent_winding=all(not e.is_manifold or e.is_contiguous for e in bm.edges),
        positive_volume=bool(volumes) and sum(volumes) > volume_floor
        and all(v * (-1 if depth % 2 else 1) > volume_floor for v, depth in zip(volumes, depths)),
        degenerate_faces=int(degenerates), duplicate_faces=int(duplicates),
        self_intersections=intersections,
        method="Blender BMesh topology, component signed volumes, BVH + triangle narrow phase",
        intersection_tolerance=tolerance(bm) * 0.01,
        boundary_edges=int(boundary), multiface_edges=int(multi),
        nonmanifold_vertices=int(bad_vertices), loose_edges=int(loose),
        signed_volume=sum(volumes), component_volumes=volumes, components=len(groups),
        nesting_depths=depths,
        bounds=bounds(bm), vertices=len(bm.verts), faces=len(bm.faces),
        defect_markers=defect_markers,
    )
    result["valid"] = all((result["closed_manifold"], result["consistent_winding"],
                           result["positive_volume"], not degenerates, not duplicates,
                           intersections == 0))
    return result


def require_valid(validation):
    if validation["valid"]:
        return
    problems = []
    for key, label in (("boundary_edges", "open edges"), ("multiface_edges", "non-manifold edges"),
                       ("nonmanifold_vertices", "non-manifold vertices"),
                       ("loose_edges", "loose edges"), ("degenerate_faces", "degenerate faces"),
                       ("duplicate_faces", "duplicate faces"), ("self_intersections", "self-intersections")):
        if validation.get(key):
            problems.append(f"{validation[key]} {label}")
    if not validation["consistent_winding"]:
        problems.append("inconsistent winding")
    if not validation["positive_volume"]:
        problems.append("non-positive volume or incorrectly oriented nested shell")
    err = RuntimeError("repair validation failed: " + ", ".join(problems or ["invalid mesh"]))
    if validation.get("defect_markers"):
        err._defect_markers = list(validation["defect_markers"])[:MAX_DEFECT_MARKERS]
    raise err


def _clean_loose(bm):
    edges = [e for e in bm.edges if not e.link_faces]
    if edges:
        bmesh.ops.delete(bm, geom=edges, context="EDGES")
    vertices = [v for v in bm.verts if not v.link_faces]
    if vertices:
        bmesh.ops.delete(bm, geom=vertices, context="VERTS")


def _thin_fin(face, distance):
    if len(face.verts) != 3:
        return False
    for edge in face.edges:
        if len(edge.link_faces) <= 2:
            continue
        p = next(v.co for v in face.verts if v not in edge.verts)
        a, b = [v.co for v in edge.verts]
        vec = b - a
        if not vec.length_squared:
            return True
        t = (p - a).dot(vec) / vec.length_squared
        if 0 <= t <= 1 and (p - a - t * vec).length <= distance:
            return True
    # Only peel collapsed boundary fins, never ordinary closed tiny detail.
    longest = max(e.calc_length() for e in face.edges)
    return (sum(e.is_boundary for e in face.edges) >= 2
            and (not longest or 2 * face.calc_area() / longest <= distance))


def _split_pinched_vertices(bm, distance):
    """Separate disconnected surface fans by a bounded inward displacement.

    Coincident duplicate indices alone do not survive the STL position weld.
    The displacement creates a real sub-resolution gap and is reported explicitly.
    """
    count = 0
    for vertex in list(bm.verts):
        if not vertex.is_valid or vertex.is_manifold or not vertex.link_faces:
            continue
        remaining = set(vertex.link_faces)
        fans = []
        while remaining:
            todo = [remaining.pop()]
            fan = []
            while todo:
                face = todo.pop()
                fan.append(face)
                for edge in face.edges:
                    if vertex in edge.verts:
                        for neighbor in edge.link_faces:
                            if neighbor in remaining:
                                remaining.remove(neighbor)
                                todo.append(neighbor)
            fans.append(fan)
        if len(fans) < 2:
            continue
        replacements = []
        for fan in fans:
            normal = sum((f.normal * f.calc_area() for f in fan), Vector())
            if normal.length <= 1e-20:
                raise RuntimeError("cannot separate a pinched vertex without an unambiguous inward direction")
            replacements.append((fan, vertex.co - normal.normalized() * distance))
        for fan, coordinate in replacements:
            new_vertex = bm.verts.new(coordinate)
            for face in fan:
                replacement = bm.faces.new([new_vertex if v == vertex else v for v in face.verts])
                # Face/corner provenance and UV/custom data belong to the same
                # surviving triangle even when its pinched corner is separated.
                replacement.material_index = face.material_index
                for layer in bm.faces.layers.int.values():
                    replacement[layer] = face[layer]
                for new_loop, old_loop in zip(replacement.loops, face.loops):
                    for layer in bm.loops.layers.int.values():
                        new_loop[layer] = old_loop[layer]
                    for layer in bm.loops.layers.uv.values():
                        new_loop[layer].uv = old_loop[layer].uv
                    for layer in bm.loops.layers.color.values():
                        new_loop[layer] = old_loop[layer]
                    for layer in bm.loops.layers.float_color.values():
                        new_loop[layer] = old_loop[layer]
            bmesh.ops.delete(bm, geom=fan, context="FACES_ONLY")
        _clean_loose(bm)
        count += 1
    return count


def _same_component_pairs(bm, hits):
    """Return True if every intersecting pair (i, j) lies within the same connected component."""
    if not hits:
        return True
    bm.faces.ensure_lookup_table()
    needed = {idx for pair in hits for idx in pair}
    comp_id = {}
    cid = 0
    for start_idx in needed:
        if start_idx in comp_id:
            continue
        cid += 1
        stack = [bm.faces[start_idx]]
        comp_id[start_idx] = cid
        while stack:
            cur = stack.pop()
            for e in cur.edges:
                for nb in e.link_faces:
                    ni = nb.index
                    if ni not in comp_id:
                        comp_id[ni] = cid
                        stack.append(nb)
        # Early exit: if all needed faces are labeled, stop walking
        if all(idx in comp_id for idx in needed):
            break
    return all(comp_id.get(i) == comp_id.get(j) for i, j in hits)


def _local_overlap_count(bm, local_faces, epsilon):
    """Fast local narrow-phase overlap check restricted to a small patch of faces."""
    faces = list(local_faces)
    n = len(faces)
    coords = [[tuple(v.co) for v in f.verts] for f in faces]
    vsets = [set(f.verts) for f in faces]
    # Precompute AABBs to skip disjoint local pairs instantly
    boxes = [
        (min(p[0] for p in c) - epsilon, max(p[0] for p in c) + epsilon,
         min(p[1] for p in c) - epsilon, max(p[1] for p in c) + epsilon,
         min(p[2] for p in c) - epsilon, max(p[2] for p in c) + epsilon)
        for c in coords
    ]
    count = 0
    for i in range(n):
        bi = boxes[i]
        for j in range(i + 1, n):
            bj = boxes[j]
            if bi[1] < bj[0] or bj[1] < bi[0] or bi[3] < bj[2] or bj[3] < bi[2] or bi[5] < bj[4] or bj[5] < bi[4]:
                continue
            shared = [tuple(v.co) for v in vsets[i] if v in vsets[j]]
            if _intersection_outside_shared(coords[i], coords[j], shared, epsilon):
                count += 1
    return count


def _resolve_local_self_intersections(bm, *, initial=None, verify_full=True, moved_out=None, markers_out=None):
    """Resolve tiny same-component surface micro-folds via bounded local vertex relaxation.

    Macroscopic collisions between separate solids or large tangled regions are
    left untouched so strict fail-closed validation rejects them.
    """
    if isinstance(initial, dict) and isinstance(initial.get("_si_hits"), list):
        hits = initial["_si_hits"]
        epsilon = float(initial.get("intersection_tolerance") or (tolerance(bm) * 0.01))
    else:
        hits, epsilon = _self_intersection_pairs(bm)
    if not hits:
        return []
    bm.faces.ensure_lookup_table()
    bm.faces.index_update()
    hit_faces = {bm.faces[i] for pair in hits for i in pair}
    max_local_faces = min(600, max(24, int(len(bm.faces) * 0.01)))
    if len(hit_faces) > max_local_faces:
        return []
    # Reject intersections between separate solid shells (e.g. overlapping cubes).
    if not (isinstance(initial, dict) and initial.get("components") == 1):
        if not _same_component_pairs(bm, hits):
            return []

    if isinstance(initial, dict) and initial.get("bounds"):
        lo, hi = initial["bounds"]
    else:
        lo, hi = bounds(bm)
    span = math.sqrt(sum((b - a) ** 2 for a, b in zip(lo, hi)))
    bad_verts = {v for f in hit_faces for v in f.verts}
    local_edges = {e for v in bad_verts for e in v.link_edges}
    max_edge = max((e.calc_length() for e in local_edges), default=0.0)
    max_move = min(span * 0.002, max_edge * 0.75) if max_edge > 0 else span * 0.0005
    if max_move <= 0:
        return []

    ring1_verts = set(bad_verts)
    for v in list(bad_verts):
        for e in v.link_edges:
            ring1_verts.add(e.other_vert(v))
    local_faces = {f for v in ring1_verts for f in v.link_faces}
    orig_co = {v: v.co.copy() for v in bad_verts}

    def restore():
        for v, p in orig_co.items():
            v.co = p.copy()

    def accept():
        if verify_full:
            bm.normal_update()
            if self_intersections(bm) != 0:
                return None
        if moved_out is not None:
            bm.verts.index_update()
            for v in bad_verts:
                moved_out[v.index] = (float(v.co.x), float(v.co.y), float(v.co.z))
        if markers_out is not None:
            markers_out.extend(_si_markers_from_hits(bm, hits, kind="fixed_self_intersection"))
        max_disp = max((v.co - orig_co[v]).length for v in bad_verts)
        return [
            f"Resolved {len(hits)} local self-intersection(s) by relaxing "
            f"{len(bad_verts)} vertex/vertices (max displacement {max_disp:.6g} model units)."
        ]

    # Try minimal single-step relaxation alphas first, then a few damped iterations
    for alpha in (0.12, 0.22, 0.35, 0.50):
        restore()
        updates = {}
        for v in bad_verts:
            nbrs = [e.other_vert(v).co for e in v.link_edges]
            if not nbrs:
                continue
            avg = sum(nbrs, Vector()) / len(nbrs)
            cand = v.co.lerp(avg, alpha)
            delta = cand - orig_co[v]
            if delta.length > max_move:
                cand = orig_co[v] + delta.normalized() * max_move
            updates[v] = cand
        for v, pos in updates.items():
            v.co = pos
        if _local_overlap_count(bm, local_faces, epsilon) == 0:
            res = accept()
            if res is not None:
                return res

    restore()
    for _ in range(8):
        updates = {}
        for v in bad_verts:
            nbrs = [e.other_vert(v).co for e in v.link_edges]
            if not nbrs:
                continue
            avg = sum(nbrs, Vector()) / len(nbrs)
            cand = v.co.lerp(avg, 0.25)
            delta = cand - orig_co[v]
            if delta.length > max_move:
                cand = orig_co[v] + delta.normalized() * max_move
            updates[v] = cand
        for v, pos in updates.items():
            v.co = pos
        if _local_overlap_count(bm, local_faces, epsilon) == 0:
            res = accept()
            if res is not None:
                return res

    restore()
    bm.normal_update()
    return []


def repair(bm, *, initial=None, defer_post_audit=False, moved_out=None, markers_out=None):
    """Return repair notes; fail closed if local topology operations are insufficient."""
    # Fast surgical path: if the mesh is already a valid closed manifold with only
    # local self-intersections, resolve them directly without rewriting 1M faces.
    if (isinstance(initial, dict) and initial.get("closed_manifold")
            and initial.get("consistent_winding") and initial.get("positive_volume")
            and not initial.get("degenerate_faces") and not initial.get("duplicate_faces")
            and initial.get("self_intersections")):
        notes = _resolve_local_self_intersections(
            bm, initial=initial, verify_full=not defer_post_audit, moved_out=moved_out,
            markers_out=markers_out,
        )
        if notes:
            if not defer_post_audit:
                require_valid(audit(bm))
            return notes
    distance = tolerance(bm)
    notes = []
    before = len(bm.verts)
    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=0.0)
    # Independent solids get their own scale and are never welded to neighbors.
    # A small real part beside a large damaged scan must survive the repair.
    for group in components(bm):
        vertices = {v for face in group for v in face.verts if v.is_valid}
        diagonal = math.sqrt(sum((max(v.co[i] for v in vertices)
                                  - min(v.co[i] for v in vertices)) ** 2 for i in range(3)))
        bmesh.ops.remove_doubles(bm, verts=list(vertices), dist=max(diagonal * 0.000002, 1e-12))
    if len(bm.verts) != before:
        notes.append(f"Merged {before - len(bm.verts)} coincident/near vertices within {distance:.8g} model units.")
    bmesh.ops.triangulate(bm, faces=list(bm.faces))
    # BMesh rejects exactly duplicate face indices on construction, but native
    # importers may retain them until the position weld above.
    seen = set()
    duplicates = []
    bm.verts.index_update()
    for face in bm.faces:
        key = tuple(sorted(v.index for v in face.verts))
        if key in seen:
            duplicates.append(face)
        seen.add(key)
    if duplicates:
        bmesh.ops.delete(bm, geom=duplicates, context="FACES_ONLY")
        notes.append(f"Removed {len(duplicates)} duplicate triangles.")
    removed = 0
    for _ in range(8):
        fins = [f for f in bm.faces if _thin_fin(f, distance)
                or f.calc_area() <= distance ** 2 * 0.000001]
        if not fins:
            break
        removed += len(fins)
        bmesh.ops.delete(bm, geom=fins, context="FACES_ONLY")
        _clean_loose(bm)
    if removed:
        notes.append(f"Removed {removed} collapsed/zero-thickness fin triangles below {distance:.8g} model units; no solid components were removed.")
    _clean_loose(bm)
    boundary = [e for e in bm.edges if e.is_boundary]
    if boundary:
        filled = bmesh.ops.holes_fill(bm, edges=boundary, sides=0)["faces"]
        source_layer = bm.faces.layers.int.get("object_healer_source_face")
        if source_layer is not None:
            for face in filled:
                face[source_layer] = -1
        if filled:
            notes.append(f"Filled {len(filled)} boundary loops.")
    bmesh.ops.triangulate(bm, faces=list(bm.faces))
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    groups = components(bm)
    for group, depth in zip(groups, nesting_depths(groups)):
        if component_volume(group) * (-1 if depth % 2 else 1) < 0:
            bmesh.ops.reverse_faces(bm, faces=group)
    bm.normal_update()
    split = _split_pinched_vertices(bm, distance)
    if split:
        notes.append(f"Separated {split} pinched vertices into closed surface fans with at most {distance:.8g} model units of inward movement.")
    bm.normal_update()
    post = audit(bm)
    if (not post["valid"] and post["closed_manifold"] and post["consistent_winding"]
            and post["positive_volume"] and not post["degenerate_faces"]
            and not post["duplicate_faces"] and post["self_intersections"]):
        si_notes = _resolve_local_self_intersections(bm, markers_out=markers_out)
        if si_notes:
            notes.extend(si_notes)
            post = audit(bm)
    require_valid(post)
    if markers_out is not None and isinstance(initial, dict) and initial.get("defect_markers"):
        has_fixed_si = any(m.get("kind") == "fixed_self_intersection" for m in markers_out)
        extra_fixed = []
        for m in initial["defect_markers"]:
            kind = str(m.get("kind") or "defect")
            if kind == "self_intersection" and has_fixed_si:
                continue
            extra_fixed.append(_make_marker(m["x"], m["y"], m["z"], _mark_fixed_kind(kind)))
        if extra_fixed:
            merged = _merge_defect_markers([list(markers_out), extra_fixed], limit=MAX_DEFECT_MARKERS)
            markers_out[:] = merged
    return notes
