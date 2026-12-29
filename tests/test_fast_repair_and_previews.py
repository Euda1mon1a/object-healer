"""Regression tests for <5s 3MF repair, Quick Fix, and 3D/2.5D/2D previews across all Fettle tabs."""
import json
import os
import zipfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from object_healer import bambu_checks, bambu_prepare, plate_fill as pf, three_mf


def _cube_mesh(cx=0.0, cy=0.0, cz=0.0, half=5.0):
    verts = [
        (cx - half, cy - half, cz - half), (cx + half, cy - half, cz - half),
        (cx + half, cy + half, cz - half), (cx - half, cy + half, cz - half),
        (cx - half, cy - half, cz + half), (cx + half, cy - half, cz + half),
        (cx + half, cy + half, cz + half), (cx - half, cy + half, cz + half),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3),
    ]
    return verts, tris


def _make_scaled_3mf(path: Path, scale: float = 2.5, offset_xy=(20.0, -10.0)):
    verts, tris = _cube_mesh(offset_xy[0], offset_xy[1], 0.0, half=5.0)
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
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources><object id="2" type="model"><components>\n'
        '  <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
        ' </components></object></resources>\n'
        f' <build><item objectid="2" transform="{scale} 0 0 0 {scale} 0 0 0 {scale} 128 128 12.5" printable="1"/></build>\n'
        '</model>\n'
    )
    mset = (
        '<config><object id="2"><metadata key="name" value="ScaledCube"/>'
        '<metadata key="extruder" value="1"/></object>'
        '<plate><metadata key="plater_id" value="1"/>'
        '<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/>'
        '<metadata key="identify_id" value="100"/></model_instance></plate></config>'
    )
    cfg = {
        "printer_model": "Bambu Lab A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL A1",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "filament_colour": ["#FFFFFF"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "enable_support": "1",
        "support_type": "tree(auto)",
        "support_style": "default",
        "machine_start_gcode": "; stale old A1 gcode\nG28",
        "different_settings_to_system": ["enable_support;support_type", "", ""],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root_model)
        z.writestr("3D/Objects/object_1.model", sub_model)
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))
    return path


def test_stage_3d_does_not_double_transform_scaled_plan_and_centers_bounds(tmp_path):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer.plate_stage import PlateStage
    from object_healer import stage_3d

    src = _make_scaled_3mf(tmp_path / "scaled.3mf", scale=2.5, offset_xy=(20.0, -10.0))
    plan = pf.Plan(src)
    lay = plan.layout(4)
    assert lay.fits
    # Each cube is 10 mm * 2.5 scale = 25 mm wide/deep/tall
    assert lay.part[0] == pytest.approx(25.0, abs=0.1)
    assert lay.part[1] == pytest.approx(25.0, abs=0.1)

    stage = PlateStage()
    stage.resize(640, 480)
    stage.set_state(plan=plan, layout=lay, mode="fill", rotate=0.0)
    parts, _colours, max_z = stage_3d._collect_world_parts(stage)
    assert len(parts) == 4
    assert max_z == pytest.approx(25.0, abs=0.2)
    for item in parts:
        x0, x1, y0, y1, z0, z1 = item["bounds"]
        # Must NOT be double-scaled to 2.5*2.5 = 62.5 mm and must stay strictly inside 256x256 bed
        assert (x1 - x0) == pytest.approx(25.0, abs=0.2)
        assert (y1 - y0) == pytest.approx(25.0, abs=0.2)
        assert 0.0 <= x0 < x1 <= 256.0
        assert 0.0 <= y0 < y1 <= 256.0
        assert z0 == pytest.approx(0.0, abs=0.1)
        assert z1 == pytest.approx(25.0, abs=0.2)
        verts = item["verts"]
        vb = stage_3d._bounds_of_verts(verts)
        assert vb[1] - vb[0] == pytest.approx(25.0, abs=0.2)
        assert vb[3] - vb[2] == pytest.approx(25.0, abs=0.2)
        assert 0.0 <= vb[0] < vb[1] <= 256.0

    for mode in ("3d", "2.5d", "2d"):
        stage.set_view_mode(mode)
        pm = stage.grab()
        assert not pm.isNull()


def test_mesh_preview_engine_and_widgets_across_formats(tmp_path):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer import mesh_preview as mp

    src_3mf = _make_scaled_3mf(tmp_path / "bauble.3mf", scale=2.0)
    scene = mp.load_preview_scene(src_3mf)
    assert not scene.error
    assert len(scene.parts) == 1
    assert scene.size_mm[0] == pytest.approx(20.0, abs=0.2)
    slices = mp.compute_25d_slices(scene.parts[0].verts, scene.parts[0].tris, n_layers=6)
    assert len(slices) >= 4
    hull = mp.compute_2d_outline(scene.parts[0].verts)
    assert len(hull) >= 4

    # ASCII OBJ preview
    obj_path = tmp_path / "box.obj"
    verts, tris = _cube_mesh(0, 0, 0, half=4.0)
    obj_lines = [f"v {x} {y} {z}" for x, y, z in verts] + [f"f {a+1} {b+1} {c+1}" for a, b, c in tris]
    obj_path.write_text("\n".join(obj_lines))
    obj_scene = mp.load_preview_scene(obj_path)
    assert not obj_scene.error and obj_scene.raw_faces == 12

    w = mp.MeshPreviewWidget(title="PREVIEW", plate_mode=True)
    w.resize(480, 320)
    w.load_file(src_3mf, sync=True)
    w.set_status_badge("CERTIFIED", "#8ccf7e")
    for mode in ("3d", "2.5d", "2d"):
        w.set_view_mode(mode)
        assert not w.grab().isNull()
    w.close()


def test_quick_fix_refreshes_templates_upgrades_supports_and_converts_h2c(tmp_path):
    sys_dir = tmp_path / "BBL"
    for sub in ("machine", "process", "filament"):
        (sys_dir / sub).mkdir(parents=True)
    (sys_dir / "machine" / "Bambu Lab A1 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab A1 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab A1", "physical_extruder_map": ["0"], "nozzle_diameter": ["0.4"],
        "machine_start_gcode": "; fresh A1 gcode\nG28\nM400",
        "default_print_profile": "0.20mm Standard @BBL A1",
    }))
    (sys_dir / "machine" / "Bambu Lab H2C 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab H2C 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab H2C", "physical_extruder_map": ["1", "0"],
        "nozzle_diameter": ["0.4", "0.4"], "extruder_max_nozzle_count": ["1", "6"],
        "extruder_variant_list": ["Direct Drive Standard,Direct Drive High Flow", "Direct Drive Standard"],
        "machine_start_gcode": "; fresh H2C gcode\nG28\nM400",
        "default_print_profile": "0.20mm Standard @BBL H2C",
    }))
    (sys_dir / "process" / "0.20mm Standard @BBL A1.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm Standard @BBL A1", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
        "enable_support": "0", "support_type": "normal(auto)", "support_style": "default",
    }))
    (sys_dir / "process" / "0.20mm Standard @BBL H2C.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm Standard @BBL H2C", "instantiation": "true",
        "compatible_printers": ["Bambu Lab H2C 0.4 nozzle"],
        "enable_support": "0", "support_type": "normal(auto)", "support_style": "default",
    }))
    (sys_dir / "filament" / "Bambu PLA Basic @BBL A1.json").write_text(json.dumps({
        "type": "filament", "name": "Bambu PLA Basic @BBL A1", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
    }))
    (sys_dir / "filament" / "Bambu PLA Basic @BBL H2C.json").write_text(json.dumps({
        "type": "filament", "name": "Bambu PLA Basic @BBL H2C", "instantiation": "true",
        "compatible_printers": ["Bambu Lab H2C 0.4 nozzle"],
    }))

    src = _make_scaled_3mf(tmp_path / "ornament.3mf")
    out_a1 = tmp_path / "ornament_fixed_a1.3mf"
    res_a1 = bambu_prepare.quick_fix_project(src, out_a1, system_dir=sys_dir)
    assert res_a1["reverting_settings"] == 0
    cfg_a1 = bambu_prepare._settings(out_a1)
    assert cfg_a1["machine_start_gcode"] == "; fresh A1 gcode\nG28\nM400"
    assert cfg_a1["support_style"] == "tree_hybrid"
    assert bambu_checks.audit_project(out_a1, sys_dir)["gui_parity_passed"]

    out_h2c = tmp_path / "ornament_fixed_h2c.3mf"
    res_h2c = bambu_prepare.quick_fix_project(src, out_h2c, machine="Bambu Lab H2C 0.4 nozzle", system_dir=sys_dir)
    assert res_h2c["reverting_settings"] == 0
    assert res_h2c["process"] == "0.20mm Standard @BBL H2C"
    cfg_h2c = bambu_prepare._settings(out_h2c)
    assert cfg_h2c["extruder_nozzle_stats"] == ["Standard#1", "Standard#6"]
    assert cfg_h2c["print_compatible_printers"] == ["Bambu Lab H2C 0.4 nozzle"]
    assert cfg_h2c["support_style"] == "tree_hybrid"
    assert bambu_checks.audit_project(out_h2c, sys_dir)["gui_parity_passed"]


def test_bambu_panel_concise_gcode_summary_and_heal_tab_preview_stays_on_heal(tmp_path, monkeypatch):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer import bambu_panel, gui

    huge_gcode = "\n".join(f"G1 X{i} Y{i}" for i in range(200))
    summary = bambu_panel._format_setting_value(huge_gcode)
    assert "200 lines" in summary and len(summary) < 120

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App(probe_stomata=False)
    src = _make_scaled_3mf(tmp_path / "drop_on_heal.3mf")
    # Dropping directly on Heal tab keeps user on Heal tab with live preview!
    win._add_files([str(src)], switch_to_fill=False)
    assert win._tabs.currentIndex() == 0
    assert win.heal_preview._active_path == src
    assert win.heal_preview.canvas._scene is not None
    win.close()


def test_sparse_vertex_patch_and_verify():
    np = pytest.importorskip("numpy")
    orig = b'<vertices><vertex x="0.0" y="0.0" z="0.0"/><vertex x="1.0" y="2.0" z="3.0"/><vertex x="4.0" y="5.0" z="6.0"/></vertices>'
    v0 = np.array([[0.0, 0.0, 0.0], [1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float64)
    v1 = v0.copy()
    v1[1] = [1.5, 2.5, 3.5]
    patched, diff = three_mf._patch_sparse_vertices(orig, b"vertices", v0, v1, np)
    assert patched is not None and diff.tolist() == [1]
    assert b'x="0.0" y="0.0" z="0.0"' in patched
    assert b'x="1.5" y="2.5" z="3.5"' in patched
    full_orig = b"<mesh>" + orig + b"</mesh>"
    full_saved = b"<mesh>" + patched + b"</mesh>"
    assert three_mf._verify_sparse_vertices_block(
        full_saved, full_orig, 6, 6 + len(orig), patched, b"vertices", diff, v1
    )


def _make_multiplate_3mf(path: Path, *, extra_offgrid_plate: bool = False) -> Path:
    """Create a synthetic 3-plate (or 4-plate) Bambu 3MF with off-origin plate transforms."""
    specs = [
        # (obj_id, mesh_id, name, extruder, half_xyz, tx, ty, tz)
        ("2", "1", "housing_back", "1", (10.0, 10.0, 10.0), 80.0, 70.0, 10.0),
        ("4", "3", "housing_front", "1", (10.0, 10.0, 10.0), 80.0, 150.0, 10.0),
        ("6", "5", "paddle_rotor", "3", (15.0, 15.0, 8.0), 415.2, 128.0, 8.0),
        ("8", "7", "crank_input", "3", (20.0, 30.0, 12.0), 90.0, -190.0, 12.0),
        ("10", "9", "compound_gear", "3", (10.0, 10.0, 7.0), 180.0, -200.0, 7.0),
    ]
    if extra_offgrid_plate:
        specs.append(("12", "11", "offgrid_part", "2", (10.0, 10.0, 5.0), -30.0, -40.0, 1.0))

    sub_models: dict[str, str] = {}
    root_objs: list[str] = []
    build_items: list[str] = []
    mset_objs: list[str] = []

    for oid, mid, name, ext, (hx, hy, hz), tx, ty, tz in specs:
        verts = [
            (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
            (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
        ]
        tris = [
            (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
            (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
            (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3),
        ]
        v_xml = "\n".join(f'     <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
        t_xml = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
        sub_path = f"3D/Objects/object_{mid}.model"
        sub_models[sub_path] = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
            f' <resources><object id="{mid}" type="model"><mesh>\n'
            f'  <vertices>\n{v_xml}\n  </vertices>\n'
            f'  <triangles>\n{t_xml}\n  </triangles>\n'
            ' </mesh></object></resources></model>\n'
        )
        root_objs.append(
            f'  <object id="{oid}" type="model"><components>'
            f'<component p:path="/{sub_path}" objectid="{mid}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '</components></object>'
        )
        build_items.append(
            f'  <item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {tx} {ty} {tz}" printable="1"/>'
        )
        mset_objs.append(
            f'  <object id="{oid}"><metadata key="name" value="{name}"/>'
            f'<metadata key="extruder" value="{ext}"/></object>'
        )

    # Deliberately list plates out of order (3, 1, 2) to verify sorting by plater_id
    plate_blocks = [
        (
            '  <plate><metadata key="plater_id" value="3"/>'
            '<metadata key="plater_name" value="crank &amp; gear"/>'
            '<model_instance><metadata key="object_id" value="8"/><metadata key="instance_id" value="0"/></model_instance>'
            '<model_instance><metadata key="object_id" value="10"/><metadata key="instance_id" value="0"/></model_instance>'
            '</plate>'
        ),
        (
            '  <plate><metadata key="plater_id" value="1"/>'
            '<metadata key="plater_name" value=" housing halves "/>'
            '<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/></model_instance>'
            '<model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/></model_instance>'
            '</plate>'
        ),
        (
            '  <plate><metadata key="plater_id" value="2"/>'
            '<metadata key="plater_name" value="paddle rotor"/>'
            '<model_instance><metadata key="object_id" value="6"/><metadata key="instance_id" value="0"/></model_instance>'
            '</plate>'
        ),
    ]
    if extra_offgrid_plate:
        plate_blocks.append(
            '  <plate><metadata key="plater_id" value="4"/>'
            '<metadata key="plater_name" value="offgrid"/>'
            '<model_instance><metadata key="object_id" value="12"/><metadata key="instance_id" value="0"/></model_instance>'
            '</plate>'
        )

    root_model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources>\n' + "\n".join(root_objs) + '\n </resources>\n'
        ' <build>\n' + "\n".join(build_items) + '\n </build>\n'
        '</model>\n'
    )
    mset = "<config>\n" + "\n".join(mset_objs + plate_blocks) + "\n</config>\n"
    cfg = {
        "printer_model": "Bambu Lab A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "filament_colour": ["#F99963", "#DBC8B6", "#F4EE2A"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root_model)
        for sp, content in sub_models.items():
            z.writestr(sp, content)
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))
    return path


def test_multiplate_3mf_parsing_filtering_and_bed_normalization(tmp_path, monkeypatch):
    from object_healer import mesh_preview as mp

    src = _make_multiplate_3mf(tmp_path / "multiplate.3mf", extra_offgrid_plate=True)

    # plate=None preserves all build items in raw coordinates and populates sorted plates metadata
    all_scene = mp.load_preview_scene(src)
    assert not all_scene.error
    assert all_scene.active_plate is None
    assert len(all_scene.parts) == 6
    assert all_scene.plates == [
        {"id": 1, "name": "housing halves", "object_ids": ["2", "4"]},
        {"id": 2, "name": "paddle rotor", "object_ids": ["6"]},
        {"id": 3, "name": "crank & gear", "object_ids": ["8", "10"]},
        {"id": 4, "name": "offgrid", "object_ids": ["12"]},
    ]
    assert all_scene.bounds[1] > 400.0
    assert all_scene.bounds[2] < -200.0

    # Plate 1: already inside [0, 256] x [0, 256], exact authored coordinates kept
    p1 = mp.load_preview_scene(src, plate=1)
    assert p1.active_plate == 1
    assert len(p1.parts) == 2
    assert p1.bounds == pytest.approx((70.0, 90.0, 60.0, 160.0, 0.0, 20.0), abs=0.05)

    # Plate 2: large positive X shifted cleanly onto [0, 256] via Bambu 1.2x grid offset
    p2 = mp.load_preview_scene(src, plate=2)
    assert p2.active_plate == 2
    assert len(p2.parts) == 1
    assert 0.0 <= p2.bounds[0] < p2.bounds[1] <= 256.0
    assert 0.0 <= p2.bounds[2] < p2.bounds[3] <= 256.0
    assert p2.bounds[0] == pytest.approx(400.2 - 307.2, abs=0.05)
    assert p2.bounds[4] >= 0.0

    # Plate 3: negative Y shifted cleanly into [0, 256] while preserving sibling part spacing
    p3 = mp.load_preview_scene(src, plate=3)
    assert p3.active_plate == 3
    assert len(p3.parts) == 2
    assert 0.0 <= p3.bounds[0] < p3.bounds[1] <= 256.0
    assert 0.0 <= p3.bounds[2] < p3.bounds[3] <= 256.0
    assert p3.bounds[4] >= 0.0
    by_name = {part.name: part for part in p3.parts}
    crank_b, gear_b = by_name["crank_input"].bounds, by_name["compound_gear"].bounds
    cx_crank, cy_crank = 0.5 * (crank_b[0] + crank_b[1]), 0.5 * (crank_b[2] + crank_b[3])
    cx_gear, cy_gear = 0.5 * (gear_b[0] + gear_b[1]), 0.5 * (gear_b[2] + gear_b[3])
    assert (cx_gear - cx_crank) == pytest.approx(90.0, abs=0.05)
    assert (cy_gear - cy_crank) == pytest.approx(-10.0, abs=0.05)
    assert p3.primary_transform is not None
    tx_pt = mp._transform_point_3mf(0.0, 0.0, 0.0, p3.primary_transform)
    assert 0.0 <= tx_pt[0] <= 256.0 and 0.0 <= tx_pt[1] <= 256.0

    # Plate 4: non-grid-multiple off-origin XY and negative Z -> centered on bed with Z >= 0
    p4 = mp.load_preview_scene(src, plate=4)
    assert p4.active_plate == 4
    assert len(p4.parts) == 1
    assert p4.bounds == pytest.approx((118.0, 138.0, 118.0, 138.0, 0.0, 10.0), abs=0.05)

    # Unknown plate falls back gracefully to all items without error
    p_unknown = mp.load_preview_scene(src, plate=99)
    assert p_unknown.active_plate is None
    assert len(p_unknown.parts) == 6

    # Pure-Python fallback (no NumPy) shifts off-origin plates identically
    monkeypatch.setattr(mp, "_try_numpy", lambda: None)
    p3_py = mp.load_preview_scene(src, plate=3)
    assert p3_py.active_plate == 3 and len(p3_py.parts) == 2
    assert p3_py.bounds == pytest.approx(p3.bounds, abs=0.05)


def test_mesh_preview_widget_plate_filter_and_preserve_camera(tmp_path):
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer import mesh_preview as mp

    src = _make_multiplate_3mf(tmp_path / "widget_plates.3mf")
    w = mp.MeshPreviewWidget(title="PROJECT & PLATE PREVIEW", plate_mode=True)
    w.resize(560, 360)

    w.load_file(src, target_printer="a1", plate=1, sync=True)
    assert w.canvas._scene is not None
    assert w.canvas._scene.active_plate == 1
    assert len(w.canvas._scene.parts) == 2

    # Orbit camera away from defaults, then reload with preserve_camera=True
    w.canvas.set_camera_state(48.5, 61.0, 1.75)
    w.load_file(src, target_printer="a1", plate=3, preserve_camera=True, sync=True)
    assert w.canvas._scene.active_plate == 3
    assert len(w.canvas._scene.parts) == 2
    assert w.canvas.camera_state() == pytest.approx((48.5, 61.0, 1.75))

    # set_plate_filter keeps target_printer and preserves camera when requested
    w.set_plate_filter(2, preserve_camera=True, sync=True)
    assert w.canvas._scene.active_plate == 2
    assert len(w.canvas._scene.parts) == 1
    assert w._active_target_printer == "a1"
    assert w.canvas.camera_state() == pytest.approx((48.5, 61.0, 1.75))

    for mode in ("3d", "2.5d", "2d"):
        w.set_view_mode(mode)
        assert not w.grab().isNull()

    # Default preserve_camera=False resets yaw/pitch/zoom across scene swap
    w.set_plate_filter(None, sync=True)
    assert w.canvas._scene.active_plate is None
    assert len(w.canvas._scene.parts) == 5
    assert w.canvas.camera_state() == pytest.approx((-34.0, 26.0, 1.0))
    w.close()


def test_water_whisk_multiplate_preview_smoke():
    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from object_healer import mesh_preview as mp

    water_whisk = Path(__file__).resolve().parent / "local_samples" / "multiplate.3mf"
    if not water_whisk.is_file():
        pytest.skip("Optional tests/local_samples/multiplate.3mf is unavailable")

    raw_all = mp.load_preview_scene(water_whisk, target_printer="a1")
    assert not raw_all.error
    assert raw_all.active_plate is None
    assert len(raw_all.parts) == 5
    assert raw_all.plates == [
        {"id": 1, "name": "housing halves", "object_ids": ["2", "4"]},
        {"id": 2, "name": "paddle rotor", "object_ids": ["6"]},
        {"id": 3, "name": "crank and compound gear", "object_ids": ["8", "10"]},
    ]
    raw_by_name = {part.name: part.bounds for part in raw_all.parts}
    raw_crank, raw_gear = raw_by_name["04_crank_input"], raw_by_name["05_compound_gear"]
    raw_dx = 0.5 * (raw_gear[0] + raw_gear[1]) - 0.5 * (raw_crank[0] + raw_crank[1])
    raw_dy = 0.5 * (raw_gear[2] + raw_gear[3]) - 0.5 * (raw_crank[2] + raw_crank[3])

    expected_counts = {1: 2, 2: 1, 3: 2}
    w = mp.MeshPreviewWidget(title="PROJECT & PLATE PREVIEW", plate_mode=True)
    w.resize(560, 360)
    w.load_file(water_whisk, target_printer="a1", plate=1, sync=True)
    w.canvas.set_camera_state(22.0, 44.0, 1.35)

    for plate_id, exp_parts in expected_counts.items():
        w.set_plate_filter(plate_id, preserve_camera=True, sync=True)
        sc = w.canvas._scene
        assert sc is not None and not sc.error
        assert sc.active_plate == plate_id
        assert len(sc.parts) == exp_parts
        assert 0.0 <= sc.bounds[0] < sc.bounds[1] <= 256.0
        assert 0.0 <= sc.bounds[2] < sc.bounds[3] <= 256.0
        assert sc.bounds[4] >= 0.0
        assert w.canvas.camera_state() == pytest.approx((22.0, 44.0, 1.35))
        if plate_id == 3:
            p3_by_name = {part.name: part.bounds for part in sc.parts}
            c_b, g_b = p3_by_name["04_crank_input"], p3_by_name["05_compound_gear"]
            p3_dx = 0.5 * (g_b[0] + g_b[1]) - 0.5 * (c_b[0] + c_b[1])
            p3_dy = 0.5 * (g_b[2] + g_b[3]) - 0.5 * (c_b[2] + c_b[3])
            assert p3_dx == pytest.approx(raw_dx, abs=0.1)
            assert p3_dy == pytest.approx(raw_dy, abs=0.1)
        for mode in ("3d", "2.5d", "2d"):
            w.set_view_mode(mode)
            assert not w.grab().isNull()

    # Exercise the real async _PreviewLoadWorker path on the 1.9 MB 3MF
    w.canvas.set_camera_state(15.0, 55.0, 1.4)
    w.set_plate_filter(3, preserve_camera=True)
    for worker in list(w._workers):
        assert worker.wait(5000)
    _app.processEvents()
    assert w.canvas._scene is not None and w.canvas._scene.active_plate == 3
    assert len(w.canvas._scene.parts) == 2
    assert w.canvas.camera_state() == pytest.approx((15.0, 55.0, 1.4))

    w.load_file(water_whisk, target_printer="a1", plate=2, preserve_camera=False)
    for worker in list(w._workers):
        assert worker.wait(5000)
    _app.processEvents()
    assert w.canvas._scene is not None and w.canvas._scene.active_plate == 2
    assert w.canvas.camera_state() == pytest.approx((-34.0, 26.0, 1.0))
    w.close()


@pytest.mark.parametrize("count", [0, 1, 2048])
def test_preview_affine_transform_keeps_row_order_and_finite_values(count):
    """A batch of vertices must agree with scalar 3MF math without FP warnings."""
    from object_healer.mesh_preview import _apply_xf_np

    np = pytest.importorskip("numpy")
    points = np.arange(count * 3, dtype=np.float32).reshape(count, 3) / 32
    transform = (0, 1, 0, -1, 0, 0, 0, 0, 2, 14.5, -6.25, 3)
    original = points.copy()
    with np.errstate(all="raise"):
        result = _apply_xf_np(points, transform, np)
    expected = np.empty_like(points)
    expected[:, 0] = 14.5 - points[:, 1]
    expected[:, 1] = points[:, 0] - 6.25
    expected[:, 2] = points[:, 2] * 2 + 3
    np.testing.assert_array_equal(result, expected)
    np.testing.assert_array_equal(points, original)
    assert result.dtype == points.dtype
