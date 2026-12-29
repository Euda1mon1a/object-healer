"""Round-trip checks for the editable-project and native executable archive boundaries."""
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from object_healer.bambu_checks import audit_project, inspect_slice, resolve_preset


MACHINE = "H2C 0.6"
START = ";===== machine: H2C\nM993 A0 B0 C0\nM400\nG151 P{initial_head} M"
MESH = '<model><resources><mesh><triangles><triangle/></triangles></mesh></resources></model>'


@pytest.fixture
def profiles(tmp_path):
    profiles = {
        "machine": {"base": {"printer_model": "Bambu Lab H2C", "physical_extruder_map": ["1", "0"],
                             "nozzle_diameter": ["0.6", "0.6"]}, MACHINE: {"inherits": "base"},
                    "base template machine_start_gcode": {"machine_start_gcode": START}},
        "process": {"Standard": {"layer_height": "0.3", "line_width": "0.62"}},
        "filament": {"PLA": {"filament_max_volumetric_speed": ["18", "35", "40"]}},
    }
    for kind, nodes in profiles.items():
        folder = tmp_path / kind
        folder.mkdir()
        for name, data in nodes.items():
            (folder / (name + ".json")).write_text(json.dumps({"name": name, **data}))
    return tmp_path


def settings(**overrides):
    return {"filament_settings_id": ["PLA", "PLA"], "printer_settings_id": MACHINE,
            "print_settings_id": "Standard", "physical_extruder_map": ["1", "0"],
            "nozzle_diameter": ["0.6", "0.6"], "machine_start_gcode": START,
            "different_settings_to_system": ["", "", "", ""], **overrides}


def editable(tmp_path, cfg, geometry=MESH):
    path = tmp_path / "editable.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", geometry)
        z.writestr("Metadata/model_settings.config",
                   '<config><plate><metadata key="plater_id" value="1"/></plate></config>')
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
    return path


def test_all_editable_overrides_reported_for_owning_slot(profiles):
    cfg = settings(layer_height="0.42", filament_max_volumetric_speed=["16", "21", "18", "22"],
                   filament_extruder_variant=["Direct Drive Standard", "Direct Drive High Flow"] * 2,
                   filament_self_index=["1", "1", "2", "2"])
    path = editable(profiles, cfg)
    report = audit_project(path, profiles)
    assert not report["gui_parity_passed"]
    assert {(r["slot"], r["key"]) for r in report["reverts"]} == {
        (0, "layer_height"), (1, "filament_max_volumetric_speed"), (2, "filament_max_volumetric_speed")}
    cfg["different_settings_to_system"] = ["layer_height", "filament_max_volumetric_speed",
                                           "filament_max_volumetric_speed", ""]
    assert audit_project(editable(profiles, cfg), profiles)["gui_parity_passed"]


@pytest.mark.parametrize("change", [{"filament_self_index": ["0", "1"]},
                                    {"printer_settings_id": "missing"},
                                    {"different_settings_to_system": [""]}])
def test_reject_invalid_or_unresolved_project(profiles, change):
    report = audit_project(editable(profiles, settings(**change)), profiles)
    assert not report["gui_parity_passed"]
    assert report["errors"] and report["reverting_settings"] is None


def test_missing_mesh_or_selected_plate(profiles):
    assert not audit_project(editable(profiles, settings(), "<model/>"), profiles)["gui_parity_passed"]
    assert not audit_project(editable(profiles, settings()), profiles, 2)["gui_parity_passed"]


def test_inheritance_templates_and_cycles(profiles):
    assert resolve_preset(profiles, "machine", MACHINE)["machine_start_gcode"] == START
    (profiles / "machine/base.json").write_text(json.dumps({"name": "base", "inherits": MACHINE}))
    with pytest.raises(ValueError, match="Cyclic"):
        resolve_preset(profiles, "machine", MACHINE)


EXECUTABLE = "\n".join(["; EXECUTABLE_BLOCK_START", ";===== machine: H2C", "M993 A0 B0 C0",
                        "M400", "M104 S220 T0", "G151 P0 M", "; CHANGE_LAYER", "G1 X10"]) + "\n"


def sliced(tmp_path, body=EXECUTABLE, checksum=None, cfg=None, nozzle_id=2):
    path = tmp_path / "plate.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/model_settings.config", '<config>' + ''.join(
            f'<plate><metadata key="plater_id" value="{n}"/></plate>' for n in (1, 2)) + '</config>')
        z.writestr("Metadata/slice_info.config", '<config>' + ''.join(
            f'<plate><metadata key="index" value="{n}"/><metadata key="prediction" value="{90*n}"/>'
            f'<metadata key="weight" value="{n}.3"/><nozzle extruder_id="{nozzle_id}" '
            'nozzle_diameter="0.6"/></plate>' for n in (1, 2)) + '</config>')
        z.writestr("Metadata/project_settings.config", json.dumps(cfg or settings()))
        z.writestr("Metadata/plate_2.gcode", body)
        z.writestr("Metadata/plate_2.gcode.md5", checksum or hashlib.md5(body.encode()).hexdigest())
    return path


def test_selected_plate_estimates_nozzle_and_startup(profiles):
    path = sliced(profiles)
    result = inspect_slice(path, profiles, 2, "right", 0.6)
    assert (result["plate"], result["prediction_seconds"], result["weight_grams"]) == (2, 180, 2.3)
    assert result["startup_physical_ids"] == [0]
    with pytest.raises(ValueError, match="plate_1.gcode"):
        inspect_slice(path, profiles, 1, "right", 0.6)
    with pytest.raises(ValueError, match="expected 0.4"):
        inspect_slice(path, profiles, 2, "right", 0.4)


@pytest.mark.parametrize("change", [
    {"body": EXECUTABLE.replace("G151 P0 M", "; G151 P0 M") + "G151 P0 M\n"},
    {"body": EXECUTABLE.replace("M104 S220 T0", "M104 S220 T1")},
    {"body": EXECUTABLE.replace("M993 A0 B0 C0", "; M993 A0 B0 C0")},
    {"body": EXECUTABLE.replace("G151 P0 M", "G151 P0 MISMATCH")},
    {"nozzle_id": 1}, {"checksum": "0" * 32}, {"cfg": settings(machine_start_gcode="G28")},
])
def test_conflicting_or_missing_start_evidence_fails(profiles, change):
    with pytest.raises(ValueError):
        inspect_slice(sliced(profiles, **change), profiles, 2, "right", 0.6)


def with_two_heads(path, selected_plate_map):
    """Use both H2C heads and set a stale, unused global Auto recommendation."""
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    cfg = json.loads(entries["Metadata/project_settings.config"])
    cfg.update(filament_map_mode="Auto For Flush", filament_map=["1", "1"])
    entries["Metadata/project_settings.config"] = json.dumps(cfg)
    entries["Metadata/model_settings.config"] = entries["Metadata/model_settings.config"].decode().replace(
        'key="plater_id" value="2"/>', 'key="plater_id" value="2"/>'
        f'<metadata key="filament_maps" value="{selected_plate_map}"/>')
    entries["Metadata/slice_info.config"] = entries["Metadata/slice_info.config"].decode().replace(
        '<nozzle extruder_id="2" nozzle_diameter="0.6"/>',
        '<metadata key="filament_maps" value="2 1"/>'
        '<nozzle id="0" extruder_id="1" nozzle_diameter="0.6"/>'
        '<nozzle id="1" extruder_id="2" nozzle_diameter="0.6"/>'
        '<filament id="1" group_id="1"/><filament id="2" group_id="0"/>')
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def test_global_auto_is_overridden_and_single_head_expectation_rejects_second_head(profiles):
    path = with_two_heads(sliced(profiles), "2 1")
    assert [n["head"] for n in inspect_slice(path, profiles, 2)["used_nozzles"]] == ["left", "right"]
    with pytest.raises(ValueError, match="expected right"):
        inspect_slice(path, profiles, 2, "right")


def test_used_filament_map_conflict_even_if_both_heads_exist(profiles):
    path = with_two_heads(sliced(profiles), "1 2")
    with pytest.raises(ValueError, match="plate filament map|Plate filament map"):
        inspect_slice(path, profiles, 2)


def test_explicit_both_heads_requires_left_and_right_on_selected_plate(profiles):
    path = sliced(profiles)
    with pytest.raises(ValueError, match="both H2C heads"):
        inspect_slice(path, profiles, 2, "both")
    with_two_heads(path, "2 1")
    assert len(inspect_slice(path, profiles, 2, "both", 0.6)["used_nozzles"]) == 2
    with pytest.raises(ValueError, match="expected 0.4"):
        inspect_slice(path, profiles, 2, "both", 0.4)


def test_a1_point_normalization_and_single_nozzle_inspect(tmp_path):
    start = ";===== machine: A1\nG392 S0\nM9833.2\nM104 S140\nG28 X\nM400"
    for kind, nodes in {
        "machine": {
            "Bambu Lab A1 0.4 nozzle": {
                "type": "machine",
                "instantiation": "true",
                "printer_model": "Bambu Lab A1",
                "physical_extruder_map": ["0"],
                "nozzle_diameter": ["0.4"],
                "default_wipe_tower_pos": "0.0x1.0",
                "best_object_pos": "0.5x0.5",
                "bed_exclude_area": [],
                "machine_start_gcode": start,
            },
        },
        "process": {"0.20mm Standard @BBL A1": {"layer_height": "0.2"}},
        "filament": {"Bambu PLA Basic @BBL A1": {"filament_max_volumetric_speed": ["21"]}},
    }.items():
        folder = tmp_path / kind
        folder.mkdir()
        for name, data in nodes.items():
            (folder / f"{name}.json").write_text(json.dumps({"name": name, **data}))

    cfg = {
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL A1",
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "default_wipe_tower_pos": "0,1",
        "best_object_pos": "0.5,0.5",
        "bed_exclude_area": [],
        "filament_extruder_variant": ["Direct Drive Standard"],
        "filament_self_index": ["1"],
        "machine_start_gcode": start,
        "different_settings_to_system": ["", "", ""],
    }
    report = audit_project(editable(tmp_path, cfg), tmp_path)
    assert report["gui_parity_passed"]
    assert report["reverting_settings"] == 0

    body = "\n".join(["; EXECUTABLE_BLOCK_START", start, "; CHANGE_LAYER", "G1 X10"]) + "\n"
    slice_path = tmp_path / "a1.gcode.3mf"
    with zipfile.ZipFile(slice_path, "w") as z:
        z.writestr("Metadata/model_settings.config",
                   '<config><plate><metadata key="plater_id" value="1"/>'
                   '<metadata key="filament_maps" value="1"/></plate></config>')
        z.writestr("Metadata/slice_info.config",
                   '<config><plate><metadata key="index" value="1"/>'
                   '<metadata key="prediction" value="420"/><metadata key="weight" value="9.5"/>'
                   '<metadata key="filament_maps" value="1"/>'
                   '<nozzle id="0" extruder_id="1" nozzle_diameter="0.4"/>'
                   '<filament id="1" group_id="0"/></plate></config>')
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        z.writestr("Metadata/plate_1.gcode", body)
        z.writestr("Metadata/plate_1.gcode.md5", hashlib.md5(body.encode()).hexdigest())

    result = inspect_slice(slice_path, tmp_path, 1, "single", 0.4)
    assert result["machine"] == "Bambu Lab A1 0.4 nozzle"
    assert result["printer_model"] == "Bambu Lab A1"
    assert result["used_nozzles"] == [{"head": "single", "logical_id": 1, "physical_id": 0, "nozzle_mm": 0.4}]
    assert result["startup_physical_ids"] == []
    with pytest.raises(ValueError, match="single-nozzle printer"):
        inspect_slice(slice_path, tmp_path, 1, "both")
    with pytest.raises(ValueError, match="uses single head, expected right"):
        inspect_slice(slice_path, tmp_path, 1, "right", 0.4)
    with pytest.raises(ValueError, match="expected 0.6"):
        inspect_slice(slice_path, tmp_path, 1, "single", 0.6)
