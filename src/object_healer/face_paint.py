"""Whole-triangle Bambu assignments. No inference, repair, or NumPy required."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import struct

# Maquette's H2C export writes these exact 1-based filament states. A split
# selector tree is not a swatch, even if most of its leaves use the same slot.
CODES = ("4", "8", *(f"{i:X}C" for i in range(14)))
SLOT = {code: i for i, code in enumerate(CODES, 1)}
SETTINGS = "Metadata/project_settings.config"
_COLOR = re.compile(r"#[A-Fa-f0-9]{6}(?:[A-Fa-f0-9]{2})?")


def palette(values):
    if not isinstance(values, list):
        return ()
    return tuple(v.upper() if isinstance(v, str) and _COLOR.fullmatch(v) else None
                 for v in values[:16])


def project_palette(settings):
    try:
        if settings and len(settings) <= 8 * 1024**2:
            doc = json.loads(settings)
            if isinstance(doc, dict):
                return palette(doc.get("filament_colour"))
    except (ValueError, RecursionError):
        pass
    return ()


def swatch(colors, slot):
    return colors[slot - 1] if 1 <= slot <= len(colors) else None


def _face_identity(points, state):
    """Cyclic vertex order is immaterial. A reversed winding is a different face."""
    a, b, c = points
    points = min((a, b, c), (b, c, a), (c, a, b))
    return hashlib.sha256(struct.pack("<9dB", *points[0], *points[1], *points[2], state)).digest()


def _digest(identities):
    h = hashlib.sha256()
    identities.sort()
    for stamp in identities:
        h.update(stamp)
    return h.hexdigest()


def _resource(mesh, unit, colors, *, fingerprint):
    from .three_mf import CORE
    counts = Counter()
    identities = []
    single_precision = []
    nodes = mesh.element.find(f"{{{CORE}}}triangles")
    if not mesh.topology_annotations:
        # Unannotated meshes can be represented as arrays without XML children.
        counts[0] = mesh.triangle_count
    else:
        if nodes is None or len(nodes) != mesh.triangle_count:
            raise ValueError("Cannot resolve the paint on every triangle.")
        for face in nodes:
            raw = face.get("paint_color")
            counts[0 if raw is None else SLOT.get(raw, -1)] += 1
    if fingerprint:
        verts = mesh._vertices_np if mesh._vertices_np is not None else mesh.vertices
        faces = mesh._triangles_np if mesh._triangles_np is not None else mesh.triangles
        xyz = struct.Struct("<3f")
        for i, face in enumerate(faces):
            code = nodes[i].get("paint_color") if mesh.topology_annotations else None
            state = 0 if code is None else SLOT.get(code, 255)
            points = [tuple(verts[j]) for j in face]
            identities.append(_face_identity(points, state))
            # Blender uses single-precision vertex storage. Diagnose this
            # separately. It must never turn a non-match into an exact pass.
            try:
                rounded = [xyz.unpack(xyz.pack(*point)) for point in points]
            except OverflowError:
                raise ValueError("Mesh coordinates exceed the supported display range.") from None
            single_precision.append(_face_identity(rounded, state))
    slots = [{"slot": slot, "hex": swatch(colors, slot), "faces": counts[slot]}
             for slot in sorted(counts) if slot > 0]
    result = dict(resource=mesh.label, unit=unit, faces=mesh.triangle_count,
                  unpainted=counts[0], unresolved=counts[-1], slots=slots)
    if fingerprint:
        result["oriented_faces_and_slots_sha256"] = _digest(identities)
        result["float32_faces_and_slots_sha256"] = _digest(single_precision)
    return result


def inspect(path, *, fingerprint=False):
    from .three_mf import Package
    source = Path(path)
    if source.suffix.lower() != ".3mf" or not source.is_file():
        raise ValueError("Choose an editable .3mf project.")
    with source.open("rb") as stream:
        before = os.fstat(stream.fileno())
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
        stream.seek(0)
        package = Package(stream)
        after = source.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("The project changed during paint inspection. Open the saved file again.")
    colors = project_palette(package.entries.get(SETTINGS))
    resources = [_resource(m, package.models[m.model_path].unit, colors, fingerprint=fingerprint)
                 for m in sorted(package.meshes, key=lambda m: m.label)]
    unresolved = sum(r["unresolved"] for r in resources)
    painted = sum(s["faces"] for r in resources for s in r["slots"])
    missing = sorted({s["slot"] for r in resources for s in r["slots"] if not s["hex"]})
    return dict(sha256=h.hexdigest(), resources=resources, whole_faces=painted,
                unpainted=sum(r["unpainted"] for r in resources), unresolved=unresolved,
                missing_swatches=missing, complete=bool(painted and not unresolved and not missing),
                scope="Explicit triangle paint per mesh resource. Excludes default extruders, "
                      "build placement, instances, printer routing and loaded material.")


def check(source, candidate=None):
    if Path(source).name.lower().endswith(".maquette.zip"):
        from .maquette_colors import inspect as inspect_project
        return inspect_project(source, candidate)
    first = inspect(source, fingerprint=candidate is not None)
    if candidate is None:
        return first
    second = inspect(candidate, fingerprint=True)

    return compare(first, second)


def compare(first, second):
    def single(report):
        return [{k: v for k, v in r.items() if k != "oriented_faces_and_slots_sha256"}
                for r in report["resources"]]
    resolved = (first["complete"] and second["complete"]
                and all("oriented_faces_and_slots_sha256" in r and "float32_faces_and_slots_sha256" in r
                        for f in (first, second) for r in f["resources"]))
    return dict(source=first, candidate=second,
                same_painted_geometry=resolved and first["resources"] == second["resources"],
                same_at_float32=resolved and single(first) == single(second),
                scope="Exact resource IDs, coordinates, winding, explicit slots and their swatches. "
                      "The float32 comparison diagnoses rounding only. A geometry change requires review.")


def comparison_text(first, second):
    report = compare(first, second)
    if report["same_painted_geometry"]:
        return "Saved mesh faces and paint match. Placement and printer routing are separate."
    if report["same_at_float32"]:
        return "Coordinates differ. The painted faces match at Blender’s single precision. Check the fit."
    if not first["complete"] or not second["complete"]:
        return "Cannot verify all face colors. Check for split paint, missing swatches or unpainted parts."
    return "Paint or mesh resources differ. Compare both copies before slicing."
