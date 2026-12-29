"""Blender-side local repair, with success gated on the saved and reloaded artifact.

    blender --background --factory-startup --python heal.py -- IN --output OUT
    blender --background --factory-startup --python heal.py -- --mesh-json IN --mesh-json-output OUT

The JSON boundary repairs one mesh resource without flattening a 3MF package.
No voxelization, decimation, smoothing or solid-component removal is performed.
Unresolved defects fail without replacing an existing destination.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
import struct
import sys
import tempfile

import bmesh
import bpy

# Load our companion from the installed script location, never the caller's cwd.
_spec = importlib.util.spec_from_file_location(
    "object_healer_mesh_repair", os.path.join(os.path.dirname(__file__), "_mesh_repair.py"))
geometry = importlib.util.module_from_spec(_spec)
# Blender runs its own interpreter. Caching the helper beside this script
# would add an unsigned file to Fettle.app and invalidate its code signature.
_previous_bytecode_setting = sys.dont_write_bytecode
try:
    sys.dont_write_bytecode = True
    _spec.loader.exec_module(geometry)
finally:
    sys.dont_write_bytecode = _previous_bytecode_setting

MIN_BLENDER = (4, 0, 0)
RESULT_PREFIX = "OBJECT_HEALER_RESULT "

# An OBJ does not say which way is up. Slicers and Fettle's own preview take its numbers as they
# stand, Z up like an STL, so both directions keep them; Blender's default would turn the part
# on its side whenever the input and output formats differ.
IMPORTERS = {
    ".obj": lambda p: bpy.ops.wm.obj_import(filepath=p, forward_axis="Y", up_axis="Z"),
    ".stl": lambda p: bpy.ops.wm.stl_import(filepath=p),
    ".ply": lambda p: bpy.ops.wm.ply_import(filepath=p),
    ".glb": lambda p: bpy.ops.import_scene.gltf(filepath=p),
    ".gltf": lambda p: bpy.ops.import_scene.gltf(filepath=p),
}
EXPORTERS = {
    ".obj": lambda p: bpy.ops.wm.obj_export(
        filepath=p, export_selected_objects=True,
        export_materials=False, forward_axis="Y", up_axis="Z"),
    ".stl": lambda p: bpy.ops.wm.stl_export(filepath=p, export_selected_objects=True),
    ".ply": lambda p: bpy.ops.wm.ply_export(filepath=p, export_selected_objects=True),
    ".glb": lambda p: bpy.ops.export_scene.gltf(filepath=p, use_selection=True, export_format="GLB"),
    ".gltf": lambda p: bpy.ops.export_scene.gltf(filepath=p, use_selection=True, export_format="GLTF_SEPARATE"),
}


def report(status, path, out=None, verts=None, faces=None, reason=None, validation=None, notes=None,
           provenance_output=None, provenance_sha256=None):
    if status == "ok":
        print(f"OK:{out}:{verts}:{faces}", flush=True)
    else:
        print(f"{status.upper()}:{path}:{reason}", flush=True)
    result = {"status": status, "input": path, "output": out,
              "vertices": verts, "faces": faces, "reason": reason,
              "validation": validation, "notes": notes or [],
              "provenance_output": provenance_output, "provenance_sha256": provenance_sha256}
    print(RESULT_PREFIX + json.dumps(result), flush=True)


def default_output(input_path):
    stem, ext = os.path.splitext(input_path)
    return stem + "_healed" + ext


def imported_object(input_path, extension):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if "FINISHED" not in IMPORTERS[extension](input_path):
        raise RuntimeError("Blender cancelled the import")
    meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
    if not meshes:
        raise RuntimeError("no mesh in the file")
    bpy.ops.object.select_all(action="DESELECT")
    for obj in meshes:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = meshes[0]
    if len(meshes) > 1:
        bpy.ops.object.join()
    obj = bpy.context.active_object
    # Geometry validation and export use the same world coordinates.
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    return obj


def object_bmesh(obj, *, weld=False):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    # Normal/UV seams in OBJ and glTF split indices at exactly the same position.
    # Only exact-position welding is allowed during validation, never repair.
    if weld:
        bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=0.0)
    bmesh.ops.triangulate(bm, faces=list(bm.faces))
    return bm


def check_preserved_bounds(before, after, allowed):
    if any(abs(a - b) > allowed * 2 for aa, bb in zip(before, after) for a, b in zip(aa, bb)):
        raise RuntimeError("repair would change the model's bounds beyond the local repair tolerance")


def _audit_saved_stl(path):
    """STL import quietly discards duplicate triangles; audit the real bytes first."""
    with open(path, "rb") as stream:
        data = stream.read()
    if len(data) < 84:
        raise RuntimeError("saved STL is missing its binary header")
    count = struct.unpack_from("<I", data, 80)[0]
    if len(data) != 84 + 50 * count:
        raise RuntimeError("saved STL triangle count does not match its payload")
    seen = set()
    for record in struct.iter_unpack("<12fH", data[84:]):
        coordinates = record[3:12]
        if not all(math.isfinite(n) for n in coordinates):
            raise RuntimeError("saved STL contains a non-finite vertex")
        triangle = [tuple(coordinates[i:i + 3]) for i in (0, 3, 6)]
        key = tuple(sorted(triangle))
        if key in seen:
            raise RuntimeError("saved STL contains duplicate triangles")
        seen.add(key)
        a, b, c = triangle
        cross = geometry._cross(geometry._sub(b, a), geometry._sub(c, a))
        if not geometry._dot(cross, cross):
            raise RuntimeError("saved STL contains a degenerate triangle")
    return count


def _export_validated(obj, output_path, original_bounds, allowed):
    extension = os.path.splitext(output_path)[1].lower()
    folder = os.path.dirname(os.path.abspath(output_path))
    # Staging beside the destination makes the final os.replace atomic. glTF
    # sidecars receive a unique stem, preventing overwrites of old project data.
    with tempfile.TemporaryDirectory(prefix=".object-healer-", dir=folder) as staged:
        filename = os.path.basename(output_path)
        if extension == ".gltf":
            filename = "mesh-" + os.path.basename(staged).removeprefix(".object-healer-") + ".gltf"
        candidate = os.path.join(staged, filename)
        if "FINISHED" not in EXPORTERS[extension](candidate):
            raise RuntimeError("Blender cancelled the export")
        if not os.path.isfile(candidate) or os.path.getsize(candidate) <= 0:
            raise RuntimeError("Blender did not write a nonempty output file")
        triangle_count = _audit_saved_stl(candidate) if extension == ".stl" else None
        reloaded = imported_object(candidate, extension)
        bm = object_bmesh(reloaded, weld=True)
        try:
            validation = geometry.audit(bm)
            validation.pop("_si_hits", None)
            geometry.require_valid(validation)
            if triangle_count is not None and validation["faces"] != triangle_count:
                raise RuntimeError("saved STL importer changed the triangle count")
            check_preserved_bounds(original_bounds, validation["bounds"], allowed)
        finally:
            bm.free()
        promoted_sidecars = []
        try:
            for name in os.listdir(staged):
                source = os.path.join(staged, name)
                if source == candidate:
                    continue
                target = os.path.join(folder, name)
                if os.path.exists(target):
                    raise RuntimeError("an export sidecar already exists; refusing to overwrite it")
                os.replace(source, target)
                promoted_sidecars.append(target)
            os.replace(candidate, output_path)
        except Exception:
            for path in promoted_sidecars:
                if os.path.isfile(path):
                    os.unlink(path)
            raise
    validation["saved_and_reloaded"] = True
    return validation


def _finalize_defect_markers(validation, initial_markers, fixed_markers):
    """Attach JSON-safe initial/remaining/fixed and display defect_markers to validation."""
    limit = geometry.MAX_DEFECT_MARKERS
    init_list = list(initial_markers or [])[:limit]
    remaining_list = list(validation.get("defect_markers") or [])[:limit]
    fixed_list = list(fixed_markers or [])[:limit]
    if not fixed_list and init_list and validation.get("valid"):
        fixed_list = [
            geometry._make_marker(m["x"], m["y"], m["z"], geometry._mark_fixed_kind(m.get("kind")))
            for m in init_list
        ]
    validation["defect_markers"] = geometry._merge_defect_markers(
        [remaining_list, fixed_list], limit=limit,
    )
    validation["initial_defect_markers"] = init_list
    validation["remaining_defect_markers"] = remaining_list
    validation["fixed_defect_markers"] = fixed_list
    return validation


def _attach_error_markers(exc, initial_markers):
    if initial_markers:
        if not getattr(exc, "_defect_markers", None):
            exc._defect_markers = list(initial_markers)[:geometry.MAX_DEFECT_MARKERS]
        if not getattr(exc, "_initial_defect_markers", None):
            exc._initial_defect_markers = list(initial_markers)[:geometry.MAX_DEFECT_MARKERS]


def heal(input_path, output_path):
    in_ext = os.path.splitext(input_path)[1].lower()
    out_ext = os.path.splitext(output_path)[1].lower()
    if in_ext not in IMPORTERS:
        report("skip", input_path, reason=f"unsupported format {in_ext or '(none)'}")
        return False
    if out_ext not in EXPORTERS:
        report("skip", input_path, reason=f"unsupported output format {out_ext or '(none)'}")
        return False
    if os.path.realpath(input_path) == os.path.realpath(output_path):
        raise RuntimeError("the output would overwrite the input")
    obj = imported_object(input_path, in_ext)
    if in_ext == ".obj":
        # An untrusted .mtl may reference arbitrary local images.
        obj.data.materials.clear()
    bm = object_bmesh(obj, weld=True)
    initial_markers = []
    fixed_markers = []
    try:
        original_bounds = geometry.bounds(bm)
        allowed = geometry.tolerance(bm)
        initial = geometry.audit(bm)
        initial_markers = list(initial.get("defect_markers") or [])
        notes = [] if initial["valid"] else geometry.repair(bm, initial=initial, markers_out=fixed_markers)
        validation = geometry.audit(bm)
        validation.pop("_si_hits", None)
        geometry.require_valid(validation)
        check_preserved_bounds(original_bounds, validation["bounds"], allowed)
        bm.to_mesh(obj.data)
        obj.data.update()
    except RuntimeError as exc:
        _attach_error_markers(exc, initial_markers)
        raise
    finally:
        bm.free()
    try:
        validation = _export_validated(obj, output_path, original_bounds, allowed)
    except RuntimeError as exc:
        _attach_error_markers(exc, initial_markers)
        raise
    _finalize_defect_markers(validation, initial_markers, fixed_markers)
    notes.append("Saved output was reimported and passed topology, winding, volume and self-intersection checks.")
    report("ok", input_path, out=output_path, verts=validation["vertices"],
           faces=validation["faces"], validation=validation, notes=notes)
    return True


def _mesh_payload(path):
    with open(path, encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload, dict) or set(payload) != {"vertices", "triangles"}:
        raise RuntimeError("mesh JSON must contain exactly vertices and triangles")
    vertices, triangles = payload["vertices"], payload["triangles"]
    if not isinstance(vertices, list) or not vertices or not isinstance(triangles, list) or not triangles:
        raise RuntimeError("mesh JSON has no vertices or triangles")
    for vertex in vertices:
        if (not isinstance(vertex, list) or len(vertex) != 3
                or any(type(n) not in (float, int) or not math.isfinite(n) for n in vertex)):
            raise RuntimeError("mesh JSON contains an invalid vertex")
    for triangle in triangles:
        if (not isinstance(triangle, list) or len(triangle) != 3
                or any(type(i) is not int or i < 0 or i >= len(vertices) for i in triangle)):
            raise RuntimeError("mesh JSON contains an invalid triangle")
    return payload


BIN_MAGIC = b"FMB1"


def _read_mesh_bin(path):
    """Read compact binary mesh payload: b'FMB1' + uint32 n_v + uint32 n_f + float64[n_v,3] + uint32[n_f,3]."""
    import numpy as np
    with open(path, "rb") as stream:
        data = stream.read()
    if len(data) < 12 or data[:4] != BIN_MAGIC:
        raise RuntimeError("mesh binary has invalid header")
    n_v, n_f = struct.unpack_from("<II", data, 4)
    if n_v == 0 or n_f == 0:
        raise RuntimeError("mesh binary has no vertices or triangles")
    v_bytes = n_v * 3 * 8
    f_bytes = n_f * 3 * 4
    if len(data) != 12 + v_bytes + f_bytes:
        raise RuntimeError("mesh binary payload size mismatch")
    verts = np.frombuffer(data, dtype="<f8", count=n_v * 3, offset=12).reshape(n_v, 3).copy()
    tris = np.frombuffer(data, dtype="<u4", count=n_f * 3, offset=12 + v_bytes).reshape(n_f, 3).copy()
    if not np.all(np.isfinite(verts)):
        raise RuntimeError("mesh binary contains a non-finite vertex")
    if int(tris.max()) >= n_v:
        raise RuntimeError("mesh binary contains an invalid triangle index")
    return verts, tris


def _write_mesh_bin(path, verts, tris):
    import numpy as np
    v_arr = np.ascontiguousarray(verts, dtype="<f8")
    f_arr = np.ascontiguousarray(tris, dtype="<u4")
    if v_arr.ndim != 2 or v_arr.shape[1] != 3 or f_arr.ndim != 2 or f_arr.shape[1] != 3:
        raise RuntimeError("invalid mesh binary array shape")
    header = BIN_MAGIC + struct.pack("<II", v_arr.shape[0], f_arr.shape[0])
    with open(path, "wb") as stream:
        stream.write(header)
        stream.write(v_arr.tobytes())
        stream.write(f_arr.tobytes())


def _arrays_bmesh(verts, tris):
    """Build BMesh directly from numpy arrays via foreach_set (~5x faster than from_pydata)."""
    import numpy as np
    n_v = int(verts.shape[0])
    n_f = int(tris.shape[0])
    mesh = bpy.data.meshes.new("resource")
    mesh.vertices.add(n_v)
    mesh.vertices.foreach_set("co", np.ascontiguousarray(verts, dtype=np.float32).ravel())
    mesh.loops.add(n_f * 3)
    mesh.loops.foreach_set("vertex_index", np.ascontiguousarray(tris, dtype=np.int32).ravel())
    mesh.polygons.add(n_f)
    mesh.polygons.foreach_set("loop_start", np.arange(0, n_f * 3, 3, dtype=np.int32))
    mesh.polygons.foreach_set("loop_total", np.full(n_f, 3, dtype=np.int32))
    mesh.update()
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bpy.data.meshes.remove(mesh)
    return bm


def _bmesh_to_arrays(bm):
    """Extract float64 vertex coordinates and uint32 triangle indices from BMesh via foreach_get."""
    import numpy as np
    n_v = len(bm.verts)
    n_f = len(bm.faces)
    mesh = bpy.data.meshes.new("resource_out")
    try:
        bm.to_mesh(mesh)
        v_flat = np.empty(n_v * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", v_flat)
        f_flat = np.empty(n_f * 3, dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", f_flat)
    finally:
        bpy.data.meshes.remove(mesh)
    return v_flat.reshape(n_v, 3), f_flat.reshape(n_f, 3).astype(np.uint32)


def heal_mesh_bin(input_path, output_path):
    """Fast binary mesh-resource repair/validation boundary (zero JSON overhead)."""
    if os.path.realpath(input_path) == os.path.realpath(output_path):
        raise RuntimeError("the output would overwrite the input")
    orig_verts, orig_tris = _read_mesh_bin(input_path)
    lo = orig_verts.min(axis=0).tolist()
    hi = orig_verts.max(axis=0).tolist()
    original_bounds = [lo, hi]
    diagonal = math.sqrt(sum((b - a) ** 2 for a, b in zip(lo, hi)))
    allowed = max(diagonal * 0.000002, 1e-12)
    bm = _arrays_bmesh(orig_verts, orig_tris)
    initial_markers = []
    fixed_markers = []
    try:
        initial = geometry.audit(bm, verts_np=orig_verts, tris_np=orig_tris)
        initial_markers = list(initial.get("defect_markers") or [])
        notes = []
        if not initial["valid"]:
            moved_out = {}
            notes = geometry.repair(
                bm, initial=initial, defer_post_audit=True,
                moved_out=moved_out, markers_out=fixed_markers,
            )
            if moved_out and len(bm.verts) == len(orig_verts) and len(bm.faces) == len(orig_tris):
                # Surgical micro-fold update: preserve exact float64 precision on all
                # untouched vertices and avoid rebuilding a 1M-face bpy.Mesh just to read 14 coords.
                out_verts = orig_verts.copy()
                for v_idx, coord in moved_out.items():
                    out_verts[v_idx] = coord
                out_tris = orig_tris
            else:
                out_verts, out_tris = _bmesh_to_arrays(bm)
        else:
            # Preserve exact float64 coordinates and original indices on valid meshes.
            out_verts, out_tris = orig_verts, orig_tris
    except RuntimeError as exc:
        _attach_error_markers(exc, initial_markers)
        raise
    finally:
        bm.free()
    folder = os.path.dirname(os.path.abspath(output_path))
    with tempfile.TemporaryDirectory(prefix=".object-healer-", dir=folder) as staged:
        candidate = os.path.join(staged, "mesh.fmb")
        _write_mesh_bin(candidate, out_verts, out_tris)
        re_verts, re_tris = _read_mesh_bin(candidate)
        import numpy as np
        if (initial["valid"]
                and np.array_equal(re_verts, orig_verts)
                and np.array_equal(re_tris, orig_tris)):
            validation = dict(initial)
            validation.pop("_si_hits", None)
            geometry.require_valid(validation)
            check_preserved_bounds(original_bounds, validation["bounds"], allowed)
        else:
            reloaded = _arrays_bmesh(re_verts, re_tris)
            try:
                same_topo = (
                    initial.get("closed_manifold")
                    and initial.get("consistent_winding")
                    and not initial.get("duplicate_faces")
                    and initial.get("components") == 1
                    and np.array_equal(re_tris, orig_tris)
                )
                if same_topo:
                    validation = geometry.audit_reloaded_same_topology(
                        reloaded, verts_np=re_verts, tris_np=re_tris, prior_audit=initial,
                    )
                else:
                    validation = geometry.audit(reloaded, verts_np=re_verts, tris_np=re_tris)
                    validation.pop("_si_hits", None)
                geometry.require_valid(validation)
                check_preserved_bounds(original_bounds, validation["bounds"], allowed)
            except RuntimeError as exc:
                _attach_error_markers(exc, initial_markers)
                raise
            finally:
                reloaded.free()
        os.replace(candidate, output_path)
    validation["saved_and_reloaded"] = True
    _finalize_defect_markers(validation, initial_markers, fixed_markers)
    report("ok", input_path, out=output_path, verts=validation["vertices"],
           faces=validation["faces"], validation=validation, notes=notes)
    return True


def _json_bmesh(payload):
    # Mesh.from_pydata accepts duplicate and degenerate faces that BMesh.faces.new
    # refuses, letting the audit see and reject the actual imported triangle soup.
    mesh = bpy.data.meshes.new("resource")
    mesh.from_pydata(payload["vertices"], [], payload["triangles"])
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bpy.data.meshes.remove(mesh)
    return bm


def _mark_provenance(bm, original):
    source_face = bm.faces.layers.int.new("object_healer_source_face")
    source_corner = bm.loops.layers.int.new("object_healer_source_corner")
    bm.verts.index_update()
    for index, face in enumerate(bm.faces):
        if [v.index for v in face.verts] != original["triangles"][index]:
            raise RuntimeError("mesh import changed original triangle corner order")
        face[source_face] = index
        for corner, loop in enumerate(face.loops):
            loop[source_corner] = corner
    return source_face, source_corner


def _repaired_payload(bm, original, layers):
    """Return geometry plus exact source triangle/corner provenance.

    Cyclic rotation keeps the original starting corner without changing outward
    winding. An actual reversal remains explicit so a paint adapter must handle
    its encoding or refuse it instead of copying an incompatible subdivision.
    """
    source_face, source_corner = layers
    bm.verts.index_update()
    vertices = [list(v.co) for v in bm.verts]
    triangles, sources, corners, reversed_faces = [], [], [], []
    vertex_sources = [set() for _ in vertices]
    for face in bm.faces:
        indices = [v.index for v in face.verts]
        source = face[source_face]
        origins = [loop[source_corner] for loop in face.loops]
        if source < 0:
            source, origins = None, None
        else:
            if source >= len(original["triangles"]) or sorted(origins) != [0, 1, 2]:
                raise RuntimeError("a repaired triangle lost reliable corner provenance")
            start = origins.index(0)
            indices = indices[start:] + indices[:start]
            origins = origins[start:] + origins[:start]
            for index, corner in zip(indices, origins):
                vertex_sources[index].add(original["triangles"][source][corner])
        triangles.append(indices)
        sources.append(source)
        corners.append(origins)
        reversed_faces.append(origins != [0, 1, 2] if origins is not None else None)
    represented = {source for source in sources if source is not None}
    maximum_displacement = 0.0
    for coordinate, origins in zip(vertices, vertex_sources):
        for source in origins:
            maximum_displacement = max(maximum_displacement, math.dist(coordinate, original["vertices"][source]))
    provenance = {
        "schema": 1,
        "source_triangle_count": len(original["triangles"]),
        "triangle_sources": sources,
        "triangle_corner_sources": corners,
        "triangle_reversed": reversed_faces,
        "removed_source_faces": sorted(set(range(len(original["triangles"]))) - represented),
        "vertex_sources": [sorted(origins) for origins in vertex_sources],
        "max_vertex_displacement": maximum_displacement,
    }
    return {"vertices": vertices, "triangles": triangles}, provenance


def heal_mesh_json(input_path, output_path, provenance_output=None):
    if os.path.realpath(input_path) == os.path.realpath(output_path):
        raise RuntimeError("the output would overwrite the input")
    payload = _mesh_payload(input_path)
    original = payload
    bm = _json_bmesh(payload)
    initial_markers = []
    fixed_markers = []
    try:
        if len(bm.faces) != len(payload["triangles"]):
            raise RuntimeError("mesh import changed source triangle count; provenance is not reliable")
        original_bounds = geometry.bounds(bm)
        allowed = geometry.tolerance(bm)
        initial = geometry.audit(bm)
        initial_markers = list(initial.get("defect_markers") or [])
        notes = []
        layers = _mark_provenance(bm, original)
        if not initial["valid"]:
            notes = geometry.repair(bm, initial=initial, markers_out=fixed_markers)
            payload, provenance = _repaired_payload(bm, original, layers)
        else:
            provenance = {
                "schema": 1, "source_triangle_count": len(payload["triangles"]),
                "triangle_sources": list(range(len(payload["triangles"]))),
                "triangle_corner_sources": [[0, 1, 2] for _ in payload["triangles"]],
                "triangle_reversed": [False for _ in payload["triangles"]],
                "removed_source_faces": [],
                "vertex_sources": [[i] for i in range(len(payload["vertices"]))],
                "max_vertex_displacement": 0.0,
            }
        # A valid mesh is passed through with all original numeric precision and
        # indices, preserving per-triangle paint and package metadata mappings.
        check_preserved_bounds(original_bounds, geometry.bounds(bm), allowed)
        provenance["repair_tolerance"] = allowed
        with open(input_path, "rb") as stream:
            provenance["source_sha256"] = hashlib.sha256(stream.read()).hexdigest()
    except RuntimeError as exc:
        _attach_error_markers(exc, initial_markers)
        raise
    finally:
        bm.free()
    folder = os.path.dirname(os.path.abspath(output_path))
    with tempfile.TemporaryDirectory(prefix=".object-healer-", dir=folder) as staged:
        candidate = os.path.join(staged, "mesh.json")
        with open(candidate, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, allow_nan=False, separators=(",", ":"))
        reloaded = _json_bmesh(_mesh_payload(candidate))
        try:
            validation = geometry.audit(reloaded)
            validation.pop("_si_hits", None)
            geometry.require_valid(validation)
            check_preserved_bounds(original_bounds, validation["bounds"], allowed)
        except RuntimeError as exc:
            _attach_error_markers(exc, initial_markers)
            raise
        finally:
            reloaded.free()
        if provenance_output:
            if os.path.realpath(provenance_output) in (os.path.realpath(input_path), os.path.realpath(output_path)):
                raise RuntimeError("provenance output must be a separate file")
            provenance_candidate = os.path.join(staged, "provenance.json")
            with open(provenance_candidate, "w", encoding="utf-8") as stream:
                json.dump(provenance, stream, allow_nan=False, separators=(",", ":"))
            os.replace(provenance_candidate, provenance_output)
        os.replace(candidate, output_path)
    validation["saved_and_reloaded"] = True
    _finalize_defect_markers(validation, initial_markers, fixed_markers)
    provenance_hash = None
    if provenance_output:
        with open(provenance_output, "rb") as stream:
            provenance_hash = hashlib.sha256(stream.read()).hexdigest()
    report("ok", input_path, out=output_path, verts=validation["vertices"],
           faces=validation["faces"], validation=validation, notes=notes,
           provenance_output=provenance_output, provenance_sha256=provenance_hash)
    return True


def main(argv):
    parser = argparse.ArgumentParser(prog="heal.py")
    parser.add_argument("inputs", nargs="*")
    parser.add_argument("--output", help="output path; only with a single input")
    parser.add_argument("--mesh-json", help="one mesh-resource JSON input")
    parser.add_argument("--mesh-json-output", help="validated mesh-resource JSON output")
    parser.add_argument("--mesh-bin", help="one compact binary mesh-resource input")
    parser.add_argument("--mesh-bin-output", help="validated binary mesh-resource output")
    parser.add_argument("--mesh-provenance-output", help="optional source face/corner mapping JSON")
    args = parser.parse_args(argv)
    if args.mesh_bin or args.mesh_bin_output:
        if (not (args.mesh_bin and args.mesh_bin_output) or args.inputs or args.output
                or args.mesh_json or args.mesh_json_output or args.mesh_provenance_output):
            parser.error("--mesh-bin and --mesh-bin-output must be used together alone")
        paths = [(args.mesh_bin, args.mesh_bin_output, heal_mesh_bin)]
    elif args.mesh_json or args.mesh_json_output:
        if not (args.mesh_json and args.mesh_json_output) or args.inputs or args.output:
            parser.error("--mesh-json and --mesh-json-output must be used together, without ordinary inputs")
        paths = [(args.mesh_json, args.mesh_json_output,
                  lambda source, target: heal_mesh_json(source, target, args.mesh_provenance_output))]
    else:
        if args.mesh_provenance_output:
            parser.error("--mesh-provenance-output requires --mesh-json")
        if not args.inputs:
            parser.error("at least one input is required")
        if args.output and len(args.inputs) > 1:
            parser.error("--output takes a single input")
        paths = [(path, args.output or default_output(path), heal) for path in args.inputs]
    if bpy.app.version < MIN_BLENDER:
        found = ".".join(str(n) for n in bpy.app.version)
        for path, _, _ in paths:
            report("error", path, reason=f"needs Blender 4.0 or later, found {found}")
        return 1
    failed = False
    for path, output, handler in paths:
        try:
            ok = handler(path, output)
        except Exception as error:
            markers = getattr(error, "_defect_markers", None)
            init_markers = getattr(error, "_initial_defect_markers", None)
            err_validation = None
            if markers or init_markers:
                active = list(markers or init_markers or [])[:geometry.MAX_DEFECT_MARKERS]
                init_list = list(init_markers or active)[:geometry.MAX_DEFECT_MARKERS]
                err_validation = {
                    "defect_markers": active,
                    "initial_defect_markers": init_list,
                    "remaining_defect_markers": active,
                    "fixed_defect_markers": [],
                }
            report("error", path, reason=" ".join(str(error).split()) or type(error).__name__,
                   validation=err_validation)
            ok = False
        failed = failed or not ok
    return 1 if failed else 0


if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    sys.exit(main(argv))
