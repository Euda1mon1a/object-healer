"""Compare editable Bambu projects against the installed presets used on reopening."""
import json
import re
import xml.etree.ElementTree as ET
import zipfile

from .bambu_profiles import DEFAULT_SYSTEM_DIR, _resolve, preset_name, resolve_preset
from .bambu_slice import inspect_slice

__all__ = ["audit_project", "inspect_slice", "resolve_preset", "DEFAULT_SYSTEM_DIR"]

# Preset identity, project-owned settings and GUI-derived retraction values.
_EXCLUDED = set("""
type name inherits from setting_id instantiation description filament_id compatible_printers
compatible_printers_condition compatible_prints compatible_prints_condition renamed_from version
is_custom_defined filament_colour filament_map filament_map_mode flush_volumes_matrix
flush_volumes_vector different_settings_to_system inherits_group long_retractions_when_ec
retraction_distances_when_ec
""".split())
_STRUCTURAL = ("_extruder_variant", "_extruder_id", "_self_index", "_settings_id", "_variant_list")
_VARIANTS = ("Direct Drive Standard", "Direct Drive High Flow", "Direct Drive E3D High Flow")
_PERCENT_FIELDS = {"bottom_surface_density", "top_surface_density", "monotonic_travel_into_wall"}


def _normal(value, key):
    if isinstance(value, list):
        return [_normal(v, key) for v in value]
    value = str(value).strip()
    if key in _PERCENT_FIELDS:
        value = value.removesuffix("%")
    point = re.fullmatch(r"(-?(?:\d+(?:\.\d*)?|\.\d+))[x,](-?(?:\d+(?:\.\d*)?|\.\d+))", value)
    if point:
        return (float(point[1]), float(point[2]))
    try:
        return float(value)
    except ValueError:
        return value


def _list(value):
    return value if isinstance(value, list) else [value]


def _retain_match(cfg, profile, key):
    actual, expected = _list(cfg[key]), _list(profile[key])
    if len(expected) == 1:
        expected = expected * len(actual)
    return _normal(actual, key) == _normal(expected, key)


def _filament_pairs(values, defaults, filament, owners, variants, count):
    """Match per-filament and per-hotend arrays against this filament's preset."""
    actual, expected = _list(values), _list(defaults)
    if len(actual) == len(owners) and owners:
        for offset, owner in enumerate(owners):
            if owner != filament:
                continue
            variant = variants[offset]
            if len(expected) == 1:
                yield actual[offset], expected[0]
            elif variant in _VARIANTS and _VARIANTS.index(variant) < len(expected):
                yield actual[offset], expected[_VARIANTS.index(variant)]
            else:
                raise ValueError(f"Unsupported hotend variant {variant!r}")
    elif len(actual) == count and expected:
        yield actual[filament - 1], expected[0]
    else:
        raise ValueError("Unsupported filament setting layout")


_TRI_TAG_RE = re.compile(rb"<(?:\w+:)?triangle(?:\s|/|>|\Z)")


def _mesh_present(archive):
    for name in archive.namelist():
        if name.endswith(".model"):
            with archive.open(name) as model:
                tail = b""
                while chunk := model.read(262144):
                    buf = tail + chunk
                    if _TRI_TAG_RE.search(buf):
                        return True
                    tail = buf[-32:]
    return False


def _audit(archive, system_dir, plate):
    cfg = json.loads(archive.read("Metadata/project_settings.config"))
    filaments = cfg.get("filament_settings_id")
    if not isinstance(filaments, list) or not all(isinstance(x, str) for x in filaments) or not filaments:
        raise ValueError("Missing filament preset IDs")
    count = len(filaments)
    model = ET.fromstring(archive.read("Metadata/model_settings.config"))
    selected_plates = [p for p in model.findall("plate") if
                       p.find(f"metadata[@key='plater_id'][@value='{int(plate)}']") is not None]
    if plate < 1 or len(selected_plates) != 1 or not _mesh_present(archive):
        raise ValueError(f"An editable project with a unique plate {plate} and mesh geometry is required")
    variants = cfg.get("filament_extruder_variant", [])
    owners = [int(v) for v in cfg.get("filament_self_index", [])]
    if variants or owners or "extruder_variant_list" in cfg:
        if len(variants) != len(owners) or set(owners) != set(range(1, count + 1)):
            raise ValueError("Invalid filament_extruder_variant / filament_self_index layout")
    diff = cfg.get("different_settings_to_system") or [""] * (count + 2)
    if not isinstance(diff, list) or len(diff) != count + 2 or not all(isinstance(x, str) for x in diff):
        raise ValueError("Invalid different_settings_to_system slot count or type")
    kept = [set(slot.split(";")) for slot in diff]
    cache = {}
    names = [cfg["print_settings_id"], *filaments, cfg["printer_settings_id"]]
    reverts = []
    for slot, settings_id in enumerate(names):
        kind = "process" if slot == 0 else "machine" if slot == count + 1 else "filament"
        label = {"process": "print", "machine": "printer", "filament": f"filament {slot}"}[kind]
        profile = _resolve(system_dir, kind, preset_name(cfg, slot, settings_id), cache)
        for key in sorted((profile.keys() & cfg.keys()) - _EXCLUDED - kept[slot]):
            if key.endswith(_STRUCTURAL):
                continue
            # The flattened archive carries this per-filament vector. Both
            # process and filament profiles declare the legacy key.
            if kind == "process" and key == "pre_start_fan_time":
                continue
            if key.startswith("filament_dev_"):
                # AMS device drying tables have per-device layouts unrelated to slicing.
                continue
            if kind != "filament":
                if _retain_match(cfg, profile, key):
                    continue
                actual, wanted = cfg[key], profile[key]
            else:
                try:
                    pairs = _filament_pairs(cfg[key], profile[key], slot, owners, variants, count)
                    mismatch = next(((v, w) for v, w in pairs if _normal(v, key) != _normal(w, key)), None)
                except ValueError as exc:
                    raise ValueError(f"{label} / {key}: {exc}") from exc
                if mismatch is None:
                    continue
                actual, wanted = mismatch
            reverts.append({"slot": slot, "preset": label, "key": key, "project": actual,
                            "gui_will_use": wanted})
    return reverts


def audit_project(path, system_dir=DEFAULT_SYSTEM_DIR, plate=1):
    errors = []
    reverts = []
    try:
        with zipfile.ZipFile(path) as archive:
            reverts = _audit(archive, system_dir, plate)
        if reverts:
            errors.append(f"{len(reverts)} settings differ from their preset and lack retained overrides")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, ET.ParseError, zipfile.BadZipFile) as exc:
        errors.append(str(exc))
    return {"file": str(path), "plate": plate, "gui_parity_passed": not errors,
            "reverting_settings": len(reverts) if reverts or not errors else None,
            "reverts": reverts, "errors": errors}
