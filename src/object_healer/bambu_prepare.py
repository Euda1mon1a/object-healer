"""Build and check a new editable project using an isolated Bambu Studio CLI."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

from .bambu_checks import DEFAULT_SYSTEM_DIR, audit_project, inspect_slice, resolve_preset
from .bambu_profiles import compatible_processes, machine_info_from_preset, remap_filament_preset
from .stomata_workload import clean_subprocess_env, workload_lease

BAMBU_STUDIO = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
SETTINGS = "Metadata/project_settings.config"
PROFILE_METADATA = {
    "name", "type", "setting_id", "inherits", "include", "from", "instantiation", "filament_id",
    "version", "compatible_printers", "compatible_prints", "compatible_printers_condition",
    "compatible_prints_condition", "description", "renamed_from", "is_custom_defined",
}


def _settings(path):
    with zipfile.ZipFile(path) as archive:
        cfg = json.loads(archive.read(SETTINGS))
    if not isinstance(cfg, dict):
        raise ValueError("Expected Bambu project settings")
    return cfg


def _settings_slots(cfg):
    filaments = cfg.get("filament_settings_id")
    if not isinstance(filaments, list) or not filaments or not all(isinstance(x, str) for x in filaments):
        raise ValueError("The source must have at least one filament preset")
    ids = [cfg["print_settings_id"], *filaments, cfg["printer_settings_id"]]
    parents = cfg.get("inherits_group") or [""] * len(ids)
    diff = cfg.get("different_settings_to_system") or [""] * len(ids)
    if not all(isinstance(v, list) and len(v) == len(ids) and all(isinstance(s, str) for s in v)
               for v in (diff, parents)):
        raise ValueError("Invalid project preset/override slot count")
    names = [p or i for p, i in zip(parents, ids)]
    keys = [set(filter(None, s.split(";"))) for s in diff]
    return names, keys


def _slot_value(cfg, key, slot, count, base):
    """Retrieve one filament's entries from Bambu's flattened per-variant arrays."""
    value = cfg[key]
    if not isinstance(value, list):
        return value
    if len(value) == count:
        values = [value[slot - 1]]
    else:
        indexes = cfg.get("filament_self_index", [])
        if len(value) != len(indexes):
            raise ValueError(f"Cannot map {key!r} to filament slot {slot}")
        values = [v for v, i in zip(value, indexes) if int(i) == slot]
    if not values:
        raise ValueError(f"Missing {key!r} for filament slot {slot}")
    if isinstance(base, list):
        return values
    if len(values) == 1:
        return values[0]
    raise ValueError(f"Ambiguous values of {key!r} for filament slot {slot}")


def _requested(base, overrides):
    values = {}
    for k, v in (overrides or {}).items():
        if k not in base or k in PROFILE_METADATA or k.endswith("_settings_id"):
            raise ValueError(f"{k!r} is not a setting of the selected {base.get('name', 'preset')}")
        if not isinstance(v, (str, int, float)) or not str(v).strip():
            raise ValueError(f"Supply one value for {k!r}")
        value = str(v).strip()
        values[k] = [value] * len(base[k]) if isinstance(base[k], list) else value
    return values


def _comparable(value):
    # Normalize serialization precision while retaining percent vs. absolute units.
    parts = value if isinstance(value, list) else [value]
    result = []
    for v in parts:
        s = str(v).strip()
        try:
            result.append((Decimal(s.rstrip("%")), s.endswith("%")))
        except InvalidOperation:
            result.append(s)
    return result


def _equivalent(a, b):
    a, b = _comparable(a), _comparable(b)
    if len(a) != len(b) and a and b:
        # A project can save just the standard variant of a uniform preset vector.
        return all(x == a[0] for x in a + b)
    return a == b


def _make_presets(cfg, original, retained, names, overrides, system_dir, job):
    count = len(names) - 2
    colors = cfg.get("filament_colour", [])
    if colors and len(colors) != count:
        raise ValueError("Cannot map every source filament color to its preset")
    expected = []
    bases = {}
    for slot, name in enumerate(names):
        kind = "process" if slot == 0 else "machine" if slot == count + 1 else "filament"
        if (kind, name) not in bases:
            bases[kind, name] = resolve_preset(system_dir, kind, name)
        base = bases[kind, name]
        compatible = base.get("compatible_printers")
        if compatible and names[-1] not in compatible:
            raise ValueError(f"Preset {name!r} is incompatible with {names[-1]!r}")
        if base.get("instantiation") == "false" or base.get("type") == "machine_model":
            raise ValueError(f"{name!r} is a base template; select a printer-specific preset")
        changes = {}
        if original[slot] == name:
            for k in retained[slot]:
                if k in PROFILE_METADATA or k not in cfg:
                    continue
                if kind == "filament":
                    changes[k] = _slot_value(cfg, k, slot, count, base.get(k))
                else:
                    changes[k] = cfg[k]
        changes.update(_requested(base, overrides[slot]))
        if kind == "process" and "pre_start_fan_time" not in (overrides[slot] or {}):
            # Process presets carry legacy 1-element pre_start_fan_time that can
            # clobber per-filament arrays when filaments stay unchanged (e.g. A1 0.4 -> 0.6/0.8).
            changes.pop("pre_start_fan_time", None)
        expected.append(changes)
        # Bambu applies only the fields provided via --load-settings. For an
        # unchanged process, sending its entire installed profile could reset
        # file values that the author is still investigating.
        if kind == "process" and original[slot] == name:
            profile = {k: base[k] for k in PROFILE_METADATA if k in base}
            profile.update(_requested(base, overrides[slot]))
        else:
            profile = {**base, **changes}
            if kind == "process" and "pre_start_fan_time" not in (overrides[slot] or {}):
                profile.pop("pre_start_fan_time", None)
        profile.update(name=name, inherits="", **{"from": "system"})
        if kind == "filament":
            if original[slot] == name and "filament_extruder_variant" in cfg:
                profile["filament_extruder_variant"] = _slot_value(
                    cfg, "filament_extruder_variant", slot, count, [])
            if colors:
                profile["filament_colour"] = [colors[slot - 1]]
        (job / f"preset_{slot}.json").write_text(json.dumps(profile))
    return expected


# Native Print::validate emits these advisories alongside collision warnings.
# A NON_CRITICAL severity alone is insufficient: unsupported overhangs use it too.
_OUTER_WALL_NOTICE = "Precise outer wall will be ignored unless the order of walls is set to inner/outer"
_INFORMATIONAL = {
    _OUTER_WALL_NOTICE,
    "Precise Z height gives the objects different layer heights, which may greatly increase the size of the prime tower.",
}


def _plate_messages(stdout, stderr):
    messages = []
    # Bambu's validation pass logs multiple warnings as one multiline record.
    # The JSON slice result retains only the *last* slicing warning.
    for log in (stdout, stderr):
        for record in re.split(r"(?m)^\[\d{4}-\d{2}-\d{2} ", log):
            mark = re.search(r"\[BambuStudio\.cpp:[^]\n]+\] (?:got warnings:|plate \d+: found "
                             r"(?:NON_CRITICAL )?slicing warnings:)\s*", record)
            if mark:
                messages.extend(t.strip() for t in record[mark.end():].splitlines() if t.strip())
    return messages


def _plate_notices(result, selected, plate, process_overrides):
    messages = list(result.get("validation_messages", []))
    messages.extend((selected.get("warning_message") or "").splitlines())
    notices = list(dict.fromkeys(text.strip() for text in messages if text.strip()))
    for value in notices:
        if value not in _INFORMATIONAL or (value == _OUTER_WALL_NOTICE
                                            and (process_overrides or {}).get("precise_outer_wall") in ("1", 1)):
            raise ValueError(f"Bambu Studio plate {plate}: {value}")
    return notices


def _native(binary, job, label, args):
    stage = job / label
    stage.mkdir()
    command = [str(binary), "--debug", "2", "--datadir", str(job / "slicer-state"),
               "--outputdir", str(stage), *args]
    try:
        proc = subprocess.run(command, cwd=stage, capture_output=True,
                              text=True, errors="replace", timeout=900,
                              env=clean_subprocess_env())
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Bambu Studio timed out during {label}") from exc
    result_path = stage / "result.json"
    info = json.loads(result_path.read_text()) if result_path.exists() else {}
    if proc.returncode or info.get("return_code") != 0:
        detail = info.get("error_string") or proc.stderr.strip()[-600:] or "missing success result"
        raise ValueError(f"Bambu Studio {label} failed (exit {proc.returncode}): {detail}")
    info["validation_messages"] = _plate_messages(proc.stdout, proc.stderr)
    return info


def _check_export(cfg, names, expected, colors):
    actual_parents, _ = _settings_slots(cfg)
    if actual_parents != names:
        raise ValueError("Native export changed a requested preset or filament slot")
    if colors and cfg.get("filament_colour") != colors:
        raise ValueError("Native export changed the source filament colors")
    count = len(names) - 2
    for slot, changes in enumerate(expected):
        for k, want in changes.items():
            if k not in cfg:
                raise ValueError(f"Native export dropped setting {k!r} in preset slot {slot}")
            got = _slot_value(cfg, k, slot, count, want) if 1 <= slot <= count else cfg[k]
            if not _equivalent(got, want):
                raise ValueError(f"Native export changed {k!r} in preset slot {slot}: "
                                 f"expected {str(want)[:100]}, got {str(got)[:100]}")


# System-managed machine template/compatibility keys that should refresh to the
# installed Bambu Studio preset when not explicitly customized in the source file.
_SYSTEM_REFRESH_MACHINE_KEYS = {
    "machine_start_gcode",
    "machine_end_gcode",
    "change_filament_gcode",
    "upward_compatible_machine",
}


def _normalize_dual_head_nozzles(cfg, machine_info, head=None, count=1):
    """Populate H2C dual-head nozzle arrays when converting from a single-nozzle project."""
    if not machine_info or not machine_info.get("is_dual_head"):
        return False
    physical = machine_info.get("physical_extruder_map") or []
    diameters = machine_info.get("nozzle_diameters") or []
    n_heads = len(physical)
    if n_heads < 2 or len(diameters) != n_heads:
        return False
    cur_counts = cfg.get("extruder_nozzle_count")
    cur_stats = cfg.get("extruder_nozzle_stats")
    needs_fix = (
        not isinstance(cur_counts, list)
        or len(cur_counts) != n_heads
        or not isinstance(cur_stats, list)
        or len(cur_stats) != n_heads
    )
    if not needs_fix:
        return False
    raw_max = cfg.get("extruder_max_nozzle_count")
    if isinstance(raw_max, list) and len(raw_max) == n_heads and all(str(v).isdigit() for v in raw_max):
        per_head = [max(1, int(v)) for v in raw_max]
    else:
        per_head = [1] * n_heads
    total_slots = sum(per_head)
    d_per_slot = []
    for cnt, diam in zip(per_head, diameters):
        d_per_slot.extend([f"{float(diam):g}"] * cnt)
    cfg["extruder_nozzle_count"] = [str(v) for v in per_head]
    cfg["extruder_nozzle_diameter"] = d_per_slot
    cfg["extruder_nozzle_volume_type"] = ["Standard"] * total_slots
    cfg["extruder_nozzle_slot"] = [str(i) for i in range(total_slots)]
    cfg["extruder_nozzle_stats"] = [f"Standard#{cnt}" for cnt in per_head]
    cfg["extruder_nozzle_stats_new"] = [f"Standard#{cnt}" for cnt in per_head]
    if isinstance(cfg.get("flush_multiplier"), list) and len(cfg["flush_multiplier"]) < n_heads:
        cfg["flush_multiplier"] = [cfg["flush_multiplier"][0]] * n_heads
    if isinstance(cfg.get("flush_volumes_matrix"), list) and len(cfg["flush_volumes_matrix"]) == 1 and count == 1:
        cfg["flush_volumes_matrix"] = ["0"] * n_heads
    if isinstance(cfg.get("nozzle_type"), list) and len(cfg["nozzle_type"]) < n_heads:
        cfg.pop("nozzle_type", None)
    cfg.setdefault("filament_nozzle_map", ["1"] * max(1, count))
    cfg.setdefault("filament_map_2", ["1"] * max(1, count))
    cfg.setdefault("filament_extruder_compatibility", ["0"] * max(1, count))
    cfg.setdefault("ams_nozzle_idx", ["0"] * max(1, count))
    cfg.setdefault("filament_diameter_map", [f"{float(diameters[0]):g}"] * max(1, count))
    cfg.setdefault("filament_volume_map", ["0"] * max(1, count))
    return True


def _update_plate_filament_map(model_settings_bytes, plate, head, count):
    """Align Metadata/model_settings.config plate filament_maps when routing single->H2C head."""
    if head not in ("left", "right"):
        return model_settings_bytes
    logical = "1" if head == "left" else "2"
    root = ET.fromstring(model_settings_bytes)
    changed = False
    for node in root.findall("plate"):
        pid = None
        for meta in node.findall("metadata"):
            if meta.get("key") == "plater_id":
                pid = meta.get("value")
                break
        if pid != str(plate):
            continue
        fmap_str = " ".join([logical] * max(1, count))
        seen_mode = seen_map = False
        for meta in node.findall("metadata"):
            if meta.get("key") == "filament_map_mode":
                meta.set("value", "Manual")
                seen_mode = True
                changed = True
            elif meta.get("key") == "filament_maps":
                meta.set("value", fmap_str)
                seen_map = True
                changed = True
        if not seen_mode:
            ET.SubElement(node, "metadata", {"key": "filament_map_mode", "value": "Manual"})
            changed = True
        if not seen_map:
            ET.SubElement(node, "metadata", {"key": "filament_maps", "value": fmap_str})
            changed = True
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) if changed else model_settings_bytes


def _repair_retention(project, audit, requested, *, machine_info=None, head=None, plate=1):
    cfg = _settings(project)
    names, kept = _settings_slots(cfg)
    count = len(names) - 2
    for entry in audit["reverts"]:
        kept[entry["slot"]].add(entry["key"])
    for keys, changes in zip(kept, requested):
        keys.update(changes)
    cfg["different_settings_to_system"] = [";".join(sorted(keys)) for keys in kept]
    _normalize_dual_head_nozzles(cfg, machine_info, head=head, count=count)
    revised = project.with_name("editable.3mf")
    with zipfile.ZipFile(project) as src, zipfile.ZipFile(revised, "x", compresslevel=1) as dest:
        for item in src.infolist():
            if item.filename.lower().endswith((".gcode", ".gcode.md5")):
                raise ValueError("Native editable export contains cached sliced data")
            if item.filename == SETTINGS:
                dest.writestr(item, json.dumps(cfg, indent=4), compresslevel=1)
            else:
                with src.open(item) as r, dest.open(item, "w") as w:
                    shutil.copyfileobj(r, w)
    return revised


def _layout(path):
    """Compare build placement, plate membership and object/part material assignments."""
    with zipfile.ZipFile(path) as z:
        cfg = ET.fromstring(z.read("Metadata/model_settings.config"))
        instances = []
        with z.open("3D/3dmodel.model") as stream:
            for _, node in ET.iterparse(stream):
                if node.tag.rsplit("}", 1)[-1] == "item":
                    transform = tuple(round(float(v), 5) for v in node.get("transform", "").split())
                    instances.append((node.get("objectid"), transform, node.get("printable", "1")))
                node.clear()

    def metadata(node):
        return {v.get("key"): v.get("value") for v in node.findall("metadata") if v.get("key")}

    objects = {}
    for obj in cfg.findall("object"):
        settings = metadata(obj)
        parts = [(p.get("subtype", "normal_part"), metadata(p).get("name"),
                  metadata(p).get("extruder")) for p in obj.findall("part")]
        objects[obj.get("id")] = (settings.get("name"), settings.get("extruder"), tuple(parts))
    plates = []
    for plate in cfg.findall("plate"):
        members = [metadata(m) for m in plate.findall("model_instance")]
        settings = metadata(plate)
        routes = {k: v for k, v in settings.items() if k.startswith("filament_map") or k == "bed_type"}
        plates.append((settings.get("plater_id"),
                       sorted((m.get("object_id", ""), m.get("instance_id", "")) for m in members),
                       tuple(sorted(routes.items()))))
    if not instances or not objects:
        raise ValueError("Choose an editable Bambu 3MF with build objects")
    return sorted(instances), objects, sorted(plates)


def _sha256(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def _publish(project, output):
    # Stage on the destination filesystem. link(2) atomically refuses an existing
    # name, including an output created by another preparation during our slice.
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".fettle-") as staged:
        with project.open("rb") as source:
            shutil.copyfileobj(source, staged)
        staged.flush()
        os.link(staged.name, output)


def _resolve_filaments(originals, machine, system_dir):
    """Keep compatible filament slots; remap incompatible slots to matching target presets."""
    resolved = []
    cache = {}
    for name in originals:
        base = resolve_preset(system_dir, "filament", name)
        compatible = base.get("compatible_printers")
        if not compatible or machine in compatible:
            resolved.append(name)
        else:
            resolved.append(remap_filament_preset(system_dir, name, machine, cache=cache))
    return resolved


def list_project_plates(source) -> list[dict]:
    """Read Metadata/model_settings.config and return plate metadata sorted by id.

    Returns [{"id": int, "name": str, "object_ids": list[str], "object_names": list[str]}].
    Falls back to a single Plate 1 if model_settings.config has no <plate> tags.
    """
    source = Path(source).expanduser()
    obj_names: dict[str, str] = {}
    all_object_ids: list[str] = []
    plates: list[dict] = []
    with zipfile.ZipFile(source) as archive:
        if "Metadata/model_settings.config" not in archive.namelist():
            return [{"id": 1, "name": "", "object_ids": [], "object_names": []}]
        root = ET.fromstring(archive.read("Metadata/model_settings.config"))
    for obj in root.findall("object"):
        oid = obj.get("id")
        if not oid:
            continue
        name = ""
        for meta in obj.findall("metadata"):
            if meta.get("key") == "name" and meta.get("value"):
                name = str(meta.get("value")).strip()
                break
        if not name:
            for part in obj.findall("part"):
                for meta in part.findall("metadata"):
                    if meta.get("key") == "name" and meta.get("value"):
                        name = str(meta.get("value")).strip()
                        break
                if name:
                    break
        obj_names[oid] = name or f"object_{oid}"
        if oid not in all_object_ids:
            all_object_ids.append(oid)
    for pl in root.findall("plate"):
        meta = {m.get("key"): (m.get("value") or "") for m in pl.findall("metadata") if m.get("key")}
        try:
            pid = int(meta.get("plater_id") or 1)
        except ValueError:
            continue
        oids: list[str] = []
        for inst in pl.findall("model_instance"):
            oid = next(
                (str(m.get("value")) for m in inst.findall("metadata")
                 if m.get("key") == "object_id" and m.get("value")),
                "",
            )
            if oid and oid not in oids:
                oids.append(oid)
        plates.append({
            "id": pid,
            "name": " ".join(meta.get("plater_name", "").split()),
            "object_ids": oids,
            "object_names": [obj_names.get(oid, f"object_{oid}") for oid in oids],
        })
    plates.sort(key=lambda p: int(p["id"]))
    if not plates:
        return [{
            "id": 1,
            "name": "",
            "object_ids": list(all_object_ids),
            "object_names": [obj_names.get(oid, f"object_{oid}") for oid in all_object_ids],
        }]
    return plates


def prepare_project(source, output, *, machine, process, filament=None, head=None,
                    nozzle=None, plate=1, process_overrides=None, filament_overrides=None,
                    orient_mode="keep", prefer_bed_face="auto", orient_all_plates: bool = False,
                    system_dir=None, binary=None):
    """Prepare an editable copy, cold-slice one plate and return CLI evidence.

    Selecting a different preset starts that slot from the new system defaults.
    Keep filament unset to preserve each slot's material; incompatible slots are
    remapped to the matching target-machine system preset for their material
    family. Head and nozzle describe the required sliced result; native routing
    comes from the project.
    """
    source = Path(source).expanduser().resolve()
    output = Path(output).expanduser().absolute()
    system_dir = Path(system_dir or DEFAULT_SYSTEM_DIR).expanduser()
    binary = Path(binary or BAMBU_STUDIO).expanduser().resolve()
    if output.suffix.lower() != ".3mf" or output.name.lower().endswith(".gcode.3mf"):
        raise ValueError("Choose an editable .3mf output name")
    if os.path.lexists(output):
        raise FileExistsError(f"Choose a new output name; {output} already exists")
    if not output.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {output.parent}")
    if not isinstance(plate, int) or isinstance(plate, bool) or plate < 1:
        raise ValueError("Plate must be a positive integer")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"Bambu Studio executable unavailable: {binary}")

    with tempfile.TemporaryDirectory(prefix="fettle-bambu-") as temp, \
            workload_lease(app="fettle", job="prepare-bambu", est_ram_gb=2.5):
        job = Path(temp)
        src = job / "source.3mf"
        digest = hashlib.sha256()
        with source.open("rb") as incoming, src.open("wb") as snapshot:
            while chunk := incoming.read(1024 * 1024):
                snapshot.write(chunk)
                digest.update(chunk)
        try:
            orientation_report = None
            eff_orient = (orient_mode or "keep").strip().lower()
            if eff_orient != "keep":
                from .orient import orient_3mf
                oriented_src = job / "oriented_source.3mf"
                orientation_report = orient_3mf(
                    src, oriented_src, mode=eff_orient,
                    prefer_bed_face=prefer_bed_face or "auto",
                    process_name=process,
                    plate=None if orient_all_plates else plate,
                )
                src = oriented_src
            cfg = _settings(src)
            initial_layout = _layout(src)
            if str(plate) not in {ident for ident, *_ in initial_layout[2]}:
                raise ValueError(f"Source has no plate {plate}")
            original, retained = _settings_slots(cfg)
            machine_preset = resolve_preset(system_dir, "machine", machine)
            if machine_preset.get("instantiation") == "false" or machine_preset.get("type") == "machine_model":
                raise ValueError(f"{machine!r} is a base template; select a printer-specific preset")
            info = machine_info_from_preset(machine_preset, machine)
            if info["heads"] == ["single"]:
                if head is None:
                    head = "single"
                elif head != "single":
                    raise ValueError(f"{machine} is a single-nozzle printer; use head='single' (got {head!r})")
                if nozzle is None and len(info["nozzle_diameters"]) == 1:
                    nozzle = info["nozzle_diameters"][0]
            elif info["is_dual_head"] and head == "single":
                raise ValueError(f"{machine} is a dual-head printer; choose 'left', 'right', or 'both' (got 'single')")
            count = len(original) - 2
            filaments = [filament] * count if filament else _resolve_filaments(original[1:-1], machine, system_dir)
            names = [process, *filaments, machine]
            source_audit = audit_project(src, system_dir, plate)
            if source_audit["reverting_settings"] is None and names == original:
                raise ValueError("Source project audit failed: " + "; ".join(source_audit["errors"]))
            # Keep file values whose overrides would reset when its preset reopens,
            # EXCEPT uncustomized system machine G-code/compatibility templates (which
            # must refresh to the installed system preset so startup G-code checks pass).
            explicit_machine_overrides = set(retained[-1])
            refresh_machine = False
            for r in source_audit["reverts"]:
                if (r["slot"] == count + 1
                        and r["key"] in _SYSTEM_REFRESH_MACHINE_KEYS
                        and r["key"] not in explicit_machine_overrides):
                    refresh_machine = True
                    continue
                retained[r["slot"]].add(r["key"])
            dropped = [{"slot": i, "previous_preset": old, "selected_preset": new,
                        "previous_override_keys": sorted(retained[i])}
                       for i, (old, new) in enumerate(zip(original, names)) if old != new]
            supplied = [process_overrides, *([filament_overrides] * count), {}]
            expected = _make_presets(cfg, original, retained, names, supplied, system_dir, job)
            profiles = [str(job / f"preset_{i}.json") for i in range(count + 2)]
            settings = []
            if names[-1] != original[-1] or refresh_machine:
                settings.append(profiles[-1])
            if names[0] != original[0] or process_overrides:
                settings.append(profiles[0])
            args = ["--load-settings", ";".join(settings)] if settings else []
            if names[1:-1] != original[1:-1] or filament_overrides:
                args.extend(["--load-filaments", ";".join(profiles[1:-1])])
            _native(binary, job, "export", [*args, "--export-3mf", "project.3mf", str(src)])
            project = job / "export/project.3mf"
            if _layout(project) != initial_layout:
                raise ValueError("Native export changed build placement, plate membership or object/material layout")
            exported = _settings(project)
            _check_export(exported, names, expected, cfg.get("filament_colour"))
            routing_keys = {"curr_bed_type"}
            if names[-1] == original[-1]:
                routing_keys.update(k for k in cfg if k.startswith("filament_map"))
                routing_keys.update({"physical_extruder_map", "nozzle_diameter"})
                if names[1:-1] == original[1:-1]:
                    routing_keys.update({"filament_extruder_variant", "filament_self_index"})
            for key in routing_keys:
                if key in cfg and cfg[key] != exported.get(key):
                    raise ValueError(f"Native export changed source {key}")
            preflight = audit_project(project, system_dir, plate)
            if preflight["reverting_settings"] is None:
                raise ValueError("Native export audit failed: " + "; ".join(preflight["errors"]))
            project = _repair_retention(
                project, preflight, expected,
                machine_info=info if names[-1] != original[-1] else None,
                head=head if names[-1] != original[-1] else None,
                plate=plate,
            )
            audit = audit_project(project, system_dir, plate)
            if not audit["gui_parity_passed"] or audit["reverting_settings"] != 0:
                raise ValueError("Editable project retention check failed: " + "; ".join(audit["errors"]))
            result = _native(binary, job, "slice", ["--slice", str(plate), "--mstpp", "750",
                              "--export-3mf", "plate.gcode.3mf", "--min-save", str(project)])
            selected = [p for p in result.get("sliced_plates", []) if p["id"] == plate]
            if len(selected) != 1 or not selected[0].get("objects"):
                raise ValueError(f"Bambu Studio did not report a fresh slice of plate {plate}")
            notices = _plate_notices(result, selected[0], plate, process_overrides)
            checked = inspect_slice(job / "slice/plate.gcode.3mf", system_dir, plate, head, nozzle)
            report = {**checked, "output": str(output), "source": str(source), "source_sha256": digest.hexdigest(), "plate": plate,
                      "gui_parity_passed": True, "reverting_settings": 0,
                      "output_sha256": _sha256(project), "preset_changes": dropped,
                      "source_audit_errors": source_audit["errors"], "native_warnings": notices, "process_overrides": process_overrides or {},
                      "filament_overrides": filament_overrides or {}}
            if orientation_report is not None:
                report["orientation"] = {
                    "requested_mode": orientation_report["requested_mode"],
                    "resolved_mode": orientation_report["resolved_mode"],
                    "selected_face": orientation_report["selected_face"],
                    "prefer_bed_face": orientation_report["prefer_bed_face"],
                    "reason": orientation_report["reason"],
                    "rotated_objects": orientation_report["rotated_objects"],
                    "skipped_objects": orientation_report["skipped_objects"],
                    "bed_contact_delta_mm2": orientation_report["bed_contact_delta_mm2"],
                    "overhang_delta_mm2": orientation_report["overhang_delta_mm2"],
                }
            _publish(project, output)
            return report
        except (KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
            raise ValueError(f"Invalid Bambu project or native export: {exc}") from exc


def _apply_preset_dict(cfg, base, slot_kind, count=1, slot=1):
    """Apply resolved system preset fields onto a project_settings dict cleanly."""
    for key, val in base.items():
        if key in PROFILE_METADATA or key.endswith("_settings_id"):
            continue
        if slot_kind == "process" and key == "pre_start_fan_time":
            continue
        if slot_kind == "filament":
            if key == "filament_colour":
                continue
            existing = cfg.get(key)
            if isinstance(existing, list) and len(existing) == count:
                v0 = val[0] if isinstance(val, list) and val else val
                updated = list(existing)
                updated[slot - 1] = str(v0)
                cfg[key] = updated
        else:
            cfg[key] = val


_STRUCTURAL_SUFFIXES = ("_extruder_variant", "_extruder_id", "_self_index", "_settings_id", "_variant_list")
_HOTEND_VARIANTS = ("Direct Drive Standard", "Direct Drive High Flow", "Direct Drive E3D High Flow")


def _preset_scalar(val) -> str:
    v0 = val[0] if isinstance(val, list) and val else val
    return str(v0)


def _extract_slot_scalar(orig_val, slot_idx, count, old_owners, old_variants, preferred_variant=None):
    if not isinstance(orig_val, list) or not orig_val:
        return None
    if len(orig_val) == count:
        return str(orig_val[slot_idx - 1])
    if old_owners and len(orig_val) == len(old_owners):
        if preferred_variant and len(old_variants) == len(old_owners):
            for v, owner, var in zip(orig_val, old_owners, old_variants):
                if owner == slot_idx and var == preferred_variant:
                    return str(v)
        for v, owner in zip(orig_val, old_owners):
            if owner == slot_idx:
                return str(v)
    return None


def _resize_flush_and_extruder_arrays(cfg, info, count):
    """Resize flush_volumes_matrix/multipliers and clean extruder arrays across extruder counts."""
    n_heads = max(1, len(info.get("physical_extruder_map") or info.get("nozzle_diameters") or [1]))
    fvm = cfg.get("flush_volumes_matrix")
    if isinstance(fvm, list):
        block_len = count * count
        desired = n_heads * block_len
        if len(fvm) != desired:
            if block_len > 0 and len(fvm) >= block_len and len(fvm) % block_len == 0:
                block = [str(v) for v in fvm[:block_len]]
            else:
                block = ["0" if i == j else "280" for i in range(count) for j in range(count)]
            cfg["flush_volumes_matrix"] = block * n_heads
    for key in ("flush_multiplier", "flush_multiplier_fast"):
        cur = cfg.get(key)
        if isinstance(cur, list) and cur and len(cur) != n_heads:
            cfg[key] = [str(cur[0])] * n_heads
    if not info.get("is_dual_head"):
        if isinstance(cfg.get("extruder_nozzle_count"), list) and len(cfg["extruder_nozzle_count"]) != 1:
            cfg["extruder_nozzle_count"] = ["1"]
        diameters = info.get("nozzle_diameters") or []
        if isinstance(cfg.get("extruder_nozzle_diameter"), list) and len(cfg["extruder_nozzle_diameter"]) != 1 and diameters:
            cfg["extruder_nozzle_diameter"] = [f"{float(diameters[0]):g}"]
        if isinstance(cfg.get("extruder_nozzle_volume_type"), list) and len(cfg["extruder_nozzle_volume_type"]) != 1:
            cfg["extruder_nozzle_volume_type"] = ["Standard"]
        for key in ("extruder_nozzle_slot", "extruder_nozzle_stats", "extruder_nozzle_stats_new", "extruder_ams_count"):
            if isinstance(cfg.get(key), list) and len(cfg[key]) > 1:
                cfg[key] = []
        if isinstance(cfg.get("nozzle_type"), list) and len(cfg["nozzle_type"]) > 1:
            cfg.pop("nozzle_type", None)


def _replaced_overrides(before, after, kept_before, kept_after):
    """What the owner had changed from a preset and a new preset now overwrites, as `key old -> new`."""
    def shown(cfg, key):
        value = cfg.get(key)
        return ",".join(map(str, value)) if isinstance(value, list) else str(value)
    keys = set().union(*(old - new for old, new in zip(kept_before, kept_after)))
    def same(old, new):  # one value written once per nozzle or slot is the same value
        if isinstance(old, list) and isinstance(new, list) and len(old) != len(new):
            return set(map(str, old)) == set(map(str, new))
        return old == new
    return [f"{key} {shown(before, key)[:24]} → {shown(after, key)[:24]}" for key in sorted(keys)
            if key in before and not same(before[key], after.get(key))]


def compute_quick_fix_config(source, *, machine=None, process=None, filament=None, head=None,
                             plate=1, process_overrides=None, filament_overrides=None,
                             fix_overhang_supports=True, system_dir=None):
    """Compute updated Bambu Metadata/project_settings.config bytes in ~80 ms.

    Reads only the small config entries (never the 3MF mesh), refreshes stale
    system machine templates, upgrades optional target presets, switches default
    organic tree supports to tree_hybrid when enabled, normalizes H2C dual-head
    nozzle metadata, and reconciles different_settings_to_system to 0 reverts.
    Returns `(cfg_bytes, meta_dict)`.
    """
    source = Path(source).expanduser().resolve()
    system_dir = Path(system_dir or DEFAULT_SYSTEM_DIR).expanduser()
    if not isinstance(plate, int) or isinstance(plate, bool) or plate < 1:
        raise ValueError("Plate must be a positive integer")

    cfg = _settings(source)
    orig_cfg = dict(cfg)
    old_owners = [int(v) for v in cfg.get("filament_self_index", [])]
    old_variants = list(cfg.get("filament_extruder_variant", []))
    original, retained = _settings_slots(cfg)
    original_retained = [set(keys) for keys in retained]
    count = len(original) - 2
    source_audit = audit_project(source, system_dir, plate)

    target_machine = machine or original[-1]
    machine_preset = resolve_preset(system_dir, "machine", target_machine)
    if machine_preset.get("instantiation") == "false" or machine_preset.get("type") == "machine_model":
        raise ValueError(f"{target_machine!r} is a base template; select a printer-specific preset")
    info = machine_info_from_preset(machine_preset, target_machine)
    target_process = process or original[0]
    if target_machine != original[-1] and not process:
        compat_procs = compatible_processes(system_dir, target_machine)
        if compat_procs and target_process not in compat_procs:
            target_process = info.get("default_print_profile") or compat_procs[0]
    target_filaments = (
        [filament] * count
        if filament
        else _resolve_filaments(original[1:-1], target_machine, system_dir)
    )
    names = [target_process, *target_filaments, target_machine]
    process_preset = resolve_preset(system_dir, "process", target_process)
    target_f_presets = [resolve_preset(system_dir, "filament", fname) for fname in target_filaments]

    changes: list[str] = []
    machine_changed = target_machine != original[-1]
    preferred_variant = None
    if machine_changed:
        _apply_preset_dict(cfg, machine_preset, "machine")
        cfg["printer_settings_id"] = target_machine
        retained[-1] = set()
        changes.append(f"Printer preset: {original[-1]} → {target_machine}")
        if "nozzle_volume_type" in cfg or info["is_dual_head"]:
            cfg["nozzle_volume_type"] = ["Standard"] * max(1, len(info.get("nozzle_diameters") or [0.4]))
        if "extruder_variant_list" in machine_preset:
            ev = list(machine_preset["extruder_variant_list"])
            cfg["extruder_variant_list"] = ev
            preferred_variant = str(ev[0]).split(",")[0].strip() if ev else "Direct Drive Standard"
            cfg["filament_extruder_variant"] = [preferred_variant] * count
            cfg["filament_self_index"] = [str(i) for i in range(1, count + 1)]
        else:
            cfg.pop("extruder_variant_list", None)
            cfg.pop("filament_extruder_variant", None)
            cfg.pop("filament_self_index", None)
        _resize_flush_and_extruder_arrays(cfg, info, count)
    else:
        refreshed = []
        for r in source_audit.get("reverts", []):
            if (r["slot"] == count + 1
                    and r["key"] in _SYSTEM_REFRESH_MACHINE_KEYS
                    and r["key"] not in retained[-1]
                    and r["key"] in machine_preset):
                cfg[r["key"]] = machine_preset[r["key"]]
                refreshed.append(r["key"])
        if refreshed:
            changes.append("Refreshed stale system templates: " + ", ".join(sorted(set(refreshed))))

    if target_process != original[0]:
        prev_support = {
            k: cfg[k] for k in ("enable_support", "support_type", "support_style", "support_on_build_plate_only")
            if k in retained[0] and k in cfg
        }
        _apply_preset_dict(cfg, process_preset, "process")
        cfg["print_settings_id"] = target_process
        if "print_compatible_printers" in cfg or process_preset.get("compatible_printers"):
            cfg["print_compatible_printers"] = list(process_preset.get("compatible_printers") or [target_machine])
        retained[0] = set()
        for k, v in prev_support.items():
            cfg[k] = v
            retained[0].add(k)
        changes.append(f"Process preset: {original[0]} → {target_process}")

    changed_slots: set[int] = set()
    for slot_idx, (old_f, new_f) in enumerate(zip(original[1:-1], target_filaments), start=1):
        if new_f != old_f:
            cfg["filament_settings_id"][slot_idx - 1] = new_f
            retained[slot_idx] = set()
            changed_slots.add(slot_idx)
            changes.append(f"Filament slot {slot_idx}: {old_f} → {new_f}")

    if machine_changed or changed_slots:
        all_f_keys = {
            k
            for f_preset in target_f_presets
            for k in f_preset
            if k not in PROFILE_METADATA and k != "filament_colour" and not k.endswith(_STRUCTURAL_SUFFIXES)
        }
        for key in sorted(all_f_keys):
            existing = cfg.get(key)
            if not isinstance(existing, list):
                continue
            orig_val = orig_cfg.get(key, existing)
            if machine_changed:
                rebuilt: list[str] = []
                for slot_idx, f_preset in enumerate(target_f_presets, start=1):
                    if slot_idx not in changed_slots and (
                        len(orig_val) == count or key in retained[slot_idx]
                    ):
                        kept_val = _extract_slot_scalar(
                            orig_val, slot_idx, count, old_owners, old_variants, preferred_variant
                        )
                        if kept_val is not None:
                            rebuilt.append(kept_val)
                            continue
                    if key in f_preset:
                        rebuilt.append(_preset_scalar(f_preset[key]))
                    else:
                        fallback = _extract_slot_scalar(
                            orig_val, slot_idx, count, old_owners, old_variants, preferred_variant
                        )
                        rebuilt.append(fallback if fallback is not None else (str(orig_val[0]) if orig_val else ""))
                cfg[key] = rebuilt
            elif len(existing) == count:
                updated = list(existing)
                for slot_idx in sorted(changed_slots):
                    f_preset = target_f_presets[slot_idx - 1]
                    if key in f_preset:
                        updated[slot_idx - 1] = _preset_scalar(f_preset[key])
                cfg[key] = updated
            elif old_owners and len(existing) == len(old_owners):
                updated = list(existing)
                for slot_idx in sorted(changed_slots):
                    f_preset = target_f_presets[slot_idx - 1]
                    if key not in f_preset:
                        continue
                    raw_val = f_preset[key]
                    vals = raw_val if isinstance(raw_val, list) and raw_val else [raw_val]
                    for idx, owner in enumerate(old_owners):
                        if owner != slot_idx:
                            continue
                        var = old_variants[idx] if idx < len(old_variants) else ""
                        if len(vals) > 1 and var in _HOTEND_VARIANTS and _HOTEND_VARIANTS.index(var) < len(vals):
                            updated[idx] = str(vals[_HOTEND_VARIANTS.index(var)])
                        else:
                            updated[idx] = str(vals[0])
                cfg[key] = updated
            else:
                rebuilt = []
                for slot_idx, f_preset in enumerate(target_f_presets, start=1):
                    if key in f_preset:
                        rebuilt.append(_preset_scalar(f_preset[key]))
                    else:
                        rebuilt.append(str(orig_val[0]) if orig_val else "")
                cfg[key] = rebuilt

    replaced = _replaced_overrides(orig_cfg, cfg, original_retained, retained)
    if replaced:  # first, because a caller may show only the first few changes
        changes.insert(0, "Your own settings replaced by the new presets: " + ", ".join(replaced))

    if "inherits_group" in cfg and isinstance(cfg["inherits_group"], list) and len(cfg["inherits_group"]) == len(names):
        cfg["inherits_group"] = list(names)

    proc_ov = dict(process_overrides or {})
    if (fix_overhang_supports
            and "support_style" not in proc_ov
            and "support_type" not in proc_ov
            and str(cfg.get("enable_support", "0")) == "1"
            and str(cfg.get("support_type", "")) == "tree(auto)"
            and str(cfg.get("support_style", "default")) == "default"):
        proc_ov["support_style"] = "tree_hybrid"
        changes.append("Support style: default → tree_hybrid (reaches tight low overhangs)")

    for k, v in _requested(process_preset, proc_ov).items():
        cfg[k] = v
        retained[0].add(k)
        changes.append(f"Process override: {k}={v}")

    if filament_overrides:
        cur_owners = [int(v) for v in cfg.get("filament_self_index", [])]
        for slot_idx, f_preset in enumerate(target_f_presets, start=1):
            for k, v in _requested(f_preset, filament_overrides).items():
                v0 = _preset_scalar(v)
                cur_val = cfg.get(k)
                if isinstance(cur_val, list) and len(cur_val) == count:
                    updated = list(cur_val)
                    updated[slot_idx - 1] = v0
                    cfg[k] = updated
                elif isinstance(cur_val, list) and cur_owners and len(cur_val) == len(cur_owners):
                    updated = list(cur_val)
                    for idx, owner in enumerate(cur_owners):
                        if owner == slot_idx:
                            updated[idx] = v0
                    cfg[k] = updated
                else:
                    cfg[k] = [v0] * count if isinstance(v, list) else v0
                retained[slot_idx].add(k)
        changes.append("Applied filament overrides: " + ", ".join(sorted(filament_overrides)))

    effective_head = head
    if effective_head is None and info["is_dual_head"] and target_machine != original[-1]:
        effective_head = "right"
    fixed_dual = _normalize_dual_head_nozzles(cfg, info, head=effective_head, count=count)
    if fixed_dual:
        changes.append(f"Normalized dual-head H2C nozzle map ({effective_head or 'auto'})")

    with tempfile.TemporaryDirectory(prefix="fettle-qf-probe-") as temp:
        cfg["different_settings_to_system"] = [";".join(sorted(keys)) for keys in retained]
        probe_zip = Path(temp) / "probe.3mf"
        with zipfile.ZipFile(source) as src_z, zipfile.ZipFile(probe_zip, "w") as pz:
            pz.writestr(SETTINGS, json.dumps(cfg))
            pz.writestr("Metadata/model_settings.config", src_z.read("Metadata/model_settings.config"))
            pz.writestr("3D/probe.model", "<model><resources><object id='1'><mesh><triangles><triangle v1='0' v2='1' v3='2'/></triangles></mesh></object></resources></model>")
        probe_audit = audit_project(probe_zip, system_dir, plate)
        if probe_audit["reverting_settings"] is None:
            raise ValueError("Quick fix audit failed: " + "; ".join(probe_audit["errors"]))
        for entry in probe_audit["reverts"]:
            retained[entry["slot"]].add(entry["key"])
        cfg["different_settings_to_system"] = [";".join(sorted(keys)) for keys in retained]

        # Re-verify zero reverts on the tiny probe archive
        probe_zip2 = Path(temp) / "probe2.3mf"
        cfg_bytes = json.dumps(cfg, indent=4).encode("utf-8")
        with zipfile.ZipFile(source) as src_z, zipfile.ZipFile(probe_zip2, "w") as pz:
            pz.writestr(SETTINGS, cfg_bytes)
            pz.writestr("Metadata/model_settings.config", src_z.read("Metadata/model_settings.config"))
            pz.writestr("3D/probe.model", "<model><resources><object id='1'><mesh><triangles><triangle v1='0' v2='1' v3='2'/></triangles></mesh></object></resources></model>")
        verify_audit = audit_project(probe_zip2, system_dir, plate)
        if not verify_audit["gui_parity_passed"] or verify_audit["reverting_settings"] != 0:
            raise ValueError("Quick fix retention verification failed: " + "; ".join(verify_audit["errors"]))

    return cfg_bytes, {
        "machine": target_machine,
        "process": target_process,
        "filaments": target_filaments,
        "changes": changes,
        "source_reverts_fixed": int(source_audit.get("reverting_settings") or 0),
    }


def quick_fix_project(source, output, *, machine=None, process=None, filament=None, head=None,
                      plate=1, process_overrides=None, filament_overrides=None,
                      fix_overhang_supports=True, orient_mode="keep", prefer_bed_face="auto",
                      orient_all_plates: bool = False, system_dir=None):
    """Fast (~1s) editable Bambu project fix without waiting for a full CLI slice."""
    import time
    t0 = time.perf_counter()
    source = Path(source).expanduser().resolve()
    output = Path(output).expanduser().absolute()
    system_dir = Path(system_dir or DEFAULT_SYSTEM_DIR).expanduser()
    if output.suffix.lower() != ".3mf" or output.name.lower().endswith(".gcode.3mf"):
        raise ValueError("Choose an editable .3mf output name")
    if os.path.lexists(output):
        raise FileExistsError(f"Choose a new output name; {output} already exists")
    if not output.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {output.parent}")

    cfg_bytes, meta = compute_quick_fix_config(
        source, machine=machine, process=process, filament=filament, head=head, plate=plate,
        process_overrides=process_overrides, filament_overrides=filament_overrides,
        fix_overhang_supports=fix_overhang_supports, system_dir=system_dir,
    )
    with tempfile.TemporaryDirectory(prefix="fettle-quickfix-") as temp:
        working_src = source
        orientation_report = None
        eff_orient = (orient_mode or "keep").strip().lower()
        if eff_orient != "keep":
            from .orient import orient_3mf
            oriented_src = Path(temp) / "oriented_source.3mf"
            orientation_report = orient_3mf(
                source, oriented_src, mode=eff_orient,
                prefer_bed_face=prefer_bed_face or "auto",
                process_name=meta["process"],
                plate=None if orient_all_plates else plate,
            )
            working_src = oriented_src
        staged = Path(temp) / "quick_fixed.3mf"
        with zipfile.ZipFile(working_src) as src_z, zipfile.ZipFile(staged, "w", compresslevel=1) as dst_z:
            dst_z.comment = src_z.comment
            for item in src_z.infolist():
                if item.filename.lower().endswith((".gcode", ".gcode.md5")):
                    continue
                if item.filename == SETTINGS:
                    dst_z.writestr(item, cfg_bytes, compresslevel=1)
                else:
                    out_info = zipfile.ZipInfo(item.filename, item.date_time)
                    out_info.compress_type = item.compress_type
                    with src_z.open(item) as r, dst_z.open(out_info, "w") as w:
                        shutil.copyfileobj(r, w, 1 << 20)
        post_audit = audit_project(staged, system_dir, plate)
        if not post_audit["gui_parity_passed"] or post_audit["reverting_settings"] != 0:
            raise ValueError("Quick fix retention verification failed: " + "; ".join(post_audit["errors"]))
        _publish(staged, output)

    result = {
        "output": str(output),
        "source": str(source),
        "plate": plate,
        "machine": meta["machine"],
        "process": meta["process"],
        "filaments": meta["filaments"],
        "gui_parity_passed": True,
        "reverting_settings": 0,
        "sliced_verified": False,
        "changes": meta["changes"],
        "source_reverts_fixed": meta["source_reverts_fixed"],
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
    }
    if orientation_report is not None:
        result["orientation"] = {
            "requested_mode": orientation_report["requested_mode"],
            "resolved_mode": orientation_report["resolved_mode"],
            "selected_face": orientation_report["selected_face"],
            "prefer_bed_face": orientation_report["prefer_bed_face"],
            "reason": orientation_report["reason"],
            "rotated_objects": orientation_report["rotated_objects"],
            "skipped_objects": orientation_report["skipped_objects"],
            "bed_contact_delta_mm2": orientation_report["bed_contact_delta_mm2"],
            "overhang_delta_mm2": orientation_report["overhang_delta_mm2"],
        }
    return result
