"""Tests for Bambu Lab A1 profile discovery, capabilities, and bundled A1 presets."""
import json
from pathlib import Path

import pytest

from object_healer.bambu_profiles import (
    A1_MACHINES,
    A1_NOZZLES,
    DEFAULT_SYSTEM_DIR,
    H2C_MACHINES,
    H2C_NOZZLES,
    a1_machine_name,
    compatible_filaments,
    compatible_processes,
    h2c_machine_name,
    list_machines,
    machine_info,
    resolve_preset,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
A1_PRESETS_DIR = REPO_ROOT / "presets" / "a1"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


@pytest.fixture
def fake_bbl(tmp_path: Path) -> Path:
    root = tmp_path / "BBL"
    _write_json(root / "machine" / "fdm_bbl_3dp_001_common.json", {
        "type": "machine",
        "name": "fdm_bbl_3dp_001_common",
        "instantiation": "false",
        "physical_extruder_map": ["0"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "bed_exclude_area": ["0x0", "28x0", "28x28", "0x28"],
    })
    _write_json(root / "machine" / "Bambu Lab A1.json", {
        "type": "machine_model",
        "name": "Bambu Lab A1",
        "nozzle_diameter": "0.4;0.2;0.6;0.8",
    })
    _write_json(root / "machine" / "Bambu Lab A1 0.4 nozzle template machine_start_gcode.json", {
        "name": "Bambu Lab A1 0.4 nozzle template machine_start_gcode",
        "instantiation": "false",
        "machine_start_gcode": ";===== machine: A1\nG392 S0\nM400",
    })
    _write_json(root / "machine" / "Bambu Lab A1 0.4 nozzle.json", {
        "type": "machine",
        "name": "Bambu Lab A1 0.4 nozzle",
        "inherits": "fdm_bbl_3dp_001_common",
        "instantiation": "true",
        "setting_id": "GM030",
        "printer_model": "Bambu Lab A1",
        "printer_variant": "0.4",
        "nozzle_diameter": ["0.4"],
        "printable_height": "256",
        "bed_exclude_area": [],
        "default_print_profile": "0.20mm Standard @BBL A1",
        "default_filament_profile": ["Bambu PLA Basic @BBL A1"],
    })
    _write_json(root / "machine" / "Bambu Lab A1 0.6 nozzle.json", {
        "type": "machine",
        "name": "Bambu Lab A1 0.6 nozzle",
        "inherits": "Bambu Lab A1 0.4 nozzle",
        "instantiation": "true",
        "setting_id": "GM031",
        "printer_model": "Bambu Lab A1",
        "printer_variant": "0.6",
        "nozzle_diameter": ["0.6"],
        "default_print_profile": "0.30mm Strength @BBL A1 0.6 nozzle",
    })
    _write_json(root / "machine" / "Bambu Lab A1 mini 0.4 nozzle.json", {
        "type": "machine",
        "name": "Bambu Lab A1 mini 0.4 nozzle",
        "inherits": "fdm_bbl_3dp_001_common",
        "instantiation": "true",
        "setting_id": "GM020",
        "printer_model": "Bambu Lab A1 mini",
        "printer_variant": "0.4",
        "nozzle_diameter": ["0.4"],
        "printable_area": ["0x0", "180x0", "180x180", "0x180"],
        "printable_height": "180",
        "bed_exclude_area": [],
    })
    _write_json(root / "machine" / "Bambu Lab H2C 0.4 nozzle.json", {
        "type": "machine",
        "name": "Bambu Lab H2C 0.4 nozzle",
        "instantiation": "true",
        "setting_id": "GM040",
        "printer_model": "Bambu Lab H2C",
        "printer_variant": "0.4",
        "physical_extruder_map": ["1", "0"],
        "nozzle_diameter": ["0.4", "0.4"],
        "printable_area": ["0x0", "330x0", "330x320", "0x320"],
        "printable_height": "325",
        "default_print_profile": "0.20mm Standard @BBL H2C",
    })
    _write_json(root / "process" / "fdm_process_base.json", {
        "type": "process",
        "name": "fdm_process_base",
        "instantiation": "false",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
    })
    _write_json(root / "process" / "0.20mm Standard @BBL A1.json", {
        "type": "process",
        "name": "0.20mm Standard @BBL A1",
        "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
    })
    _write_json(root / "process" / "0.30mm Standard @BBL A1 0.6 nozzle.json", {
        "type": "process",
        "name": "0.30mm Standard @BBL A1 0.6 nozzle",
        "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.6 nozzle"],
    })
    _write_json(root / "filament" / "Bambu PLA Basic @base.json", {
        "type": "filament",
        "name": "Bambu PLA Basic @base",
        "instantiation": "false",
    })
    _write_json(root / "filament" / "Bambu PLA Basic @BBL A1.json", {
        "type": "filament",
        "name": "Bambu PLA Basic @BBL A1",
        "inherits": "Bambu PLA Basic @base",
        "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle", "Bambu Lab A1 0.6 nozzle"],
    })
    return root


def test_machine_constants_and_name_helpers():
    assert A1_NOZZLES == ("0.2", "0.4", "0.6", "0.8")
    assert A1_MACHINES == (
        "Bambu Lab A1 0.2 nozzle",
        "Bambu Lab A1 0.4 nozzle",
        "Bambu Lab A1 0.6 nozzle",
        "Bambu Lab A1 0.8 nozzle",
    )
    assert H2C_NOZZLES == ("0.2", "0.4", "0.6", "0.8")
    assert len(H2C_MACHINES) == 4
    assert a1_machine_name(0.6) == "Bambu Lab A1 0.6 nozzle"
    assert a1_machine_name("0.40") == "Bambu Lab A1 0.4 nozzle"
    assert h2c_machine_name("0.4") == "Bambu Lab H2C 0.4 nozzle"
    with pytest.raises(ValueError, match="Unsupported Bambu Lab A1 nozzle"):
        a1_machine_name("0.5")


def test_list_machines_and_machine_info_exclude_bases_and_a1_mini(fake_bbl):
    all_machines = list_machines(fake_bbl)
    assert "Bambu Lab A1" not in all_machines
    assert "fdm_bbl_3dp_001_common" not in all_machines
    assert "Bambu Lab A1 0.4 nozzle" in all_machines
    assert "Bambu Lab A1 mini 0.4 nozzle" in all_machines

    a1_only = list_machines(fake_bbl, printer_model="Bambu Lab A1")
    assert a1_only == ["Bambu Lab A1 0.4 nozzle", "Bambu Lab A1 0.6 nozzle"]

    info = machine_info(fake_bbl, "Bambu Lab A1 0.6 nozzle")
    assert info["printer_model"] == "Bambu Lab A1"
    assert info["printer_variant"] == "0.6"
    assert info["setting_id"] == "GM031"
    assert info["nozzle_diameters"] == [0.6]
    assert info["physical_extruder_map"] == [0]
    assert info["is_dual_head"] is False
    assert info["heads"] == ["single"]
    assert info["default_head"] == "single"
    assert info["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert info["printable_height"] == "256"
    assert info["bed_exclude_area"] == []

    h2c_info = machine_info(fake_bbl, "Bambu Lab H2C 0.4 nozzle")
    assert h2c_info["is_dual_head"] is True
    assert h2c_info["heads"] == ["left", "right"]
    assert h2c_info["default_head"] is None

    with pytest.raises(ValueError, match="not an instantiated machine preset"):
        machine_info(fake_bbl, "Bambu Lab A1")
    with pytest.raises(ValueError, match="not an instantiated machine preset"):
        machine_info(fake_bbl, "fdm_bbl_3dp_001_common")

    assert compatible_processes(fake_bbl, "Bambu Lab A1 0.4 nozzle") == ["0.20mm Standard @BBL A1"]
    assert compatible_filaments(fake_bbl, "Bambu Lab A1 0.6 nozzle") == ["Bambu PLA Basic @BBL A1"]


def test_missing_system_dir_returns_empty_lists(tmp_path):
    missing = tmp_path / "nope"
    assert list_machines(missing) == []
    assert compatible_processes(missing, "Bambu Lab A1 0.4 nozzle") == []
    assert compatible_filaments(missing, "Bambu Lab A1 0.4 nozzle") == []


def test_bundled_a1_presets_schema():
    files = sorted(A1_PRESETS_DIR.glob("*.json"))
    assert len(files) == 4
    for path in files:
        data = json.loads(path.read_text())
        assert data["type"] == "process"
        assert data["name"] == path.stem == data["print_settings_id"]
        assert data["inherits"].endswith("@BBL A1") or "@BBL A1 " in data["inherits"]
        assert len(data["compatible_printers"]) == 1
        assert data["compatible_printers"][0] in A1_MACHINES
        if "print_extruder_id" in data:
            assert data["print_extruder_id"] == ["1"]
            assert data["print_extruder_variant"] == ["Direct Drive Standard"]
        for key, value in data.items():
            if key.endswith("_speed"):
                assert isinstance(value, list) and len(value) == 1


@pytest.mark.skipif(not (DEFAULT_SYSTEM_DIR / "machine").is_dir(), reason="Bambu Studio system profiles not installed")
def test_real_installed_a1_profiles_and_bundled_preset_parents():
    cache = {}
    assert list_machines(DEFAULT_SYSTEM_DIR, printer_model="Bambu Lab A1", cache=cache) == list(A1_MACHINES)
    expected_counts = {
        "Bambu Lab A1 0.2 nozzle": (0.2, 8, 43),
        "Bambu Lab A1 0.4 nozzle": (0.4, 10, 80),
        "Bambu Lab A1 0.6 nozzle": (0.6, 6, 80),
        "Bambu Lab A1 0.8 nozzle": (0.8, 5, 80),
    }
    for machine, (diam, proc_n, fil_n) in expected_counts.items():
        info = machine_info(DEFAULT_SYSTEM_DIR, machine, cache=cache)
        assert info["printer_model"] == "Bambu Lab A1"
        assert info["nozzle_diameters"] == [diam]
        assert info["physical_extruder_map"] == [0]
        assert info["is_dual_head"] is False
        assert info["heads"] == ["single"]
        assert info["default_head"] == "single"
        assert info["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
        assert info["printable_height"] == "256"
        assert info["bed_exclude_area"] == []
        procs = compatible_processes(DEFAULT_SYSTEM_DIR, machine, cache=cache)
        fils = compatible_filaments(DEFAULT_SYSTEM_DIR, machine, cache=cache)
        assert len(procs) >= proc_n
        assert len(fils) >= fil_n
        assert info["default_print_profile"] in procs

    for path in sorted(A1_PRESETS_DIR.glob("*.json")):
        data = json.loads(path.read_text())
        parent = resolve_preset(DEFAULT_SYSTEM_DIR, "process", data["inherits"])
        assert data["compatible_printers"][0] in parent["compatible_printers"]
