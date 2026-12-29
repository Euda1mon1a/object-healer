"""Read one validated glTF scene under Maquette's resource guard. No rig flattening."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import struct
import sys

BATCH = 32768
MAX_FACES = 2_000_000


def _write(surface, count, batches, *, maquette_mm=False):
    import numpy as np
    record = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    header = b"Fettle | Maquette | millimetres | Z up".ljust(80, b"\0") + struct.pack("<I", count)
    error, offset, flat = 0., 0, 0
    with surface.open("wb+") as writer:
        writer.write(header)
        for points in batches:
            # Y up to Z up. All node and ancestor transforms are already in world space.
            xyz = points if maquette_mm else points[:, :, [0, 2, 1]] * [1000., -1000., 1000.]
            rows = np.zeros(len(xyz), dtype=record)
            rows["v"] = xyz
            if not np.isfinite(rows["v"]).all():
                raise ValueError("A vertex is outside the STL coordinate range.")
            error = max(error, float(np.abs(rows["v"]-xyz).max()))
            if error > .001:
                hint = ("Check the export axes. For Reveal in Finder, select Maquette millimetres, "
                        "Z up (--maquette-mm). " if not maquette_mm else "")
                raise ValueError(hint + "STL rounding would exceed 0.001 mm. Move the model closer to its origin.")
            a, b, c = rows["v"].astype(float).transpose(1, 0, 2)
            normals = np.cross(b-a, c-a)
            length = np.linalg.norm(normals, axis=1)
            valid = length > 0
            if not valid.all():
                first, second, third = xyz[~valid].transpose(1, 0, 2)
                if np.any(np.cross(second-first, third-first)):
                    raise ValueError("STL rounding would collapse a triangle.")
                # Pre-existing damage is allowed. It is why the file may need Fettle.
                flat += int((~valid).sum())
            rows["n"][valid] = normals[valid]/length[valid, None]
            writer.write(rows.tobytes())
            # Read the actual bytes back before discarding this batch of transformed coordinates.
            writer.seek(84+offset*50)
            saved = np.frombuffer(writer.read(len(rows)*50), dtype=record)
            if not np.array_equal(saved["v"], xyz.astype("<f4")):
                raise ValueError("A saved triangle differs from the source model.")
            offset += len(rows)
            writer.seek(84+offset*50)
        if offset != count or writer.read(1):
            raise ValueError("The number of STL faces changed.")
        writer.seek(0)
        if writer.read(84) != header:
            raise ValueError("Incomplete STL header.")
        writer.seek(0)
        digest = hashlib.file_digest(writer, "sha256").hexdigest()
    return dict(max_rounding_mm=error, degenerate=flat, stl_sha256=digest)


def _batches(doc, data, world):
    import numpy as np
    from maquette.rigging import _array
    for index, node in enumerate(doc["nodes"]):
        if "mesh" not in node:
            continue
        transform = world[index]
        flip = np.linalg.det(transform[:3, :3]) < 0
        for part in doc["meshes"][node["mesh"]]["primitives"]:
            position = _array(doc, data, part["attributes"]["POSITION"], "VEC3", (5126,))
            points = position @ transform[:3, :3].T + transform[:3, 3]
            if "indices" in part:
                order = _array(doc, data, part["indices"], "SCALAR", (5121, 5123, 5125))
            else:
                order = np.arange(len(points))
            faces = order.reshape(-1, 3)
            if flip:
                faces = faces[:, [0, 2, 1]]
            for start in range(0, len(faces), BATCH):
                yield points[faces[start:start+BATCH]]


def _read(work):
    from maquette.parts import read_parts
    doc, data, world, facts, digest = read_parts(work/"input.glb")
    count = facts["triangles"]
    if not 1 <= count <= MAX_FACES:
        raise ValueError("Use a model with up to two million faces for inspection.")
    moving = bool(doc.get("animations") or doc.get("skins"))
    joints = facts["joints"] + facts["rigid_joints"]
    record = dict(sha256=digest, triangles=count, meshes=len(doc["meshes"]), vertices=facts["vertices"],
                  moving=moving, joints=joints)
    maquette_mm = (work/"maquette-mm").exists()
    if moving:
        if maquette_mm:
            raise ValueError("Motion GLBs use metres and Y up. Choose the standard glTF axes.")
        last = facts["last_key_s"] or 0
        if not 0 <= last <= 3600:
            raise ValueError("Unsupported animation duration.")
        record.update(last_frame=min(599, math.floor(last*30+.001)), fps=30, last_key_s=last)
    else:
        record.update(_write(work/"surface.stl", count, _batches(doc, data, world), maquette_mm=maquette_mm))
    (work/"model.json").write_text(json.dumps(record, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    try:
        code, = sys.argv[1:]
        sys.path.insert(0, code)
        import maquette
        if Path(maquette.__file__).resolve().parent != Path(code)/"maquette":
            raise ValueError("Use the checked Maquette installation for model inspection.")
        _read(Path.cwd())
    except Exception as problem:
        sys.exit(str(problem)[:680] or "Could not read model geometry.")
