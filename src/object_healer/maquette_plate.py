"""Build a separate editable painted plate with the installed Maquette.

The subprocess works on a private copy. Only publish the checked folder. A
companion report from disk can describe an earlier slice, never a live printer.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from . import face_paint
from .stomata_workload import workload_lease

APP = Path("/Applications/Maquette.app")
LIMIT = 384 * 1024**2
_MACHINE = "Bambu Lab H2C 0.4 nozzle"


def _hash(source, snapshot=None):
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        total = 0
        for chunk in iter(lambda: stream.read(1024**2), b""):
            total += len(chunk)
            if total > LIMIT:
                raise ValueError("Use a saved project up to 384 MiB.")
            digest.update(chunk)
            if snapshot is not None:
                snapshot.write(chunk)
    return digest.hexdigest()


def _read_snapshot(source, target):
    if not source.name.lower().endswith(".maquette.zip"):
        raise ValueError("Select a .maquette.zip saved after Reduce Colors.")
    if not source.is_file():
        raise ValueError("Maquette project not found. Choose the saved file again.")
    with target.open("xb") as copy:
        digest = _hash(source, copy)
    try:
        with zipfile.ZipFile(target) as z:
            names = z.namelist()
            if len(names) > 256 or len(set(names)) != len(names):
                raise ValueError("Use a single saved Maquette project without duplicate entries.")
            for key, limit in (("manifest.json", 8*1024**2), ("mesh.glb", 128*1024**2),
                               ("face-colors.bin", 6_000_000)):
                if key not in names or not 0 < z.getinfo(key).file_size <= limit:
                    raise ValueError("Reduce Colors in Maquette and save a new project with face assignments.")
    except zipfile.BadZipFile as exc:
        raise ValueError("This is not a readable Maquette project.") from exc
    return digest


def receipt(plate, facts):
    """Only display measurements if the named project and every used swatch agree."""
    file = plate.with_name("report.json")
    if (plate.name != "Painted.3mf" or not file.is_file() or file.is_symlink()
            or file.stat().st_size > 256*1024):
        raise ValueError("No Maquette slice report for this file.")
    with file.open("rb") as stream:
        info = json.loads(stream.read(256*1024+1))
    if not isinstance(info, dict) or info.get("output_sha256") != facts["sha256"]:
        raise ValueError("The Maquette report belongs to a different saved plate.")
    resources = facts["resources"]
    if (len(resources) != 1 or resources[0]["unit"] != "millimeter"
            or not facts["complete"] or facts["unpainted"]
            or info.get("checked_faces") != facts["whole_faces"]):
        raise ValueError("The saved face count, units or paint coverage do not match the report.")
    slots = resources[0]["slots"]
    if (not 2 <= len(slots) <= 16 or [s["slot"] for s in slots] != list(range(1, len(slots)+1))
            or info.get("palette") != [s["hex"] for s in slots]):
        raise ValueError("The saved filament colors do not match the Maquette report.")
    if (info.get("machine") != _MACHINE or info.get("sent") is not False
            or info.get("live_device_verified") is not False
            or info.get("material") != "Bambu PLA Basic @BBL H2C"
            or info.get("plate") != "Textured PEI Plate"
            or info.get("editable") is not True or type(info.get("reverting_settings")) is not int
            or info.get("reverting_settings") != 0
            or any(info.get(k) is not True for k in ("startup_checked", "native_md5_matches", "gui_parity_passed"))):
        raise ValueError("The report does not confirm an editable H2C project and a checked slice.")
    tools = info.get("used_nozzles")
    if (not isinstance(tools, list) or not all(isinstance(tool, dict)
            and tool.get("nozzle_mm") == 0.4 and tool.get("head") in ("left", "right") for tool in tools)
            or {tool["head"] for tool in tools} != {"left", "right"}):
        raise ValueError("The report does not confirm both 0.4 mm nozzles.")
    warnings = info.get("native_warnings")
    if not isinstance(warnings, list) or any(not isinstance(w, str) for w in warnings):
        raise ValueError("Missing Bambu Studio warning list.")
    for key in ("weight_grams", "prediction_seconds"):
        value = info.get(key)
        if type(value) not in (int, float) or not 0 < value < 1.e9 or not math.isfinite(value):
            raise ValueError("Incomplete time or weight in the Maquette report.")
    return {key: info[key] for key in ("machine", "weight_grams", "prediction_seconds", "checked_faces",
                                       "palette", "used_nozzles", "material", "plate", "native_warnings")}


def _run(work, project, output):
    launcher = APP / "Contents/Resources/maquette"
    if sys.platform != "darwin" or not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise ValueError("Install Maquette with the painted-h2c command in Applications.")
    env = {"HOME": str(Path.home()), "TMPDIR": str(work), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
    verification = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", APP],
                                  cwd=work, env=env, capture_output=True, timeout=60)
    if verification.returncode:
        raise ValueError("Maquette failed signature verification. Check the installed app.")
    with workload_lease("painted-h2c", est_ram_gb=6) as lease, (work/"process.log").open("w+b") as log:
        if (lease.response or {}).get("admitted") is False:
            raise ValueError("Stomata declined the H2C slice. Retry when resources are available.")
        result = subprocess.run([launcher, "painted-h2c", project, "--out", output],
                                cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=660)
        if result.returncode:
            log.seek(max(0, log.tell()-850))
            raise ValueError("Maquette could not build the plate. " + log.read().decode("utf-8", "replace").strip())


def _publish(stage, dest):
    # The provider only runs on macOS. Do not replace a folder that appeared
    # while Studio was slicing, including a newly created empty directory.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    if rename(os.fsencode(stage), os.fsencode(dest), 0x00000004):  # RENAME_EXCL
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dest))


def prepare(project, output, *, expected=None):
    project = Path(project).expanduser().absolute()
    dest = Path(output).expanduser().absolute()
    if dest.exists() or dest.is_symlink() or not dest.parent.is_dir():
        raise ValueError("Choose a new folder inside an existing directory.")
    with tempfile.TemporaryDirectory(prefix=".fettle-paint-", dir=dest.parent) as folder:
        work = Path(folder)
        source = work / "input.maquette.zip"
        stage = work / "plate"
        original = _read_snapshot(project, source)
        if expected is not None and original != expected:
            raise ValueError("The reviewed project changed. Open the project again before building.")
        _run(work, source, stage)
        plate = stage / "Painted.3mf"
        if (stage.is_symlink() or not stage.is_dir() or
                {f.name for f in stage.iterdir()} != {"Painted.3mf", "report.json"} or
                any(f.is_symlink() or not f.is_file() for f in stage.iterdir())):
            raise ValueError("Unexpected Maquette output. No plate published.")
        facts = face_paint.inspect(plate)
        evidence = receipt(plate, facts)
        proof = dict(project_sha256=original, plate_sha256=facts["sha256"], paint=facts,
                     slice=evidence, sent=False, live_device_verified=False)
        if expected is not None:
            from .maquette_colors import inspect
            check = inspect(source, plate, expected=expected)
            if not check["same_painted_geometry"] or check["candidate"]["sha256"] != facts["sha256"]:
                raise ValueError("Saved plate differs from the reviewed project. No plate published.")
            proof["review"] = check
        if _hash(project) != original:
            raise ValueError("The source changed during preparation. Save the project again.")
        (stage / "Fettle.json").write_text(json.dumps(proof, indent=2, allow_nan=False)+"\n")
        _publish(stage, dest)
    return dict(plate=str(dest / plate.name), **proof)
