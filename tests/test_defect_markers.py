"""Tests for 3D defect-location markers across _mesh_repair, heal, blender, and mesh_preview."""
import importlib.resources
import json
import os
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from object_healer import blender as bl
from object_healer import plate_fill as pf


def _cube_mesh(cx=0.0, cy=0.0, cz=0.0, half=5.0):
    verts = [
        [cx - half, cy - half, cz - half], [cx + half, cy - half, cz - half],
        [cx + half, cy + half, cz - half], [cx - half, cy + half, cz - half],
        [cx - half, cy - half, cz + half], [cx + half, cy - half, cz + half],
        [cx + half, cy + half, cz + half], [cx - half, cy + half, cz + half],
    ]
    tris = [
        [0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7],
        [0, 1, 5], [0, 5, 4], [2, 3, 7], [2, 7, 6],
        [1, 2, 6], [1, 6, 5], [0, 4, 7], [0, 7, 3],
    ]
    return verts, tris


def _make_transformed_3mf(path: Path, *, broken: bool = False, scale: float = 2.5, tx: float = 128.0, ty: float = 128.0, tz: float = 20.0):
    verts, tris = _cube_mesh(0.0, 0.0, 0.0, half=5.0)
    if broken:
        tris = tris[2:]
    v_xml = "\n".join(f'     <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_xml = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    sub_model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        ' <resources><object id="1" type="model"><mesh>\n'
        f'  <vertices>\n{v_xml}\n  </vertices>\n'
        f'  <triangles>\n{t_xml}\n  </triangles>\n'
        ' </mesh></object></resources></model>\n'
    )
    root_model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
        ' <resources><object id="2" type="model"><components>\n'
        '  <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
        ' </components></object></resources>\n'
        f' <build><item objectid="2" transform="{scale} 0 0 0 {scale} 0 0 0 {scale} {tx} {ty} {tz}" printable="1"/></build>\n'
        '</model>\n'
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="r1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" Target="/3D/3dmodel.model"/>'
        '</Relationships>'
    )
    sub_rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="r1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" Target="Objects/object_1.model"/>'
        '</Relationships>'
    )
    types = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        '</Types>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr(pf.MODEL, root_model)
        zf.writestr("3D/_rels/3dmodel.model.rels", sub_rels)
        zf.writestr("3D/Objects/object_1.model", sub_model)
    return path


def _write_fmb(path: Path, verts, tris):
    np = pytest.importorskip("numpy")
    v_arr = np.ascontiguousarray(verts, dtype="<f8")
    f_arr = np.ascontiguousarray(tris, dtype="<u4")
    with open(path, "wb") as stream:
        stream.write(b"FMB1" + struct.pack("<II", v_arr.shape[0], f_arr.shape[0]))
        stream.write(v_arr.tobytes())
        stream.write(f_arr.tobytes())


def _run_heal_cli(blender_exe: str, tmp_path: Path, args: list[str]):
    cmd = [
        blender_exe, "--background", "--factory-startup", "--disable-autoexec",
        "--python-exit-code", "1", "--python", bl.heal_script(), "--", *args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp_path, timeout=60)
    records = [
        json.loads(line.split(" ", 1)[1])
        for line in proc.stdout.splitlines()
        if line.startswith(bl.RESULT_PREFIX)
    ]
    assert len(records) == 1, proc.stdout + proc.stderr
    return proc, records[0]


def test_modules_import_cleanly_without_optional_numpy():
    code = (
        "import sys; sys.modules['numpy'] = None; "
        "from object_healer import blender, mesh_preview, gui; "
        "assert hasattr(mesh_preview.MeshPreviewWidget, 'set_defect_markers'); "
        "assert hasattr(mesh_preview._PreviewCanvas, 'set_defect_markers'); "
        "assert hasattr(mesh_preview, 'extract_defect_markers')"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_mesh_repair_audit_records_all_defect_kinds_and_caps_at_32(blender, tmp_path):
    helper = str(importlib.resources.files("object_healer") / "_mesh_repair.py")
    script = tmp_path / "audit_markers.py"
    script.write_text(f"""
import importlib.util, json, math, sys
import bmesh, bpy
from mathutils import Vector

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('geometry', {helper!r})
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

def check_json_markers(markers):
    encoded = json.dumps(markers)
    decoded = json.loads(encoded)
    assert isinstance(decoded, list)
    assert len(decoded) <= 32
    for m in decoded:
        assert set(m.keys()) == {{"x", "y", "z", "kind"}}
        assert all(isinstance(m[k], (int, float)) and math.isfinite(m[k]) for k in ("x", "y", "z"))
        assert isinstance(m["kind"], str)

# 1. Valid cube -> empty defect_markers
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=10.0)
bmesh.ops.triangulate(bm, faces=list(bm.faces))
res_ok = g.audit(bm)
assert res_ok["valid"] is True
assert res_ok["defect_markers"] == []
check_json_markers(res_ok["defect_markers"])
bm.free()

# 2. Boundary defects (missing face)
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=10.0)
bmesh.ops.triangulate(bm, faces=list(bm.faces))
bmesh.ops.delete(bm, geom=[list(bm.faces)[0]], context="FACES_ONLY")
res_b = g.audit(bm)
assert res_b["boundary_edges"] > 0
assert any(m["kind"] == "boundary" for m in res_b["defect_markers"])
check_json_markers(res_b["defect_markers"])
bm.free()

# 3. Non-manifold edge (3 faces sharing an edge)
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=10.0)
bmesh.ops.triangulate(bm, faces=list(bm.faces))
e = list(bm.edges)[0]
nv = bm.verts.new((e.verts[0].co + e.verts[1].co) * 0.5 + Vector((0, 0, 2.0)))
bm.faces.new((e.verts[0], e.verts[1], nv))
res_nm = g.audit(bm)
assert res_nm["multiface_edges"] > 0
assert any(m["kind"] == "nonmanifold" for m in res_nm["defect_markers"])
check_json_markers(res_nm["defect_markers"])
bm.free()

# 4. Degenerate triangle
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=10.0)
bmesh.ops.triangulate(bm, faces=list(bm.faces))
v0 = bm.verts.new((0.0, 0.0, 20.0))
v1 = bm.verts.new((1.0, 0.0, 20.0))
v2 = bm.verts.new((2.0, 0.0, 20.0))
bm.faces.new((v0, v1, v2))
res_deg = g.audit(bm)
assert res_deg["degenerate_faces"] >= 1
assert any(m["kind"] == "degenerate" for m in res_deg["defect_markers"])
check_json_markers(res_deg["defect_markers"])
bm.free()

# 5. Self-intersection (two overlapping cubes)
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=10.0)
ret = bmesh.ops.create_cube(bm, size=10.0)
bmesh.ops.translate(bm, verts=ret["verts"], vec=(3.0, 2.0, 1.0))
bmesh.ops.triangulate(bm, faces=list(bm.faces))
res_si = g.audit(bm)
assert res_si["self_intersections"] > 0
assert any(m["kind"] == "self_intersection" for m in res_si["defect_markers"])
check_json_markers(res_si["defect_markers"])
bm.free()

# 6. Fast numpy audit path (> 10k faces) with > 32 boundary defects -> capped at 32
bm = bmesh.new()
bmesh.ops.create_icosphere(bm, subdivisions=6, radius=10.0)  # 20,480 faces
assert len(bm.faces) > 10000
to_del = list(bm.faces)[:120]
bmesh.ops.delete(bm, geom=to_del, context="FACES_ONLY")
g._clean_loose(bm)
res_fast = g.audit(bm)
assert res_fast["boundary_edges"] > 32
assert len(res_fast["defect_markers"]) == 32
assert any(m["kind"] == "boundary" for m in res_fast["defect_markers"])
check_json_markers(res_fast["defect_markers"])
bm.free()

# 7. _resolve_local_self_intersections records fixed_self_intersection markers
bm = bmesh.new()
bmesh.ops.create_icosphere(bm, subdivisions=4, radius=10.0)
bm.verts.ensure_lookup_table()
# Push one vertex slightly across an adjacent edge to create a tiny same-shell micro-fold
v = bm.verts[0]
nbrs = [e.other_vert(v) for e in v.link_edges]
target_nbr = nbrs[0]
v.co = target_nbr.co + (target_nbr.co - v.co) * 0.15
bm.normal_update()
init_fold = g.audit(bm)
assert init_fold["self_intersections"] and init_fold["self_intersections"] > 0
assert any(m["kind"] == "self_intersection" for m in init_fold["defect_markers"])
fixed_out = []
notes = g._resolve_local_self_intersections(bm, initial=init_fold, markers_out=fixed_out)
assert notes, "expected local micro-fold to resolve"
assert fixed_out and all(m["kind"] == "fixed_self_intersection" for m in fixed_out)
check_json_markers(fixed_out)
bm.free()
print("ALL_REPAIR_MARKER_CHECKS_OK")
""")
    proc = subprocess.run(
        [blender, "--background", "--factory-startup", "--disable-autoexec",
         "--python-exit-code", "1", "--python", str(script)],
        capture_output=True, text=True, cwd=tmp_path, timeout=90,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ALL_REPAIR_MARKER_CHECKS_OK" in proc.stdout


def test_heal_json_and_fmb1_and_3mf_defect_markers(blender, tmp_path):
    trimesh = pytest.importorskip("trimesh")

    # 1. Broken cube (missing faces) repaired via JSON path -> fixed_boundary markers
    verts, tris = _cube_mesh(half=5.0)
    broken_payload = {"vertices": verts, "triangles": tris[2:]}
    src_json = tmp_path / "broken.json"
    dst_json = tmp_path / "healed.json"
    src_json.write_text(json.dumps(broken_payload))
    proc, rec = _run_heal_cli(blender, tmp_path, ["--mesh-json", str(src_json), "--mesh-json-output", str(dst_json)])
    assert proc.returncode == 0, rec
    val = rec["validation"]
    assert val["saved_and_reloaded"] is True
    assert val["remaining_defect_markers"] == []
    assert any(m["kind"] == "boundary" for m in val["initial_defect_markers"])
    assert any(m["kind"] == "fixed_boundary" for m in val["fixed_defect_markers"])
    assert any(m["kind"] == "fixed_boundary" for m in val["defect_markers"])

    # 2. Broken cube repaired via binary FMB1 path -> same fixed_boundary markers
    src_fmb = tmp_path / "broken.fmb"
    dst_fmb = tmp_path / "healed.fmb"
    _write_fmb(src_fmb, verts, tris[2:])
    proc_b, rec_b = _run_heal_cli(blender, tmp_path, ["--mesh-bin", str(src_fmb), "--mesh-bin-output", str(dst_fmb)])
    assert proc_b.returncode == 0, rec_b
    val_b = rec_b["validation"]
    assert val_b["saved_and_reloaded"] is True
    assert val_b["remaining_defect_markers"] == []
    assert any(m["kind"] == "boundary" for m in val_b["initial_defect_markers"])
    assert any(m["kind"] == "fixed_boundary" for m in val_b["defect_markers"])

    # 3. Unrepairable overlapping cubes via FMB1 -> fails closed WITH active self_intersection markers
    c1 = trimesh.creation.box(extents=(10, 10, 10))
    c2 = trimesh.creation.box(extents=(10, 10, 10))
    c2.apply_translation((3, 2, 1))
    overlap = trimesh.util.concatenate([c1, c2])
    ov_fmb = tmp_path / "overlap.fmb"
    ov_out = tmp_path / "overlap_out.fmb"
    _write_fmb(ov_fmb, overlap.vertices, overlap.faces)
    proc_ov, rec_ov = _run_heal_cli(blender, tmp_path, ["--mesh-bin", str(ov_fmb), "--mesh-bin-output", str(ov_out)])
    assert proc_ov.returncode != 0
    assert rec_ov["status"] == "error"
    assert not ov_out.exists()
    assert rec_ov["validation"] is not None
    assert any(m["kind"] == "self_intersection" for m in rec_ov["validation"]["defect_markers"])

    # 4. End-to-end heal_file on broken .3mf -> top-level & resource defect_markers populated
    src_3mf = _make_transformed_3mf(tmp_path / "broken_proj.3mf", broken=True)
    dst_3mf = tmp_path / "healed_proj.3mf"
    res = bl.heal_file(str(src_3mf), str(dst_3mf), blender=blender)
    assert res.ok, res.reason
    assert isinstance(res.validation, dict)
    assert res.validation["resources"]
    assert any(m["kind"] == "fixed_boundary" for m in res.validation["resources"][0]["defect_markers"])
    assert any(m["kind"] == "fixed_boundary" for m in res.validation["defect_markers"])
    assert res.validation["remaining_defect_markers"] == []


def _count_matching_pixels(image, target_hex: str, tol: int = 28) -> int:
    from PyQt6.QtGui import QColor
    tc = QColor(target_hex)
    tr, tg, tb = tc.red(), tc.green(), tc.blue()
    count = 0
    w, h = image.width(), image.height()
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            c = image.pixelColor(x, y)
            if abs(c.red() - tr) <= tol and abs(c.green() - tg) <= tol and abs(c.blue() - tb) <= tol:
                count += 1
    return count


def test_extract_defect_markers_and_coordinate_transforms(tmp_path):
    from object_healer import mesh_preview as mp

    # extract_defect_markers handles flat dicts, 3MF resources, HealResult, None, bad entries
    assert mp.extract_defect_markers(None) == []
    assert mp.extract_defect_markers({}) == []
    flat = mp.extract_defect_markers({
        "defect_markers": [
            {"x": 1, "y": 2, "z": 3, "kind": "self_intersection"},
            {"x": float("nan"), "y": 0, "z": 0, "kind": "boundary"},
            "not-a-dict",
        ]
    })
    assert flat == [{"x": 1.0, "y": 2.0, "z": 3.0, "kind": "self_intersection"}]

    res_val = {
        "resources": [
            {"resource": "3D/Objects/a.model, object 1", "defect_markers": [{"x": 0, "y": 0, "z": 0, "kind": "boundary"}]},
            {"resource": "3D/Objects/b.model, object 2", "defect_markers": [{"x": 5, "y": 6, "z": 7, "kind": "fixed_self_intersection"}]},
        ]
    }
    extracted = mp.extract_defect_markers(res_val)
    assert len(extracted) == 2
    assert extracted[0]["resource"] == "3D/Objects/a.model, object 1"
    assert extracted[1]["resource"] == "3D/Objects/b.model, object 2"

    fake_hr = bl.HealResult(True, "in.stl", "out.stl", 8, 12, validation={"defect_markers": flat})
    assert mp.extract_defect_markers(fake_hr) == flat

    # 3MF primary_transform & model_space / auto-mapping
    proj = _make_transformed_3mf(tmp_path / "xf.3mf", scale=2.5, tx=128.0, ty=128.0, tz=20.0)
    scene = mp.load_preview_scene(proj)
    assert not scene.error
    assert scene.primary_transform == pytest.approx([2.5, 0, 0, 0, 2.5, 0, 0, 0, 2.5, 128.0, 128.0, 20.0])
    assert "3D/Objects/object_1.model, object 1" in scene.resource_transforms

    # Model-space origin (0, 0, 0) maps to (128, 128, 20)
    m_model = [{"x": 0.0, "y": 0.0, "z": 0.0, "kind": "self_intersection"}]
    resolved_explicit = mp._resolve_defect_markers(m_model, scene, model_space=True)
    assert (resolved_explicit[0]["x"], resolved_explicit[0]["y"], resolved_explicit[0]["z"]) == pytest.approx((128.0, 128.0, 20.0))
    assert resolved_explicit[0]["fixed"] is False

    # model_space=False auto-maps raw model coords that fall outside world bounds into world bounds
    resolved_auto = mp._resolve_defect_markers(m_model, scene, model_space=False)
    assert (resolved_auto[0]["x"], resolved_auto[0]["y"], resolved_auto[0]["z"]) == pytest.approx((128.0, 128.0, 20.0))

    # Already-world coords stay untouched when model_space=False (no double transform!)
    m_world = [{"x": 128.0, "y": 128.0, "z": 20.0, "kind": "fixed_self_intersection"}]
    resolved_world = mp._resolve_defect_markers(m_world, scene, model_space=False)
    assert (resolved_world[0]["x"], resolved_world[0]["y"], resolved_world[0]["z"]) == pytest.approx((128.0, 128.0, 20.0))
    assert resolved_world[0]["fixed"] is True


def test_preview_renders_red_and_green_defect_pins_in_3d_25d_and_2d(tmp_path):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer import mesh_preview as mp

    proj = _make_transformed_3mf(tmp_path / "pins.3mf", scale=2.5, tx=128.0, ty=128.0, tz=20.0)
    w = mp.MeshPreviewWidget(title="PREVIEW", plate_mode=False)
    w.resize(520, 340)
    w.load_file(proj, sync=True)

    active_markers = [
        {"x": -4.0, "y": -4.0, "z": 4.0, "kind": "self_intersection"},
        {"x": 4.0, "y": 4.0, "z": -2.0, "kind": "boundary"},
    ]
    fixed_markers = [
        {"x": 0.0, "y": 0.0, "z": 5.0, "kind": "fixed_self_intersection"},
        {"x": 3.0, "y": -3.0, "z": 1.0, "kind": "fixed_boundary"},
    ]

    for mode in ("3d", "2.5d", "2d"):
        w.set_view_mode(mode)
        w.set_defect_markers(None)
        base_img = w.canvas.grab().toImage()
        base_red = _count_matching_pixels(base_img, mp.BAD_HEX)
        base_green = _count_matching_pixels(base_img, mp.GOOD_HEX)

        w.set_defect_markers(active_markers, model_space=True)
        red_img = w.canvas.grab().toImage()
        assert _count_matching_pixels(red_img, mp.BAD_HEX) > base_red + 8, f"missing red pins in {mode}"

        w.set_defect_markers(fixed_markers, model_space=True)
        green_img = w.canvas.grab().toImage()
        assert _count_matching_pixels(green_img, mp.GOOD_HEX) > base_green + 8, f"missing green pins in {mode}"

        # Mixed active + fixed markers render both colors cleanly
        w.set_defect_markers(active_markers + fixed_markers, model_space=True)
        mixed_img = w.canvas.grab().toImage()
        assert _count_matching_pixels(mixed_img, mp.BAD_HEX) > base_red + 5
        assert _count_matching_pixels(mixed_img, mp.GOOD_HEX) > base_green + 5

    # clear() clears defect markers on both MeshPreviewWidget and _PreviewCanvas
    assert len(w.canvas._defect_markers) == 4
    w.clear()
    assert w.canvas._defect_markers == []
    assert w.canvas._scene is None

    # Setting markers BEFORE scene arrives (async load pattern) preserves & resolves them
    w.canvas.set_defect_markers(fixed_markers, model_space=True)
    assert len(w.canvas._defect_markers) == 2
    scene = mp.load_preview_scene(proj)
    w.canvas.set_scene(scene)
    resolved = w.canvas._resolved_markers()
    assert len(resolved) == 2
    assert resolved[0]["z"] == pytest.approx(20.0 + 5.0 * 2.5)
    assert not w.canvas.grab().isNull()

    # Canvas.clear() also clears markers directly
    w.canvas.clear()
    assert w.canvas._defect_markers == []
    w.close()
