"""Read the installed Bambu system profile, including inherited G-code templates."""
import json
import os
import pwd
from pathlib import Path


def account_home():
    """The home folder of the account. $HOME may point at a client's scratch folder."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


DEFAULT_SYSTEM_DIR = account_home() / "Library/Application Support/BambuStudio/system/BBL"

A1_NOZZLES = ("0.2", "0.4", "0.6", "0.8")
A1_MACHINES = tuple(f"Bambu Lab A1 {n} nozzle" for n in A1_NOZZLES)
H2C_NOZZLES = ("0.2", "0.4", "0.6", "0.8")
H2C_MACHINES = tuple(f"Bambu Lab H2C {n} nozzle" for n in H2C_NOZZLES)


def _format_nozzle(nozzle):
    if isinstance(nozzle, (int, float)) and not isinstance(nozzle, bool):
        return f"{float(nozzle):g}"
    text = str(nozzle).strip()
    try:
        return f"{float(text):g}"
    except ValueError:
        return text


def a1_machine_name(nozzle="0.4"):
    """Return the installed Bambu Lab A1 machine preset name for a nozzle diameter."""
    size = _format_nozzle(nozzle)
    if size not in A1_NOZZLES:
        raise ValueError(
            f"Unsupported Bambu Lab A1 nozzle {nozzle!r}; expected one of {', '.join(A1_NOZZLES)}"
        )
    return f"Bambu Lab A1 {size} nozzle"


def h2c_machine_name(nozzle="0.4"):
    """Return the installed Bambu Lab H2C machine preset name for a nozzle diameter."""
    size = _format_nozzle(nozzle)
    if size not in H2C_NOZZLES:
        raise ValueError(
            f"Unsupported Bambu Lab H2C nozzle {nozzle!r}; expected one of {', '.join(H2C_NOZZLES)}"
        )
    return f"Bambu Lab H2C {size} nozzle"


def _load_index(folder, kind, cache):
    cache_key = (kind, None)
    index = cache.get(cache_key)
    if index is None:
        index = {}
        exact = set()
        if folder.is_dir():
            for node in sorted(folder.glob("*.json")):
                try:
                    data = json.loads(node.read_text())
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"]:
                    name = data["name"]
                    if node.stem == name or name not in exact:
                        index[name] = data
                        if node.stem == name:
                            exact.add(name)
        cache[cache_key] = index
    return index


def _templates_by_owner(folder, kind, cache):
    cache_key = ("_templates", kind)
    templates = cache.get(cache_key)
    if templates is None:
        templates = {}
        if folder.is_dir():
            for node in sorted(folder.glob("* template *.json")):
                owner, _, key = node.stem.partition(" template ")
                if owner and key:
                    templates.setdefault(owner, []).append((key, node))
        cache[cache_key] = templates
    return templates


def _resolve(directory, kind, name, cache):
    if kind not in {"process", "machine", "filament"} or not isinstance(name, str) or not name:
        raise ValueError(f"Invalid {kind} preset name {name!r}")
    if (kind, name) in cache:
        return cache[kind, name]
    folder = Path(directory) / kind
    chain = []
    seen = set()
    cur = name
    while cur:
        if cur in seen:
            raise ValueError(f"Cyclic {kind} preset inheritance at {cur!r}")
        seen.add(cur)
        profile = None
        index = cache.get((kind, None))
        if index is not None and cur in index:
            profile = index[cur]
        else:
            # Installed profiles normally use the preset name as their filename. Some
            # shared base profiles have a different filename and an internal name.
            if "/" not in cur and "\\" not in cur:
                direct = folder / f"{cur}.json"
                if direct.is_file():
                    candidate = json.loads(direct.read_text())
                    if isinstance(candidate, dict) and candidate.get("name") == cur:
                        profile = candidate
            if profile is None:
                index = _load_index(folder, kind, cache)
                if cur not in index:
                    raise ValueError(f"Cannot resolve {kind} preset {cur!r} under {folder}")
                profile = index[cur]
        chain.append(profile)
        cur = profile.get("inherits")
    templates = _templates_by_owner(folder, kind, cache)
    resolved = {}
    for node in reversed(chain):
        resolved.update(node)
        for key, template in templates.get(node["name"], ()):
            data = json.loads(template.read_text())
            if key not in data:
                raise ValueError(f"Missing {key!r} in {template}")
            resolved[key] = data[key]
    cache[kind, chain[0]["name"]] = resolved
    return resolved


def resolve_preset(system_dir, kind, name):
    return _resolve(system_dir, kind, name, {})


def _as_list(value):
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def machine_info_from_preset(preset, name=None):
    """Extract normalized printer capabilities from a resolved machine preset dict."""
    if not isinstance(preset, dict):
        preset = {}
    raw_physical = _as_list(preset.get("physical_extruder_map"))
    physical = [int(v) for v in raw_physical]
    raw_nozzles = preset.get("nozzle_diameter")
    if isinstance(raw_nozzles, str):
        raw_nozzles = [part.strip() for part in raw_nozzles.split(";") if part.strip()]
    else:
        raw_nozzles = _as_list(raw_nozzles)
    nozzles = [float(v) for v in raw_nozzles]
    if physical == [0]:
        heads = ["single"]
        is_dual_head = False
        default_head = "single"
    elif physical == [1, 0] or len(physical) == 2:
        heads = ["left", "right"]
        is_dual_head = True
        default_head = None
    else:
        heads = []
        is_dual_head = False
        default_head = None
    return {
        "name": str(preset.get("name") or name or ""),
        "printer_model": str(preset.get("printer_model") or ""),
        "printer_variant": str(preset.get("printer_variant") or ""),
        "setting_id": str(preset.get("setting_id") or ""),
        "nozzle_diameters": nozzles,
        "physical_extruder_map": physical,
        "is_dual_head": is_dual_head,
        "heads": heads,
        "default_head": default_head,
        "default_print_profile": str(preset.get("default_print_profile") or ""),
        "default_filament_profile": [str(v) for v in _as_list(preset.get("default_filament_profile"))],
        "printable_area": [str(v) for v in _as_list(preset.get("printable_area"))],
        "printable_height": str(preset.get("printable_height") or ""),
        "bed_exclude_area": [str(v) for v in _as_list(preset.get("bed_exclude_area"))],
    }


def machine_info(system_dir, machine_name, *, cache=None):
    """Return normalized capabilities for an instantiated machine preset."""
    if cache is None:
        cache = {}
    resolved = _resolve(system_dir, "machine", machine_name, cache)
    if resolved.get("type") == "machine_model" or resolved.get("instantiation") == "false":
        raise ValueError(f"{machine_name!r} is not an instantiated machine preset")
    return machine_info_from_preset(resolved, machine_name)


def list_machines(system_dir, *, printer_model=None, cache=None):
    """List instantiated machine presets under system_dir, optionally filtered by exact printer_model."""
    if cache is None:
        cache = {}
    folder = Path(system_dir) / "machine"
    index = _load_index(folder, "machine", cache)
    results = []
    for name, data in index.items():
        if " template " in name:
            continue
        if data.get("type") == "machine_model" or data.get("instantiation") == "false":
            continue
        if data.get("type") not in (None, "machine"):
            continue
        if data.get("type") is None and data.get("instantiation") != "true":
            continue
        resolved = _resolve(system_dir, "machine", name, cache)
        if resolved.get("type") == "machine_model" or resolved.get("instantiation") == "false":
            continue
        if printer_model is not None and resolved.get("printer_model") != printer_model:
            continue
        results.append(name)
    return sorted(results)


def _compatible_presets(system_dir, kind, machine_name, cache):
    if not isinstance(machine_name, str) or not machine_name.strip():
        return []
    if cache is None:
        cache = {}
    folder = Path(system_dir) / kind
    index = _load_index(folder, kind, cache)
    matches = []
    for name, data in index.items():
        if " template " in name or data.get("instantiation") == "false":
            continue
        if data.get("type") not in (None, kind):
            continue
        resolved = _resolve(system_dir, kind, name, cache)
        if resolved.get("instantiation") == "false":
            continue
        printers = resolved.get("compatible_printers")
        if printers and machine_name in printers:
            matches.append(name)
    return sorted(matches)


def compatible_processes(system_dir, machine_name, *, cache=None):
    """List instantiated process presets compatible with machine_name."""
    return _compatible_presets(system_dir, "process", machine_name, cache)


def compatible_filaments(system_dir, machine_name, *, cache=None):
    """List instantiated filament presets compatible with machine_name."""
    return _compatible_presets(system_dir, "filament", machine_name, cache)


def filament_family(name):
    """Return the material family prefix of a Bambu filament preset name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Invalid filament preset name {name!r}")
    return name.split(" @", 1)[0].strip()


def remap_filament_preset(system_dir, name, target_machine, *, cache=None):
    """Return a filament preset compatible with target_machine for the same material family.

    If `name` is already compatible with `target_machine`, it is returned unchanged.
    Otherwise searches installed system filament presets in `system_dir` for a unique
    instantiated preset of the same material family whose `compatible_printers` includes
    `target_machine`. Raises ValueError if none or multiple match.
    """
    if cache is None:
        cache = {}
    base = _resolve(system_dir, "filament", name, cache)
    compatible = base.get("compatible_printers")
    if not compatible or target_machine in compatible:
        return name

    family = filament_family(name)
    folder = Path(system_dir) / "filament"
    families = cache.get(("filament_families", None))
    if families is None:
        index = _load_index(folder, "filament", cache)
        families = {}
        for preset, data in index.items():
            if data.get("instantiation") == "false":
                continue
            families.setdefault(filament_family(preset), []).append(preset)
        cache["filament_families", None] = families

    matches = []
    for candidate in families.get(family, ()):
        resolved = _resolve(system_dir, "filament", candidate, cache)
        if resolved.get("instantiation") == "false":
            continue
        printers = resolved.get("compatible_printers")
        if printers and target_machine in printers:
            matches.append(candidate)

    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(
            f"Preset {name!r} is incompatible with {target_machine!r}: "
            f"no compatible {family!r} system preset exists for {target_machine!r}"
        )
    raise ValueError(
        f"Preset {name!r} is incompatible with {target_machine!r}: "
        f"multiple {family!r} system presets match {target_machine!r}: {', '.join(sorted(matches))}"
    )


def preset_name(config, slot, settings_id):
    parents = config.get("inherits_group") or []
    return parents[slot] if slot < len(parents) and parents[slot] else settings_id
