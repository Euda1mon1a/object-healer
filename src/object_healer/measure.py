"""Exact size and triangle counts for the small set's `fettle_inspect`.

Use the full mesh without a rendering pass. The preview also measures its source vertices
before thinning. In a project this measures
one plate, keeps the span of everything on that plate apart from the size of each part, and counts
every copy. Files are untrusted, so the limits are the ones `plate_fill` uses.
"""
from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path
from typing import Any

from . import mesh_preview as mp, plate_fill as pf

UNIT_MM = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0,
           "inch": 25.4, "foot": 304.8, "meter": 1000.0}


class MeasureError(ValueError):
    """The file holds nothing that can be measured; the message is meant for the person."""


_HEAD = 1 << 16  # where a model file must have opened its <model> element


def units(archive: zipfile.ZipFile) -> set[str]:
    """The unit of every model file in an open .3mf. A big project keeps its meshes in files of
    their own, each with its own unit. One that cannot be read counts as "unknown"."""
    found = set()
    for name in archive.namelist():
        if name.lower().endswith(".model"):
            with archive.open(name) as part:
                head = re.sub(rb"<!--.*?-->", b"", part.read(_HEAD), flags=re.S)
            tag = re.search(rb"<(?:\w+:)?model\b[^>]*>", head)
            unit = re.search(rb"""\sunit\s*=\s*["']([^"']*)["']""", tag[0]) if tag else None
            name_of = unit[1].decode("ascii", "replace") if unit else "millimeter" if tag else "unknown"
            found.add(name_of if name_of in UNIT_MM else "unknown")
    return found


def _span(box, scale: float = 1.0) -> list[float]:
    return [round(max(0.0, (box[k + 3] - box[k]) * scale), 2) for k in range(3)]


def _join(a, b):
    return b if a is None else tuple(map(min, a[:3], b[:3])) + tuple(map(max, a[3:], b[3:]))


def _box(points, linear):
    """Bounding box (x0, y0, z0, x1, y1, z1) of points turned and scaled, but not moved."""
    np = pf._try_numpy()
    if np is not None:
        turned = np.asarray(points, dtype=np.float64) @ np.array(linear, dtype=np.float64).reshape(3, 3)
        return (*map(float, turned.min(axis=0)), *map(float, turned.max(axis=0)))
    turned = [[sum(p[k] * linear[3 * k + axis] for k in range(3)) for axis in range(3)] for p in points]
    return (*(min(p[a] for p in turned) for a in range(3)), *(max(p[a] for p in turned) for a in range(3)))


def mesh(path: Path) -> dict[str, Any]:
    """Size and counts of an .stl, .obj, .ply, .glb or .gltf file."""
    scene = mp.load_preview_scene(path, max_tris=sys.maxsize)  # a limit no mesh reaches: nothing is thinned
    if scene.error:
        raise MeasureError(f"Fettle could not read a mesh in {path.name}: {scene.error}")
    doc = {"vertices": scene.raw_vertices, "faces": scene.raw_faces,
           "size_mm": [round(value, 2) for value in scene.size_mm]}
    if path.suffix.lower() in (".glb", ".gltf"):
        doc["up_axis"] = "y"  # the glTF standard: the height is the second number
    return doc


class _Project:
    """The meshes of one open .3mf, each read once however many copies use it."""

    def __init__(self, archive: zipfile.ZipFile):
        self.archive, self.bytes, self.meshes, self.boxes, self.visits = archive, {}, {}, {}, 0

    def _mesh(self, path: str, block: bytes, key):
        if key not in self.meshes:
            points, triangles = mp._parse_3mf_block_fast(block, pf._try_numpy())
            self.meshes[key] = (points, len(triangles))
        return self.meshes[key]

    def object(self, path: str, objectid: str, xf, stack=()):
        """(box, vertices, faces) of an object with its components, placed by `xf`; box may be None."""
        path, objectid = path.lstrip("/"), pf.object_id(objectid)
        key = (path, objectid)
        self.visits += 1
        if self.visits > pf.MAX_COMPONENTS or key in stack or len(stack) >= pf.MAX_DEPTH:
            raise MeasureError("The .3mf nests or repeats its components too deeply to measure.")
        found = re.search(rb'<object\b[^>]*\bid="%s"[^>]*>.*?</object>' % objectid.encode(),
                          pf._read(self.archive, path, self.bytes), re.S)
        if not found:
            raise MeasureError(f"object {objectid} is missing from {path}")
        components = re.findall(rb"<component\b[^>]*>", found.group(0))
        if components:
            box, vertices, faces = None, 0, 0
            for tag in components:
                given = dict(pf.ATTR.findall(tag.decode("utf-8", "replace")))
                part, v, f = self.object(given.get("p:path", "/" + path), given.get("objectid", ""),
                                         pf.compose(_transform(given), xf), (*stack, key))
                box = _join(box, part) if part else box
                vertices, faces = vertices + v, faces + f
            return box, vertices, faces
        points, faces = self._mesh(path, found.group(0), key)
        if not len(points) or not faces:
            return None, 0, 0
        turned = (key, tuple(xf[:9]))
        if turned not in self.boxes:  # copies differ only in where they stand
            self.boxes[turned] = _box(points, xf[:9])
        box = self.boxes[turned]
        return tuple(box[k] + xf[9 + k % 3] for k in range(6)), len(points), faces


def _transform(attributes) -> list[float]:
    values = [float(v) for v in attributes.get("transform", pf.fmt(pf.IDENT)).split()]
    if len(values) != 12:
        raise MeasureError("A transform in the .3mf is malformed.")
    return values


def _on_plate(items, instances):
    """The build items on a plate, given its (object id, instance number) pairs."""
    seen: dict[str, int] = {}
    for item in items:
        objectid = item.get("objectid", "")
        number = seen.get(objectid, 0)
        seen[objectid] = number + 1
        if (objectid, number) in instances or (objectid, None) in instances:
            yield item


def project(path: Path, plate: int, limit: int) -> dict[str, Any]:
    """Size and counts of what stands on one plate of a .3mf. Refuses a plate that is not there."""
    with zipfile.ZipFile(path) as archive:
        if pf.MODEL not in archive.namelist():
            raise MeasureError(f"Fettle could not read a mesh in {path.name}: it has no 3D model.")
        reader = _Project(archive)
        model = pf._read(archive, pf.MODEL, reader.bytes).decode("utf-8", "replace")
        settings = (pf._read(archive, pf.MSET, reader.bytes).decode("utf-8", "replace")
                    if pf.MSET in archive.namelist() else "")
        _, names, plates, instances = mp._parse_model_settings(settings)
        ids = [entry["id"] for entry in plates] or [1]
        if plate not in ids:
            raise MeasureError(f"{path.name} has no plate {plate}. Use one of: {', '.join(map(str, ids[:40]))}.")
        build = re.search(r"<build\b.*?</build>", model, re.S)
        items = [dict(pf.ATTR.findall(tag)) for tag in
                 re.findall(r"<item\b[^>]*>", build.group(0) if build else "")]
        if plates:
            items = list(_on_plate(items, set(instances[plate])))
        found = units(archive)
        if "unknown" in found:
            raise MeasureError(f"{path.name} is measured in an unknown unit.")
        if len(found) > 1:
            raise MeasureError(f"{path.name} mixes units ({', '.join(sorted(found))}), so Fettle cannot measure it.")
        scale = UNIT_MM[found.pop()]
        span, parts, vertices, faces, sizes = None, 0, 0, 0, {}
        for item in items:
            objectid = item.get("objectid", "")
            box, v, f = reader.object(pf.MODEL, objectid, _transform(item))
            if box is None:
                continue
            span, parts, vertices, faces = _join(span, box), parts + 1, vertices + v, faces + f
            size = (names.get(objectid, ""), tuple(_span(box, scale)))
            sizes[size] = sizes.get(size, 0) + 1
    if span is None:
        where = f"on plate {plate} of {path.name}" if len(ids) > 1 else f"in {path.name}"
        raise MeasureError(f"Fettle could not read a mesh {where}. Plates: {', '.join(map(str, ids[:40]))}.")
    return {
        "plate": plate, "plates_total": len(ids), "parts": parts,
        "part_sizes": [{"name": name[:80], "size_mm": list(size), "copies": copies}
                       for (name, size), copies in list(sizes.items())[:limit]],
        "part_sizes_total": len(sizes),
        "all_parts_span_mm": _span(span, scale), "vertices": vertices, "faces": faces,
    }
