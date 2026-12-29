"""Regression checks at the editable-project publication boundary."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

from object_healer import bambu_prepare as builder


def write_archive(path, config):
    with zipfile.ZipFile(path, "x") as z:
        z.writestr(builder.SETTINGS, json.dumps(config))
        z.writestr("3D/3dmodel.model", '<model><build><item objectid="1"/></build></model>')
        z.writestr("Metadata/model_settings.config", """
            <config><object id="1"><metadata key="extruder" value="1"/></object>
            <plate><metadata key="plater_id" value="1"/><model_instance>
            <metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>
            </model_instance></plate></config>""")


@pytest.fixture
def job(tmp_path, monkeypatch):
    source = tmp_path / "wall.3mf"
    output = tmp_path / "prepared.3mf"
    config = {
        "print_settings_id": "Fine", "filament_settings_id": ["PLA", "PETG"],
        "printer_settings_id": "Machine", "different_settings_to_system": ["layer_height", "", "", ""],
        "layer_height": "0.42", "wall_loops": "2", "filament_colour": ["#110011", "#212121"],
    }
    write_archive(source, config)
    presets = {"Fine": {"name": "Fine", "layer_height": "0.25", "wall_loops": "2"}}
    monkeypatch.setattr(builder, "resolve_preset", lambda system, kind, name: presets.get(name, {}))
    audit_result = {"reverts": [], "errors": [], "gui_parity_passed": True, "reverting_settings": 0}
    monkeypatch.setattr(builder, "audit_project", lambda *a: audit_result)
    calls = []
    controls = {}
    def native(binary, work, stage, args):
        calls.append((stage, args))
        (work / stage).mkdir()
        if stage == "export":
            exported = builder._settings(Path(args[-1]))
            if "--load-settings" in args:
                selected = Path(args[args.index("--load-settings") + 1])
                exported["wall_loops"] = json.loads(selected.read_text())["wall_loops"]
            if "change" in controls:
                exported.update(controls["change"])
            write_archive(work / stage / "project.3mf", exported)
        return {"sliced_plates": [{"id": 1, "objects": ["wall"]}]}
    monkeypatch.setattr(builder, "_native", native)
    def inspect(*args):
        if "reject" in controls:
            raise ValueError("Wrong nozzle")
        if controls.get("race"):
            output.write_bytes(b"other build")
        return {"prediction_seconds": 240, "weight_grams": 33.2}
    monkeypatch.setattr(builder, "inspect_slice", inspect)
    return SimpleNamespace(
        source=source, output=output, calls=calls, controls=controls, audit=audit_result,
        run=lambda: builder.prepare_project(source, output, machine="Machine", process="Fine",
                                            process_overrides={"wall_loops": "3"}, binary=sys.executable),
    )


def test_publishes_checked_copy_and_retains_mixed_filaments(job):
    source_hash = hashlib.sha256(job.source.read_bytes()).hexdigest()
    report = job.run()
    assert report["source_sha256"] == source_hash == hashlib.sha256(job.source.read_bytes()).hexdigest()
    assert report["output_sha256"] == hashlib.sha256(job.output.read_bytes()).hexdigest()
    assert report["weight_grams"] == 33.2
    assert [stage for stage, args in job.calls] == ["export", "slice"]
    assert "--load-filaments" not in job.calls[0][1]
    settings = builder._settings(job.output)
    assert settings["layer_height"] == "0.42"
    assert settings["filament_settings_id"] == ["PLA", "PETG"]
    assert settings["different_settings_to_system"] == ["layer_height;wall_loops", "", "", ""]


def test_rejects_lost_requested_override_before_slicing(job):
    job.controls["change"] = {"wall_loops": "2"}
    with pytest.raises(ValueError, match="changed 'wall_loops'"):
        job.run()
    assert [stage for stage, args in job.calls] == ["export"]
    assert not job.output.exists()


def test_rejects_unresolved_audit(job):
    job.audit.update(reverting_settings=None, errors=["bad filament indexes"])
    with pytest.raises(ValueError, match="bad filament indexes"):
        job.run()
    assert not job.calls and not job.output.exists()


def test_slice_rejection_prevents_publication(job):
    job.controls["reject"] = True
    with pytest.raises(ValueError, match="Wrong nozzle"):
        job.run()
    assert not job.output.exists()


def test_cannot_trample_concurrent_or_existing_output(job):
    job.controls["race"] = True
    with pytest.raises(FileExistsError):
        job.run()
    assert job.output.read_bytes() == b"other build"
    job.calls.clear()
    with pytest.raises(FileExistsError):
        job.run()
    assert not job.calls


def test_failed_native_result_blocks_export_even_with_exit_zero(tmp_path, monkeypatch):
    def run(command, *, cwd, **kwargs):
        # Native failures can write their diagnostics into the process working directory.
        assert cwd == tmp_path / "slice"
        (cwd / "result.json").write_text(json.dumps({"return_code": 91, "error_string": "bad model"}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(builder.subprocess, "run", run)
    with pytest.raises(ValueError, match="bad model"):
        builder._native(sys.executable, tmp_path, "slice", [])


def test_native_notice_does_not_mask_prior_collision():
    stamp = "[2026-11-20 18:45:12] [thread] [warning] [BambuStudio.cpp:7571 run] "
    stdout = stamp + "got warnings: Prime Tower is too close to others, and collisions may be caused.\n"
    stdout += builder._OUTER_WALL_NOTICE + "\n" + stamp + "unrelated logger message\n"
    warnings = builder._plate_messages(stdout, "")
    with pytest.raises(ValueError, match="collisions"):
        builder._plate_notices({"validation_messages": warnings}, {"warning_message": ""}, 1, None)
    result = {"validation_messages": [builder._OUTER_WALL_NOTICE]}
    assert builder._plate_notices(result, {}, 1, {}) == [builder._OUTER_WALL_NOTICE]
    with pytest.raises(ValueError, match="will be ignored"):
        builder._plate_notices(result, {}, 1, {"precise_outer_wall": "1"})


def test_unknown_noncritical_geometry_warning_blocks_publication():
    native_log = ("[2026-11-20 18:45:12] [thread] [warning] [BambuStudio.cpp:7688 run] "
                  "plate 2: found NON_CRITICAL slicing warnings: Unsupported overhangs were detected.\n")
    result = {"validation_messages": builder._plate_messages(native_log, "")}
    with pytest.raises(ValueError, match="overhangs"):
        builder._plate_notices(result, {}, 2, {})


def test_process_preset_strips_legacy_pre_start_fan_time_and_a1_auto_infers_head(tmp_path, monkeypatch):
    source = tmp_path / "a1_04.3mf"
    output = tmp_path / "a1_06.3mf"
    config = {
        "print_settings_id": "0.20mm Standard @BBL A1",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1", "Bambu PLA Basic @BBL A1"],
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "different_settings_to_system": ["", "", "", ""],
        "filament_colour": ["#111111", "#222222"],
        "pre_start_fan_time": ["2", "2"],
    }
    write_archive(source, config)
    presets = {
        ("machine", "Bambu Lab A1 0.6 nozzle"): {
            "name": "Bambu Lab A1 0.6 nozzle",
            "type": "machine",
            "instantiation": "true",
            "printer_model": "Bambu Lab A1",
            "physical_extruder_map": ["0"],
            "nozzle_diameter": ["0.6"],
        },
        ("process", "0.30mm Standard @BBL A1 0.6 nozzle"): {
            "name": "0.30mm Standard @BBL A1 0.6 nozzle",
            "instantiation": "true",
            "compatible_printers": ["Bambu Lab A1 0.6 nozzle"],
            "layer_height": "0.3",
            "pre_start_fan_time": ["0"],
        },
        ("filament", "Bambu PLA Basic @BBL A1"): {
            "name": "Bambu PLA Basic @BBL A1",
            "instantiation": "true",
            "compatible_printers": ["Bambu Lab A1 0.4 nozzle", "Bambu Lab A1 0.6 nozzle"],
            "pre_start_fan_time": ["2"],
        },
    }
    monkeypatch.setattr(builder, "resolve_preset", lambda system, kind, name: presets[kind, name])
    monkeypatch.setattr(
        builder, "audit_project",
        lambda *a: {"reverts": [], "errors": [], "gui_parity_passed": True, "reverting_settings": 0},
    )
    loaded_process = {}
    inspect_calls = []

    def native(binary, work, stage, args):
        (work / stage).mkdir()
        if stage == "export":
            exported = builder._settings(Path(args[-1]))
            for p in args[args.index("--load-settings") + 1].split(";"):
                data = json.loads(Path(p).read_text())
                if data["name"].startswith("Bambu Lab"):
                    exported["printer_settings_id"] = data["name"]
                else:
                    loaded_process.update(data)
                    exported["print_settings_id"] = data["name"]
            write_archive(work / stage / "project.3mf", exported)
        return {"sliced_plates": [{"id": 1, "objects": ["part"]}]}

    monkeypatch.setattr(builder, "_native", native)

    def fake_inspect(path, system_dir, plate, head, nozzle):
        inspect_calls.append((plate, head, nozzle))
        return {"prediction_seconds": 120, "weight_grams": 5.0}

    monkeypatch.setattr(builder, "inspect_slice", fake_inspect)

    # Single-nozzle A1 rejects dual-head expectation before invoking Studio.
    with pytest.raises(ValueError, match="single-nozzle printer"):
        builder.prepare_project(
            source, output,
            machine="Bambu Lab A1 0.6 nozzle",
            process="0.30mm Standard @BBL A1 0.6 nozzle",
            head="right",
            binary=sys.executable,
        )
    assert not inspect_calls

    report = builder.prepare_project(
        source, output,
        machine="Bambu Lab A1 0.6 nozzle",
        process="0.30mm Standard @BBL A1 0.6 nozzle",
        binary=sys.executable,
    )
    assert report["weight_grams"] == 5.0
    assert inspect_calls == [(1, "single", 0.6)]
    assert "pre_start_fan_time" not in loaded_process
    assert builder._settings(output)["pre_start_fan_time"] == ["2", "2"]


def test_quick_fix_multi_variant_3slot_pla_petg_pla_to_a1(tmp_path):
    """Multi-variant 3-slot dual-nozzle project must rebuild each slot from its own A1 preset."""
    from object_healer import bambu_checks

    sys_dir = tmp_path / "BBL"
    for sub in ("machine", "process", "filament"):
        (sys_dir / sub).mkdir(parents=True)

    (sys_dir / "machine" / "Bambu Lab X2D 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab X2D 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab X2D", "physical_extruder_map": ["1", "0"],
        "nozzle_diameter": ["0.4", "0.4"], "extruder_max_nozzle_count": ["1", "1"],
        "extruder_variant_list": [
            "Direct Drive Standard,Direct Drive High Flow,Direct Drive E3D High Flow",
            "Bowden Standard,Bowden High Flow,Bowden E3D High Flow",
        ],
        "default_print_profile": "0.20mm High Quality @BBL X2D",
    }))
    (sys_dir / "machine" / "Bambu Lab A1 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab A1 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab A1", "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "extruder_variant_list": ["Direct Drive Standard"],
        "default_print_profile": "0.20mm Standard @BBL A1",
    }))
    (sys_dir / "process" / "0.20mm High Quality @BBL X2D.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm High Quality @BBL X2D", "instantiation": "true",
        "compatible_printers": ["Bambu Lab X2D 0.4 nozzle"],
        "enable_support": "0", "support_type": "normal(auto)", "support_style": "default",
    }))
    (sys_dir / "process" / "0.20mm Standard @BBL A1.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm Standard @BBL A1", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
        "enable_support": "0", "support_type": "normal(auto)", "support_style": "default",
    }))

    def _fjson(name, printer, *, temp, flow, mvs, min_spd, retract, wipe, wipe_dist, zhop, dry_t):
        return {
            "type": "filament", "name": name, "instantiation": "true",
            "compatible_printers": [printer],
            "nozzle_temperature": [temp],
            "nozzle_temperature_initial_layer": [temp],
            "filament_flow_ratio": [flow],
            "filament_max_volumetric_speed": [mvs],
            "slow_down_min_speed": [min_spd],
            "filament_retraction_length": [retract],
            "filament_wipe": [wipe],
            "filament_wipe_distance": [wipe_dist],
            "filament_z_hop_types": [zhop],
            "filament_dev_ams_drying_temperature": [dry_t] * 4,
            "long_retractions_when_ec": ["0"],
            "retraction_distances_when_ec": ["0"],
        }

    presets = [
        ("Bambu PLA Matte @BBL X2D 0.4 nozzle", "Bambu Lab X2D 0.4 nozzle",
         dict(temp="220", flow="0.98", mvs="22", min_spd="20", retract="nil", wipe="nil", wipe_dist="nil", zhop="nil", dry_t="45")),
        ("Bambu PETG Basic @BBL X2D 0.4 nozzle", "Bambu Lab X2D 0.4 nozzle",
         dict(temp="250", flow="0.95", mvs="14", min_spd="10", retract="0.4", wipe="1", wipe_dist="1", zhop="Spiral Lift", dry_t="65")),
        ("Bambu PLA Basic @BBL X2D 0.4 nozzle", "Bambu Lab X2D 0.4 nozzle",
         dict(temp="220", flow="0.98", mvs="21", min_spd="20", retract="nil", wipe="nil", wipe_dist="nil", zhop="nil", dry_t="45")),
        ("Bambu PLA Matte @BBL A1", "Bambu Lab A1 0.4 nozzle",
         dict(temp="220", flow="0.98", mvs="22", min_spd="20", retract="nil", wipe="nil", wipe_dist="nil", zhop="nil", dry_t="45")),
        ("Bambu PETG Basic @BBL A1", "Bambu Lab A1 0.4 nozzle",
         dict(temp="245", flow="0.94", mvs="13", min_spd="10", retract="0.4", wipe="1", wipe_dist="1", zhop="Spiral Lift", dry_t="65")),
        ("Bambu PLA Basic @BBL A1", "Bambu Lab A1 0.4 nozzle",
         dict(temp="220", flow="0.98", mvs="21", min_spd="20", retract="nil", wipe="nil", wipe_dist="nil", zhop="nil", dry_t="45")),
    ]
    for pname, mname, kw in presets:
        (sys_dir / "filament" / f"{pname}.json").write_text(json.dumps(_fjson(pname, mname, **kw)))

    variants_per_slot = [
        "Direct Drive Standard", "Direct Drive High Flow", "Direct Drive E3D High Flow",
        "Bowden Standard", "Bowden High Flow", "Bowden E3D High Flow",
    ]
    cfg = {
        "print_settings_id": "0.20mm High Quality @BBL X2D",
        "printer_settings_id": "Bambu Lab X2D 0.4 nozzle",
        "filament_settings_id": [
            "Bambu PLA Matte @BBL X2D 0.4 nozzle",
            "Bambu PETG Basic @BBL X2D 0.4 nozzle",
            "Bambu PLA Basic @BBL X2D 0.4 nozzle",
        ],
        "different_settings_to_system": ["enable_support;support_style", "", "", "", ""],
        "enable_support": "1",
        "support_type": "tree(auto)",
        "support_style": "tree_hybrid",
        "filament_colour": ["#FFFFFF", "#0000FF", "#222222"],
        "extruder_variant_list": [
            "Direct Drive Standard,Direct Drive High Flow,Direct Drive E3D High Flow",
            "Bowden Standard,Bowden High Flow,Bowden E3D High Flow",
        ],
        "filament_extruder_variant": variants_per_slot * 3,
        "filament_self_index": ["1"] * 6 + ["2"] * 6 + ["3"] * 6,
        "nozzle_temperature": ["220"] * 6 + ["250"] * 6 + ["220"] * 6,
        "nozzle_temperature_initial_layer": ["220"] * 6 + ["250"] * 6 + ["220"] * 6,
        "filament_flow_ratio": ["0.98"] * 6 + ["0.95"] * 6 + ["0.98"] * 6,
        "filament_max_volumetric_speed": ["22"] * 6 + ["14"] * 6 + ["21"] * 6,
        "slow_down_min_speed": ["20"] * 6 + ["10"] * 6 + ["20"] * 6,
        "filament_retraction_length": ["nil"] * 6 + ["0.4"] * 6 + ["nil"] * 6,
        "filament_wipe": ["nil"] * 6 + ["1"] * 6 + ["nil"] * 6,
        "filament_wipe_distance": ["nil"] * 6 + ["1"] * 6 + ["nil"] * 6,
        "filament_z_hop_types": ["nil"] * 6 + ["Spiral Lift"] * 6 + ["nil"] * 6,
        "filament_dev_ams_drying_temperature": ["45"] * 4 + ["65"] * 4 + ["45"] * 4,
        "long_retractions_when_ec": ["1"] * 18,
        "retraction_distances_when_ec": ["3"] * 18,
        "flush_volumes_matrix": ["0", "283", "326", "198", "0", "650", "208", "650", "0"] * 2,
        "flush_multiplier": ["1", "1"],
        "extruder_nozzle_stats": ["Standard#1", "Standard#1"],
        "nozzle_type": ["hardened_steel"] * 6,
    }
    src = tmp_path / "multi_variant_x2d.3mf"
    with zipfile.ZipFile(src, "x") as z:
        z.writestr(builder.SETTINGS, json.dumps(cfg))
        z.writestr(
            "3D/3dmodel.model",
            '<model><resources><object id="1"><mesh><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources>'
            '<build><item objectid="1"/></build></model>',
        )
        z.writestr(
            "Metadata/model_settings.config",
            '<config><object id="1"><metadata key="extruder" value="1"/></object>'
            '<plate><metadata key="plater_id" value="1"/><model_instance>'
            '<metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>'
            '</model_instance></plate></config>',
        )

    out_a1 = tmp_path / "converted_a1.3mf"
    res = builder.quick_fix_project(src, out_a1, machine="Bambu Lab A1 0.4 nozzle", system_dir=sys_dir)
    assert res["reverting_settings"] == 0
    assert res["gui_parity_passed"] is True

    out_cfg = builder._settings(out_a1)
    assert out_cfg["filament_settings_id"] == [
        "Bambu PLA Matte @BBL A1",
        "Bambu PETG Basic @BBL A1",
        "Bambu PLA Basic @BBL A1",
    ]
    assert out_cfg["nozzle_temperature"] == ["220", "245", "220"]
    assert out_cfg["nozzle_temperature_initial_layer"] == ["220", "245", "220"]
    assert out_cfg["filament_flow_ratio"] == ["0.98", "0.94", "0.98"]
    assert out_cfg["filament_max_volumetric_speed"] == ["22", "13", "21"]
    assert out_cfg["slow_down_min_speed"] == ["20", "10", "20"]
    assert out_cfg["filament_retraction_length"] == ["nil", "0.4", "nil"]
    assert out_cfg["filament_wipe"] == ["nil", "1", "nil"]
    assert out_cfg["filament_wipe_distance"] == ["nil", "1", "nil"]
    assert out_cfg["filament_z_hop_types"] == ["nil", "Spiral Lift", "nil"]
    assert out_cfg["filament_dev_ams_drying_temperature"] == ["45", "65", "45"]
    assert out_cfg["long_retractions_when_ec"] == ["0", "0", "0"]
    assert out_cfg["retraction_distances_when_ec"] == ["0", "0", "0"]
    # Zero spurious filament overrides in different_settings_to_system
    assert out_cfg["different_settings_to_system"][1:4] == ["", "", ""]
    assert out_cfg["filament_self_index"] == ["1", "2", "3"]
    assert out_cfg["filament_extruder_variant"] == ["Direct Drive Standard"] * 3
    assert out_cfg["flush_volumes_matrix"] == ["0", "283", "326", "198", "0", "650", "208", "650", "0"]
    assert out_cfg["flush_multiplier"] == ["1"]
    assert out_cfg["extruder_nozzle_stats"] == []
    assert "nozzle_type" not in out_cfg
    audit = bambu_checks.audit_project(out_a1, sys_dir, plate=1)
    assert audit["gui_parity_passed"] is True
    assert audit["reverting_settings"] == 0

    # Same-machine filament switch on multi-variant archive also updates all 18 entries cleanly
    out_same = tmp_path / "same_machine_petg.3mf"
    builder.quick_fix_project(
        src, out_same, filament="Bambu PETG Basic @BBL X2D 0.4 nozzle", system_dir=sys_dir
    )
    same_cfg = builder._settings(out_same)
    assert same_cfg["nozzle_temperature"] == ["250"] * 18
    assert same_cfg["filament_flow_ratio"] == ["0.95"] * 18
    assert same_cfg["different_settings_to_system"][1:4] == ["", "", ""]
    assert bambu_checks.audit_project(out_same, sys_dir, plate=1)["reverting_settings"] == 0


def test_list_project_plates_multi_plate_and_fallback(tmp_path):
    multi = tmp_path / "multi.3mf"
    with zipfile.ZipFile(multi, "x") as z:
        z.writestr(
            "Metadata/model_settings.config",
            """<config>
            <object id="2"><metadata key="name" value="01_housing_back"/></object>
            <object id="4"><metadata key="name" value="02_housing_front"/></object>
            <object id="6"><metadata key="name" value="03_paddle_rotor"/></object>
            <plate>
              <metadata key="plater_id" value="2"/>
              <metadata key="plater_name" value="  paddle rotor "/>
              <model_instance><metadata key="object_id" value="6"/><metadata key="instance_id" value="0"/></model_instance>
            </plate>
            <plate>
              <metadata key="plater_id" value="1"/>
              <metadata key="plater_name" value=" housing halves"/>
              <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/></model_instance>
              <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="1"/></model_instance>
              <model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/></model_instance>
            </plate>
            </config>""",
        )
    plates = builder.list_project_plates(multi)
    assert plates == [
        {"id": 1, "name": "housing halves", "object_ids": ["2", "4"], "object_names": ["01_housing_back", "02_housing_front"]},
        {"id": 2, "name": "paddle rotor", "object_ids": ["6"], "object_names": ["03_paddle_rotor"]},
    ]

    no_plate_tags = tmp_path / "no_plates.3mf"
    with zipfile.ZipFile(no_plate_tags, "x") as z:
        z.writestr(
            "Metadata/model_settings.config",
            '<config><object id="9"><metadata key="name" value="solo_part"/></object></config>',
        )
    assert builder.list_project_plates(no_plate_tags) == [
        {"id": 1, "name": "", "object_ids": ["9"], "object_names": ["solo_part"]},
    ]

    bare = tmp_path / "bare.3mf"
    with zipfile.ZipFile(bare, "x") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
    assert builder.list_project_plates(bare) == [
        {"id": 1, "name": "", "object_ids": [], "object_names": []},
    ]


def test_orient_all_plates_passthrough_for_prepare_and_quick_fix(job, monkeypatch):
    from object_healer import orient

    seen_plates = []

    def fake_orient_3mf(src, dst, *, mode="auto", prefer_bed_face="auto", process_name="", plate=1, skip_flat_fasteners=True):
        seen_plates.append(plate)
        dst.write_bytes(Path(src).read_bytes())
        return {
            "requested_mode": mode, "resolved_mode": mode, "selected_face": "-z",
            "prefer_bed_face": prefer_bed_face, "reason": "kept", "rotated_objects": 0,
            "skipped_objects": 0, "bed_contact_delta_mm2": 0.0, "overhang_delta_mm2": 0.0,
        }

    monkeypatch.setattr(orient, "orient_3mf", fake_orient_3mf)

    out1 = job.output.with_name("prep_one.3mf")
    builder.prepare_project(
        job.source, out1, machine="Machine", process="Fine",
        orient_mode="strength", binary=sys.executable,
    )
    out2 = job.output.with_name("prep_all.3mf")
    builder.prepare_project(
        job.source, out2, machine="Machine", process="Fine",
        orient_mode="strength", orient_all_plates=True, binary=sys.executable,
    )
    out3 = job.output.with_name("qf_one.3mf")
    builder.quick_fix_project(job.source, out3, orient_mode="strength")
    out4 = job.output.with_name("qf_all.3mf")
    builder.quick_fix_project(job.source, out4, orient_mode="strength", orient_all_plates=True)

    assert seen_plates == [1, None, 1, None]
