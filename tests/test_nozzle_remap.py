"""Tests for automatic nozzle-aware filament preset remapping."""
import json
import sys
import zipfile
from pathlib import Path

import pytest

from object_healer import bambu_prepare as builder
from object_healer.bambu_profiles import (
    DEFAULT_SYSTEM_DIR,
    filament_family,
    remap_filament_preset,
)

H2C_02 = "Bambu Lab H2C 0.2 nozzle"
H2C_04 = "Bambu Lab H2C 0.4 nozzle"
H2C_06 = "Bambu Lab H2C 0.6 nozzle"
H2C_08 = "Bambu Lab H2C 0.8 nozzle"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _write_archive(path: Path, config: dict) -> None:
    with zipfile.ZipFile(path, "x") as z:
        z.writestr(builder.SETTINGS, json.dumps(config))
        z.writestr("3D/3dmodel.model", '<model><build><item objectid="1"/></build></model>')
        z.writestr(
            "Metadata/model_settings.config",
            """
            <config><object id="1"><metadata key="extruder" value="1"/></object>
            <plate><metadata key="plater_id" value="1"/><model_instance>
            <metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/>
            </model_instance></plate></config>
            """,
        )


@pytest.fixture
def system_dir(tmp_path: Path) -> Path:
    """Build a realistic BBL system profile tree mirroring real H2C naming conventions."""
    root = tmp_path / "BBL"
    for machine in (H2C_02, H2C_04, H2C_06, H2C_08):
        _write_json(root / "machine" / f"{machine}.json", {"name": machine, "instantiation": "true"})

    processes = [
        ("0.08mm High Quality @BBL H2C 0.2 nozzle", [H2C_02]),
        ("0.20mm Standard @BBL H2C", [H2C_04]),
        ("0.30mm Standard @BBL H2C 0.6 nozzle", [H2C_06]),
        ("0.40mm Standard @BBL H2C 0.8 nozzle", [H2C_08]),
    ]
    for name, printers in processes:
        _write_json(
            root / "process" / f"{name}.json",
            {"name": name, "instantiation": "true", "compatible_printers": printers, "wall_loops": "2"},
        )

    # Base templates (must never be selected as remap targets).
    for base_name in (
        "Bambu PLA Basic @base",
        "Bambu ASA @base",
        "Generic PLA @base",
        "Bambu PLA-CF @base",
    ):
        _write_json(
            root / "filament" / f"{base_name}.json",
            {"name": base_name, "instantiation": "false", "nozzle_temperature": ["220"]},
        )

    # Concrete H2C filament presets reflecting real BBL conventions:
    # - Bambu PLA Basic / ASA: unsuffixed @BBL H2C is 0.4 nozzle.
    # - Generic PLA: unsuffixed @BBL H2C covers 0.6 & 0.8 nozzles; 0.4 nozzle is suffixed.
    # - Bambu PLA-CF: unsuffixed @BBL H2C is 0.6 nozzle; NO 0.2 nozzle preset exists.
    filaments = [
        ("Bambu PLA Basic @BBL H2C 0.2 nozzle", "Bambu PLA Basic @base", [H2C_02]),
        ("Bambu PLA Basic @BBL H2C", "Bambu PLA Basic @base", [H2C_04]),
        ("Bambu PLA Basic @BBL H2C 0.6 nozzle", "Bambu PLA Basic @base", [H2C_06]),
        ("Bambu PLA Basic @BBL H2C 0.8 nozzle", "Bambu PLA Basic @base", [H2C_08]),
        ("Bambu ASA @BBL H2C 0.2 nozzle", "Bambu ASA @base", [H2C_02]),
        ("Bambu ASA @BBL H2C", "Bambu ASA @base", [H2C_04]),
        ("Bambu ASA @BBL H2C 0.6 nozzle", "Bambu ASA @base", [H2C_06]),
        ("Bambu ASA @BBL H2C 0.8 nozzle", "Bambu ASA @base", [H2C_08]),
        ("Generic PLA @BBL H2C 0.2 nozzle", "Generic PLA @base", [H2C_02]),
        ("Generic PLA @BBL H2C 0.4 nozzle", "Generic PLA @base", [H2C_04]),
        ("Generic PLA @BBL H2C", "Generic PLA @base", [H2C_06, H2C_08]),
        ("Bambu PLA-CF @BBL H2C 0.4 nozzle", "Bambu PLA-CF @base", [H2C_04]),
        ("Bambu PLA-CF @BBL H2C", "Bambu PLA-CF @base", [H2C_06]),
        ("Bambu PLA-CF @BBL H2C 0.8 nozzle", "Bambu PLA-CF @base", [H2C_08]),
    ]
    for name, inherits, printers in filaments:
        _write_json(
            root / "filament" / f"{name}.json",
            {
                "name": name,
                "inherits": inherits,
                "instantiation": "true",
                "compatible_printers": printers,
                "nozzle_temperature": ["220"],
            },
        )
    # Non-preset metadata JSON that exists in real BBL/filament directories.
    _write_json(root / "filament" / "filament_id_map.json", {"GM004": "ignored"})
    return root


def test_filament_family_parses_suffixed_and_unsuffixed_names():
    assert filament_family("Bambu PLA Basic @BBL H2C 0.6 nozzle") == "Bambu PLA Basic"
    assert filament_family("Generic PLA @BBL H2C") == "Generic PLA"
    assert filament_family("Generic PLA") == "Generic PLA"
    with pytest.raises(ValueError, match="Invalid filament preset name"):
        filament_family("")


@pytest.mark.parametrize(
    "source_preset,target_machine,expected",
    [
        # 0.6 -> 0.2 (the caution_elf_mess.3mf scenario)
        ("Bambu PLA Basic @BBL H2C 0.6 nozzle", H2C_02, "Bambu PLA Basic @BBL H2C 0.2 nozzle"),
        ("Bambu ASA @BBL H2C 0.6 nozzle", H2C_02, "Bambu ASA @BBL H2C 0.2 nozzle"),
        ("Generic PLA @BBL H2C", H2C_02, "Generic PLA @BBL H2C 0.2 nozzle"),
        # 0.4 -> 0.6 (including unsuffixed 0.4mm -> suffixed 0.6mm and suffixed 0.4mm -> unsuffixed)
        ("Bambu PLA Basic @BBL H2C", H2C_06, "Bambu PLA Basic @BBL H2C 0.6 nozzle"),
        ("Bambu ASA @BBL H2C", H2C_06, "Bambu ASA @BBL H2C 0.6 nozzle"),
        ("Generic PLA @BBL H2C 0.4 nozzle", H2C_06, "Generic PLA @BBL H2C"),
        # 0.2 -> 0.4 (including unsuffixed @BBL H2C 0.4mm convention)
        ("Bambu PLA Basic @BBL H2C 0.2 nozzle", H2C_04, "Bambu PLA Basic @BBL H2C"),
        ("Bambu ASA @BBL H2C 0.2 nozzle", H2C_04, "Bambu ASA @BBL H2C"),
        ("Generic PLA @BBL H2C 0.2 nozzle", H2C_04, "Generic PLA @BBL H2C 0.4 nozzle"),
        # 0.6 -> 0.8 (Generic PLA @BBL H2C already supports 0.8, stays unchanged)
        ("Bambu PLA Basic @BBL H2C 0.6 nozzle", H2C_08, "Bambu PLA Basic @BBL H2C 0.8 nozzle"),
        ("Generic PLA @BBL H2C", H2C_08, "Generic PLA @BBL H2C"),
    ],
)
def test_remap_filament_preset_directions(system_dir, source_preset, target_machine, expected):
    assert remap_filament_preset(system_dir, source_preset, target_machine) == expected


def test_remap_fails_closed_when_material_unsupported_on_target_nozzle(system_dir):
    with pytest.raises(ValueError, match="no compatible 'Bambu PLA-CF' system preset exists"):
        remap_filament_preset(system_dir, "Bambu PLA-CF @BBL H2C", H2C_02)


def test_remap_fails_closed_on_ambiguous_candidates(system_dir):
    _write_json(
        system_dir / "filament" / "Bambu ASA @BBL H2C 0.2 nozzle alt.json",
        {
            "name": "Bambu ASA @BBL H2C 0.2 nozzle alt",
            "inherits": "Bambu ASA @base",
            "instantiation": "true",
            "compatible_printers": [H2C_02],
        },
    )
    with pytest.raises(ValueError, match="multiple 'Bambu ASA' system presets match"):
        remap_filament_preset(system_dir, "Bambu ASA @BBL H2C 0.6 nozzle", H2C_02)


def _patch_native_prepare(monkeypatch):
    """Stub native Bambu Studio export/slice while preserving real preset loading."""
    calls = []

    def native(binary, work, stage, args):
        calls.append((stage, args))
        (work / stage).mkdir()
        if stage == "export":
            exported = builder._settings(Path(args[-1]))
            if "--load-settings" in args:
                for p in args[args.index("--load-settings") + 1].split(";"):
                    data = json.loads(Path(p).read_text())
                    if data.get("name", "").startswith("Bambu Lab"):
                        exported["printer_settings_id"] = data["name"]
                    else:
                        exported["print_settings_id"] = data["name"]
            if "--load-filaments" in args:
                filament_paths = args[args.index("--load-filaments") + 1].split(";")
                filament_ids = []
                filament_colours = []
                for p in filament_paths:
                    data = json.loads(Path(p).read_text())
                    filament_ids.append(data["name"])
                    filament_colours.append(data["filament_colour"][0])
                exported["filament_settings_id"] = filament_ids
                exported["filament_colour"] = filament_colours
            _write_archive(work / stage / "project.3mf", exported)
        return {"sliced_plates": [{"id": 1, "objects": ["sign"]}]}

    monkeypatch.setattr(builder, "_native", native)
    monkeypatch.setattr(
        builder,
        "audit_project",
        lambda *a: {"reverts": [], "errors": [], "gui_parity_passed": True, "reverting_settings": 0},
    )
    monkeypatch.setattr(
        builder,
        "inspect_slice",
        lambda *a: {"prediction_seconds": 600, "weight_grams": 12.5},
    )
    return calls


def test_prepare_project_remaps_mixed_slots_preserves_colors_and_reports_changes(
    tmp_path, system_dir, monkeypatch
):
    calls = _patch_native_prepare(monkeypatch)
    source = tmp_path / "caution_elf.3mf"
    output = tmp_path / "prepared_02.3mf"
    source_filaments = [
        "Bambu PLA Basic @BBL H2C 0.6 nozzle",
        "Generic PLA @BBL H2C",
        "Bambu ASA @BBL H2C 0.6 nozzle",
        "Bambu PLA Basic @BBL H2C 0.6 nozzle",
        "Bambu PLA Basic @BBL H2C 0.6 nozzle",
        "Generic PLA @BBL H2C",
        "Generic PLA @BBL H2C",
        "Generic PLA @BBL H2C",
    ]
    colors = [
        "#C12E1F", "#057748", "#FFFFFF", "#F4EE2A",
        "#0A2989", "#161616", "#C1C1C1", "#443089",
    ]
    _write_archive(
        source,
        {
            "print_settings_id": "0.30mm Standard @BBL H2C 0.6 nozzle",
            "filament_settings_id": source_filaments,
            "printer_settings_id": H2C_06,
            "different_settings_to_system": [""] * (len(source_filaments) + 2),
            "filament_colour": colors,
        },
    )

    report = builder.prepare_project(
        source,
        output,
        machine=H2C_02,
        process="0.08mm High Quality @BBL H2C 0.2 nozzle",
        system_dir=system_dir,
        binary=sys.executable,
    )

    expected_filaments = [
        "Bambu PLA Basic @BBL H2C 0.2 nozzle",
        "Generic PLA @BBL H2C 0.2 nozzle",
        "Bambu ASA @BBL H2C 0.2 nozzle",
        "Bambu PLA Basic @BBL H2C 0.2 nozzle",
        "Bambu PLA Basic @BBL H2C 0.2 nozzle",
        "Generic PLA @BBL H2C 0.2 nozzle",
        "Generic PLA @BBL H2C 0.2 nozzle",
        "Generic PLA @BBL H2C 0.2 nozzle",
    ]
    exported = builder._settings(output)
    assert exported["filament_settings_id"] == expected_filaments
    assert exported["filament_colour"] == colors
    assert exported["printer_settings_id"] == H2C_02
    assert "--load-filaments" in calls[0][1]

    # Every remapped slot (plus process slot 0 and machine slot 9) is recorded in preset_changes.
    by_slot = {entry["slot"]: entry for entry in report["preset_changes"]}
    assert set(by_slot) == set(range(10))
    for idx, (old, new) in enumerate(zip(source_filaments, expected_filaments), start=1):
        assert by_slot[idx]["previous_preset"] == old
        assert by_slot[idx]["selected_preset"] == new


def test_prepare_project_fails_closed_for_cf_on_02_nozzle(tmp_path, system_dir, monkeypatch):
    calls = _patch_native_prepare(monkeypatch)
    source = tmp_path / "cf_project.3mf"
    output = tmp_path / "cf_02.3mf"
    _write_archive(
        source,
        {
            "print_settings_id": "0.30mm Standard @BBL H2C 0.6 nozzle",
            "filament_settings_id": [
                "Bambu PLA Basic @BBL H2C 0.6 nozzle",
                "Bambu PLA-CF @BBL H2C",
            ],
            "printer_settings_id": H2C_06,
            "different_settings_to_system": ["", "", "", ""],
            "filament_colour": ["#111111", "#222222"],
        },
    )

    with pytest.raises(ValueError, match="no compatible 'Bambu PLA-CF' system preset exists"):
        builder.prepare_project(
            source,
            output,
            machine=H2C_02,
            process="0.08mm High Quality @BBL H2C 0.2 nozzle",
            system_dir=system_dir,
            binary=sys.executable,
        )
    assert not calls
    assert not output.exists()


def test_prepare_project_explicit_filament_override_unchanged(tmp_path, system_dir, monkeypatch):
    _patch_native_prepare(monkeypatch)
    source = tmp_path / "mixed.3mf"
    output = tmp_path / "override.3mf"
    _write_archive(
        source,
        {
            "print_settings_id": "0.30mm Standard @BBL H2C 0.6 nozzle",
            "filament_settings_id": [
                "Bambu PLA Basic @BBL H2C 0.6 nozzle",
                "Bambu ASA @BBL H2C 0.6 nozzle",
            ],
            "printer_settings_id": H2C_06,
            "different_settings_to_system": ["", "", "", ""],
            "filament_colour": ["#111111", "#222222"],
        },
    )

    # Explicit compatible --filament still overrides all slots to that preset.
    builder.prepare_project(
        source,
        output,
        machine=H2C_02,
        process="0.08mm High Quality @BBL H2C 0.2 nozzle",
        filament="Bambu PLA Basic @BBL H2C 0.2 nozzle",
        system_dir=system_dir,
        binary=sys.executable,
    )
    exported = builder._settings(output)
    assert exported["filament_settings_id"] == [
        "Bambu PLA Basic @BBL H2C 0.2 nozzle",
        "Bambu PLA Basic @BBL H2C 0.2 nozzle",
    ]
    assert exported["filament_colour"] == ["#111111", "#222222"]

    # Explicit incompatible --filament still fails closed without silent remapping.
    output_bad = tmp_path / "override_bad.3mf"
    with pytest.raises(ValueError, match="is incompatible with"):
        builder.prepare_project(
            source,
            output_bad,
            machine=H2C_02,
            process="0.08mm High Quality @BBL H2C 0.2 nozzle",
            filament="Bambu PLA Basic @BBL H2C 0.6 nozzle",
            system_dir=system_dir,
            binary=sys.executable,
        )
    assert not output_bad.exists()


@pytest.mark.skipif(not (DEFAULT_SYSTEM_DIR / "filament").is_dir(), reason="Bambu Studio system profiles not installed")
def test_real_installed_bbl_profiles_remap():
    cache = {}
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL H2C 0.6 nozzle", H2C_02, cache=cache) == (
        "Bambu PLA Basic @BBL H2C 0.2 nozzle"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu ASA @BBL H2C 0.6 nozzle", H2C_02, cache=cache) == (
        "Bambu ASA @BBL H2C 0.2 nozzle"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Generic PLA @BBL H2C", H2C_02, cache=cache) == (
        "Generic PLA @BBL H2C 0.2 nozzle"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL H2C 0.2 nozzle", H2C_04, cache=cache) == (
        "Bambu PLA Basic @BBL H2C"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL H2C", H2C_06, cache=cache) == (
        "Bambu PLA Basic @BBL H2C 0.6 nozzle"
    )
    with pytest.raises(ValueError, match="no compatible 'Bambu PLA-CF' system preset exists"):
        remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA-CF @BBL H2C", H2C_02, cache=cache)


@pytest.mark.skipif(not (DEFAULT_SYSTEM_DIR / "filament").is_dir(), reason="Bambu Studio system profiles not installed")
def test_real_installed_bbl_profiles_remap_for_a1():
    cache = {}
    a1_02 = "Bambu Lab A1 0.2 nozzle"
    a1_04 = "Bambu Lab A1 0.4 nozzle"
    a1_06 = "Bambu Lab A1 0.6 nozzle"
    a1_08 = "Bambu Lab A1 0.8 nozzle"
    # Unchanged across A1 0.4 / 0.6 / 0.8 for Bambu PLA Basic, remaps for 0.2.
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL A1", a1_06, cache=cache) == (
        "Bambu PLA Basic @BBL A1"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL A1", a1_08, cache=cache) == (
        "Bambu PLA Basic @BBL A1"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL A1", a1_02, cache=cache) == (
        "Bambu PLA Basic @BBL A1 0.2 nozzle"
    )
    # Bambu ASA splits 0.4 vs 0.6/0.8 on A1.
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu ASA @BBL A1 0.4 nozzle", a1_06, cache=cache) == (
        "Bambu ASA @BBL A1 0.6 nozzle"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu ASA @BBL A1 0.6 nozzle", a1_08, cache=cache) == (
        "Bambu ASA @BBL A1 0.6 nozzle"
    )
    # Bambu PETG HF splits 0.4 (@BBL A1) vs 0.6/0.8 (@BBL A1 0.8 nozzle).
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PETG HF @BBL A1", a1_06, cache=cache) == (
        "Bambu PETG HF @BBL A1 0.8 nozzle"
    )
    # Cross-printer H2C -> A1 remap.
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA Basic @BBL H2C 0.6 nozzle", a1_04, cache=cache) == (
        "Bambu PLA Basic @BBL A1"
    )
    assert remap_filament_preset(DEFAULT_SYSTEM_DIR, "Generic PLA @BBL H2C", a1_02, cache=cache) == (
        "Generic PLA @BBL A1 0.2 nozzle"
    )
    # Abrasive CF fails closed on A1 0.2 nozzle.
    with pytest.raises(ValueError, match="no compatible 'Bambu PLA-CF' system preset exists"):
        remap_filament_preset(DEFAULT_SYSTEM_DIR, "Bambu PLA-CF @BBL A1", a1_02, cache=cache)
