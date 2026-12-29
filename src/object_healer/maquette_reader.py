"""Run with the same Python and signed source that the installed Maquette CLI uses.

Only read_part and verify_geometry consume the copied files. Do not load project
textures, rebuild a model, run the print worker, or import code from the project.
This file also runs outside Fettle's package in an isolated Python process.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import zipfile
from xml.etree import ElementTree as ET


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _patches(mesh, slots, palette):
    """Contiguous paint shares an edge. A meeting at one vertex is not a bridge."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    area = np.asarray(mesh.area_faces, dtype=float)
    left, right = mesh.face_adjacency.T
    same = slots[left] == slots[right]
    matrix = coo_matrix((np.ones(same.sum(), dtype="u1"), (left[same], right[same])),
                         shape=(len(slots), len(slots)))
    _, patch = connected_components(matrix, directed=False)
    patch_areas = np.bincount(patch, weights=area)
    if not np.isfinite(patch_areas).all() or not np.all(patch_areas > 0):
        raise ValueError("This part has a patch with no measurable area.")
    first = np.empty(len(patch_areas), dtype="u1")
    first[patch] = slots
    total = float(patch_areas.sum())
    rows = []
    for label, color in enumerate(palette):
        sizes = patch_areas[first == label]
        surface = float(sizes.sum())
        rows.append(dict(slot=label+1, hex=color, faces=int(np.count_nonzero(slots == label)),
                         patches=len(sizes), smallest_patch_mm2=float(sizes.min()),
                         area_mm2=surface, surface_percent=100*surface/total))
    return rows


def _compare(part, plate, labels, swatches, provider):
    """Accept only one editable part in Maquette's centered H2C layout."""
    try:
        with zipfile.ZipFile(plate) as z:
            models = [n for n in z.namelist() if n.lower().endswith(".model")]
            if sorted(models) != ["3D/3dmodel.model", "3D/Objects/object_1.model"]:
                raise ValueError("Choose a single Maquette H2C plate.")
            root = ET.fromstring(z.read("3D/3dmodel.model"))
            obj, = root.findall("./{*}resources/{*}object")
            item, = root.findall("./{*}build/{*}item")
            component, = obj.findall("./{*}components/{*}component")
            if (obj.get("id") != item.get("objectid") or item.get("printable", "1") not in ("1", "true")
                    or obj.find("./{*}mesh") is not None):
                raise ValueError("The active assembly or its printable part changed.")
            with z.open("3D/Objects/object_1.model") as stream:
                nodes = ET.iterparse(stream, events=("start",))
                _, first = next(nodes)
                if first.get("unit", "millimeter") != "millimeter":
                    raise ValueError("The part is no longer measured in millimetres.")
                _, part_node = next((e, v) for e, v in nodes if v.tag.endswith("}object"))
                if component.get("objectid") != part_node.get("id"):
                    raise ValueError("The assembly references a different part.")
        facts = provider.verify_geometry(part.mesh.vertices, part.mesh.faces, labels, plate, swatches)
        if (facts["checked_faces"] != len(labels) or facts["checked_vertices"] != len(part.mesh.vertices)
                or facts["palette"] != swatches or not 0 <= facts["max_vertex_error_mm"] <= .0001):
            raise ValueError("The placement and face check was incomplete.")
        return dict(matches=True, **facts)
    except (ValueError, KeyError, IndexError, TypeError, StopIteration, ET.ParseError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else ""
        return dict(matches=False, reason=reason or "Use a single editable Maquette H2C plate.")


def _read(folder):
    import numpy as np
    from maquette import painted_h2c as provider
    source = folder/"input.maquette.zip"
    part = provider.read_part(source, folder)
    used = part.used()
    labels = np.searchsorted(used, part.labels).astype("u1")
    swatches = [row["hex"] for row in part.summary["palette"]]
    if not 1 <= len(used) == len(swatches) <= 16 or int(labels.max()) >= len(used):
        raise ValueError("The checked palette does not describe every face.")
    result = dict(sha256=_hash(source), triangles=len(labels), vertices=len(part.mesh.vertices),
                  size_mm=part.mesh.extents.tolist(), detail_mm=part.summary["detail_mm"],
                  slots=_patches(part.mesh, labels, swatches),
                  distinct=len(set(swatches)) == len(swatches))
    plate = folder/"copy.3mf"
    if plate.is_file():
        result["comparison"] = _compare(part, plate, labels, swatches, provider)
        result["candidate_sha256"] = _hash(plate)
    if (folder/"preview").exists():
        # These files carry only checked numbers. No pickle or materials.
        np.asarray(part.mesh.vertices, dtype="<f4").tofile(folder/"positions.bin")
        np.asarray(part.mesh.faces, dtype="<i4").tofile(folder/"triangles.bin")
        (folder/"slots.bin").write_bytes((labels+1).tobytes())
    (folder/"map.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


def main():
    code, = sys.argv[1:]
    sys.path.insert(0, code)
    import maquette
    if Path(maquette.__file__).resolve().parent != Path(code)/"maquette":
        raise ValueError("The paint reader must come from the checked Maquette installation.")
    _read(Path.cwd())


if __name__ == "__main__":
    try:
        main()
    except Exception as problem:
        sys.exit(str(problem)[:680] or "Could not read saved face assignments.")
