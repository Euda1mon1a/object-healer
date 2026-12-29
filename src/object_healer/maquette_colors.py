"""Inspect checked Maquette paint without running a slicer or contacting a printer."""
from __future__ import annotations

from contextlib import ExitStack
import math
from pathlib import Path
import subprocess
import tempfile
import zipfile

from . import face_paint, maquette_plate as plate
from . import maquette_runtime


def is_project(source):
    return Path(source).name.lower().endswith(".maquette.zip")


def _small(work):
    # A checked assignment is exactly one byte per output face. These sizes
    # only select the first budget. Maquette enforces it against actual memory.
    with zipfile.ZipFile(work/"input.maquette.zip") as source:
        if (source.getinfo("face-colors.bin").file_size > 180_000
                or source.getinfo("mesh.glb").file_size > 16*1024**2):
            return False
    candidate = work/"copy.3mf"
    if candidate.is_file():
        with zipfile.ZipFile(candidate) as project:
            if sum(m.file_size for m in project.infolist()) > 24*1024**2:
                return False
    return True


def _scan(work, stack):
    return maquette_runtime.read("paint", work, stack, small=_small(work))


def _result(facts, digest):
    rows, count = facts["slots"], facts["triangles"]
    colors = face_paint.palette([row["hex"] for row in rows])
    if (facts["sha256"] != digest or not 1 <= len(rows) <= 16 or not all(colors) or
            not 1 <= count <= 6_000_000 or not 3 <= facts["vertices"] <= count*3 or
            sum(row["faces"] for row in rows) != count or
            any(row["slot"] != slot or not 1 <= row["patches"] <= row["faces"]
                or not 0 < row["smallest_patch_mm2"] <= row["area_mm2"] < math.inf
                for slot, row in enumerate(rows, 1)) or
            not math.isclose(sum(row["surface_percent"] for row in rows), 100, abs_tol=1e-6) or
            len(facts["size_mm"]) != 3 or not all(0 < v < math.inf for v in facts["size_mm"])):
        raise ValueError("The restored shape and color table do not agree.")
    resource = dict(resource="Maquette print mesh", unit="millimeter", faces=count,
                    unpainted=0, unresolved=0, slots=rows)
    return dict(sha256=digest, kind="maquette", complete=True, whole_faces=count,
                unpainted=0, unresolved=0, missing_swatches=[], resources=[resource],
                vertices=facts["vertices"], size_mm=facts["size_mm"], detail_mm=facts["detail_mm"],
                reader_memory=facts["usage"],
                maquette_revision=facts["maquette_revision"], can_build=1 < len(rows) == len(set(colors)),
                scope="Saved face assignments restored on the full Maquette print mesh. Patches "
                      "share edges. Surface area is not a prediction of printed color or material use.")


def _scene(work, source, facts):
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError("Use Fettle.app with NumPy to preview project paint.") from exc
    from collections import Counter
    from .mesh_preview import PreviewPart, PreviewScene, _cluster_preview
    v, f = facts["vertices"], facts["whole_faces"]
    colors = tuple(row["hex"] for row in facts["resources"][0]["slots"])
    arrays = []
    for key, dtype, n in (("positions", "<f4", v*3), ("triangles", "<i4", f*3), ("slots", "u1", f)):
        raw = work/(key+".bin")
        if raw.stat().st_size != n*np.dtype(dtype).itemsize:
            raise ValueError("Incomplete paint preview. Check the saved project.")
        arrays.append(np.fromfile(raw, dtype=dtype, count=n))
    points, faces, slots = arrays[0].reshape(-1, 3), arrays[1].reshape(-1, 3), arrays[2]
    counts = Counter({row["slot"]: row["faces"] for row in facts["resources"][0]["slots"]})
    if (not np.isfinite(points).all() or faces.min() < 0 or faces.max() >= v
            or list(np.bincount(slots)) != [0, *counts.values()] or
            not np.allclose(np.ptp(points, axis=0), facts["size_mm"], rtol=0, atol=.0001)):
        raise ValueError("The preview geometry or slots do not match the saved colors.")
    lo, hi = points.min(0), points.max(0)
    bounds = tuple(float(x) for x in np.stack((lo,hi), axis=1).ravel())
    xyz, tris, selected = _cluster_preview(points, faces, 4200)
    shown = slots if selected is None else slots[selected]
    part = PreviewPart(xyz, tris, bounds, name="Restored paint", paint_slots=shown.tobytes())
    original = PreviewPart(points, faces, bounds, paint_slots=slots.tobytes()) if selected is not None else None
    return PreviewScene(source, parts=[part], raw_vertices=v, raw_faces=f, bounds=bounds, raw_bounds=bounds,
                        palette=colors, paint_counts=counts, paint_sampled=selected is not None,
                        paint_detail=[original] if original else None)


def _copy_plate(candidate, target):
    if candidate.suffix.lower() != ".3mf" or not candidate.is_file():
        raise ValueError("Compare with one editable Maquette H2C .3mf plate.")
    with target.open("xb") as out:
        digest = plate._hash(candidate, out)
    with zipfile.ZipFile(target) as archive:
        members = archive.infolist()
        if (len(members) > 512 or len({m.filename for m in members}) != len(members)
                or sum(m.file_size for m in members) > 768*1024**2 or
                any(m.file_size > 8*1024**2 for m in members if m.filename in
                    ("3D/3dmodel.model", face_paint.SETTINGS))):
            raise ValueError("Choose a single, complete Maquette H2C plate.")
    return digest


def inspect(source, candidate=None, *, preview=False, expected=None):
    """One private snapshot. Avoid a geometry hash join across different coordinate spaces."""
    source = Path(source).expanduser().absolute()
    other = Path(candidate).expanduser().absolute() if candidate else None
    try:
        with tempfile.TemporaryDirectory(prefix="fettle-map-") as folder, ExitStack() as stack:
            work = Path(folder)
            digest = plate._read_snapshot(source, work/"input.maquette.zip")
            if expected is not None and digest != expected:
                raise ValueError("The source project changed. Reopen it before comparing.")
            if preview:
                (work/"preview").touch()
            if other:
                second = _copy_plate(other, work/"copy.3mf")
            facts = _scan(work, stack)
            result = _result(facts, digest)
            scene = _scene(work, source, result) if preview else None
            if other:
                saved = face_paint.inspect(work/"copy.3mf")
                if second != facts["candidate_sha256"] or second != saved["sha256"] or plate._hash(other) != second:
                    raise ValueError("The saved plate changed during comparison. Check the latest copy.")
                check = facts["comparison"]
                rows = [{k: row[k] for k in ("slot","hex","faces")} for row in facts["slots"]]
                same = (check["matches"] and result["can_build"] and saved["complete"] and
                        saved["unpainted"] == 0 and len(saved["resources"]) == 1 and
                        saved["resources"][0]["unit"] == "millimeter" and saved["resources"][0]["slots"] == rows and
                        saved["whole_faces"] == result["whole_faces"])
                result = dict(source=result, candidate=saved, placement_check=check,
                              same_painted_geometry=bool(same),
                              scope="One centered Maquette H2C plate. Every vertex within 0.0001 mm, "
                                    "oriented face, slot and swatch. Excludes actual printer settings and feeds.")
            if plate._hash(source) != digest:
                raise ValueError("The saved project changed. Reopen it for review.")
            return (result, scene) if preview else result
    except (zipfile.BadZipFile, KeyError, TypeError, IndexError, RecursionError) as exc:
        raise ValueError("Incomplete Maquette project, saved plate or paint response.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Maquette did not finish the paint check in time.") from exc
