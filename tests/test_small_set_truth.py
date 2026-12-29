"""What the small set reports must be what happened: the material kept, the plate measured, the
part still standing. Every input is synthetic and lives under tmp_path."""
import json
import os
import re
import struct
import tempfile
import zipfile
from pathlib import Path

import pytest

from object_healer import blender as repair, local_tools as lt, small_set as s
from test_small_set import FACES, FakeHeal, needs_presets, refused, scratch  # noqa: F401

SIZE = (10, 20, 30)  # no two sides alike, so a turned part cannot pass for an upright one
BOX = [(x, y, z) for z in (0, 30) for x, y in ((0, 0), (10, 0), (10, 20), (0, 20))]
A1 = {"printer_model": "Bambu Lab A1", "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
      "print_settings_id": "0.20mm Standard @BBL A1", "filament": "Bambu PETG Basic @BBL A1",
      "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256",
      "physical_extruder_map": ["0"],
      "nozzle_diameter": ["0.4"]}
H2C = {"printer_model": "Bambu Lab H2C", "printer_settings_id": "Bambu Lab H2C 0.4 nozzle",
       "print_settings_id": "0.20mm Standard @BBL H2C", "filament": "Bambu PETG Basic @BBL H2C 0.4 nozzle",
       "printable_area": ["0x0", "330x0", "330x320", "0x320"], "printable_height": "325",
       "extruder_printable_height": ["320", "325"], "physical_extruder_map": ["1", "0"],
       "nozzle_diameter": ["0.4", "0.4"]}
TYPES = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
         '<Default Extension="config" ContentType="text/plain"/></Types>')
RELS = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="r1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')


def box_stl(path: Path) -> Path:
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *BOX[a], *BOX[b], *BOX[c], 0) for a, b, c in FACES)
    path.write_bytes(b"synthetic box".ljust(80) + struct.pack("<I", len(FACES)) + body)
    return path


def project(path: Path, printer=A1, *, plates=1, slots=1, own=None, settings=True, model=True,
            unit="millimeter", height=30, extra=None) -> Path:
    """One 10 x 20 x 30 mm part per plate. `own` are settings the owner changed from the preset."""
    points = "".join(f'<vertex x="{x}" y="{y}" z="{z and height}"/>' for x, y, z in BOX)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in FACES)
    ids = range(1, plates + 1)
    objects = "".join(f'<object id="{i}" type="model"><mesh><vertices>{points}</vertices>'
                      f"<triangles>{triangles}</triangles></mesh></object>" for i in ids)
    items = "".join(f'<item objectid="{i}" transform="1 0 0 0 1 0 0 0 1 {i * 300 - 200} 128 0"/>' for i in ids)
    config = {key: value for key, value in printer.items() if key != "filament"}
    config.update({"filament_settings_id": [printer["filament"]] * slots, "filament_type": ["PETG"] * slots,
                   "filament_colour": ["#FFFFFF"] * slots, "enable_support": "0", **(own or {}),
                   "different_settings_to_system": [";".join(own or {})] + [""] * (slots + 1)})
    parts = "<config>" + "".join(
        f'<object id="{i}"><metadata key="name" value="Box {i}"/><metadata key="extruder" value="1"/></object>'
        for i in ids) + "".join(
        f'<plate><metadata key="plater_id" value="{i}"/><model_instance><metadata key="object_id" value="{i}"/>'
        f'<metadata key="instance_id" value="0"/><metadata key="identify_id" value="{99 + i}"/>'
        "</model_instance></plate>" for i in ids) + "</config>"
    with zipfile.ZipFile(path, "w") as made:
        made.writestr("[Content_Types].xml", TYPES)
        made.writestr("_rels/.rels", RELS)
        if model:
            made.writestr("3D/3dmodel.model", f'<model unit="{unit}" xmlns="http://schemas.microsoft.com/'
                          f'3dmanufacturing/core/2015/02"><resources>{objects}</resources><build>{items}</build></model>')
        if settings:
            made.writestr("Metadata/project_settings.config", json.dumps(config))
            made.writestr("Metadata/model_settings.config", parts)
        for name, data in (extra or {}).items():
            made.writestr(name, data)
    return path


def settings_of(path: Path) -> dict:
    with zipfile.ZipFile(path) as made:
        return json.loads(made.read("Metadata/project_settings.config"))


# ---- Another printer keeps the material -------------------------------------------------------

@needs_presets
@pytest.mark.parametrize("start, target, machine", [
    (A1, "h2c", "Bambu Lab H2C 0.4 nozzle"), (H2C, "a1", "Bambu Lab A1 0.4 nozzle")])
def test_fill_for_another_printer_keeps_the_material_and_lists_the_changes(tmp_path, start, target, machine):
    source = project(tmp_path / "petg.3mf", start, own={"sparse_infill_density": "42%"})
    out = tmp_path / "two.3mf"
    doc = s.fill(str(source), 2, str(out), target)
    made = settings_of(out)
    assert made["printer_settings_id"] == machine == doc["printer_preset"]
    assert doc["source_printer_preset"] == start["printer_settings_id"] and doc["printer"] == target
    assert set(made["filament_type"]) == {"PETG"} and made["filament_settings_id"][0].startswith("Bambu PETG Basic")
    assert made["enable_support"] == "0"
    listed = " | ".join(doc["changes"])
    assert machine in listed and "Bambu PETG Basic" in listed and doc["changes_total"] >= len(doc["changes"])
    assert "sparse_infill_density 42%" in doc["changes"][0]  # the owner's own setting comes first
    assert s.inspect(str(out))["bambu_audit"]["reverting_settings"] == 0
    assert s.count_fit(str(source), target)["max_fit"] == doc["max_fit"] >= 2


@needs_presets
def test_fill_and_fix_agree_on_the_settings_for_another_printer(tmp_path):
    source = project(tmp_path / "petg.3mf", own={"enable_support": "1"})
    s.fill(str(source), 2, str(tmp_path / "filled.3mf"), "h2c")
    s.fix(str(source), str(tmp_path / "fixed.3mf"), "presets", "h2c")
    filled, fixed = settings_of(tmp_path / "filled.3mf"), settings_of(tmp_path / "fixed.3mf")
    assert filled["enable_support"] == fixed["enable_support"] == "1"  # supports he turned on stay on
    moved = {"wipe_tower_x", "wipe_tower_y"}
    assert {k: v for k, v in filled.items() if k not in moved} == {k: v for k, v in fixed.items() if k not in moved}


@needs_presets
def test_fill_for_the_printer_the_project_already_has_changes_no_setting(tmp_path):
    source = project(tmp_path / "petg.3mf", slots=6)  # more slots than an AMS Lite holds
    doc = s.fill(str(source), 2, str(tmp_path / "two.3mf"), "a1")
    before, after = settings_of(source), settings_of(tmp_path / "two.3mf")
    assert after["filament_type"] == ["PETG"] * 6 and "changes" not in doc
    assert after["filament_settings_id"] == before["filament_settings_id"]


@needs_presets
def test_a_printer_change_bambu_studio_would_undo_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "_settings_reset", lambda path: 2)
    out = tmp_path / "two.3mf"
    refused(lambda: s.fill(str(project(tmp_path / "petg.3mf")), 2, str(out), "h2c"), 'Use printer "source"')
    assert sorted(p.name for p in tmp_path.iterdir()) == ["petg.3mf"]


def test_fill_leaves_out_what_was_sliced_for_the_old_plate(tmp_path):
    source = project(tmp_path / "sliced.3mf", extra={"Metadata/plate_1.gcode": "G28", "Metadata/plate_1.gcode.md5": "0"})
    s.fill(str(source), 2, str(tmp_path / "two.3mf"))
    with zipfile.ZipFile(tmp_path / "two.3mf") as made:
        assert not [name for name in made.namelist() if ".gcode" in name]


# ---- A .3mf without Bambu settings ------------------------------------------------------------

def test_a_plain_3mf_is_never_said_to_have_changed_printer(tmp_path, scratch, monkeypatch):  # noqa: F811
    bare = project(tmp_path / "bare.3mf", settings=False)
    fake = FakeHeal(monkeypatch)
    out = tmp_path / "out.3mf"
    for mode in ("heal_and_presets", "presets"):
        refused(lambda: s.fix(str(bare), str(out), mode, "h2c"), "has no Bambu settings", 'Use printer "source"')
    line = refused(lambda: s.fix(str(bare), str(out), "presets"), "has no Bambu settings", 'Use mode "heal"')
    assert "There is no item" not in line and not fake.calls and not out.exists()
    doc = s.fix(str(bare), str(out))
    assert doc["mode"] == "heal" and fake.calls[0][2]["fix_bambu"] is False
    assert "no Bambu settings" in doc["notes"][0]
    for call in (lambda: s.count_fit(str(bare)), lambda: s.fill(str(bare), 2, str(tmp_path / "x.3mf"))):
        refused(call, "has no Bambu settings", "saved by Bambu Studio")


def test_a_missing_part_of_a_project_is_named_without_zipfiles_sentence(tmp_path):
    whole = project(tmp_path / "whole.3mf")
    with zipfile.ZipFile(whole) as old, zipfile.ZipFile(tmp_path / "half.3mf", "w") as half:
        for name in old.namelist():
            if name != "Metadata/model_settings.config":
                half.writestr(name, old.read(name))
    error = s._engine_error(KeyError("There is no item named 'Metadata/x.config' in the archive"), "half.3mf")
    assert str(error) == "half.3mf has no Metadata/x.config; it is not a complete Bambu Studio project."
    line = refused(lambda: s.fix(str(tmp_path / "half.3mf"), str(tmp_path / "out.3mf"), "presets"))
    assert "There is no item" not in line


# ---- What fits ---------------------------------------------------------------------------------

def both(source: Path, printer: str = "source"):
    """The two calls that say what fits, each as a function to run."""
    out = source.with_name("filled.3mf")
    return (lambda: s.count_fit(str(source), printer)), (lambda: s.fill(str(source), 2, str(out), printer))


@needs_presets
def test_a_part_taller_than_the_other_printer_does_not_fit_it(tmp_path):
    source = project(tmp_path / "tall.3mf", H2C, height=300)
    assert s.count_fit(str(source))["max_fit"] > 1  # it does fit the printer it was made for
    for call in both(source, "a1"):
        refused(call, "The part is 300 mm tall", 'printer "a1" prints up to 256 mm, so no copy fits')
    for call in both(project(tmp_path / "taller.3mf", height=400), "h2c"):
        refused(call, "400 mm tall", "up to 320 mm with every nozzle")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tall.3mf", "taller.3mf"]


def test_a_part_may_be_exactly_as_tall_as_its_printer(tmp_path):
    for call in both(project(tmp_path / "full.3mf", height=256)):
        doc = call()
        assert (doc["part_height_mm"], doc["max_height_mm"]) == (256.0, 256.0) and doc["max_fit"] > 1
    for call in both(project(tmp_path / "over.3mf", height=256.5)):
        refused(call, "256.5 mm tall", "up to 256 mm")
    # the lower of two nozzles is the limit, as the plate is where both of them reach
    assert s.count_fit(str(project(tmp_path / "h2c.3mf", H2C, height=320)))["max_height_mm"] == 320.0
    refused(both(project(tmp_path / "h2c.3mf", H2C, height=323))[0], "320 mm with every nozzle")


@pytest.mark.parametrize("height", [None, "", "tall", "nan", "inf"])
def test_a_printer_of_unknown_height_is_not_called_a_fit(tmp_path, height):
    printer = {**A1, "printable_height": height}
    for call in both(project(tmp_path / "one.3mf", printer)):
        refused(call, "does not say how tall its printer can print")


@pytest.mark.parametrize("unit, named", [("inch", "inch"), ("centimeter", "centimeter"), ("cubit", "unknown")])
def test_a_project_in_another_unit_gets_no_count_and_no_plate(tmp_path, unit, named):
    for call in both(project(tmp_path / "other.3mf", unit=unit)):
        refused(call, "is not measured in millimetres", named, "Save it again in Bambu Studio")
    assert [p.name for p in tmp_path.iterdir()] == ["other.3mf"]


def test_the_unit_of_a_mesh_kept_in_its_own_file_counts_too(tmp_path):
    source = project(tmp_path / "split.3mf", extra={
        "3D/Objects/part.model": "<!-- <model unit='millimeter'> --><model xml:lang='en' unit='inch'></model>"})
    for call in both(source):
        refused(call, "is not measured in millimetres", "inch")
    refused(lambda: s.inspect(str(source)), "mixes units (inch, millimeter)")


# ---- Measuring --------------------------------------------------------------------------------

def test_inspect_measures_the_plate_it_was_asked_for(tmp_path):
    two = project(tmp_path / "two.3mf", plates=2)
    for plate in (1, 2):
        doc = s.inspect(str(two), plate)["geometry"]
        assert doc["part_sizes"] == [{"name": f"Box {plate}", "size_mm": [10.0, 20.0, 30.0], "copies": 1}]
        assert (doc["plate"], doc["plates_total"], doc["parts"], doc["faces"]) == (plate, 2, 1, 12)
        assert doc["all_parts_span_mm"] == [10.0, 20.0, 30.0] and "size_mm" not in doc
    refused(lambda: s.inspect(str(two), 9), "has no plate 9", "Use one of: 1, 2.")
    refused(lambda: s.inspect(str(project(tmp_path / "bare.3mf", settings=False)), 2), "Use one of: 1.")


def test_inspect_tells_the_size_of_a_part_from_the_span_of_its_copies(tmp_path):
    out = tmp_path / "six.3mf"
    s.fill(str(project(tmp_path / "one.3mf")), 6, str(out))
    doc = s.inspect(str(out))["geometry"]
    assert doc["part_sizes"] == [{"name": "Box 1", "size_mm": [10.0, 20.0, 30.0], "copies": 6}]
    assert doc["parts"] == 6 and doc["faces"] == 72 and doc["all_parts_span_mm"] == [52.0, 44.0, 30.0]


def test_inspect_says_so_when_there_is_nothing_to_measure(tmp_path):
    refused(lambda: s.inspect(str(project(tmp_path / "nomesh.3mf", model=False))),
            "could not read a mesh in nomesh.3mf")
    empty = tmp_path / "empty.stl"
    empty.write_bytes(b"")
    refused(lambda: s.inspect(str(empty)), "could not read a mesh in empty.stl")


def test_inspect_cuts_long_names_from_the_file(tmp_path):
    long = "x\n" * 10_000
    own = {key: long for key in ("support_type", "support_style")}
    source = project(tmp_path / "long.3mf", {**A1, "printer_settings_id": long, "print_settings_id": long,
                                            "filament": long}, own=own)
    doc = s.inspect(str(source))
    for text in (doc["printer"], doc["process"], doc["support_type"], doc["support_style"], *doc["filaments"]):
        assert len(text) <= s.MAX_ERROR_CHARS and "\n" not in text
    assert len(json.dumps(doc)) < lt.RESULT_BYTES


def test_inspect_follows_components_and_the_unit_of_the_file(tmp_path):
    inches = project(tmp_path / "inch.3mf", settings=False, unit="inch")
    assert s.inspect(str(inches))["geometry"]["all_parts_span_mm"] == [254.0, 508.0, 762.0]
    text = zipfile.ZipFile(project(tmp_path / "flat.3mf", settings=False)).read("3D/3dmodel.model").decode()
    text = text.replace("</resources>", '<object id="7" type="model"><components><component objectid="1"/>'
                        '<component objectid="1" transform="0 1 0 -1 0 0 0 0 1 100 0 0"/></components></object></resources>')
    text = re.sub(r'<item objectid="1"', '<item objectid="7"', text)
    pair = tmp_path / "pair.3mf"
    with zipfile.ZipFile(pair, "w") as made:
        made.writestr("3D/3dmodel.model", text)
    doc = s.inspect(str(pair))["geometry"]
    assert doc["parts"] == 1 and doc["faces"] == 24 and doc["all_parts_span_mm"] == [100.0, 20.0, 30.0]


def test_inspect_measures_a_dense_mesh_exactly(tmp_path):
    trimesh = pytest.importorskip("trimesh")
    ball = trimesh.creation.icosphere(subdivisions=4, radius=50)
    ball.export(tmp_path / "ball.stl")
    assert s.inspect(str(tmp_path / "ball.stl"))["geometry"]["size_mm"] == [100.0, 100.0, 100.0]


# ---- Repairing does not turn the part ---------------------------------------------------------

def _raw_height(path: Path) -> float:
    """The Z extent written in an OBJ file, read without any loader's idea of which way is up."""
    heights = [float(line.split()[3]) for line in path.read_text().splitlines() if line.startswith("v ")]
    return max(heights) - min(heights)


def test_fix_keeps_the_part_standing_in_every_format(blender, tmp_path, scratch):  # noqa: F811
    source = box_stl(tmp_path / "box.stl")
    for ending in ("stl", "obj", "ply"):
        out = tmp_path / f"out.{ending}"
        assert "up_axis" not in s.fix(str(source), str(out))
        assert s.inspect(str(out))["geometry"]["size_mm"] == [10.0, 20.0, 30.0], ending
    assert _raw_height(tmp_path / "out.obj") == pytest.approx(30)
    s.fix(str(tmp_path / "out.obj"), str(tmp_path / "back.stl"))
    assert s.inspect(str(tmp_path / "back.stl"))["geometry"]["size_mm"] == [10.0, 20.0, 30.0]
    s.fix(str(tmp_path / "out.obj"), str(tmp_path / "again.obj"))
    assert _raw_height(tmp_path / "again.obj") == pytest.approx(30)


def test_a_glb_says_that_y_is_up_and_comes_back_standing(blender, tmp_path, scratch):  # noqa: F811
    glb = tmp_path / "out.glb"
    assert s.fix(str(box_stl(tmp_path / "box.stl")), str(glb))["up_axis"] == "y"
    seen = s.inspect(str(glb))["geometry"]
    assert seen["up_axis"] == "y" and seen["size_mm"] == [10.0, 30.0, 20.0]
    s.fix(str(glb), str(tmp_path / "back.stl"))
    assert s.inspect(str(tmp_path / "back.stl"))["geometry"]["size_mm"] == [10.0, 20.0, 30.0]


# ---- Stopping ---------------------------------------------------------------------------------

def test_the_engines_temporary_files_live_where_a_stop_removes_them(tmp_path, scratch, monkeypatch):  # noqa: F811
    seen = []
    fake = FakeHeal(monkeypatch)

    def heal(src, dst, **options):
        assert os.environ["TMPDIR"] == os.path.dirname(dst)  # what Blender itself will use
        seen.append((tempfile.gettempdir(), os.path.dirname(dst)))
        return fake(src, dst, **options)
    monkeypatch.setattr(repair, "heal_file", heal)
    s.fix(str(box_stl(tmp_path / "box.stl")), str(tmp_path / "out.stl"))
    assert seen[0][0] == seen[0][1] and tempfile.gettempdir() == str(scratch)
    assert os.environ["TMPDIR"] == str(scratch)
