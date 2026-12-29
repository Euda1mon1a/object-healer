"""Save one measured surface without rescaling the design, centering or repairing it."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

from . import maquette_runtime as runtime
from .maquette_plate import _hash
from .maquette_static import MAX_FACES

REPOUSSE = Path("/Applications/Repousse.app")
MAX_STL = 84 + MAX_FACES * 50


def _project(source, output):
    try:
        with zipfile.ZipFile(source) as saved:
            names = saved.namelist()
            if len(names) > 256 or len(set(names)) != len(names) or "mesh.glb" not in names:
                raise ValueError("Expected a single project.")
            for key, cap in (("manifest.json", 8 * 1024**2), ("mesh.stl", MAX_STL)):
                item = saved.getinfo(key)
                if item.flag_bits & 1 or not 0 < item.file_size <= cap:
                    raise ValueError("Incomplete or locked project.")
            manifest = json.loads(saved.read("manifest.json"))
            if not isinstance(manifest, dict) or manifest.get("format") != "maquette.project.v1":
                raise ValueError("Unknown project format.")
            # The archive already contains the placed binary STL. No GLB export,
            # extraction of project paths, color reconstruction or re-tessellation.
            with saved.open("mesh.stl") as stream, output.open("xb") as out:
                for chunk in iter(lambda: stream.read(1024**2), b""):
                    out.write(chunk)
                    if out.tell() > MAX_STL:
                        raise ValueError("Oversized STL.")
            return dict(kind="placed", moving=False, has_assignments="face-colors.bin" in names,
                        transform="Saved mesh.stl in millimetres, Z up")
    except (KeyError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError("Save the Maquette project again with its placed STL up to two million faces.") from exc


def measure(surface):
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError("Use Fettle.app with NumPy to check STL dimensions.") from exc
    length = surface.stat().st_size
    if surface.is_symlink() or not 134 <= length <= MAX_STL:
        raise ValueError("Use a complete binary STL with up to two million faces.")
    with surface.open("rb") as stream:
        header = stream.read(84)
        count = struct.unpack_from("<I", header, 80)[0] if len(header) == 84 else 0
        if not 1 <= count <= MAX_FACES or length != 84+50*count:
            raise ValueError("The STL length and triangle count differ.")
        digest = hashlib.sha256(header)
        lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
        for start in range(0, count, 32768):
            n = min(32768, count-start)
            chunk = stream.read(n*50)
            if len(chunk) != n*50:
                raise ValueError("Incomplete STL body.")
            digest.update(chunk)
            data = np.ndarray((n, 4, 3), "<f4", chunk, strides=(50, 12, 4))
            if not np.isfinite(data).all():
                raise ValueError("The surface has invalid coordinates or normals.")
            points = data[:, 1:]
            lo = np.minimum(lo, points.min(axis=(0, 1)))
            hi = np.maximum(hi, points.max(axis=(0, 1)))
        if stream.read(1):
            raise ValueError("The STL changed during inspection.")
    return dict(stl_sha256=digest.hexdigest(), triangles=count, size_mm=(hi-lo).tolist(),
                bounds_mm=[lo.tolist(), hi.tolist()], units="mm", up="Z", centered=False)


def _check_pose(directory, record, frame):
    report, surface, frozen = (directory/n for n in ("report.json", "pose.stl", "pose.glb"))
    if (directory.is_symlink() or any(not p.is_file() or p.is_symlink() for p in (report, surface, frozen))
            or report.stat().st_size > 128*1024 or frozen.stat().st_size > 256*1024**2):
        raise ValueError("Repoussé did not save a complete pose.")
    data = json.loads(report.read_text(encoding="utf-8"))
    pose = data["pose"]
    fingerprint = hashlib.sha256(json.dumps(pose, sort_keys=True, allow_nan=False).encode()).hexdigest()
    measured = measure(surface)
    expected = dict(frame=frame, fps=30, source_sha256=record["source_sha256"], frozen_sha256=_hash(frozen),
                    last_frame=record["last_frame"], joints=record["joints"], triangles=record["triangles"],
                    maquette_revision=record["maquette_revision"])
    if (data["schema"] != "repousse.pose.v1" or data["frame"] != frame or data["pose_receipt"] != fingerprint
            or data["centered"] is not False or type(pose["frame"]) is not int
            or any(pose[k] != v for k, v in expected.items()) or any(data[k] != v for k, v in measured.items())
            or not 0 <= data["max_rounding_mm"] <= .001):
        raise ValueError("The pose record, chosen frame and STL do not agree.")
    return dict(pose=pose, pose_receipt=fingerprint, max_rounding_mm=data["max_rounding_mm"],
                degenerate=data["degenerate"], **measured)


def _freeze(work, record, frame):
    if type(frame) is not int or not 0 <= frame <= record["last_frame"]:
        raise ValueError(f"Choose a frame from 0 to {record['last_frame']} at 30 fps.")
    resources = REPOUSSE/"Contents/Resources"
    cli = resources/"bin/repousse"
    if (sys.platform != "darwin" or not cli.is_file() or not os.access(cli, os.X_OK)
            or not (resources/"engine/image_relief/pose_model.py").is_file()):
        raise ValueError("Install Repoussé with the pose command and Blender in Applications, "
                         "or open a frozen STL from Repoussé.")
    runtime.verify(REPOUSSE, work)
    dest = work/"frozen"
    task = subprocess.run([cli, "pose", work/"input.glb", "--frame", str(frame),
                           "--source-sha256", record["source_sha256"], "-o", dest],
                          cwd=work, env=runtime.environment(work), capture_output=True, timeout=430,
                          stdin=subprocess.DEVNULL)
    if task.returncode:
        reason = (task.stderr or task.stdout).decode(errors="replace").strip()
        raise ValueError("Repoussé could not freeze the selected frame. " + reason[-480:])
    facts = _check_pose(dest, record, frame)
    (dest/"pose.stl").rename(work/"surface.stl")
    return facts


def _read(source, work, *, frame, expected, maquette_mm):
    project = source.name.lower().endswith(".maquette.zip")
    if not source.is_file() or not (project or source.suffix.lower() == ".glb"):
        raise ValueError("Choose one saved .maquette.zip project or embedded .glb model.")
    if not project:
        if source.stat().st_size > 104*1024**2:
            raise ValueError("Use a GLB up to 104 MiB for a static set or 96 MiB for motion.")
        if not maquette_mm and (source.name.lower().endswith("-bambu.glb") or (
                source.name.lower() in ("mesh.glb", "raw_mesh.glb") and source.with_name("manifest.json").is_file())):
            raise ValueError("Choose the project archive or select Maquette millimetres, Z up (--maquette-mm).")
    elif maquette_mm or frame is not None:
        raise ValueError("A project already has a placed STL. Leave frame and GLB axes unset.")
    snapshot = work/("input.maquette.zip" if project else "input.glb")
    surface = work/"surface.stl"
    with snapshot.open("xb") as out:
        digest = _hash(source, out)
    if expected is not None and digest != expected:
        raise ValueError("The source changed. Reopen it before making a copy.")
    record = dict(schema="fettle.maquette-mesh.v1", source_sha256=digest, frame=frame,
                  scope="Geometry only. No paint, rig, repair, plate or printer operation.")
    if project:
        record.update(_project(snapshot, surface))
        record.update(measure(surface))
    else:
        if maquette_mm:
            (work/"maquette-mm").touch()
        with ExitStack() as stack:
            model = runtime.read("geometry", work, stack, small=snapshot.stat().st_size <= 16*1024**2)
        if model.pop("sha256") != digest or not 1 <= model["triangles"] <= MAX_FACES:
            raise ValueError("The inspected model differs from the source.")
        transform = "Maquette millimetres, Z up" if maquette_mm else "glTF (x,y,z) metres to (x,-z,y) millimetres"
        record.update(kind="motion" if model["moving"] else "static", transform=transform, **model)
        if model["moving"]:
            if frame is not None:
                record.update(_freeze(work, record, frame))
            else:
                record.update(needs_frame=True, hint=f"Choose --frame 0 to {model['last_frame']} at 30 fps.")
        elif frame is not None:
            raise ValueError("A static GLB needs no frame. Omit --frame.")
        else:
            actual = measure(surface)
            if (actual["stl_sha256"] != model["stl_sha256"] or actual["triangles"] != model["triangles"]
                    or not 0 <= model["max_rounding_mm"] <= .001):
                raise ValueError("The saved surface and checked model disagree.")
            record.update(actual)
    if _hash(source) != digest:
        raise ValueError("The source changed during inspection. Reopen it for review.")
    return record


def read(source, work, *, frame=None, expected=None, maquette_mm=False):
    """The caller owns a fresh private directory until the preview is saved or discarded."""
    try:
        return _read(Path(source).expanduser().absolute(), Path(work), frame=frame,
                     expected=expected, maquette_mm=maquette_mm)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Timed out while checking model geometry.") from exc
    except (KeyError, TypeError, IndexError, RecursionError, struct.error, AttributeError) as exc:
        raise ValueError("Incomplete Maquette model or Repoussé pose record.") from exc


def _destination(target):
    target = Path(target).expanduser().absolute()
    if (target.suffix.lower() != ".stl" or not target.parent.is_dir() or target.is_symlink() or target.exists()):
        raise ValueError("Choose a new .stl file in an existing folder. Existing files are kept.")
    return target


def publish(source, work, target, record):
    if record.get("needs_frame"):
        raise ValueError(record["hint"])
    target = _destination(target)
    with tempfile.TemporaryDirectory(prefix=".fettle-stl-", dir=target.parent) as folder:
        copy = Path(folder)/"saved.stl"
        with copy.open("xb") as stream:
            saved = _hash(Path(work)/"surface.stl", stream)
        if saved != record["stl_sha256"] or _hash(Path(source)) != record["source_sha256"]:
            raise ValueError("The source or preview changed. Inspect the model again before saving.")
        # The temporary file and final name share a volume. Never replace a file
        # created after the Save dialog, even if it is empty or a dangling link.
        os.link(copy, target)
    return dict(record, output=str(target))


def convert(source, output=None, **options):
    source = Path(source).expanduser().absolute()
    if output is not None:
        _destination(output)
    with tempfile.TemporaryDirectory(prefix="fettle-mesh-") as folder:
        work = Path(folder)
        record = read(source, work, **options)
        return publish(source, work, output, record) if output is not None else record
