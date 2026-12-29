"""Fill plate 1 of a Bambu Studio project with N copies of its object, in a tight grid.

Copies are written as instances of one object, so they share one mesh. The bed, the
areas each nozzle reaches, excluded areas and the prime tower come from the project's
own settings. Bambu Studio's Arrange uses wide automatic spacing and spills extra copies
onto new plates; this refuses instead, and says how many fit.

The source is a saved 3mf; save in Bambu Studio first so it carries your printer and
filaments. Standard library only.
"""
from __future__ import annotations

import html
import json
import math
import re
import shutil
import subprocess
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .stomata_workload import clean_subprocess_env, workload_lease

MODEL = "3D/3dmodel.model"
MSET = "Metadata/model_settings.config"
PSET = "Metadata/project_settings.config"
IDENT = [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0, 0, 0, 0]
ATTR = re.compile(r'([\w:]+)="([^"]*)"')
EXTRA_PLATE = re.compile(
    r"^Metadata/(?:plate|plate_no_light|top|pick)_(\d+)(?:_small)?\.(?:png|json|gcode|gcode\.md5)$")


class FillError(Exception):
    """A plate fill that cannot be done; the message is meant for the person."""


def compose(a, b):
    """3mf transforms are row-vector 3x4 (9 linear, then 3 translation). Apply a, then b."""
    rows = [a[0:3], a[3:6], a[6:9], a[9:12]]
    out = []
    for r, row in enumerate(rows):
        v = [sum(row[k] * b[3 * k + c] for k in range(3)) for c in range(3)]
        if r == 3:
            v = [v[c] + b[9 + c] for c in range(3)]
        out += v
    return out


def rot_z(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [c, s, 0, -s, c, 0, 0, 0, 1.0, 0, 0, 0]


def fmt(xf):
    return " ".join("%.6g" % (0.0 if abs(v) < 1e-12 else v) for v in xf)


MAX_MEMBER = 512 << 20    # bytes of one uncompressed 3mf part
MAX_ARCHIVE = 2 << 30     # declared uncompressed bytes of the whole 3mf
MAX_POINTS = 5_000_000    # vertices across every copy of the mesh being measured
MAX_COMPONENTS = 10_000   # object visits while following components (fan-out, not just depth)
MAX_DEPTH = 16            # component nesting
_MODEL_HEAD_BYTES = 1 << 16
_KNOWN_3MF_UNITS = frozenset({"micron", "millimeter", "centimeter", "inch", "foot", "meter"})


def _check_model_units(z: zipfile.ZipFile) -> None:
    """Refuse 3MF archives whose .model files declare a non-millimeter or unknown unit."""
    found: set[str] = set()
    for name in z.namelist():
        if name.lower().endswith(".model"):
            with z.open(name) as part:
                head = re.sub(rb"<!--.*?-->", b"", part.read(_MODEL_HEAD_BYTES), flags=re.S)
            tag = re.search(rb"<(?:\w+:)?model\b[^>]*>", head)
            unit = re.search(rb"""\sunit\s*=\s*["']([^"']*)["']""", tag[0]) if tag else None
            unit_name = unit[1].decode("ascii", "replace") if unit else "millimeter" if tag else "unknown"
            found.add(unit_name if unit_name in _KNOWN_3MF_UNITS else "unknown")
    other = sorted(found - {"millimeter"})
    if other:
        raise FillError(
            f"The project is not measured in millimetres (unit: {', '.join(other)}). "
            "Save it again in Bambu Studio, which writes millimetres."
        )


def object_id(value):
    """3mf object ids are integers; anything else is refused before it reaches a regex or XML."""
    if not re.fullmatch(r"\d{1,9}", str(value)):
        raise FillError(f"Unexpected object id {value!r} in the 3mf.")
    return str(value)


def _read(z, path, cache):
    if path not in cache:
        try:
            info = z.getinfo(path)
        except KeyError:
            raise FillError(f"The 3mf has no {path}.") from None
        if info.file_size > MAX_MEMBER:
            raise FillError(f"{path} is larger than {MAX_MEMBER >> 20} MB uncompressed.")
        cache[path] = z.read(info)
    return cache[path]


_VERT_RE = re.compile(rb'<(?:\w+:)?vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/>')
_TRI_RE = re.compile(rb'<(?:\w+:)?triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"[^>]*/>')


def _try_numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


def _points(z, objectid, path, xf, cache, stack=(), budget=None):
    """Every mesh vertex of an object (following components), transformed by xf.

    Untrusted files are bounded: component cycles, deep nesting, fan-out and runaway vertex
    counts raise FillError instead of exhausting the stack, CPU or memory.
    Returns a float32 NumPy array of shape (N, 3) when NumPy is available for fast large-mesh
    loads, or a list of (x, y, z) tuples when NumPy is absent.
    """
    path, objectid = path.lstrip("/"), object_id(objectid)
    key = (path, objectid)
    budget = budget if budget is not None else {"points": 0, "visits": 0}
    budget["visits"] += 1
    if budget["visits"] > MAX_COMPONENTS:
        raise FillError(f"The 3mf expands to more than {MAX_COMPONENTS:,} components.")
    if key in stack:
        raise FillError("The 3mf's components refer to each other in a loop.")
    if len(stack) >= MAX_DEPTH:
        raise FillError("The 3mf nests components too deeply.")
    m = re.search(rb'<object\b[^>]*\bid="%s"[^>]*>.*?</object>' % objectid.encode(),
                  _read(z, path, cache), re.S)
    if not m:
        raise FillError(f"object {objectid} is missing from {path}")
    block = m.group(0)
    np = _try_numpy()
    chunks = []
    for tag in re.findall(rb"<component\b[^>]*>", block):
        at = dict(ATTR.findall(tag.decode("utf-8", "replace")))
        sub = [float(v) for v in at.get("transform", fmt(IDENT)).split()]
        if len(sub) != 12:
            raise FillError("A component transform in the 3mf is malformed.")
        sub_pts = _points(z, at.get("objectid", ""), at.get("p:path", "/" + path), compose(sub, xf),
                          cache, stack + (key,), budget)
        if len(sub_pts):
            chunks.append(sub_pts)

    if np is not None and len(block) > 65536:
        vs = block.find(b"<vertices")
        ve = block.find(b"</vertices>", vs) if vs >= 0 else -1
        if vs >= 0 and ve > vs:
            v_body = block[block.find(b">", vs) + 1:ve]
            v_buf, nv = _VERT_RE.subn(rb" \1 \2 \3 ", v_body)
            if nv > 0:
                budget["points"] += nv
                if budget["points"] > MAX_POINTS:
                    raise FillError(f"The object has more than {MAX_POINTS:,} vertices.")
                arr = np.fromstring(v_buf, dtype=np.float64, sep=" ")
                if len(arr) == nv * 3:
                    V = arr.reshape(nv, 3)
                else:
                    V = np.array(
                        [(float(a), float(b), float(c)) for a, b, c in _VERT_RE.findall(v_body)],
                        dtype=np.float64,
                    )
                R = np.array([
                    [xf[0], xf[1], xf[2]],
                    [xf[3], xf[4], xf[5]],
                    [xf[6], xf[7], xf[8]],
                ], dtype=np.float64)
                t = np.array([xf[9], xf[10], xf[11]], dtype=np.float64)
                chunks.append((V @ R + t).astype(np.float32))
                if len(chunks) == 1:
                    return chunks[0]
                return np.vstack([np.asarray(c, dtype=np.float32) for c in chunks])

    pts = []
    for x, y, zz in re.findall(rb'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"', block):
        budget["points"] += 1
        if budget["points"] > MAX_POINTS:
            raise FillError(f"The object has more than {MAX_POINTS:,} vertices.")
        x, y, zz = float(x), float(y), float(zz)
        pts.append((x * xf[0] + y * xf[3] + zz * xf[6] + xf[9],
                    x * xf[1] + y * xf[4] + zz * xf[7] + xf[10],
                    x * xf[2] + y * xf[5] + zz * xf[8] + xf[11]))
    if not chunks:
        return pts
    if np is not None and any(hasattr(c, "shape") for c in chunks):
        if pts:
            chunks.append(np.asarray(pts, dtype=np.float32))
        return np.vstack([np.asarray(c, dtype=np.float32) for c in chunks])
    out = []
    for c in chunks:
        out.extend(c)
    out.extend(pts)
    return out


def _triangles(z, objectid, path, cache):
    """Return indexed triangles for `objectid` in `path` (int32 ndarray when large+NumPy, else list)."""
    objectid, path = object_id(objectid), path.lstrip("/")
    m = re.search(rb'<object\b[^>]*\bid="%s"[^>]*>.*?</object>' % objectid.encode(),
                  _read(z, path, cache), re.S)
    if not m:
        return []
    block = m.group(0)
    np = _try_numpy()
    if np is not None and len(block) > 65536:
        ts = block.find(b"<triangles")
        te = block.find(b"</triangles>", ts) if ts >= 0 else -1
        if ts >= 0 and te > ts:
            t_body = block[block.find(b">", ts) + 1:te]
            t_buf, nt = _TRI_RE.subn(rb" \1 \2 \3 ", t_body)
            if nt > 0:
                arr = np.fromstring(t_buf, dtype=np.int32, sep=" ")
                if len(arr) == nt * 3:
                    return arr.reshape(nt, 3)
    tris = [
        (int(a), int(b), int(c))
        for a, b, c in re.findall(rb'<triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"', block)
    ]
    if tris:
        return tris
    for tag in re.findall(rb"<component\b[^>]*>", block):
        at = dict(ATTR.findall(tag.decode("utf-8", "replace")))
        sub_tris = _triangles(z, at.get("objectid", ""), at.get("p:path", "/" + path), cache)
        if len(sub_tris):
            return sub_tris
    return []


def poly_box(points):
    """'0x0' style points (a list, or one comma-joined string) -> (x0, y0, x1, y1)."""
    if isinstance(points, str):
        points = points.split(",")
    pts = [tuple(float(v) for v in p.split("x")) for p in points if p.strip()]
    if not pts:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def hits(a, b, pad):
    """Do rects (x0, y0, x1, y1) come closer than pad?"""
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


# --- the project Bambu Studio opened last ----------------------------------------------------

BAMBU_CONF = Path.home() / "Library/Application Support/BambuStudio/BambuStudio.conf"


def recent_project(conf=None):
    """The 3mf Bambu Studio opened or saved most recently, if it still exists.

    Unsaved edits are not in it. Bambu Studio's own crash backup is not used: it is rewritten
    only after an edit, so right after opening a file it still holds the previous project.
    """
    try:
        text = Path(conf or BAMBU_CONF).read_text()
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
        recent = data.get("recent_projects") or {}
        for key in sorted(recent):
            path = Path(recent[key])
            if path.suffix.lower() == ".3mf" and path.is_file():
                return path
    except (OSError, ValueError):
        pass
    return None


# --- planning and writing -------------------------------------------------------------------

@dataclass
class Layout:
    count: int
    gap: float
    part: tuple          # footprint (width, depth) in mm
    area: tuple          # usable (x0, y0, x1, y1)
    grid: tuple          # (columns, rows) of the lattice
    free: int            # lattice cells clear of the tower and excluded areas
    tower: tuple | None  # reserved prime-tower rect
    xfs: list = field(default_factory=list)  # one transform per placed copy
    core_extruder: str | None = None
    veneer_mm: float = 0.8
    printer: str = "source"
    h2c: bool = False
    ams_slots: int = 0

    @property
    def fits(self):
        return len(self.xfs) >= self.count

    def summary(self):
        w, d = self.part
        tags = []
        if self.printer == "a1":
            tags.append("A1 256x256")
        elif self.printer == "h2c":
            tags.append("H2C 330x320")
        if self.printer == "a1" and self.ams_slots > 4:
            tags.append(f"AMS Lite {self.ams_slots}/4 slots")
        if self.core_extruder:
            tags.append(f"core slot {self.core_extruder} ({self.veneer_mm:g}mm veneer)")
        tag = f" [{' · '.join(tags)}]" if tags else ""
        head = f"{w:.1f} x {d:.1f} mm part, {self.gap:g} mm gap{tag}: "
        if self.fits:
            return head + f"{self.count} placed, room for {self.free} on plate 1"
        return head + f"only {self.free} fit on one plate, not {self.count}"


def _compute_tower_rect(cfg: dict, area, mode="corner", depth=None, *, promoted: bool = False):
    """Compute reserved prime-tower rectangle `(x0, y0, x1, y1)` for `cfg` inside `area`.

    Bambu Lab A1 defaults to back-left (`x >= 15 mm`, avoiding the back-right head-wrap
    detection zone at `226..256 x 224..256`); H2C and other printers use back-right.
    """
    if str(cfg.get("enable_prime_tower", "0")) != "1" or len(cfg.get("filament_colour") or []) < 2:
        return None
    width = float(cfg.get("prime_tower_width", 35))
    depth = depth or width  # real depth is known only after slicing
    from . import assemble as asm
    is_a1 = asm.detect_printer_kind(cfg) == "a1"
    if mode == "keep":
        wx = cfg.get("wipe_tower_x")
        wy = cfg.get("wipe_tower_y")
        if isinstance(wx, list) and wx and isinstance(wy, list) and wy:
            x, y = float(wx[0]), float(wy[0])
            in_bounds = area[0] <= x and area[1] <= y and x + width <= area[2] and y + depth <= area[3]
            if not promoted or in_bounds:
                return (x, y, x + width, y + depth)
    if is_a1:
        x = max(area[0], 15.0)
        if x + width > area[2]:
            x = area[0]
        y = area[3] - depth
    else:  # back-right corner of the usable area
        x, y = area[2] - width, area[3] - depth
    return (x, y, x + width, y + depth)


def _used_extruder_slots_mset(mset: str, core_extruder: str | None = None) -> set[int]:
    """Return 1-based extruder slot indices referenced in `model_settings.config`."""
    slots: set[int] = set()
    for val in re.findall(r'<metadata\s+key="extruder"\s+value="(\d+)"', mset):
        iv = int(val)
        if iv >= 1:
            slots.add(iv)
    if core_extruder:
        try:
            iv = int(str(core_extruder))
            if iv >= 1:
                slots.add(iv)
        except ValueError:
            pass
    return slots or {1}


def read_settings(path):
    """Project settings text from a 3mf, or from a project_settings.config file."""
    path = Path(path).expanduser()
    if path.suffix.lower() == ".3mf":
        with zipfile.ZipFile(path) as z:
            return z.read(PSET).decode("utf-8")
    return path.read_text()


class Plan:
    """One source project, read once. Layouts are cheap to recompute from it."""

    def __init__(self, path, settings=None, out_dir=None, out_stem=None):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_ARCHIVE:
                raise FillError(f"The 3mf unpacks to more than {MAX_ARCHIVE >> 30} GB.")
            _check_model_units(z)
            cache = {}
            self.model = _read(z, MODEL, cache).decode("utf-8")
            self.mset = _read(z, MSET, cache).decode("utf-8")
            self.cfg = json.loads(settings if settings is not None else _read(z, PSET, cache).decode("utf-8"))
            build = re.search(r"<build\b.*?</build>", self.model, re.S)
            items = [dict(ATTR.findall(t)) for t in
                     re.findall(r"<item\b[^>]*>", build.group(0) if build else "")]
            objs = sorted({it["objectid"] for it in items})
            if len(objs) != 1:
                raise FillError(f"The project has {len(objs)} different objects; plate fill copies "
                                "one. Keep one object in Bambu Studio, save, and try again.")
            self.objectid = object_id(objs[0])
            lin = [float(v) for v in items[0].get("transform", fmt(IDENT)).split()]
            if len(lin) != 12:
                raise FillError("The build item's transform is malformed.")
            self.lin = lin[:9] + [0.0] * 3
            self.points = _points(z, self.objectid, MODEL, self.lin, cache)
            self.tris = _triangles(z, self.objectid, MODEL, cache)
        if len(self.points) == 0:
            raise FillError("The object has no mesh.")
        if "printable_area" not in self.cfg:
            raise FillError("The project settings have no printable_area.")
        m = re.search(r'<object id="%s">\s*<metadata key="name" value="([^"]*)"' % self.objectid, self.mset)
        self.name = html.unescape(m.group(1)) if m else f"object {self.objectid}"  # XML-escaped
        self.printer = self.cfg.get("printer_settings_id", "unknown printer")
        self.out_dir = Path(out_dir) if out_dir else self.path.parent
        self.out_stem = out_stem or self.path.stem
        self._boxes = {}
        self._preview_cache = None
        self._slices_cache = {}
        self._hull_cache = {}

    @property
    def bed(self) -> tuple[float, float, float, float]:
        """Full build-plate bounding box (x0, y0, x1, y1) in mm from printable_area."""
        return poly_box(self.cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])

    def _active_cfg(self, printer: str | None = None) -> dict:
        if printer is None or printer == "source":
            return self.cfg
        from . import assemble as asm
        target = asm.normalize_printer_target(printer)
        if target == "source":
            return self.cfg
        if target == "a1":
            if asm.detect_printer_kind(self.cfg) == "a1":
                return dict(self.cfg)
            return asm.a1_settings(self.cfg)
        if target == "h2c":
            if asm.detect_printer_kind(self.cfg) == "h2c":
                return dict(self.cfg)
            return asm.h2c_settings(self.cfg)
        return self.cfg

    def bed_for(self, printer: str | None = None) -> tuple[float, float, float, float]:
        """Full build-plate bounding box (x0, y0, x1, y1) in mm for target `printer`."""
        cfg = self._active_cfg(printer)
        return poly_box(cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])

    def box(self, rotate=0.0):
        """Footprint of the object turned by `rotate` degrees: (x0, x1, y0, y1, z0)."""
        key = round(rotate % 360, 6)
        if key not in self._boxes:
            c, s = math.cos(math.radians(key)), math.sin(math.radians(key))
            if hasattr(self.points, "shape"):
                xs = self.points[:, 0] * c - self.points[:, 1] * s
                ys = self.points[:, 0] * s + self.points[:, 1] * c
                self._boxes[key] = (
                    float(xs.min()), float(xs.max()),
                    float(ys.min()), float(ys.max()),
                    float(self.points[:, 2].min()),
                )
            else:
                xs = [x * c - y * s for x, y, _ in self.points]
                ys = [x * s + y * c for x, y, _ in self.points]
                self._boxes[key] = (min(xs), max(xs), min(ys), max(ys), min(p[2] for p in self.points))
        return self._boxes[key]

    def z_height(self) -> float:
        """Height (max Z - min Z) of the object in mm."""
        if hasattr(self.points, "shape"):
            return max(2.0, float(self.points[:, 2].max() - self.points[:, 2].min()))
        zs = [p[2] for p in self.points]
        return max(2.0, max(zs) - min(zs)) if zs else 12.0

    def preview_mesh(self, max_tris: int = 3200):
        """Cached coherently decimated (verts, tris) in `self.lin` space for 60 FPS preview."""
        if self._preview_cache is None:
            from . import mesh_preview as mp
            self._preview_cache = mp.decimate_preview(self.points, self.tris, max_tris=max_tris)
        return self._preview_cache

    def preview_slices_25d(self, rotate: float = 0.0, n_layers: int = 10):
        """Cached horizontal 2.5D Z-slice segments in rotated local space (z shifted so min Z = 0)."""
        key = (round(rotate % 360, 6), n_layers)
        if key not in self._slices_cache:
            from . import mesh_preview as mp
            pv, pf_tris = self.preview_mesh()
            b = self.box(rotate)
            c, s = math.cos(math.radians(key[0])), math.sin(math.radians(key[0]))
            np = _try_numpy()
            if np is not None and len(pv) > 0:
                V = np.asarray(pv, dtype=np.float32)
                Vr = np.empty_like(V)
                Vr[:, 0] = V[:, 0] * c - V[:, 1] * s
                Vr[:, 1] = V[:, 0] * s + V[:, 1] * c
                Vr[:, 2] = V[:, 2] - float(b[4])
                self._slices_cache[key] = mp.compute_25d_slices(Vr, pf_tris, n_layers=n_layers)
            else:
                self._slices_cache[key] = []
        return self._slices_cache[key]

    def preview_hull_2d(self, rotate: float = 0.0) -> list[tuple[float, float]]:
        """Cached 2D silhouette outline in rotated `self.lin` space (add `(xf[9], xf[10])` for world)."""
        key = round(rotate % 360, 6)
        if key not in self._hull_cache:
            from . import mesh_preview as mp
            pv, _ = self.preview_mesh()
            c, s = math.cos(math.radians(key)), math.sin(math.radians(key))
            np = _try_numpy()
            if np is not None and len(pv) > 0:
                V = np.asarray(pv, dtype=np.float32)
                Vr = np.empty((len(V), 3), dtype=np.float32)
                Vr[:, 0] = V[:, 0] * c - V[:, 1] * s
                Vr[:, 1] = V[:, 0] * s + V[:, 1] * c
                Vr[:, 2] = 0.0
                self._hull_cache[key] = mp.compute_2d_outline(Vr)
            else:
                rot_pts = [(x * c - y * s, x * s + y * c, 0.0) for x, y, _ in pv]
                self._hull_cache[key] = mp.compute_2d_outline(rot_pts)
        return self._hull_cache[key]

    def usable_area(self, any_nozzle=False, edge=3.0, *, printer: str | None = None):
        cfg = self._active_cfg(printer)
        area = poly_box(cfg["printable_area"])
        if not any_nozzle:  # stay where every nozzle reaches (H2C/H2D single-nozzle strips)
            for reach in cfg.get("extruder_printable_area") or []:
                r = poly_box(reach)
                if r:
                    area = (max(area[0], r[0]), max(area[1], r[1]), min(area[2], r[2]), min(area[3], r[3]))
        return (area[0] + edge, area[1] + edge, area[2] - edge, area[3] - edge)

    def tower_rect(self, area, mode="corner", depth=None, *, printer: str | None = None):
        from . import assemble as asm
        target = asm.normalize_printer_target(printer)
        cfg = self._active_cfg(target)
        return _compute_tower_rect(cfg, area, mode=mode, depth=depth, promoted=(target != "source"))

    def layout(self, count, gap=4.0, rotate=0.0, edge=3.0, tower="corner", tower_depth=None,
               any_nozzle=False, core_extruder: str | None = None, veneer_mm: float = 0.8,
               *, printer: str | None = None):
        if count < 1:
            raise FillError("Ask for at least one copy.")
        from . import assemble as asm
        target = asm.normalize_printer_target(printer)
        cfg = self._active_cfg(target)
        if "printable_height" in cfg:
            try:
                nozzles = (
                    [] if any_nozzle
                    else [float(v) for v in cfg.get("extruder_printable_height") or []]
                )
                reach = min([float(cfg["printable_height"]), *nozzles])
                if not math.isfinite(reach):
                    raise ValueError(reach)
            except (TypeError, ValueError):
                raise FillError(
                    "The project has an invalid printable_height setting; save it again in Bambu Studio."
                ) from None
            if hasattr(self.points, "shape"):
                height = float(self.points[:, 2].max() - self.points[:, 2].min())
            else:
                zs = [p[2] for p in self.points]
                height = max(zs) - min(zs)
            if not height <= reach + 0.01:
                limit = f"{reach:g} mm" + (" with every nozzle" if len(nozzles) > 1 else "")
                raise FillError(
                    f'The part is {round(height, 2):g} mm tall; printer "{cfg.get("printer_settings_id", target)}" '
                    f"prints up to {limit}, so no copy fits."
                )
        b = self.box(rotate)
        w, d = b[1] - b[0], b[3] - b[2]
        area = self.usable_area(any_nozzle, edge, printer=target)
        blocked = []
        excl = poly_box(cfg.get("bed_exclude_area") or [])
        if excl and excl[2] > excl[0] and excl[3] > excl[1]:
            blocked.append(excl)
        trect = self.tower_rect(area, tower, tower_depth, printer=target)
        if trect:
            blocked.append(trect)
        W, H = area[2] - area[0], area[3] - area[1]
        px, py = w + gap, d + gap
        cols = int((W - w) // px) + 1 if W >= w else 0
        rows = int((H - d) // py) + 1 if H >= d else 0
        x0, y0 = area[0] + (W - (cols - 1) * px) / 2, area[1] + (H - (rows - 1) * py) / 2
        mx, my = (area[0] + area[2]) / 2, (area[1] + area[3]) / 2
        cells = []
        for j in range(rows):
            for i in range(cols):
                cx, cy = x0 + i * px, y0 + j * py
                if any(hits((cx - w / 2, cy - d / 2, cx + w / 2, cy + d / 2), r, gap) for r in blocked):
                    continue  # packed outward from the middle in rectangular rings
                cells.append((round(max(abs(cx - mx) / W, abs(cy - my) / H), 6), cy, cx))
        cells.sort()
        lin = compose(self.lin, rot_z(rotate)) if rotate else self.lin
        xfs = [lin[:9] + [cx - (b[0] + b[1]) / 2, cy - (b[2] + b[3]) / 2, -b[4]]
               for _, cy, cx in cells[:count]]
        c_slot = None
        if core_extruder:
            from . import core_veneer as cv
            c_slot = cv.resolve_core_slot(cfg.get("filament_colour"), str(core_extruder))
        colours = list(cfg.get("filament_colour") or [])
        used_slots = _used_extruder_slots_mset(self.mset, c_slot)
        if target == "a1" and len(colours) > asm.A1_AMS_LITE_SLOTS and max(used_slots, default=1) <= asm.A1_AMS_LITE_SLOTS:
            ams_slots = asm.A1_AMS_LITE_SLOTS
        else:
            ams_slots = len(colours)
        kind = asm.detect_printer_kind(cfg)
        return Layout(count, gap, (w, d), area, (cols, rows), len(cells), trect, xfs,
                      core_extruder=c_slot, veneer_mm=float(veneer_mm),
                      printer=target, h2c=(kind == "h2c"), ams_slots=ams_slots)

    def default_output(self, count):
        """<name>_x<count>.3mf beside the source, numbered rather than clobbering a file."""
        stem = re.sub(r"_x\d+(-\d+)?$", "", self.out_stem)
        out, n = self.out_dir / f"{stem}_x{count}.3mf", 2
        while out.exists():
            out, n = self.out_dir / f"{stem}_x{count}-{n}.3mf", n + 1
        return out

    def write(self, layout, out, force=False):
        """Write the filled project to out; refuse to overwrite the source or, unless forced, out."""
        out = Path(out).expanduser()
        if not layout.fits:
            raise FillError(f"Only {len(layout.xfs)} of {layout.count} fit on one plate at "
                            f"{layout.gap:g} mm. Lower the gap or the count, or turn the parts 90°.")
        if out.exists() and out.resolve() == self.path.resolve():
            raise FillError("The output would overwrite the source.")
        if out.exists() and not force:
            raise FillError(f"{out.name} already exists.")
        with workload_lease(app="fettle", job="plate-fill", est_ram_gb=2.0):
            return self._write_filled(layout, out)

    def _write_filled(self, layout, out: Path):
        from . import assemble as asm
        target = asm.normalize_printer_target(getattr(layout, "printer", None))
        cfg = dict(self._active_cfg(target))
        if target == "a1":
            used_slots = _used_extruder_slots_mset(self.mset, getattr(layout, "core_extruder", None))
            cfg = asm.fit_a1_ams_lite(cfg, used_slots)
        for key in ("wipe_tower_x", "wipe_tower_y"):
            if isinstance(cfg.get(key), list) and cfg[key]:
                cfg[key] = cfg[key][:1]  # one plate left
        if layout.tower:
            cfg["wipe_tower_x"], cfg["wipe_tower_y"] = (["%.3f" % layout.tower[0]],
                                                        ["%.3f" % layout.tower[1]])
        elif asm.detect_printer_kind(cfg) == "a1":
            asm._clamp_a1_wipe_tower(cfg)
        extra_models: dict[str, str] = {}
        model_txt, mset_txt = self.model, self.mset
        if getattr(layout, "core_extruder", None):
            from . import core_veneer as cv
            cfg["flush_into_infill"] = "1"
            with zipfile.ZipFile(self.path) as z_in:
                extra_models, model_txt, mset_txt = cv.apply_core_to_single_plan(
                    z_in, model_txt, mset_txt, self.objectid, self.name,
                    layout.core_extruder, veneer_xy=getattr(layout, "veneer_mm", 0.8),
                )
        replaced = {**extra_models,
                    MODEL: _rewrite_model(model_txt, self.objectid, layout.xfs),
                    MSET: _rewrite_settings(mset_txt, self.objectid, layout.xfs),
                    PSET: json.dumps(cfg, indent=4)}
        tmp = out.with_name(out.name + ".part")
        with zipfile.ZipFile(self.path) as z, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as o:
            names = set(z.namelist())
            for info in z.infolist():
                m = EXTRA_PLATE.match(info.filename)
                if m and int(m.group(1)) > 1:
                    continue
                if info.filename.lower().endswith((".gcode", ".gcode.md5")):
                    continue  # sliced for the plate as it was, not for this one
                data = replaced.get(info.filename)
                if data is not None:
                    o.writestr(info.filename, data, zipfile.ZIP_DEFLATED)
                    continue
                out_info = zipfile.ZipInfo(info.filename, info.date_time)
                out_info.compress_type = zipfile.ZIP_DEFLATED
                with z.open(info) as src, o.open(out_info, "w") as dst:  # stream, don't buffer
                    shutil.copyfileobj(src, dst, 1 << 20)
            if PSET not in names:
                o.writestr(PSET, replaced[PSET], zipfile.ZIP_DEFLATED)
        tmp.replace(out)
        return out


def _rewrite_model(text, objectid, xfs):
    m = re.search(r"<build\b[^>]*>.*?</build>", text, re.S)
    head = re.match(r"<build\b[^>]*>", m.group(0)).group(0)
    with_uuid = "xmlns:p=" in text
    items = []
    for xf in xfs:
        uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
        items.append(f'\n  <item objectid="{objectid}"{uid} transform="{fmt(xf)}" printable="1" />')
    return text[:m.start()] + head + "".join(items) + "\n </build>" + text[m.end():]


def _rewrite_settings(text, objectid, xfs):
    """Plate 1 gets every instance, other plates go, and the assemble view follows."""
    plates = list(re.finditer(r"[ \t]*<plate>.*?</plate>\n?", text, re.S))
    if not plates:
        raise FillError("The project has no plate in model_settings.config.")
    first = plates[0].group(0)
    ids = [int(v) for v in re.findall(r'key="identify_id" value="(\d+)"', first)] or [100]
    inst = "".join(
        f'    <model_instance>\n      <metadata key="object_id" value="{objectid}"/>\n'
        f'      <metadata key="instance_id" value="{i}"/>\n'
        f'      <metadata key="identify_id" value="{min(ids) + i}"/>\n    </model_instance>\n'
        for i in range(len(xfs)))
    body = re.sub(r"[ \t]*<model_instance>.*?</model_instance>\n?", "", first, flags=re.S)
    body = re.sub(r"([ \t]*</plate>)", lambda m: inst + m.group(1), body, count=1)
    for k in range(len(plates) - 1, -1, -1):
        text = text[:plates[k].start()] + (body if k == 0 else "") + text[plates[k].end():]
    asm = re.search(r"(<assemble>\n?)(.*?)([ \t]*</assemble>)", text, re.S)
    if asm:
        mine = f'object_id="{objectid}" instance_id='
        kept = [ln for ln in asm.group(2).splitlines(True) if mine not in ln]
        new = [f'   <assemble_item {mine}"{i}" transform="{fmt(xf)}" offset="0 0 0" />\n'
               for i, xf in enumerate(xfs)]
        text = text[:asm.start(2)] + "".join(new + kept) + text[asm.end(2):]
    return text


def open_in_bambu(path):
    """Hand the file to Bambu Studio, which loads it in place of the open project."""
    subprocess.run(["open", "-a", "BambuStudio", str(path)], check=True, timeout=30,
                   env=clean_subprocess_env())
