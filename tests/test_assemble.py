"""Tests for multi-object 3MF assembly (--mode assemble) and 1-plate packing (--mode one-plate)."""
import json
import os
import re
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import assemble as asm  # noqa: E402
from object_healer import cli, fill_panel  # noqa: E402
from object_healer import plate_fill as pf  # noqa: E402


BOX_TRIS = (
    (0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6),
    (0, 1, 4), (1, 5, 4), (2, 6, 3), (3, 6, 7),
    (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5),
)


def _box_mesh(w, d, h):
    pts = [(x, y, z) for x in (-w / 2, w / 2) for y in (-d / 2, d / 2) for z in (-h / 2, h / 2)]
    return pts, list(BOX_TRIS)


def _box_verts(w, d, h, socket=False):
    pts, tris = _box_mesh(w, d, h)
    if socket:
        # Add 4 internal socket floor vertices 6.24 x 4.24 mm at (74.2, 25.0, -7.5)
        for sx in (71.08, 77.32):
            for sy in (22.88, 27.12):
                pts.append((sx, sy, -7.5))
    v_str = "".join(f'<vertex x="{x:g}" y="{y:g}" z="{z:g}"/>' for x, y, z in pts)
    t_str = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    return f"{v_str}</vertices><triangles>{t_str}</triangles>"


@pytest.fixture
def multi_3mf(tmp_path):
    """Synthetic multi-plate 3mf with a 3-tier stand, 1 loose peg, and 3 laid-flat sign parts."""
    path = tmp_path / "stand.3mf"
    root = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources>\n'
        '  <object id="2" type="model"><components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="4" type="model"><components><component p:path="/3D/Objects/object_2.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="6" type="model"><components><component p:path="/3D/Objects/object_3.model" objectid="5" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="8" type="model"><components><component p:path="/3D/Objects/object_4.model" objectid="7" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="10" type="model"><components><component p:path="/3D/Objects/object_5.model" objectid="9" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        ' </resources>\n'
        ' <build>\n'
        '  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 13.5" printable="1" />\n'
        '  <item objectid="4" transform="1 0 0 0 1 0 0 0 1 400 128 12.5" printable="1" />\n'
        '  <item objectid="6" transform="1 0 0 0 1 0 0 0 1 400 200 4.0" printable="1" />\n'
        '  <item objectid="8" transform="1 0 0 0 1 0 0 0 1 450 110 2.0" printable="1" />\n'
        '  <item objectid="10" transform="1 0 0 0 1 0 0 0 1 450 60 3.3" printable="1" />\n'
        ' </build>\n</model>\n'
    )
    mset = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        '  <object id="2"><metadata key="name" value="White lower"/><metadata key="extruder" value="1"/>'
        '<part id="1" subtype="normal_part"><metadata key="name" value="White lower"/><metadata key="extruder" value="1"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="4"><metadata key="name" value="Red upper"/><metadata key="extruder" value="3"/>'
        '<part id="3" subtype="normal_part"><metadata key="name" value="Red upper"/><metadata key="extruder" value="3"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="6"><metadata key="name" value="Continuous square peg 1"/><metadata key="extruder" value="2"/>'
        '<part id="5" subtype="normal_part"><metadata key="name" value="Continuous square peg 1"/><metadata key="extruder" value="2"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="8"><metadata key="name" value="Flag pole"/><metadata key="extruder" value="2"/>'
        '<part id="7" subtype="normal_part"><metadata key="name" value="Flag pole"/><metadata key="extruder" value="2"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="10"><metadata key="name" value="Red sign block"/><metadata key="extruder" value="3"/>'
        '<part id="9" subtype="normal_part"><metadata key="name" value="Red sign block"/><metadata key="extruder" value="3"/><mesh_stat face_count="12"/></part></object>\n'
        '  <plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="100"/></model_instance></plate>\n'
        '  <plate><metadata key="plater_id" value="2"/><model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="101"/></model_instance></plate>\n'
        '  <assemble>\n'
        '   <assemble_item object_id="2" instance_id="0" transform="x" offset="0 0 0" />\n'
        '   <assemble_item object_id="4" instance_id="0" transform="x" offset="0 0 0" />\n'
        '  </assemble>\n</config>\n'
    )
    cfg = {
        "printer_settings_id": "Bambu Lab H2C",
        "printable_area": ["0x0", "300x0", "300x310", "0x310"],
        "extruder_printable_area": [],
        "bed_exclude_area": [],
        "enable_prime_tower": "1",
        "prime_tower_width": "35",
        "wipe_tower_x": ["250", "250"],
        "wipe_tower_y": ["250", "250"],
        "filament_colour": ["#fff", "#000", "#f00"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root)
        z.writestr("3D/Objects/object_1.model", f'<model><resources><object id="1" type="model"><mesh><vertices>{_box_verts(160, 120, 27)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_2.model", f'<model><resources><object id="3" type="model"><mesh><vertices>{_box_verts(160, 58, 25, socket=True)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_3.model", f'<model><resources><object id="5" type="model"><mesh><vertices>{_box_verts(8, 35, 8)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_4.model", f'<model><resources><object id="7" type="model"><mesh><vertices>{_box_verts(6, 100, 4)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_5.model", f'<model><resources><object id="9" type="model"><mesh><vertices>{_box_verts(60, 14, 6.6)}</mesh></object></resources></model>')
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))
        z.writestr("Metadata/plate_2.png", b"png")
    return path


def test_assemble_merges_parts_into_one_object_and_omits_loose_pegs(multi_3mf):
    mp = asm.MultiPlan(multi_3mf)
    lay = mp.layout(mode="assemble", count=1)
    assert lay.fits
    assert lay.part_count == 4 and lay.omitted_pegs == 1
    assert lay.height > 100.0  # tiers stacked + flagpole & sign standing upright
    out = mp.write(lay)
    assert out.name == "stand_assembled.3mf"
    with zipfile.ZipFile(out) as z:
        model = z.read(pf.MODEL).decode()
        mset = z.read(pf.MSET).decode()
        assert "Metadata/plate_2.png" not in z.namelist()
    assert len(re.findall(r"<item\b[^>]*>", model)) == 1
    assert len(re.findall(r"<component\b[^>]*>", model)) == 4
    assert mset.count("<plate>") == 1
    assert re.findall(r'<part id="(\d+)"', mset) == ["1", "3", "7", "9"]


def test_one_plate_packs_all_objects_flat_on_plate_1(multi_3mf):
    mp = asm.MultiPlan(multi_3mf)
    lay = mp.layout(mode="one-plate")
    assert lay.fits and len(lay.packed) == 5
    out = mp.write(lay)
    assert out.name == "stand_one_plate.3mf"
    with zipfile.ZipFile(out) as z:
        model = z.read(pf.MODEL).decode()
        mset = z.read(pf.MSET).decode()
    assert len(re.findall(r"<item\b[^>]*>", model)) == 5
    assert mset.count("<plate>") == 1
    assert mset.count("<model_instance>") == 5


def test_cli_assemble_and_one_plate(multi_3mf, capsys):
    assert cli.main(["assemble", str(multi_3mf), "--mode", "assemble", "--dry-run"]) == 0
    assert "Assembled 4 parts (1 loose peg(s) omitted)" in capsys.readouterr().out
    assert cli.main(["assemble", str(multi_3mf), "--mode", "one-plate", "--dry-run"]) == 0
    assert "all fit on plate 1" in capsys.readouterr().out


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_fill_panel_handles_multi_object_3mf(qapp, multi_3mf):
    opened = []
    panel = fill_panel.FillPanel(recent=lambda: multi_3mf, opener=opened.append)
    assert panel._fill_btn.text() == "Assemble 1 object"
    assert panel._fill_btn.isEnabled()
    assert not panel._pack_btn.isHidden() and panel._pack_btn.isEnabled()
    assert panel._red_base.isChecked()
    out_asm = panel.fill()
    assert out_asm == multi_3mf.with_name("stand_assembled.3mf") and out_asm.is_file()
    with zipfile.ZipFile(out_asm) as z:
        mset = z.read(pf.MSET).decode()
    # Both White lower (part 1) and Red upper (part 3) get extruder="3" when Red base is checked
    assert re.findall(r'<part id="(?:1|3)"[^>]*>.*?key="extruder" value="(\d+)"', mset, re.S) == ["3", "3"]
    out_pack = panel.pack()
    assert out_pack == multi_3mf.with_name("stand_one_plate.3mf") and out_pack.is_file()
    assert opened == [out_asm, out_pack]


def test_fill_panel_keeps_a_kit_that_was_edited_in_bambu_studio(qapp, multi_3mf):
    """Assembling again used to replace <name>_assembled.3mf even after edits were saved into it."""
    from object_healer.fill_panel import FillPanel
    opened = []
    panel = FillPanel(recent=lambda: multi_3mf, opener=opened.append)
    kit = multi_3mf.with_name("stand_assembled.3mf")
    assert panel.fill() == kit
    assert panel.fill() == kit, "an untouched result is replaced, not piled up"

    kit.write_bytes(b"supports painted and saved in Bambu Studio")
    second = panel.fill()
    assert second == multi_3mf.with_name("stand_assembled-2.3mf") and zipfile.is_zipfile(second)
    assert kit.read_bytes() == b"supports painted and saved in Bambu Studio"
    assert "Kept the existing stand_assembled.3mf" in panel._note.text()
    assert panel.fill() == second and opened[-1] == second

    plate = multi_3mf.with_name("stand_one_plate.3mf")
    plate.write_bytes(b"from an earlier session")
    assert panel.pack() == multi_3mf.with_name("stand_one_plate-2.3mf")
    assert plate.read_bytes() == b"from an earlier session"


def test_gui_dropping_multi_3mf_switches_to_fill_plate_tab(qapp, multi_3mf, monkeypatch):
    from object_healer import gui
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()
    assert win._tabs.currentIndex() == 0
    win._add_files([str(multi_3mf)])
    assert win._tabs.currentWidget() is win.fill_panel
    assert win.fill_panel._multi is not None


def test_plate_stage_renders_both_modes(qapp, multi_3mf):
    panel = fill_panel.FillPanel(recent=lambda: multi_3mf, opener=lambda p: None)
    panel.resize(1080, 720)
    assert panel._view_mode == "3d"
    for vmode in ("3d", "2.5d", "2d"):
        panel._set_view_mode(vmode)
        pm_asm = panel._stage.grab()
        assert not pm_asm.isNull() and pm_asm.width() > 0
    panel._set_preview_mode("one-plate")
    panel._core_veneer.setChecked(True)
    for vmode in ("3d", "2.5d", "2d"):
        panel._set_view_mode(vmode)
        pm_pack = panel._stage.grab()
        assert not pm_pack.isNull() and pm_pack.width() > 0



def test_core_veneer_in_assemble_and_one_plate(multi_3mf, tmp_path):
    plan = asm.MultiPlan(multi_3mf, out_dir=tmp_path)
    lay_asm = plan.layout("assemble", 1, base_extruder="3", core_extruder="black", veneer_mm=0.8)
    assert lay_asm.core_extruder == "2"
    assert "core slot 2 (0.8mm veneer)" in lay_asm.summary()
    out_asm = plan.write(lay_asm)
    with zipfile.ZipFile(out_asm) as z:
        mset = z.read(pf.MSET).decode()
        pset = json.loads(z.read(pf.PSET).decode())
    assert pset.get("flush_into_infill") == "1"
    mods = re.findall(r'<part id="\d+" subtype="modifier_part">.*?</part>', mset, re.S)
    assert len(mods) >= 2
    assert all('<metadata key="extruder" value="2"/>' in m for m in mods)

    lay_pack = plan.layout("one-plate", 1, base_extruder="3", core_extruder="black", veneer_mm=0.8)
    out_pack = plan.write(lay_pack)
    with zipfile.ZipFile(out_pack) as z:
        mset_pack = z.read(pf.MSET).decode()
    assert 'subtype="modifier_part"' in mset_pack


def test_raw_stl_wrap_and_single_part_core_veneer(qapp, tmp_path):
    from object_healer import core_veneer as cv
    verts, tris = _box_mesh(20.0, 20.0, 10.0)
    facets = []
    for a, b, c in tris:
        v1, v2, v3 = verts[a], verts[b], verts[c]
        facets.append(
            f"facet normal 0 0 1\n outer loop\n"
            f"  vertex {v1[0]} {v1[1]} {v1[2]}\n"
            f"  vertex {v2[0]} {v2[1]} {v2[2]}\n"
            f"  vertex {v3[0]} {v3[1]} {v3[2]}\n"
            f" endloop\nendfacet"
        )
    stl_path = tmp_path / "sign_logo.stl"
    stl_path.write_text("solid logo\n" + "\n".join(facets) + "\nendsolid logo\n")

    opened = []
    panel = fill_panel.FillPanel(recent=lambda: None, opener=opened.append)
    panel.load(stl_path, chosen=True)
    assert panel._plan is not None
    panel._count.setValue(1)
    panel._core_veneer.setChecked(True)
    panel._veneer_mm.setValue(0.8)
    out = panel.fill()
    assert out is not None and out.is_file()
    with zipfile.ZipFile(out) as z:
        mset = z.read(pf.MSET).decode()
    assert 'subtype="modifier_part"' in mset
    assert '<metadata key="extruder" value="2"/>' in mset


def test_detect_printer_kind_distinguishes_a1_a1mini_and_h2c():
    assert asm.detect_printer_kind({"printer_settings_id": "Bambu Lab A1 0.4 nozzle"}) == "a1"
    assert asm.detect_printer_kind({"printer_model": "Bambu Lab A1"}) == "a1"
    assert asm.detect_printer_kind({"print_settings_id": "0.20mm Standard @BBL A1"}) == "a1"
    assert asm.detect_printer_kind({"printer_settings_id": "Bambu Lab A1 mini 0.4 nozzle"}) == "other"
    assert asm.detect_printer_kind({"printer_model": "Bambu Lab A1 mini"}) == "other"
    assert asm.detect_printer_kind({"print_settings_id": "0.20mm Standard @BBL A1M"}) == "other"
    assert asm.detect_printer_kind({"printer_settings_id": "Bambu Lab H2C 0.4 nozzle"}) == "h2c"
    assert asm.detect_printer_kind({"printer_settings_id": "Bambu Lab X1 Carbon 0.4 nozzle"}) == "other"


@pytest.mark.parametrize("nozzle,expected_proc,expected_fil", [
    ("0.2", "0.10mm Standard @BBL A1 0.2 nozzle", "Bambu PLA Basic @BBL A1 0.2 nozzle"),
    ("0.4", "0.20mm Standard @BBL A1", "Bambu PLA Basic @BBL A1"),
    ("0.6", "0.30mm Standard @BBL A1 0.6 nozzle", "Bambu PLA Basic @BBL A1"),
    ("0.8", "0.40mm Standard @BBL A1 0.8 nozzle", "Bambu PLA Basic @BBL A1"),
])
def test_a1_settings_all_nozzles_and_clears_h2c_keys(nozzle, expected_proc, expected_fil):
    h2c_cfg = asm.h2c_settings({"filament_colour": ["#FFFFFF", "#000000", "#FF0000"]})
    h2c_cfg["wipe_tower_x"] = ["262.0"]
    h2c_cfg["wipe_tower_y"] = ["257.0"]
    out = asm.a1_settings(h2c_cfg, nozzle=nozzle)
    assert out["printer_model"] == "Bambu Lab A1"
    assert out["printer_settings_id"] == f"Bambu Lab A1 {nozzle} nozzle"
    assert out["print_settings_id"] == expected_proc
    assert out["filament_settings_id"] == [expected_fil] * 3
    assert out["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert out["printable_height"] == "256"
    assert out["extruder_printable_area"] == []
    assert out["bed_exclude_area"] == []
    assert out["physical_extruder_map"] == ["0"]
    assert out["nozzle_diameter"] == [nozzle]
    assert out["extruder_nozzle_count"] == ["1"]
    assert out["extruder_variant_list"] == ["Direct Drive Standard"]
    assert out["filament_self_index"] == ["1", "2", "3"]
    assert out["filament_extruder_variant"] == ["Direct Drive Standard"] * 3
    assert len(out["flush_volumes_matrix"]) == 9
    assert len(out["flush_volumes_vector"]) == 6
    assert out["prime_tower_width"] == "35"
    assert out["default_wipe_tower_pos"] == "0,1"
    assert float(out["wipe_tower_x"][0]) + 35.0 <= 256.0
    assert float(out["wipe_tower_y"][0]) + 35.0 <= 256.0
    for stale in ("deretract_speed_extruder_change", "extruder_nozzle_stats_new",
                  "farthest_point_timelapse", "unprintable_filament_types"):
        assert stale not in out


def test_printer_settings_and_error_cases():
    base = {"printer_settings_id": "Custom", "printable_area": ["0x0", "200x0", "200x200", "0x200"]}
    assert asm.printer_settings(base, None) == base
    assert asm.printer_settings(base, "source") == base
    assert asm.printer_settings(base, "a1")["printer_model"] == "Bambu Lab A1"
    assert asm.printer_settings(base, "h2c")["printer_model"] == "Bambu Lab H2C"
    with pytest.raises(ValueError, match="Unsupported printer target"):
        asm.printer_settings(base, "x1c")
    with pytest.raises(ValueError, match="Unsupported Bambu Lab A1 nozzle"):
        asm.a1_settings(base, nozzle="0.5")


def test_multiplan_a1_overrides_h2c_source_and_preserves_h2c_compat(multi_3mf, tmp_path):
    mp = asm.MultiPlan(multi_3mf, out_dir=tmp_path)
    assert mp.bed_for(printer="a1") == (0.0, 0.0, 256.0, 256.0)
    assert mp.usable_area(printer="a1") == (3.0, 3.0, 253.0, 253.0)

    # Assemble mode on A1 (overrides H2C source!)
    lay_a1 = mp.layout(mode="assemble", count=1, printer="a1")
    assert lay_a1.fits and lay_a1.printer == "a1" and not lay_a1.h2c
    assert lay_a1.area == (3.0, 3.0, 253.0, 253.0)
    assert lay_a1.tower == (15.0, 218.0, 50.0, 253.0)
    assert "A1 256x256" in lay_a1.summary() and "H2C" not in lay_a1.summary()
    out_a1 = mp.write(lay_a1, tmp_path / "stand_a1_assembled.3mf")
    with zipfile.ZipFile(out_a1) as z:
        pset = json.loads(z.read(pf.PSET))
    assert pset["printer_model"] == "Bambu Lab A1"
    assert pset["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert pset["extruder_printable_area"] == []
    assert pset["physical_extruder_map"] == ["0"]
    assert pset["wipe_tower_x"] == ["15.000"] and pset["wipe_tower_y"] == ["218.000"]

    # One-plate mode on A1
    lay_pack = mp.layout(mode="one-plate", printer="a1")
    assert lay_pack.fits and len(lay_pack.packed) == 5
    assert lay_pack.printer == "a1" and not lay_pack.h2c
    out_pack = mp.write(lay_pack, tmp_path / "stand_a1_one_plate.3mf")
    with zipfile.ZipFile(out_pack) as z:
        pset_pack = json.loads(z.read(pf.PSET))
    assert pset_pack["printer_settings_id"] == "Bambu Lab A1 0.4 nozzle"

    # Legacy h2c=True backwards compatibility
    lay_h2c = mp.layout(mode="assemble", count=1, h2c=True)
    assert lay_h2c.h2c and lay_h2c.printer == "h2c"

    # Conflicting h2c=True and printer="a1" raises ValueError
    with pytest.raises(ValueError, match="Conflicting printer options"):
        mp.layout(mode="assemble", h2c=True, printer="a1")


def test_multiplan_a1_ams_lite_slots(multi_3mf, tmp_path):
    six_colors = ["#FFFFFF", "#000000", "#FF0000", "#FFD700", "#00AA00", "#0000FF"]
    src_trim = tmp_path / "six_trim.3mf"
    with zipfile.ZipFile(multi_3mf) as zin, zipfile.ZipFile(src_trim, "w") as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == pf.PSET:
                cfg = json.loads(data)
                cfg["filament_colour"] = six_colors
                data = json.dumps(cfg).encode()
            zout.writestr(name, data)
    mp1 = asm.MultiPlan(src_trim, out_dir=tmp_path)
    lay1 = mp1.layout(mode="assemble", count=1, printer="a1")
    assert lay1.ams_slots == 4
    out1 = mp1.write(lay1, tmp_path / "six_trim_a1.3mf")
    with zipfile.ZipFile(out1) as z:
        cfg1 = json.loads(z.read(pf.PSET))
    assert len(cfg1["filament_colour"]) == 4
    assert len(cfg1["filament_self_index"]) == 4

    # When a part explicitly uses slot 5, preserve all 6 slots and report AMS Lite overflow
    src_keep = tmp_path / "six_keep.3mf"
    with zipfile.ZipFile(src_trim) as zin, zipfile.ZipFile(src_keep, "w") as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == pf.MSET:
                data = data.replace(
                    b'<part id="1" subtype="normal_part"><metadata key="name" value="White lower"/><metadata key="extruder" value="1"/>',
                    b'<part id="1" subtype="normal_part"><metadata key="name" value="White lower"/><metadata key="extruder" value="5"/>',
                )
            zout.writestr(name, data)
    mp2 = asm.MultiPlan(src_keep, out_dir=tmp_path)
    lay2 = mp2.layout(mode="assemble", count=1, printer="a1")
    assert lay2.ams_slots == 6
    assert "AMS Lite 6/4 slots" in lay2.summary()
    out2 = mp2.write(lay2, tmp_path / "six_keep_a1.3mf")
    with zipfile.ZipFile(out2) as z:
        cfg2 = json.loads(z.read(pf.PSET))
    assert len(cfg2["filament_colour"]) == 6


def test_plate_stage_renders_a1_256_bed_and_hud_badges_for_plan_and_multi(qapp, multi_3mf, tmp_path):
    from object_healer.plate_stage import PlateStage

    stage = PlateStage()
    stage.resize(720, 520)

    # MultiPlan on A1 vs H2C
    mp = asm.MultiPlan(multi_3mf, out_dir=tmp_path)
    lay_a1 = mp.layout(mode="assemble", count=1, printer="a1")
    stage.set_state(multi=mp, layout=lay_a1, mode="assemble")
    assert stage._bed_size() == (256.0, 256.0)
    assert stage._printer_kind() == "a1"
    assert stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle"
    for vmode in ("3d", "2.5d", "2d"):
        stage.set_view_mode(vmode)
        pm = stage.grab()
        assert not pm.isNull() and pm.width() > 0 and pm.height() > 0
        # Guard against painter-brush leaks onto the top-left dark HUD badge (#181a1f)
        px = pm.toImage().pixelColor(18, 14)
        assert max(px.red(), px.green(), px.blue()) < 48

    lay_h2c = mp.layout(mode="assemble", count=1, printer="h2c", base_extruder="3")
    stage.set_state(multi=mp, layout=lay_h2c, mode="assemble")
    assert stage._printer_kind() == "h2c"
    assert stage.hud_printer_badge_text().startswith("H2C Dual Nozzle ·")

    # Single-object Plan on A1 (including AMS Lite >4 badge)
    from test_plate_fill import CFG as PF_CFG, ROOT as PF_ROOT, SETTINGS as PF_SET, SUB as PF_SUB
    single_path = tmp_path / "single_box.3mf"
    with zipfile.ZipFile(single_path, "w") as z:
        z.writestr(pf.MODEL, PF_ROOT)
        z.writestr("3D/Objects/object_1.model", PF_SUB)
        z.writestr(pf.MSET, PF_SET)
        z.writestr(pf.PSET, json.dumps(PF_CFG))
    plan = pf.Plan(single_path, out_dir=tmp_path)
    assert plan.bed == (0.0, 0.0, 200.0, 100.0)
    lay_plan_a1 = plan.layout(6, gap=2.0, printer="a1")
    stage.set_state(plan=plan, layout=lay_plan_a1, mode="fill")
    assert stage._bed_size() == (256.0, 256.0)
    assert stage._printer_kind() == "a1"
    assert stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle"
    for vmode in ("3d", "2.5d", "2d"):
        stage.set_view_mode(vmode)
        pm = stage.grab()
        assert not pm.isNull() and pm.width() > 0 and pm.height() > 0
        # Guard against painter-brush leaks onto the top-left dark HUD badge (#181a1f)
        px = pm.toImage().pixelColor(18, 14)
        assert max(px.red(), px.green(), px.blue()) < 48
    assert plan.bed == (0.0, 0.0, 200.0, 100.0)  # Plan.bed remains unchanged

    lay_plan_a1.ams_slots = 6
    assert stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle · 6/4 AMS Lite"
