"""Plate fill on a synthetic Bambu-style 3mf: a 10 x 6 x 4 mm box on a 200 x 100 mm bed."""
import json
import re
import zipfile

import pytest

from object_healer import cli
from object_healer import plate_fill as pf

VERTS = [(x, y, z) for x in (-5, 5) for y in (-3, 3) for z in (-2, 2)]
MESH = "".join('<vertex x="%g" y="%g" z="%g"/>' % v for v in VERTS)
ROOT = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n <resources>\n'
        '  <object id="2" type="model"><components><component p:path="/3D/Objects/object_1.model" '
        'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n </resources>\n'
        ' <build>\n  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 50 50 2" printable="1" />\n'
        '  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 90 50 2" printable="1" />\n </build>\n</model>\n')
SUB = ('<model><resources><object id="1" type="model"><mesh><vertices>%s</vertices></mesh>'
       '</object></resources></model>' % MESH)
PLATE = ('  <plate>\n    <metadata key="plater_id" value="%d"/>\n    <model_instance>\n'
         '      <metadata key="object_id" value="2"/>\n      <metadata key="instance_id" value="%d"/>\n'
         '      <metadata key="identify_id" value="%d"/>\n    </model_instance>\n  </plate>\n')
SETTINGS = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <object id="2">\n'
            '    <metadata key="name" value="box"/>\n  </object>\n'
            + PLATE % (1, 0, 95) + PLATE % (2, 1, 96)
            + '  <assemble>\n   <assemble_item object_id="2" instance_id="0" transform="x" offset="0 0 0" />\n'
            '   <assemble_item object_id="2" volume_id="0" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
            '  </assemble>\n</config>\n')
CFG = {"printer_settings_id": "Test Printer", "printable_area": ["0x0", "200x0", "200x100", "0x100"],
       "extruder_printable_area": ["0x0,190x0,190x100,0x100", "20x0,200x0,200x100,20x100"],
       "bed_exclude_area": [], "enable_prime_tower": "1", "prime_tower_width": "30",
       "wipe_tower_x": ["100", "50"], "wipe_tower_y": ["50", "50"], "filament_colour": ["#000", "#fff"]}


@pytest.fixture
def box3mf(tmp_path):
    path = tmp_path / "box.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", SUB)
        z.writestr(pf.MSET, SETTINGS)
        z.writestr(pf.PSET, json.dumps(CFG))
        z.writestr("Metadata/plate_2.png", b"x")
    return path


def read(path):
    z = zipfile.ZipFile(path)
    return z, z.read(pf.MODEL).decode(), z.read(pf.MSET).decode(), json.loads(z.read(pf.PSET))


def test_instances_fill_one_plate_clear_of_tower_and_single_nozzle_strips(box3mf):
    plan = pf.Plan(box3mf)
    assert (plan.name, plan.printer) == ("box", "Test Printer")
    lay = plan.layout(20, gap=2)
    out = plan.write(lay, plan.default_output(20))
    assert out.name == "box_x20.3mf"
    z, model, mset, cfg = read(out)
    xfs = [[float(v) for v in t.split()] for t in re.findall(r'<item objectid="2"[^>]*transform="([^"]+)"', model)]
    assert len(xfs) == 20 and mset.count("<plate>") == 1
    assert len(set(re.findall(r'key="identify_id" value="(\d+)"', mset))) == 20
    assert len(re.findall(r'instance_id="\d+" transform', mset)) == 20 and 'volume_id="0"' in mset
    assert "Metadata/plate_2.png" not in z.namelist()
    assert {t[11] for t in xfs} == {2.0}  # resting on the bed
    tower = (float(cfg["wipe_tower_x"][0]), float(cfg["wipe_tower_y"][0]))
    tower += (tower[0] + 30, tower[1] + 30)
    assert len(cfg["wipe_tower_y"]) == 1
    rects = [(t[9] - 5, t[10] - 3, t[9] + 5, t[10] + 3) for t in xfs]
    for i, a in enumerate(rects):
        assert 20 <= a[0] and a[2] <= 190 and 0 <= a[1] and a[3] <= 100  # both nozzles reach
        assert not pf.hits(a, tower, 0)
        assert not any(pf.hits(a, b, 2 - 1e-6) for b in rects[:i])


def test_refuses_rather_than_spill_and_never_overwrites(box3mf):
    plan = pf.Plan(box3mf)
    lay = plan.layout(500)
    assert not lay.fits and "not 500" in lay.summary()
    with pytest.raises(pf.FillError, match="fit on one plate"):
        plan.write(lay, box3mf.with_name("x.3mf"))
    with pytest.raises(pf.FillError, match="overwrite the source"):
        plan.write(plan.layout(2), box3mf)
    first = plan.write(plan.layout(2), plan.default_output(2))
    assert plan.default_output(2) == first.with_name("box_x2-2.3mf")


def test_turning_swaps_the_footprint(box3mf):
    lay = pf.Plan(box3mf).layout(1, rotate=90)
    assert [round(v, 6) for v in lay.part] == [6, 10]
    assert abs(lay.xfs[0][1]) == pytest.approx(1.0)  # x axis now maps onto y


def test_two_different_objects_are_refused(box3mf, tmp_path):
    two = tmp_path / "two.3mf"
    with zipfile.ZipFile(box3mf) as z, zipfile.ZipFile(two, "w") as o:
        for name in z.namelist():
            data = z.read(name)
            if name == pf.MODEL:
                data = data.replace(b'<item objectid="2" transform="1 0 0 0 1 0 0 0 1 90',
                                    b'<item objectid="3" transform="1 0 0 0 1 0 0 0 1 90')
            o.writestr(name, data)
    with pytest.raises(pf.FillError, match="2 different objects"):
        pf.Plan(two)


def test_recent_project_is_the_newest_existing_3mf(tmp_path, box3mf):
    conf = tmp_path / "BambuStudio.conf"
    conf.write_text("# header\n" + json.dumps({"recent_projects": {
        "001": str(tmp_path / "gone.3mf"), "002": str(box3mf), "003": str(tmp_path / "older.3mf")}}))
    assert pf.recent_project(conf) == box3mf
    assert pf.recent_project(tmp_path / "missing.conf") is None


def test_cli_fill(box3mf, capsys):
    assert cli.main(["fill", str(box3mf), "-n", "12", "--dry-run"]) == 0
    assert "12 placed" in capsys.readouterr().out
    assert cli.main(["fill", str(box3mf), "-n", "900"]) == 1
    assert cli.main(["fill", str(box3mf), "-n", "12"]) == 0
    assert (box3mf.parent / "box_x12.3mf").is_file()


def rewrite(src, dst, edits):
    with zipfile.ZipFile(src) as z, zipfile.ZipFile(dst, "w") as o:
        for name in z.namelist():
            data = z.read(name)
            for old, new in edits.get(name, []):
                data = data.replace(old, new)
            o.writestr(name, data)
        for name, data in edits.get("+", []):
            o.writestr(name, data)
    return dst


def test_hostile_files_are_refused_not_crashed(box3mf, tmp_path):
    loop = rewrite(box3mf, tmp_path / "loop.3mf", {"3D/Objects/object_1.model": [(
        b"<mesh>", b'<components><component p:path="/3D/Objects/object_1.model" objectid="1"/>'
                   b"</components><mesh>")]})
    with pytest.raises(pf.FillError, match="loop"):
        pf.Plan(loop)
    weird = rewrite(box3mf, tmp_path / "id.3mf", {pf.MODEL: [(b'objectid="1"', b'objectid=".*"')]})
    with pytest.raises(pf.FillError, match="object id"):
        pf.Plan(weird)
    bad_item = rewrite(box3mf, tmp_path / "item.3mf", {pf.MODEL: [(b'objectid="2"', b'objectid="2)"')]})
    with pytest.raises(pf.FillError, match="object id"):
        pf.Plan(bad_item)


def test_component_fan_out_is_capped(box3mf, tmp_path):
    # Objects 10..14 each point at the next one ten times: 10^5 visits, no loop, few vertices.
    chain = "".join(
        '<object id="%d" type="model"><components>%s</components></object>'
        % (i, '<component objectid="%d"/>' % (i + 1) * 10) for i in range(10, 15))
    sub = SUB.replace("<resources>", "<resources>" + chain).replace('id="1"', 'id="15"')
    fan = rewrite(box3mf, tmp_path / "fan.3mf", {
        "3D/Objects/object_1.model": [(SUB.encode(), sub.encode())],
        pf.MODEL: [(b'objectid="1"', b'objectid="10"')]})
    with pytest.raises(pf.FillError, match="components"):
        pf.Plan(fan)


def test_unchanged_parts_are_copied_intact(box3mf):
    plan = pf.Plan(box3mf)
    out = plan.write(plan.layout(3), plan.default_output(3))
    with zipfile.ZipFile(box3mf) as a, zipfile.ZipFile(out) as b:
        assert a.read("3D/Objects/object_1.model") == b.read("3D/Objects/object_1.model")


def test_plan_a1_bed_promotion_and_back_left_tower(box3mf, tmp_path):
    plan = pf.Plan(box3mf, out_dir=tmp_path)
    assert plan.bed == (0.0, 0.0, 200.0, 100.0)
    assert plan.bed_for("source") == (0.0, 0.0, 200.0, 100.0)
    assert plan.bed_for("a1") == (0.0, 0.0, 256.0, 256.0)
    assert plan.bed_for("h2c") == (0.0, 0.0, 330.0, 320.0)
    assert plan.usable_area(printer="a1") == (3.0, 3.0, 253.0, 253.0)

    lay = plan.layout(20, gap=2, printer="a1")
    assert lay.fits and lay.printer == "a1" and not lay.h2c
    assert lay.tower == (15.0, 218.0, 50.0, 253.0)
    assert "A1 256x256" in lay.summary()

    out = plan.write(lay, tmp_path / "box_a1_x20.3mf")
    _, model, _, cfg = read(out)
    assert cfg["printer_model"] == "Bambu Lab A1"
    assert cfg["printer_settings_id"] == "Bambu Lab A1 0.4 nozzle"
    assert cfg["print_settings_id"] == "0.20mm Standard @BBL A1"
    assert cfg["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert cfg["printable_height"] == "256"
    assert cfg["extruder_printable_area"] == []
    assert cfg["bed_exclude_area"] == []
    assert cfg["physical_extruder_map"] == ["0"]
    assert cfg["prime_tower_width"] == "35"
    assert cfg["wipe_tower_x"] == ["15.000"]
    assert cfg["wipe_tower_y"] == ["218.000"]
    assert cfg["filament_self_index"] == ["1", "2"]
    assert len(cfg["flush_volumes_matrix"]) == 4

    xfs = [[float(v) for v in t.split()] for t in re.findall(r'<item objectid="2"[^>]*transform="([^"]+)"', model)]
    assert len(xfs) == 20
    for xf in xfs:
        rect = (xf[9] - 5, xf[10] - 3, xf[9] + 5, xf[10] + 3)
        assert 3.0 <= rect[0] and rect[2] <= 253.0 and 3.0 <= rect[1] and rect[3] <= 253.0
        assert not pf.hits(rect, lay.tower, 0)


def test_plan_a1_ams_lite_trims_unused_and_preserves_used_over_4(box3mf, tmp_path):
    six_colors = ["#FFFFFF", "#000000", "#FF0000", "#FFD700", "#00AA00", "#0000FF"]
    six_unused = rewrite(box3mf, tmp_path / "six_unused.3mf", {
        pf.PSET: [(json.dumps(CFG).encode(), json.dumps({**CFG, "filament_colour": six_colors}).encode())],
    })
    plan1 = pf.Plan(six_unused, out_dir=tmp_path)
    lay1 = plan1.layout(4, printer="a1")
    assert lay1.ams_slots == 4
    assert "AMS Lite" not in lay1.summary()
    out1 = plan1.write(lay1, tmp_path / "six_unused_a1.3mf")
    _, _, _, cfg1 = read(out1)
    assert len(cfg1["filament_colour"]) == 4
    assert len(cfg1["filament_settings_id"]) == 4
    assert len(cfg1["filament_self_index"]) == 4
    assert len(cfg1["flush_volumes_matrix"]) == 16

    six_used = rewrite(six_unused, tmp_path / "six_used.3mf", {
        pf.MSET: [(b'<metadata key="name" value="box"/>',
                   b'<metadata key="name" value="box"/>\n    <metadata key="extruder" value="5"/>')],
    })
    plan2 = pf.Plan(six_used, out_dir=tmp_path)
    lay2 = plan2.layout(4, printer="a1")
    assert lay2.ams_slots == 6
    assert "AMS Lite 6/4 slots" in lay2.summary()
    out2 = plan2.write(lay2, tmp_path / "six_used_a1.3mf")
    _, _, _, cfg2 = read(out2)
    assert len(cfg2["filament_colour"]) == 6
    assert len(cfg2["filament_self_index"]) == 6
    assert len(cfg2["flush_volumes_matrix"]) == 36


def test_plan_component_z_translation_lands_flush_on_bed(box3mf, tmp_path):
    shifted = rewrite(box3mf, tmp_path / "shifted.3mf", {
        pf.MODEL: [(b'transform="1 0 0 0 1 0 0 0 1 0 0 0"', b'transform="1 0 0 0 1 0 0 0 1 0 0 2"')],
    })
    plan = pf.Plan(shifted)
    lay = plan.layout(1, printer="a1")
    # Component already lifts z=[-2..2] by +2 to z=[0..4], so build item Z must be 0 (not +2).
    assert lay.xfs[0][11] == pytest.approx(0.0)


def test_plan_invalid_printer_target_raises(box3mf):
    plan = pf.Plan(box3mf)
    with pytest.raises(ValueError, match="Unsupported printer target"):
        plan.layout(1, printer="invalid")


def test_plan_refuses_non_millimeter_3mf(box3mf, tmp_path):
    inch_3mf = rewrite(box3mf, tmp_path / "inch.3mf", {
        pf.MODEL: [(b'unit="millimeter"', b'unit="inch"')],
    })
    with pytest.raises(pf.FillError, match="not measured in millimetres"):
        pf.Plan(inch_3mf)

    sub_inch = rewrite(box3mf, tmp_path / "sub_inch.3mf", {
        "3D/Objects/object_1.model": [(b"<model>", b'<model unit="inch">')],
    })
    with pytest.raises(pf.FillError, match="not measured in millimetres"):
        pf.Plan(sub_inch)


def test_plan_refuses_part_taller_than_printer_z_reach(box3mf, tmp_path):
    tall_verts = [(x, y, z) for x in (-5, 5) for y in (-3, 3) for z in (0, 300)]
    tall_mesh = "".join('<vertex x="%g" y="%g" z="%g"/>' % v for v in tall_verts)
    tall_sub = ('<model><resources><object id="1" type="model"><mesh><vertices>%s</vertices></mesh>'
                '</object></resources></model>' % tall_mesh)
    tall_cfg = {**CFG, "printable_height": "256"}
    tall_3mf = tmp_path / "tall.3mf"
    with zipfile.ZipFile(tall_3mf, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", tall_sub)
        z.writestr(pf.MSET, SETTINGS)
        z.writestr(pf.PSET, json.dumps(tall_cfg))
    plan = pf.Plan(tall_3mf)
    with pytest.raises(pf.FillError, match="300 mm tall"):
        plan.layout(1)

    # Dual-nozzle lower reach caps height unless any_nozzle=True
    dual_cfg = {**CFG, "printable_height": "320", "extruder_printable_height": ["320", "280"]}
    dual_3mf = tmp_path / "dual.3mf"
    with zipfile.ZipFile(dual_3mf, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", tall_sub)
        z.writestr(pf.MSET, SETTINGS)
        z.writestr(pf.PSET, json.dumps(dual_cfg))
    dual_plan = pf.Plan(dual_3mf)
    with pytest.raises(pf.FillError, match="280 mm with every nozzle"):
        dual_plan.layout(1, any_nozzle=False)
    assert dual_plan.layout(1, any_nozzle=True).fits


def test_write_strips_stale_gcode_files(box3mf, tmp_path):
    sliced = tmp_path / "sliced.3mf"
    with zipfile.ZipFile(box3mf) as z_in, zipfile.ZipFile(sliced, "w") as z_out:
        for name in z_in.namelist():
            z_out.writestr(name, z_in.read(name))
        z_out.writestr("Metadata/plate_1.gcode", b"; stale gcode")
        z_out.writestr("Metadata/plate_1.gcode.md5", b"deadbeef")
    plan = pf.Plan(sliced, out_dir=tmp_path)
    out = plan.write(plan.layout(2), tmp_path / "filled.3mf")
    with zipfile.ZipFile(out) as z:
        assert "Metadata/plate_1.gcode" not in z.namelist()
        assert "Metadata/plate_1.gcode.md5" not in z.namelist()
