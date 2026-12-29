"""Find Blender and run the repair pass (heal.py) in it, one Blender process per file."""
import hashlib
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from importlib import resources

from . import gltf, manifold_repair, stomata_workload, three_mf
from .stomata_workload import clean_subprocess_env, workload_lease

_MANIFOLD_FALLBACK_TRIGGERS = (
    "repair validation failed:",
    "cannot separate a pinched vertex",
    "shells touch at a vertex",
    "non-manifold",
    "open edges",
    "self-intersections",
)


def _should_try_manifold_fallback(reason):
    lower = (reason or "").lower()
    return any(trigger in lower for trigger in _MANIFOLD_FALLBACK_TRIGGERS)

# Exactly the formats heal.py imports and exports. Never .blend: a Blender file can carry
# Python (drivers, registered text blocks) that runs if auto-run is ever on.
SUPPORTED = (".obj", ".stl", ".3mf", ".ply", ".glb", ".gltf")
MAC_APP_PATHS = (
    "/Applications/Blender.app/Contents/MacOS/Blender",
    "~/Applications/Blender.app/Contents/MacOS/Blender",
)
RESULT_PREFIX = "OBJECT_HEALER_RESULT "
DEFAULT_TIMEOUT = 300

NOT_FOUND = (
    "Blender was not found. Install Blender 4.0 or later from https://www.blender.org/download/ "
    "or set BLENDER to its executable (on a Mac, /Applications/Blender.app/Contents/MacOS/Blender)."
)


class BlenderNotFound(RuntimeError):
    pass


def _executable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_blender(env=None, which=shutil.which, app_paths=MAC_APP_PATHS):
    """$BLENDER, then the usual Blender.app locations, then `blender` on PATH."""
    env = os.environ if env is None else env
    configured = env.get("BLENDER")
    if configured:
        path = os.path.expanduser(configured)
        if _executable(path):
            return path
        raise BlenderNotFound(f"BLENDER is set to {configured!r}, which is not an executable file.")
    for path in app_paths:
        path = os.path.expanduser(path)
        if _executable(path):
            return path
    found = which("blender")
    if found:
        return found
    raise BlenderNotFound(NOT_FOUND)


def heal_script():
    return str(resources.files("object_healer") / "heal.py")


def default_output(path):
    stem, ext = os.path.splitext(path)
    candidate = stem + "_healed" + ext
    index = 2
    while os.path.lexists(candidate):
        candidate = stem + f"_healed_{index}" + ext
        index += 1
    return candidate


@dataclass
class HealResult:
    ok: bool
    input: str
    output: str | None = None
    vertices: int | None = None
    faces: int | None = None
    reason: str | None = None
    floaters_removed: int | None = None
    validation: dict | None = None
    notes: list[str] | None = None


def check_paths(src, dst):
    """Return a reason the pair can't be healed, or None."""
    if not os.path.isfile(src):
        return "no such file"
    if any(os.path.splitext(p)[1].lower() in (".blend", ".blend1") for p in (src, dst)):
        return "Blender files (.blend) are refused: they can carry embedded Python"
    for path, what in ((src, "input"), (dst, "output")):
        ext = os.path.splitext(path)[1].lower()
        if ext not in SUPPORTED:
            return f"unsupported {what} format {ext or '(none)'}; use one of {', '.join(SUPPORTED)}"
    if os.path.realpath(src) == os.path.realpath(dst):
        return "the output would overwrite the input"
    if os.path.lexists(dst):
        return "the output already exists; choose a new output name"
    if (os.path.splitext(src)[1].lower() == ".3mf") != (os.path.splitext(dst)[1].lower() == ".3mf"):
        return "3MF healing preserves the project package; use a .3mf input and output"
    if not os.path.isdir(os.path.dirname(dst)):
        return f"the output folder {os.path.dirname(dst)} does not exist"
    return None


def run_blender(src, dst, blender, timeout=DEFAULT_TIMEOUT, run=subprocess.run, *, cwd):
    """Run heal.py in Blender with factory settings (no user add-ons or startup scripts) and
    auto-run of embedded Python off, from cwd, a folder object-healer created."""
    cmd = [blender, "--background", "--factory-startup", "--disable-autoexec",
           "--python-exit-code", "1", "--python", heal_script(), "--", src, "--output", dst]
    before = _output_state(dst)
    try:
        with workload_lease(app="fettle", job="blender-mesh", est_ram_gb=2.5):
            proc = run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                       env=clean_subprocess_env())
    except subprocess.TimeoutExpired:
        return HealResult(False, src, reason=f"Blender took longer than {timeout:g} s")
    except OSError as e:
        return HealResult(False, src, reason=f"could not start Blender: {e}")
    result = None
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            try:
                r = json.loads(line[len(RESULT_PREFIX):])
                if not isinstance(r, dict) or r.get("input") != src:
                    raise ValueError("result does not match the input")
                if result is not None:
                    raise ValueError("multiple result records")
                result = r
            except (ValueError, TypeError) as e:
                return HealResult(False, src, reason=f"invalid Blender result: {e}")
    if result is not None:
        if result.get("status") != "ok":
            return HealResult(
                False, src,
                reason=result.get("reason") or "Blender did not heal the file",
                validation=_extract_error_validation(result),
            )
        if proc.returncode != 0:
            return HealResult(False, src, reason=f"Blender exited with status {proc.returncode} after reporting success")
        if result.get("output") != dst:
            return HealResult(False, src, reason="Blender result does not match the requested output")
        counts = (result.get("vertices"), result.get("faces"))
        if any(type(n) is not int or n <= 0 for n in counts):
            return HealResult(False, src, reason="Blender reported an empty or invalid mesh")
        after = _output_state(dst)
        if after is None or after[2] <= 0:
            return HealResult(False, src, reason="Blender did not produce a nonempty regular output file")
        if after == before:
            return HealResult(False, src, reason="Blender left the existing output unchanged")
        validation = result.get("validation")
        if not _validated(validation):
            return HealResult(False, src, reason="Blender did not certify the saved mesh geometry")
        return HealResult(True, src, dst, *counts, validation=validation, notes=result.get("notes"))
    tail = [l for l in proc.stderr.splitlines() if l.strip()] or \
           [l for l in proc.stdout.splitlines() if l.strip()]
    return HealResult(False, src, reason=f"Blender exited with status {proc.returncode} and no result"
                      + (f": {tail[-1].strip()}" if tail else ""))


def _output_state(path):
    """A file identity/change check: an old healed file must not establish success."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _validated(validation):
    """A success marker and nonempty bytes do not establish mesh validity."""
    return (isinstance(validation, dict)
            and validation.get("saved_and_reloaded") is True
            and validation.get("closed_manifold") is True
            and validation.get("consistent_winding") is True
            and validation.get("positive_volume") is True
            and type(validation.get("degenerate_faces")) is int
            and validation["degenerate_faces"] == 0
            and type(validation.get("duplicate_faces")) is int
            and validation["duplicate_faces"] == 0
            and type(validation.get("self_intersections")) is int
            and validation["self_intersections"] == 0)


_MAX_DEFECT_MARKERS = 32


def _sanitize_defect_markers(raw, *, resource=None, limit=_MAX_DEFECT_MARKERS):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if len(out) >= limit:
            break
        if not isinstance(item, dict):
            continue
        try:
            x = float(item["x"])
            y = float(item["y"])
            z = float(item["z"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        marker = {"x": x, "y": y, "z": z, "kind": str(item.get("kind") or "defect")}
        res_name = resource if resource is not None else item.get("resource")
        if isinstance(res_name, str) and res_name:
            marker["resource"] = res_name
        out.append(marker)
    return out


def _merge_marker_buckets(buckets, limit=_MAX_DEFECT_MARKERS):
    active = [list(b) for b in buckets if b]
    if not active:
        return []
    merged = []
    pos = 0
    while active and len(merged) < limit:
        next_active = []
        for bucket in active:
            if pos < len(bucket) and len(merged) < limit:
                merged.append(bucket[pos])
            if pos + 1 < len(bucket):
                next_active.append(bucket)
        active = next_active
        pos += 1
    return merged


def _extract_error_validation(result, *, resource=None):
    val = result.get("validation") if isinstance(result, dict) else None
    if not isinstance(val, dict):
        return None
    markers = _sanitize_defect_markers(val.get("defect_markers"), resource=resource)
    init_markers = _sanitize_defect_markers(val.get("initial_defect_markers"), resource=resource)
    rem_markers = _sanitize_defect_markers(val.get("remaining_defect_markers"), resource=resource)
    fixed_markers = _sanitize_defect_markers(val.get("fixed_defect_markers"), resource=resource)
    if not (markers or init_markers or rem_markers or fixed_markers):
        return None
    return {
        "defect_markers": markers or rem_markers or init_markers,
        "initial_defect_markers": init_markers or markers,
        "remaining_defect_markers": rem_markers or markers,
        "fixed_defect_markers": fixed_markers,
    }


def _aggregate_resource_markers(resource_reports, key):
    tag_resource = len(resource_reports) > 1
    buckets = []
    for report in resource_reports:
        res_label = report.get("resource") if tag_resource else None
        cleaned = _sanitize_defect_markers(report.get(key), resource=res_label)
        if cleaned:
            buckets.append(cleaned)
    return _merge_marker_buckets(buckets, limit=_MAX_DEFECT_MARKERS)


_BIN_MAGIC = b"FMB1"


def _run_blender_mesh_bin(payload, label, blender, timeout, run, *, cwd):
    """Fast binary IPC path for large unpainted meshes (avoids 50MB+ JSON parsing)."""
    import numpy as np
    src = os.path.join(cwd, "resource.fmb")
    dst = os.path.join(cwd, "resource-healed.fmb")
    v_arr = payload.get("_vertices_np")
    f_arr = payload.get("_triangles_np")
    if v_arr is None:
        v_arr = np.asarray(payload["vertices"], dtype="<f8")
    else:
        v_arr = np.ascontiguousarray(v_arr, dtype="<f8")
    if f_arr is None:
        f_arr = np.asarray(payload["triangles"], dtype="<u4")
    else:
        f_arr = np.ascontiguousarray(f_arr, dtype="<u4")
    with open(src, "wb") as stream:
        stream.write(_BIN_MAGIC + struct.pack("<II", v_arr.shape[0], f_arr.shape[0]))
        stream.write(v_arr.tobytes())
        stream.write(f_arr.tobytes())
    if os.path.exists(dst):
        os.unlink(dst)
    cmd = [blender, "--background", "--factory-startup", "--disable-autoexec",
           "--python-exit-code", "1", "--python", heal_script(), "--",
           "--mesh-bin", src, "--mesh-bin-output", dst]
    try:
        with workload_lease(app="fettle", job="blender-mesh", est_ram_gb=2.5):
            proc = run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                       env=clean_subprocess_env())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label}: Blender took longer than {timeout:g} s") from None
    records = []
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            try:
                records.append(json.loads(line[len(RESULT_PREFIX):]))
            except ValueError:
                raise RuntimeError(f"{label}: invalid Blender result") from None
    if len(records) != 1 or not isinstance(records[0], dict):
        raise RuntimeError(f"{label}: Blender exited with status {proc.returncode} without one valid result")
    result = records[0]
    if result.get("status") != "ok" or proc.returncode != 0:
        err = RuntimeError(f"{label}: {result.get('reason') or 'Blender repair failed'}")
        err_val = _extract_error_validation(result, resource=label)
        if err_val:
            err._validation = err_val
            err._defect_markers = err_val["defect_markers"]
        raise err
    if (result.get("input") != src or result.get("output") != dst
            or not _validated(result.get("validation"))):
        raise RuntimeError(f"{label}: Blender did not certify the saved mesh geometry")
    with open(dst, "rb") as stream:
        raw = stream.read()
    if len(raw) < 12 or raw[:4] != _BIN_MAGIC:
        raise RuntimeError(f"{label}: invalid binary mesh returned by Blender")
    n_v, n_f = struct.unpack_from("<II", raw, 4)
    v_bytes = n_v * 3 * 8
    f_bytes = n_f * 3 * 4
    if len(raw) != 12 + v_bytes + f_bytes:
        raise RuntimeError(f"{label}: truncated binary mesh returned by Blender")
    out_v = np.frombuffer(raw, dtype="<f8", count=n_v * 3, offset=12).reshape(n_v, 3).copy()
    out_f = np.frombuffer(raw, dtype="<u4", count=n_f * 3, offset=12 + v_bytes).reshape(n_f, 3).copy()
    return {
        "_vertices_np": out_v,
        "_triangles_np": out_f,
        "validation": result["validation"],
        "notes": result.get("notes") or [],
    }


def run_blender_mesh_json(payload, label, blender, timeout, run, *, cwd):
    """Use the same validated repair engine for one mesh resource in a 3MF package."""
    if payload.get("_prefer_binary") and run is subprocess.run:
        try:
            import numpy  # noqa: F401
        except ImportError:
            pass
        else:
            return _run_blender_mesh_bin(payload, label, blender, timeout, run, cwd=cwd)
    src = os.path.join(cwd, "resource.json")
    dst = os.path.join(cwd, "resource-healed.json")
    provenance_path = os.path.join(cwd, "resource-provenance.json")
    with open(src, "w") as stream:
        json.dump(payload, stream, allow_nan=False)
    if os.path.exists(dst):
        os.unlink(dst)
    if os.path.exists(provenance_path):
        os.unlink(provenance_path)
    cmd = [blender, "--background", "--factory-startup", "--disable-autoexec",
           "--python-exit-code", "1", "--python", heal_script(), "--",
           "--mesh-json", src, "--mesh-json-output", dst,
           "--mesh-provenance-output", provenance_path]
    try:
        with workload_lease(app="fettle", job="blender-mesh", est_ram_gb=2.5):
            proc = run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                       env=clean_subprocess_env())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label}: Blender took longer than {timeout:g} s") from None
    records = []
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            try:
                records.append(json.loads(line[len(RESULT_PREFIX):]))
            except ValueError:
                raise RuntimeError(f"{label}: invalid Blender result") from None
    if len(records) != 1 or not isinstance(records[0], dict):
        raise RuntimeError(f"{label}: Blender exited with status {proc.returncode} without one valid result")
    result = records[0]
    if result.get("status") != "ok" or proc.returncode != 0:
        err = RuntimeError(f"{label}: {result.get('reason') or 'Blender repair failed'}")
        err_val = _extract_error_validation(result, resource=label)
        if err_val:
            err._validation = err_val
            err._defect_markers = err_val["defect_markers"]
        raise err
    if (result.get("input") != src or result.get("output") != dst
            or not _validated(result.get("validation"))):
        raise RuntimeError(f"{label}: Blender did not certify the saved mesh geometry")
    with open(dst) as stream:
        repaired = json.load(stream)
    if result.get("provenance_output") != provenance_path:
        raise RuntimeError(f"{label}: Blender did not certify triangle provenance")
    with open(provenance_path, "rb") as stream:
        provenance_bytes = stream.read()
    if hashlib.sha256(provenance_bytes).hexdigest() != result.get("provenance_sha256"):
        raise RuntimeError(f"{label}: Blender triangle provenance differs from its result")
    provenance = json.loads(provenance_bytes)
    with open(src, "rb") as stream:
        source_sha = hashlib.sha256(stream.read()).hexdigest()
    if not isinstance(provenance, dict) or provenance.get("source_sha256") != source_sha:
        raise RuntimeError(f"{label}: triangle provenance does not match its source geometry")
    repaired["_triangle_provenance"] = provenance
    repaired["validation"] = result["validation"]
    repaired["notes"] = result.get("notes") or []
    return repaired


def strip_in_subprocess(src, dst, timeout=DEFAULT_TIMEOUT, run=subprocess.run, *, cwd):
    """Run floaters.strip_floaters in its own Python (PyMeshLab's Qt 5 must stay out of the
    window's process); return the number of pieces removed or raise RuntimeError.

    -I keeps the working directory, PYTHONPATH and user site-packages off sys.path, so a
    planted object_healer/ folder can't stand in for the installed package; cwd is a folder
    object-healer created as well.
    """
    try:
        # Isolated mode ignores PYTHONDONTWRITEBYTECODE. Keep a signed app intact.
        proc = run([sys.executable, "-I", "-B", "-m", "object_healer.floaters", src, dst],
                   capture_output=True, text=True, timeout=timeout, cwd=cwd,
                   env=clean_subprocess_env())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"took longer than {timeout:g} s") from None
    for line in reversed(proc.stdout.splitlines()):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and "removed" in r:
            return r["removed"]
        if isinstance(r, dict) and "error" in r:
            raise RuntimeError(r["error"])
    tail = [l for l in proc.stderr.splitlines() if l.strip()]
    raise RuntimeError(f"exited with status {proc.returncode}" + (f": {tail[-1].strip()}" if tail else ""))


def heal_file(src, dst=None, *, blender, strip_floaters=False, timeout=DEFAULT_TIMEOUT,
              run=subprocess.run, reproject_paint=False, fix_bambu=False,
              bambu_machine=None, bambu_process=None, bambu_filament=None,
              bambu_head=None, bambu_plate=1, bambu_process_overrides=None,
              bambu_filament_overrides=None, fix_overhang_supports=True,
              bambu_system_dir=None):
    """Heal one mesh into dst (default <name>_healed.<ext> next to src)."""
    src = os.path.abspath(src)
    dst = os.path.abspath(dst or default_output(src))
    problem = check_paths(src, dst)
    if problem:
        return HealResult(False, src, reason=problem)

    with tempfile.TemporaryDirectory(prefix="object-healer-") as tmp:
        if os.path.splitext(src)[1].lower() == ".3mf":
            if strip_floaters:
                return HealResult(False, src, reason="floater removal is unavailable for 3MF projects; it would discard project data")
            try:
                deadline = time.monotonic() + timeout
                resource_reports, repair_notes = [], []
                outer_lease = workload_lease(app="fettle", job="blender-mesh", est_ram_gb=2.5)
                if isinstance(outer_lease, stomata_workload.WorkloadLease):
                    # Overlap initial ZIP read with Stomata HTTP admission; wait_acquired()
                    # always blocks before Blender launches, and release runs cleanly in background.
                    outer_lease.async_release = True
                    outer_lease.acquire_async()
                lease_entered = False

                def _ensure_lease():
                    nonlocal lease_entered
                    if not lease_entered:
                        outer_lease.__enter__()
                        lease_entered = True

                def repair_resource(payload, label):
                    _ensure_lease()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f"3MF healing took longer than {timeout:g} s")
                    try:
                        repaired = run_blender_mesh_json(payload, label, blender, remaining, run, cwd=tmp)
                    except RuntimeError as blender_err:
                        if not _should_try_manifold_fallback(str(blender_err)):
                            raise
                        fb_payload = payload
                        if "vertices" not in fb_payload and "_vertices_np" in fb_payload:
                            fb_payload = {
                                "vertices": fb_payload["_vertices_np"].tolist(),
                                "triangles": fb_payload["_triangles_np"].tolist(),
                            }
                        try:
                            fallback = manifold_repair.repair_mesh_payload(fb_payload, label=label)
                        except manifold_repair.ManifoldRepairError as fb_err:
                            new_err = RuntimeError(f"{blender_err} (2.5D manifold fallback: {fb_err})")
                            if hasattr(blender_err, "_validation"):
                                new_err._validation = blender_err._validation
                            if hasattr(blender_err, "_defect_markers"):
                                new_err._defect_markers = blender_err._defect_markers
                            raise new_err from None
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RuntimeError(f"3MF healing took longer than {timeout:g} s")
                        validated = run_blender_mesh_json(
                            {"vertices": fallback["vertices"], "triangles": fallback["triangles"]},
                            label, blender, remaining, run, cwd=tmp,
                        )
                        validated.pop("_triangle_provenance", None)
                        prior_markers = getattr(blender_err, "_defect_markers", None)
                        if prior_markers and isinstance(validated.get("validation"), dict):
                            val_d = validated["validation"]
                            if not val_d.get("fixed_defect_markers"):
                                fixed_fb = [
                                    {
                                        "x": m["x"], "y": m["y"], "z": m["z"],
                                        "kind": m["kind"] if str(m["kind"]).startswith("fixed_") else f"fixed_{m['kind']}",
                                    }
                                    for m in _sanitize_defect_markers(prior_markers)
                                ]
                                val_d["initial_defect_markers"] = _sanitize_defect_markers(prior_markers)
                                val_d["fixed_defect_markers"] = fixed_fb
                                val_d["remaining_defect_markers"] = _sanitize_defect_markers(val_d.get("remaining_defect_markers"))
                                val_d["defect_markers"] = _merge_marker_buckets(
                                    [val_d["remaining_defect_markers"], fixed_fb],
                                    limit=_MAX_DEFECT_MARKERS,
                                )
                        validated["notes"] = list(fallback.get("notes") or []) + list(validated.get("notes") or [])
                        repaired = validated
                    resource_reports.append({"resource": label, **repaired["validation"]})
                    for note in repaired["notes"]:
                        if note not in repair_notes:
                            repair_notes.append(note)
                    return repaired
                repair_kwargs = dict(triangle_provenance=True, discard_missing_cached_toolpaths=True)
                if reproject_paint:
                    repair_kwargs["reproject_paint"] = True
                bambu_fix_notes = []
                if fix_bambu:
                    import zipfile as _zf
                    from . import bambu_prepare as _bp
                    has_bambu_cfg = False
                    try:
                        with _zf.ZipFile(src) as _zchk:
                            has_bambu_cfg = _bp.SETTINGS in _zchk.namelist()
                    except Exception:
                        has_bambu_cfg = False
                    if has_bambu_cfg:
                        cfg_bytes, qf_meta = _bp.compute_quick_fix_config(
                            src, machine=bambu_machine, process=bambu_process,
                            filament=bambu_filament, head=bambu_head, plate=bambu_plate,
                            process_overrides=bambu_process_overrides,
                            filament_overrides=bambu_filament_overrides,
                            fix_overhang_supports=fix_overhang_supports,
                            system_dir=bambu_system_dir,
                        )
                        repair_kwargs["extra_entry_overrides"] = {_bp.SETTINGS: cfg_bytes}
                        repair_kwargs["drop_cached_gcode"] = True
                        bambu_fix_notes.append(
                            f"Bambu presets certified (0 reverts, fixed {qf_meta['source_reverts_fixed']})."
                        )
                        bambu_fix_notes.extend(qf_meta["changes"])
                try:
                    summary = three_mf.repair(src, dst, repair_resource, **repair_kwargs)
                finally:
                    if lease_entered:
                        outer_lease.__exit__(None, None, None)
                    elif isinstance(outer_lease, stomata_workload.WorkloadLease):
                        outer_lease.release(background=True)
            except (three_mf.Refused, RuntimeError, OSError, ValueError) as e:
                err_val = getattr(e, "_validation", None)
                if err_val is None and getattr(e, "_defect_markers", None):
                    markers = _sanitize_defect_markers(e._defect_markers)
                    if markers:
                        err_val = {
                            "defect_markers": markers,
                            "initial_defect_markers": markers,
                            "remaining_defect_markers": markers,
                            "fixed_defect_markers": [],
                        }
                return HealResult(False, src, reason=str(e), validation=err_val)
            combined_markers = _aggregate_resource_markers(resource_reports, "defect_markers")
            initial_markers = _aggregate_resource_markers(resource_reports, "initial_defect_markers")
            remaining_markers = _aggregate_resource_markers(resource_reports, "remaining_defect_markers")
            fixed_markers = _aggregate_resource_markers(resource_reports, "fixed_defect_markers")
            return HealResult(True, src, dst, summary.vertices, summary.faces,
                              validation={
                                  "resources": resource_reports,
                                  "defect_markers": combined_markers,
                                  "initial_defect_markers": initial_markers,
                                  "remaining_defect_markers": remaining_markers,
                                  "fixed_defect_markers": fixed_markers,
                              },
                              notes=[f"Validated {summary.mesh_count} 3MF mesh resource(s), repaired {summary.changed_meshes}; "
                                     f"{summary.preserved_entries} archive entries preserved byte-for-byte; "
                                     f"units: {', '.join(summary.units)}."] + repair_notes + bambu_fix_notes + summary.notes)
        source = src
        if os.path.splitext(src)[1].lower() in (".gltf", ".glb"):
            # Blender (and PyMeshLab) get a private copy holding only the files the model may
            # reference, so nothing outside its folder is read and nothing can be swapped in.
            try:
                source = gltf.stage(src, os.path.join(tmp, "model"))
            except gltf.Refused as e:
                return HealResult(False, src, reason=str(e))
        removed = None
        if strip_floaters:
            stripped = os.path.join(tmp, "stripped.ply")
            try:
                removed = strip_in_subprocess(source, stripped, timeout, run, cwd=tmp)
            except (RuntimeError, OSError) as e:
                return HealResult(False, src, reason=f"floater removal failed: {e}")
            source = stripped
        result = run_blender(source, dst, blender, timeout, run, cwd=tmp)
    result.input = src
    result.floaters_removed = removed
    return result
