"""Inspect native Bambu slice evidence for the selected plate."""
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile

from .bambu_profiles import preset_name, resolve_preset


def _metadata(element):
    return {m.get("key"): m.get("value") for m in element.findall("metadata")}


def _plate(archive, name, key, plate):
    root = ET.fromstring(archive.read(f"Metadata/{name}.config"))
    matches = [p for p in root.findall("plate") if _metadata(p).get(key) == str(plate)]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one plate {plate} in {name}")
    return matches[0]


def _dimension(value, label):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Invalid {label}: {value}")
    return value


def _code(line):
    return " ".join(line.partition(";")[0].split())


def _signature(template):
    """All unconditional literal commands, in execution order.

    Bambu expands variables and selects conditional branches at slice time.
    The embedded template is checked in full separately.
    """
    commands = []
    depth = 0
    for raw in template.splitlines():
        line = _code(raw)
        if line.startswith("{if"):
            depth += 1
        elif line.startswith("{endif"):
            depth -= 1
        elif depth == 0 and re.match(r"^[GMT]\d", line) and not any(ch in line for ch in "[]{}"):
            commands.append(line)
        if depth < 0:
            raise ValueError("Unrecognized startup template conditionals")
    if depth != 0:
        raise ValueError("Unrecognized startup template conditionals")
    if len(commands) < 2:
        raise ValueError("Cannot identify an executable signature for the installed startup template")
    return commands


def _startup(archive, member, template):
    signature = _signature(template)
    digest = hashlib.md5()
    active = finished = False
    marker = next((line.strip() for line in template.splitlines() if line.strip()), "")
    found_marker = False
    signatures_matched = 0
    plugs = []
    heaters = set()
    with archive.open(member) as stream:
        for raw in stream:
            digest.update(raw)
            if finished:
                continue
            line = raw.decode("utf-8", "replace").strip()
            if line == "; EXECUTABLE_BLOCK_START":
                active = True
            if not active:
                continue
            if line.startswith(("; CHANGE_LAYER", ";LAYER_CHANGE", "; layer num/total_layer_count:")):
                finished = True
                continue
            if line == marker:
                found_marker = True
            command = _code(line)
            if signatures_matched < len(signature) and command == signature[signatures_matched]:
                signatures_matched += 1
            if re.fullmatch(r"M104 S[1-9]\d*(?:\.\d+)? T\d+", command):
                heaters.add(int(command.split("T")[-1]))
            selector = re.fullmatch(r"G151 P(\d+) M", command)
            if selector:
                head_id = int(selector[1])
                if head_id not in heaters:
                    raise ValueError(f"G151 selects physical head {head_id} without matching M104 preheat")
                plugs.append(head_id)
    saved_digest = archive.read(member + ".md5").decode().strip().lower()
    if digest.hexdigest() != saved_digest:
        raise ValueError("Native plate G-code MD5 mismatch")
    if not finished or not found_marker or signatures_matched != len(signature):
        raise ValueError("System startup template signature missing from executable G-code before layer 1")
    return plugs


def _inspect(archive, system_dir, plate, head, nozzle):
    if plate < 1 or head not in {None, "single", "left", "right", "both"}:
        raise ValueError("Invalid plate number or expected head")
    config = json.loads(archive.read("Metadata/project_settings.config"))
    model = _metadata(_plate(archive, "model_settings", "plater_id", plate))
    saved = _plate(archive, "slice_info", "index", plate)
    info = _metadata(saved)
    if info.get("outside", "").lower() == "true":
        raise ValueError(f"Plate {plate} contains out-of-bounds geometry")
    member = f"Metadata/plate_{plate}.gcode"
    if model.get("gcode_file") and model["gcode_file"] != member:
        raise ValueError(f"Plate {plate} references unexpected G-code member {model['gcode_file']!r}")
    machine_name = preset_name(config, len(config["filament_settings_id"]) + 1, config["printer_settings_id"])
    machine = resolve_preset(system_dir, "machine", machine_name)
    template = machine.get("machine_start_gcode", "")
    if not template or config.get("machine_start_gcode", "").strip() != template.strip():
        raise ValueError(f"Archived startup template differs from the installed {machine_name} preset")
    physical = [int(v) for v in config["physical_extruder_map"]]
    if physical != [int(v) for v in machine["physical_extruder_map"]]:
        raise ValueError("Project physical head map differs from the installed printer")
    if physical == [0]:
        heads = ["single"]
    elif machine.get("printer_model") == "Bambu Lab H2C" and physical == [1, 0]:
        heads = ["left", "right"]
    else:
        raise ValueError(f"Unsupported physical head mapping for {machine_name}")
    diameters = [_dimension(v, "project nozzle diameter") for v in config["nozzle_diameter"]]
    if len(diameters) != len(physical):
        raise ValueError("Logical nozzle diameter count differs from the physical map")
    used = []
    for record in saved.findall("nozzle"):
        logical = int(record.attrib["extruder_id"])
        if not 1 <= logical <= len(physical):
            raise ValueError(f"Invalid logical nozzle ID {logical}")
        index = logical - 1
        diameter = _dimension(record.attrib["nozzle_diameter"], "used nozzle diameter")
        if not math.isclose(diameter, diameters[index], abs_tol=1e-5):
            raise ValueError("Saved nozzle diameter conflicts with the project")
        if head not in {None, "both"} and heads[index] != head:
            raise ValueError(f"Saved slice uses {heads[index]} head, expected {head}")
        if nozzle is not None and not math.isclose(diameter, _dimension(nozzle, "expected nozzle"), abs_tol=1e-5):
            raise ValueError(f"Saved slice uses {diameter:g} mm nozzle, expected {nozzle:g} mm")
        used.append({"head": heads[index], "logical_id": logical, "physical_id": physical[index],
                     "nozzle_mm": diameter})
    if not used:
        raise ValueError(f"No used nozzles in plate {plate}")
    if head == "both":
        if len(heads) == 1:
            raise ValueError(f"{machine_name} is a single-nozzle printer and cannot use both heads")
        if {record["head"] for record in used} != {"left", "right"}:
            raise ValueError("Expected both H2C heads to be used on the selected plate")
    # The global map is a default. A plate in Auto mode can legitimately
    # produce a different mapping for the used filament after slicing.
    model_map = model.get("filament_maps")
    if not model_map and model.get("filament_map_mode", config.get("filament_map_mode")) == "Manual":
        model_map = config.get("filament_map")
    maps = [v if isinstance(v, list) else re.split(r"[,;\s]+", v.strip()) for v in
            (info.get("filament_maps"), model_map) if v]
    nozzle_groups = {record.get("id"): int(record.attrib["extruder_id"])
                     for record in saved.findall("nozzle") if record.get("id") is not None}
    expected = {record["logical_id"] for record in used}
    for filament in saved.findall("filament"):
        slot = int(filament.attrib["id"])
        if slot < 1 or any(len(mapping) < slot for mapping in maps):
            raise ValueError("Saved filament slot is outside the plate map")
        assignments = {int(mapping[slot - 1]) for mapping in maps}
        group = filament.get("group_id")
        if group is not None and group in nozzle_groups:
            assignments.add(nozzle_groups[group])
        if len(assignments) > 1 or not assignments <= expected:
            raise ValueError("Plate filament map conflicts with saved nozzle selection")
    active = _startup(archive, member, template)
    if len(heads) == 2:
        allowed = {record["physical_id"] for record in used}
        if not active or not set(active) <= allowed:
            raise ValueError("Startup G151 hotend selection conflicts with the saved H2C nozzles")
    elif active:
        raise ValueError(f"Single-nozzle printer {machine_name} should not emit dual-head G151 commands")
    seconds = int(info["prediction"])
    if seconds <= 0:
        raise ValueError("Invalid print time estimate")
    return {"plate": plate, "machine": machine_name, "printer_model": machine.get("printer_model", ""),
            "prediction_seconds": seconds, "weight_grams": _dimension(info["weight"], "weight"),
            "used_nozzles": used, "startup_checked": True, "native_md5_matches": True,
            "startup_physical_ids": active, "live_device_verified": False}


def inspect_slice(path, system_dir, plate, head=None, nozzle=None):
    """Return estimates and physical nozzle evidence, raising on missing or contradictory evidence."""
    try:
        with zipfile.ZipFile(path) as archive:
            return _inspect(archive, system_dir, plate, head, nozzle)
    except (KeyError, TypeError, IndexError, AttributeError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise ValueError(f"Cannot inspect plate {plate}: {exc}") from exc
