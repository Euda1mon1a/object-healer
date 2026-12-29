"""Repair the mesh resources inside a 3MF package without flattening the project.

The callback exchanges plain mesh coordinates in each resource's original units.
Object IDs, assembly/component transforms, material resources, build items and
unrelated ZIP members stay in the package. Only the vertex/triangle XML sections
of changed resources are replaced; namespace prefixes and requiredextensions
therefore retain their meaning. Topology-dependent paint/material assignments
cannot safely be transferred to a different triangulation and are refused.
"""
from collections import defaultdict
from dataclasses import dataclass, field
import io
import math
import os
import posixpath
import re
import stat
import tempfile
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zipfile

from . import face_paint

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
MATERIAL = "http://schemas.microsoft.com/3dmanufacturing/material/2015/02"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
MODEL_REL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
UNITS = {"micron", "millimeter", "centimeter", "inch", "foot", "meter"}
MAX_ENTRIES = 10000
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_GEOMETRY_ITEMS = 2_000_000


class Refused(ValueError):
    """A package cannot be repaired while preserving its project semantics."""


@dataclass
class RepairSummary:
    vertices: int
    faces: int
    mesh_count: int
    changed_meshes: int
    preserved_entries: int
    units: tuple[str, ...]
    notes: list[str] = field(default_factory=list)


def _try_numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


@dataclass
class Mesh:
    model_path: str
    object_id: str
    unit: str
    _vertices: list | None
    _triangles: list | None
    element: ET.Element
    spans: dict
    topology_annotations: bool
    _vertices_np: object = None
    _triangles_np: object = None

    @property
    def vertices(self):
        if self._vertices is None and self._vertices_np is not None:
            self._vertices = self._vertices_np.tolist()
        return self._vertices

    @vertices.setter
    def vertices(self, value):
        self._vertices = value
        self._vertices_np = None

    @property
    def triangles(self):
        if self._triangles is None and self._triangles_np is not None:
            self._triangles = self._triangles_np.tolist()
        return self._triangles

    @triangles.setter
    def triangles(self, value):
        self._triangles = value
        self._triangles_np = None

    @property
    def vertex_count(self):
        if self._vertices_np is not None:
            return int(self._vertices_np.shape[0])
        return len(self._vertices)

    @property
    def triangle_count(self):
        if self._triangles_np is not None:
            return int(self._triangles_np.shape[0])
        return len(self._triangles)

    @property
    def label(self):
        return f"{self.model_path}, object {self.object_id}"

    def payload(self):
        return {"vertices": self.vertices, "triangles": self.triangles}


@dataclass
class Model:
    root: ET.Element
    objects: dict
    unit: str
    meshes: list


def _xml(data, label):
    # No DTDs, entity expansion, external files, or alternate encodings. All
    # standard 3MF producers use UTF-8; unsupported input is refused, not decoded
    # through a lossy fallback. Comments/PIs are retained in unchanged bytes.
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeError:
        raise Refused(f"{label}: XML must be UTF-8") from None
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", decoded, re.I):
        raise Refused(f"{label}: XML DTDs and entities are refused")
    declaration = re.match(r"\s*<\?xml\b[^?]*\?>", decoded)
    if declaration:
        encoding = re.search(r"encoding\s*=\s*['\"]([^'\"]+)", declaration[0], re.I)
        if encoding and encoding[1].lower() not in ("utf-8", "utf8", "us-ascii"):
            raise Refused(f"{label}: XML must be UTF-8")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise Refused(f"{label}: unreadable XML ({e})") from None


def _member_name(name):
    if (not name or "\x00" in name or "\\" in name or ":" in name or name.startswith("/")
            or any(p in (".", "..", "") for p in name.rstrip("/").split("/"))):
        raise Refused(f"unsafe ZIP member path {name!r}")
    return name


def _target(source, target):
    """Resolve one OPC part reference, entirely inside the ZIP, never on disk."""
    if not isinstance(target, str) or not target:
        raise Refused("a package reference has no target")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        raise Refused(f"external or ambiguous package reference {target!r}")
    decoded = unquote(target)
    if "\\" in decoded or "\x00" in decoded:
        raise Refused(f"unsafe package reference {target!r}")
    if decoded.startswith("/"):
        resolved = posixpath.normpath(decoded[1:])
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source), decoded))
    if resolved == ".." or resolved.startswith("../"):
        raise Refused(f"package reference escapes the archive: {target!r}")
    return _member_name(resolved)


def _finite(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise Refused(f"{label}: invalid coordinate") from None
    if not math.isfinite(number):
        raise Refused(f"{label}: non-finite coordinate")
    return number


def _index(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise Refused(f"{label}: invalid triangle index")
    return int(value)


def _transform(element, label):
    value = element.get("transform")
    if value is None:
        return
    parts = value.split()
    if len(parts) != 12:
        raise Refused(f"{label}: component/build transform must contain 12 numbers")
    matrix = [_finite(x, label) for x in parts]
    a, b, c, d, e, f, g, h, i = matrix[:9]
    if a * (e*i - f*h) - b * (d*i - f*g) + c * (d*h - e*g) == 0:
        raise Refused(f"{label}: singular component/build transform")


def _mesh_spans(data):
    """Locate mesh children by XML parser byte positions, without rewriting XML.

    A regex over XML cannot distinguish a tag from a comment/quoted attribute.
    Expat supplies the exact element positions while the regular expression here
    reads only the already identified start tag's qualified name.
    """
    parser = expat.ParserCreate(namespace_separator="}")
    stack = []
    meshes = []

    def start(name, attrs):
        begin = parser.CurrentByteIndex
        if name == CORE + "}mesh":
            meshes.append({})
        interesting = name in (CORE + "}vertices", CORE + "}triangles")
        stack.append((name, begin, interesting))

    def end(name):
        _, begin, interesting = stack.pop()
        if not interesting or not any(x[0] == CORE + "}mesh" for x in stack):
            return
        cursor = begin
        quote = None
        while cursor < len(data):
            byte = data[cursor]
            if quote:
                if byte == quote:
                    quote = None
            elif byte in (34, 39):
                quote = byte
            elif byte == 62:
                break
            cursor += 1
        opening_end = cursor + 1
        self_closing = data[begin:opening_end].rstrip().endswith(b"/>")
        if self_closing:
            finish = opening_end
        else:
            finish = data.find(b">", parser.CurrentByteIndex) + 1
        qname = re.match(rb"<([^\s/>]+)", data[begin:opening_end])[1]
        meshes[-1][name.rsplit("}", 1)[-1]] = (begin, finish, qname)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(data, True)
    return meshes


_FAST_VERT_BLOCK_RE = re.compile(rb"<((?:[A-Za-z_][\w.-]*:)?vertices)>(.*?)</\1>", re.S)
_FAST_TRI_BLOCK_RE = re.compile(rb"<((?:[A-Za-z_][\w.-]*:)?triangles)>(.*?)</\1>", re.S)


def _try_fast_model(data, path):
    """Single-pass NumPy fast-path for large plain 3MF .model files (> 256 KB).

    Returns a Model when every mesh inside `data` contains strictly plain
    `<vertex x=... y=... z=.../>` and `<triangle v1=... v2=... v3=.../>` tags
    with zero extra attributes, comments, or child elements. Returns None to
    fall back to the full ElementTree parser for any annotated or unusual XML.
    """
    if len(data) < 256 * 1024:
        return None
    np = _try_numpy()
    if np is None:
        return None
    if not data.isascii():
        try:
            data.decode("utf-8-sig")
        except UnicodeError:
            raise Refused(f"{path}: XML must be UTF-8") from None
    v_blocks = list(_FAST_VERT_BLOCK_RE.finditer(data))
    t_blocks = list(_FAST_TRI_BLOCK_RE.finditer(data))
    if not v_blocks or len(v_blocks) != len(t_blocks):
        return None
    replacements = []
    parsed_blocks = []
    allowed_num = b"0123456789eE.+-\t\r\n "
    allowed_int = b"0123456789\t\r\n "
    for vb, tb in zip(v_blocks, t_blocks):
        vq = vb.group(1)
        tq = tb.group(1)
        v_prefix = vq.rsplit(b":", 1)[0] + b":" if b":" in vq else b""
        t_prefix = tq.rsplit(b":", 1)[0] + b":" if b":" in tq else b""
        v_body = vb.group(2)
        t_body = tb.group(2)
        v_re = re.compile(
            rb"<" + re.escape(v_prefix) + rb'vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/>'
        )
        t_re = re.compile(
            rb"<" + re.escape(t_prefix) + rb'triangle\s+v1="([0-9]+)"\s+v2="([0-9]+)"\s+v3="([0-9]+)"\s*/>'
        )
        v_sub, n_v = v_re.subn(rb" \1 \2 \3 ", v_body)
        t_sub, n_t = t_re.subn(rb" \1 \2 \3 ", t_body)
        if not 0 < n_v <= MAX_GEOMETRY_ITEMS or not 0 < n_t <= MAX_GEOMETRY_ITEMS:
            return None
        # Strict C-speed coverage check: zero stray tags/attributes/non-numeric bytes outside matched tags.
        if v_sub.translate(None, allowed_num) or t_sub.translate(None, allowed_int):
            return None
        v_flat = np.fromstring(v_sub, dtype=np.float64, sep=" ")
        t_flat = np.fromstring(t_sub, dtype=np.int64, sep=" ")
        if len(v_flat) != n_v * 3 or len(t_flat) != n_t * 3:
            return None
        v_arr = v_flat.reshape(n_v, 3)
        t_arr = t_flat.reshape(n_t, 3)
        if not bool(np.all(np.isfinite(v_arr))):
            raise Refused(f"{path}: non-finite coordinate")
        if int(t_arr.max()) >= n_v:
            raise Refused(f"{path}: triangle index is outside the vertex list")
        parsed_blocks.append((
            v_arr, t_arr,
            {"vertices": (vb.start(), vb.end(), vq), "triangles": (tb.start(), tb.end(), tq)},
        ))
        replacements.append((vb.start(), vb.end(), b"<" + vq + b"></" + vq + b">"))
        replacements.append((tb.start(), tb.end(), b"<" + tq + b"></" + tq + b">"))

    # Build tiny skeleton XML (<10 KB) and run full XML/namespace/schema validation on it!
    replacements.sort(key=lambda r: r[0])
    for prev, cur in zip(replacements, replacements[1:]):
        if prev[1] > cur[0]:
            return None
    parts = []
    cursor = 0
    for start, end, rep in replacements:
        parts.append(data[cursor:start])
        parts.append(rep)
        cursor = end
    parts.append(data[cursor:])
    skeleton = b"".join(parts)

    root = _xml(skeleton, path)
    if root.tag != f"{{{CORE}}}model":
        raise Refused(f"{path}: not a 3MF core model")
    unit = root.get("unit", "millimeter")
    if unit not in UNITS:
        raise Refused(f"{path}: unsupported unit {unit!r}")
    namespaces = {}
    for event, value in ET.iterparse(io.BytesIO(skeleton), events=("start-ns", "start")):
        if event == "start":
            break
        prefix, uri = value
        namespaces[prefix] = uri
    for prefix in root.get("requiredextensions", "").split():
        if namespaces.get(prefix) not in (PRODUCTION, MATERIAL):
            raise Refused(f"{path}: unsupported required 3MF extension {prefix!r}")
    resources = root.find(f"{{{CORE}}}resources")
    if resources is None:
        raise Refused(f"{path}: no resources")
    objects = {}
    resource_ids = set()
    for resource in resources:
        key = resource.get("id")
        if key is None or not re.fullmatch(r"[1-9][0-9]*", key) or key in resource_ids:
            raise Refused(f"{path}: invalid or duplicate resource ID")
        resource_ids.add(key)
        if resource.tag == f"{{{CORE}}}object":
            objects[key] = resource

    mesh_objs = []
    for key, obj in objects.items():
        if len(obj.findall(f"{{{CORE}}}mesh")) > 1 or len(obj.findall(f"{{{CORE}}}components")) > 1:
            raise Refused(f"{path}, object {key}: duplicate mesh/components")
        mesh = obj.find(f"{{{CORE}}}mesh")
        components = obj.find(f"{{{CORE}}}components")
        if (mesh is None) == (components is None):
            raise Refused(f"{path}, object {key}: expected one mesh or components")
        if mesh is not None:
            mesh_objs.append((key, obj, mesh))
    if len(mesh_objs) != len(parsed_blocks):
        return None

    meshes = []
    safe_object_attrs = {"id", "type", "name", "partnumber", "pid", "pindex", f"{{{PRODUCTION}}}UUID"}
    for (key, obj, mesh), (v_arr, t_arr, span_map) in zip(mesh_objs, parsed_blocks):
        vertices = mesh.find(f"{{{CORE}}}vertices")
        triangles = mesh.find(f"{{{CORE}}}triangles")
        if vertices is None or triangles is None:
            return None
        if len(mesh.findall(f"{{{CORE}}}vertices")) != 1 or len(mesh.findall(f"{{{CORE}}}triangles")) != 1:
            return None
        annotations = (bool(mesh.attrib or vertices.attrib or triangles.attrib)
                       or len(mesh) != 2 or bool(set(obj.attrib) - safe_object_attrs)
                       or any(child.tag not in (f"{{{CORE}}}mesh", f"{{{CORE}}}metadata") for child in obj))
        for metadata in obj.findall(f"{{{CORE}}}metadata"):
            if re.search(r"paint|support|seam|triangle|facet|vertex|indices", metadata.get("name", ""), re.I):
                annotations = True
        if annotations:
            # If object carries annotations, let full ET path own mesh.element children.
            return None
        meshes.append(Mesh(path, key, unit, None, None, mesh, span_map, False,
                           _vertices_np=v_arr, _triangles_np=t_arr))
    return Model(root, objects, unit, meshes)


def _model(data, path):
    fast = _try_fast_model(data, path)
    if fast is not None:
        return fast
    root = _xml(data, path)
    if root.tag != f"{{{CORE}}}model":
        raise Refused(f"{path}: not a 3MF core model")
    unit = root.get("unit", "millimeter")
    if unit not in UNITS:
        raise Refused(f"{path}: unsupported unit {unit!r}")
    # Preserve extension namespace declarations verbatim, but do not claim to
    # repair geometry whose mandatory interpretation we do not implement.
    namespaces = {}
    for event, value in ET.iterparse(io.BytesIO(data), events=("start-ns", "start")):
        if event == "start":
            break
        prefix, uri = value
        namespaces[prefix] = uri
    for prefix in root.get("requiredextensions", "").split():
        if namespaces.get(prefix) not in (PRODUCTION, MATERIAL):
            raise Refused(f"{path}: unsupported required 3MF extension {prefix!r}")
    resources = root.find(f"{{{CORE}}}resources")
    if resources is None:
        raise Refused(f"{path}: no resources")
    objects = {}
    resource_ids = set()
    for resource in resources:
        key = resource.get("id")
        if key is None or not re.fullmatch(r"[1-9][0-9]*", key) or key in resource_ids:
            raise Refused(f"{path}: invalid or duplicate resource ID")
        resource_ids.add(key)
        if resource.tag == f"{{{CORE}}}object":
            objects[key] = resource
    spans = iter(_mesh_spans(data))
    meshes = []
    for key, obj in objects.items():
        if len(obj.findall(f"{{{CORE}}}mesh")) > 1 or len(obj.findall(f"{{{CORE}}}components")) > 1:
            raise Refused(f"{path}, object {key}: duplicate mesh/components")
        mesh = obj.find(f"{{{CORE}}}mesh")
        components = obj.find(f"{{{CORE}}}components")
        if (mesh is None) == (components is None):
            raise Refused(f"{path}, object {key}: expected one mesh or components")
        if mesh is None:
            continue
        vertices = mesh.find(f"{{{CORE}}}vertices")
        triangles = mesh.find(f"{{{CORE}}}triangles")
        if vertices is None or triangles is None:
            raise Refused(f"{path}, object {key}: missing mesh vertices or triangles")
        if len(mesh.findall(f"{{{CORE}}}vertices")) != 1 or len(mesh.findall(f"{{{CORE}}}triangles")) != 1:
            raise Refused(f"{path}, object {key}: duplicate mesh vertices/triangles")
        if not 0 < len(vertices) <= MAX_GEOMETRY_ITEMS or not 0 < len(triangles) <= MAX_GEOMETRY_ITEMS:
            raise Refused(f"{path}, object {key}: empty mesh or geometry limit exceeded")
        vv, tt = [], []
        safe_object_attrs = {"id", "type", "name", "partnumber", "pid", "pindex",
                             f"{{{PRODUCTION}}}UUID"}
        annotations = (bool(mesh.attrib or vertices.attrib or triangles.attrib)
                       or len(mesh) != 2 or bool(set(obj.attrib) - safe_object_attrs)
                       or any(child.tag not in (f"{{{CORE}}}mesh", f"{{{CORE}}}metadata") for child in obj))
        for metadata in obj.findall(f"{{{CORE}}}metadata"):
            if re.search(r"paint|support|seam|triangle|facet|vertex|indices", metadata.get("name", ""), re.I):
                annotations = True
        for vertex in vertices:
            if vertex.tag != f"{{{CORE}}}vertex":
                raise Refused(f"{path}: unsupported vertex element")
            vv.append([_finite(vertex.get(k), path) for k in ("x", "y", "z")])
            annotations |= set(vertex.attrib) != {"x", "y", "z"} or len(vertex) != 0
        for triangle in triangles:
            if triangle.tag != f"{{{CORE}}}triangle":
                raise Refused(f"{path}: unsupported triangle element")
            indices = [_index(triangle.get(k), path) for k in ("v1", "v2", "v3")]
            if any(index >= len(vv) for index in indices):
                raise Refused(f"{path}: triangle index is outside the vertex list")
            tt.append(indices)
            annotations |= set(triangle.attrib) != {"v1", "v2", "v3"} or len(triangle) != 0
        meshes.append(Mesh(path, key, unit, vv, tt, mesh, next(spans), annotations))
    return Model(root, objects, unit, meshes)


def _validate_geometry_numpy(v_arr, t_arr, label, np):
    """Exact NumPy equivalent of validate_geometry for large or ndarray payloads."""
    if v_arr.ndim != 2 or v_arr.shape[1] != 3 or t_arr.ndim != 2 or t_arr.shape[1] != 3:
        raise Refused(f"{label}: repair returned invalid geometry arrays")
    n_v, n_f = int(v_arr.shape[0]), int(t_arr.shape[0])
    if not 0 < n_v <= MAX_GEOMETRY_ITEMS or not 0 < n_f <= MAX_GEOMETRY_ITEMS:
        raise Refused(f"{label}: repair returned an empty or oversized mesh")
    if not bool(np.all(np.isfinite(v_arr))):
        raise Refused(f"{label}: repair returned non-finite/invalid vertices")
    if int(t_arr.min()) < 0 or int(t_arr.max()) >= n_v:
        raise Refused(f"{label}: repair returned an invalid triangle index")

    a, b, c = t_arr[:, 0], t_arr[:, 1], t_arr[:, 2]
    if bool(np.any((a == b) | (b == c) | (c == a))):
        raise Refused(f"{label}: repair left duplicate or degenerate triangles")
    if n_v < (1 << 21):
        f_sorted = np.sort(t_arr, axis=1).astype(np.uint64)
        fkeys = (f_sorted[:, 0] << np.uint64(42)) | (f_sorted[:, 1] << np.uint64(21)) | f_sorted[:, 2]
        sf = np.sort(fkeys)
    else:
        f_sorted = np.ascontiguousarray(np.sort(t_arr, axis=1), dtype=np.uint32)
        fview = f_sorted.view(np.dtype((np.void, 12))).ravel()
        sf = fview[np.argsort(fview)]
    if n_f > 1 and bool(np.any(sf[1:] == sf[:-1])):
        raise Refused(f"{label}: repair left duplicate or degenerate triangles")

    cross = np.cross(v_arr[b] - v_arr[a], v_arr[c] - v_arr[a])
    if not bool(np.all(np.any(cross != 0.0, axis=1))):
        raise Refused(f"{label}: repair left zero-area triangles")

    # Every undirected edge must appear exactly twice with opposing directions
    E = np.concatenate([np.stack([a, b], 1), np.stack([b, c], 1), np.stack([c, a], 1)], axis=0)
    dir_flag = E[:, 0] < E[:, 1]
    elo = np.minimum(E[:, 0], E[:, 1]).astype(np.uint64)
    ehi = np.maximum(E[:, 0], E[:, 1]).astype(np.uint64)
    ekeys = (elo << np.uint64(32)) | ehi
    eorder = np.argsort(ekeys)
    sk = ekeys[eorder]
    sd = dir_flag[eorder]
    if len(sk) % 2 != 0 or not bool(np.all(sk[0::2] == sk[1::2])):
        raise Refused(f"{label}: repair left open or non-manifold edges")
    if len(sk) > 2 and bool(np.any(sk[2::2] == sk[1:-1:2])):
        raise Refused(f"{label}: repair left open or non-manifold edges")
    if bool(np.any(sd[0::2] == sd[1::2])):
        raise Refused(f"{label}: repair left inconsistent/reversed faces")

    # Exact single-fan vertex manifold check via half-edge cycle pointer jumping
    he_a = eorder[0::2]
    he_b = eorder[1::2]
    twin = np.empty(3 * n_f, dtype=np.int32)
    twin[he_a] = he_b
    twin[he_b] = he_a
    perm = (twin + n_f) % (3 * n_f)
    fan_id = np.arange(3 * n_f, dtype=np.int32)
    p = perm.copy()
    for _ in range(16):
        fan_id = np.minimum(fan_id, fan_id[p])
        p = p[p]
    if not bool(np.all(fan_id == fan_id[perm])):
        # Extremely high vertex valence (> 65536): iterate until convergence
        for _ in range(16):
            fan_id = np.minimum(fan_id, fan_id[p])
            p = p[p]
            if bool(np.all(fan_id == fan_id[perm])):
                break
    origin = E[:, 0]
    first_fan = np.empty(n_v, dtype=np.int32)
    first_fan[origin] = fan_id
    if bool(np.any(fan_id != first_fan[origin])):
        raise Refused(f"{label}: repair left a non-manifold vertex")

    # Per-component nonzero signed volume + positive total solid volume
    fa = (he_a % n_f).astype(np.int32)
    fb = (he_b % n_f).astype(np.int32)
    comp = np.arange(n_f, dtype=np.int32)
    for _ in range(32):
        ca, cb = comp[fa], comp[fb]
        lo_c = np.minimum(ca, cb)
        hi_c = np.maximum(ca, cb)
        diff_m = lo_c != hi_c
        if not bool(np.any(diff_m)):
            break
        np.minimum.at(comp, hi_c[diff_m], lo_c[diff_m])
        comp = comp[comp]
        comp = comp[comp]
    for _ in range(8):
        nxt = comp[comp]
        if np.array_equal(nxt, comp):
            break
        comp = nxt
    uniq_c, inv_c = np.unique(comp, return_inverse=True)
    first_face = np.empty(len(uniq_c), dtype=np.int32)
    first_face[inv_c] = np.arange(n_f, dtype=np.int32)
    origins = v_arr[t_arr[first_face, 0]][inv_c]
    va_o = v_arr[a] - origins
    vb_o = v_arr[b] - origins
    vc_o = v_arr[c] - origins
    contrib = np.einsum("ij,ij->i", va_o, np.cross(vb_o, vc_o))
    if not bool(np.all(np.isfinite(contrib))):
        raise Refused(f"{label}: repair returned unrepresentable shell volume")
    comp_vols = np.bincount(inv_c, weights=contrib)
    if bool(np.any(comp_vols == 0.0)):
        raise Refused(f"{label}: repair left a zero-volume shell")
    if float(math.fsum(comp_vols.tolist())) <= 0.0:
        raise Refused(f"{label}: repair left non-positive total solid volume")


def validate_geometry(payload, label="mesh"):
    """Independently reject invalid callback output before it enters a package.

    This structural check supplements the repair engine's saved-file audit. It
    catches open/non-manifold edges, inconsistent winding, duplicate and zero-area
    triangles, bow-tie vertices and zero-volume shells; it is not a self-intersection
    solver and never substitutes for the engine's validation report.
    """
    if not isinstance(payload, dict):
        raise Refused(f"{label}: repair returned no geometry")
    v_np = payload.get("_vertices_np")
    t_np = payload.get("_triangles_np")
    if v_np is not None and t_np is not None:
        np = _try_numpy()
        if np is not None:
            _validate_geometry_numpy(
                np.asarray(v_np, dtype=np.float64),
                np.asarray(t_np, dtype=np.int64),
                label, np,
            )
            return
    vertices, triangles = payload.get("vertices"), payload.get("triangles")
    if not isinstance(vertices, list) or not isinstance(triangles, list):
        raise Refused(f"{label}: repair returned invalid geometry arrays")
    if not 0 < len(vertices) <= MAX_GEOMETRY_ITEMS or not 0 < len(triangles) <= MAX_GEOMETRY_ITEMS:
        raise Refused(f"{label}: repair returned an empty or oversized mesh")
    if len(triangles) >= 5_000:
        np = _try_numpy()
        if np is not None:
            try:
                v_arr = np.asarray(vertices, dtype=np.float64)
                t_arr = np.asarray(triangles, dtype=np.int64)
            except (TypeError, ValueError):
                v_arr = t_arr = None
            if (v_arr is not None and t_arr is not None
                    and v_arr.ndim == 2 and v_arr.shape[1] == 3
                    and t_arr.ndim == 2 and t_arr.shape[1] == 3):
                _validate_geometry_numpy(v_arr, t_arr, label, np)
                return
    for vertex in vertices:
        if (not isinstance(vertex, (list, tuple)) or len(vertex) != 3
                or any(type(x) not in (float, int) or not math.isfinite(x) for x in vertex)):
            raise Refused(f"{label}: repair returned non-finite/invalid vertices")
    edge_faces, incident, faces_seen = defaultdict(list), defaultdict(list), set()
    for face_id, triangle in enumerate(triangles):
        if (not isinstance(triangle, (list, tuple)) or len(triangle) != 3
                or any(type(x) is not int or not 0 <= x < len(vertices) for x in triangle)):
            raise Refused(f"{label}: repair returned an invalid triangle index")
        a, b, c = triangle
        signature = tuple(sorted(triangle))
        if len(set(triangle)) != 3 or signature in faces_seen:
            raise Refused(f"{label}: repair left duplicate or degenerate triangles")
        faces_seen.add(signature)
        va, vb, vc = (vertices[x] for x in triangle)
        u = [vb[i] - va[i] for i in range(3)]
        v = [vc[i] - va[i] for i in range(3)]
        cross = (u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0])
        if not any(cross):
            raise Refused(f"{label}: repair left zero-area triangles")
        for x, y in ((a,b), (b,c), (c,a)):
            edge_faces[tuple(sorted((x,y)))].append((face_id, x < y))
            incident[x].append(face_id)
    adjacent = defaultdict(list)
    for (x, y), faces in edge_faces.items():
        if len(faces) != 2:
            raise Refused(f"{label}: repair left open or non-manifold edges")
        if faces[0][1] == faces[1][1]:
            raise Refused(f"{label}: repair left inconsistent/reversed faces")
        left, right = faces[0][0], faces[1][0]
        adjacent[left].append(right)
        adjacent[right].append(left)
    # Each vertex's incident triangles must form one fan, not two shells
    # touching at a vertex (which an edge-only check would incorrectly accept).
    for vertex, face_ids in incident.items():
        wanted = set(face_ids)
        visited, todo = set(), [face_ids[0]]
        while todo:
            current = todo.pop()
            if current in visited:
                continue
            visited.add(current)
            todo.extend(neighbor for neighbor in adjacent[current]
                        if neighbor in wanted and neighbor not in visited)
        if visited != wanted:
            raise Refused(f"{label}: repair left a non-manifold vertex")
    unseen = set(range(len(triangles)))
    component_volumes = []
    while unseen:
        todo = [next(iter(unseen))]
        contributions = []
        reference = vertices[triangles[todo[0]][0]]
        while todo:
            current = todo.pop()
            if current not in unseen:
                continue
            unseen.remove(current)
            a, b, c = ([vertices[index][axis] - reference[axis] for axis in range(3)]
                       for index in triangles[current])
            contributions.append(sum(a[i] * (b[(i+1)%3]*c[(i+2)%3] - b[(i+2)%3]*c[(i+1)%3]) for i in range(3)))
            todo.extend(adjacent[current])
        if any(not math.isfinite(value) for value in contributions):
            raise Refused(f"{label}: repair returned unrepresentable shell volume")
        volume = math.fsum(contributions)
        if volume == 0:
            raise Refused(f"{label}: repair left a zero-volume shell")
        component_volumes.append(volume)
    # An inner cavity shell correctly has negative volume. The callback's core
    # audit certifies containment-depth winding; duplicating its intersection /
    # point-in-solid solver here would not provide an independent check.
    if math.fsum(component_volumes) <= 0:
        raise Refused(f"{label}: repair left non-positive total solid volume")


class Package:
    """An inspected in-memory package. No archive member is extracted to disk."""
    def __init__(self, src, *, discard_missing_cached_toolpaths=False):
        self.entries = {}
        self.infos = []
        self.models = {}
        self.notes = []
        try:
            with zipfile.ZipFile(src) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ENTRIES:
                    raise Refused("3MF archive entry limit exceeded")
                if sum(info.file_size for info in infos) > MAX_TOTAL_BYTES:
                    raise Refused("3MF uncompressed archive size limit exceeded")
                seen = set()
                for info in infos:
                    name = _member_name(info.filename)
                    if name.casefold() in seen:
                        raise Refused(f"duplicate or case-colliding ZIP member {name!r}")
                    seen.add(name.casefold())
                    if info.file_size > MAX_MEMBER_BYTES:
                        raise Refused(f"3MF member size limit exceeded: {name}")
                    if info.flag_bits & 1 or stat.S_ISLNK(info.external_attr >> 16):
                        raise Refused(f"encrypted or symlink ZIP member is refused: {name}")
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise Refused(f"unsupported ZIP compression: {name}")
                    self.infos.append(info)
                    self.entries[name] = archive.read(info)
                self.comment = archive.comment
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as e:
            raise Refused(f"not a readable 3MF archive ({e})") from None
        self.original_entries = dict(self.entries)
        if "[Content_Types].xml" not in self.entries or "_rels/.rels" not in self.entries:
            raise Refused("3MF is missing its content types or package relationships")
        content_types = _xml(self.entries["[Content_Types].xml"], "[Content_Types].xml")
        if content_types.tag != f"{{{CONTENT_TYPES}}}Types":
            raise Refused("3MF has invalid package content types")
        for path, data in self.entries.items():
            if path.lower().endswith(".model"):
                self.models[path] = _model(data, path)
        if not self.models:
            raise Refused("3MF contains no mesh model parts")
        self.main = None
        for path, data in self.entries.items():
            if not path.endswith(".rels"):
                continue
            root = _xml(data, path)
            if root.tag != f"{{{REL}}}Relationships":
                raise Refused(f"{path}: invalid package relationships")
            if path == "_rels/.rels":
                source = ""
            else:
                folder, filename = posixpath.split(path)
                if posixpath.basename(folder) != "_rels":
                    raise Refused(f"{path}: invalid relationships part path")
                source = posixpath.join(posixpath.dirname(folder), filename[:-5])
                if source not in self.entries:
                    raise Refused(f"{path}: missing source part for package relationships")
            changed_relationships = False
            for relationship in list(root):
                if relationship.tag != f"{{{REL}}}Relationship":
                    raise Refused(f"{path}: invalid relationship element")
                if relationship.get("TargetMode", "Internal") != "Internal":
                    # We never dereference any URI, including harmless web links;
                    # refusing external relationships keeps import readback bounded.
                    raise Refused(f"{path}: external package relationships are refused")
                target = _target(source, relationship.get("Target"))
                if target not in self.entries:
                    if (discard_missing_cached_toolpaths
                            and source == "Metadata/model_settings.config"
                            and relationship.get("Type") == "http://schemas.bambulab.com/package/2021/gcode"
                            and re.fullmatch(r"Metadata/plate_[0-9]+\.gcode", target)):
                        root.remove(relationship)
                        changed_relationships = True
                        config = _xml(self.entries[source], source)
                        for parent in config.iter():
                            for child in list(parent):
                                if (child.tag == "metadata" and child.get("key") == "gcode_file"
                                        and child.get("value") == target):
                                    parent.remove(child)
                        self.entries[source] = ET.tostring(config, encoding="utf-8", xml_declaration=True)
                        self.notes.append(f"Removed stale Bambu cached-toolpath reference to missing {target}; slice the repaired project before printing.")
                        continue
                    raise Refused(f"{path}: missing package target {target!r}")
                if path == "_rels/.rels" and relationship.get("Type") == MODEL_REL:
                    if self.main is not None:
                        raise Refused("3MF has multiple main model relationships")
                    self.main = target
            if changed_relationships:
                self.entries[path] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        if self.main not in self.models:
            raise Refused("3MF main model relationship is missing or invalid")
        self._check_references()
        self.meshes = [mesh for model in self.models.values() for mesh in model.meshes]
        if not self.meshes:
            raise Refused("3MF contains no mesh resources")

    def _reference(self, path, element):
        target = element.get(f"{{{PRODUCTION}}}path")
        part = _target(path, target) if target else path
        key = element.get("objectid")
        if part not in self.models or key not in self.models[part].objects:
            raise Refused(f"{path}: missing component/build object {key!r} in {part!r}")
        _transform(element, path)
        return part, key

    def _check_references(self):
        graph = {}
        for path, model in self.models.items():
            for key, obj in model.objects.items():
                components = obj.find(f"{{{CORE}}}components")
                graph[path,key] = []
                if components is not None:
                    if not len(components):
                        raise Refused(f"{path}, object {key}: empty components")
                    for component in components:
                        if component.tag != f"{{{CORE}}}component":
                            raise Refused(f"{path}: unsupported component element")
                        graph[path,key].append(self._reference(path, component))
            build = model.root.find(f"{{{CORE}}}build")
            if build is not None:
                for item in build:
                    if item.tag != f"{{{CORE}}}item":
                        raise Refused(f"{path}: unsupported build element")
                    self._reference(path, item)
        main_build = self.models[self.main].root.find(f"{{{CORE}}}build")
        if main_build is None or not len(main_build):
            raise Refused("3MF main model contains no build items")
        visiting, done = set(), set()

        def visit(node):
            if node in visiting:
                raise Refused("3MF contains a component cycle")
            if node in done:
                return
            visiting.add(node)
            for child in graph[node]:
                visit(child)
            visiting.remove(node)
            done.add(node)
        try:
            for node in graph:
                visit(node)
        except RecursionError:
            raise Refused("3MF component nesting limit exceeded") from None

    def _project_annotations(self):
        # Per-face data can also live in slicer sidecars (Prusa volume ranges,
        # Bambu text/cut connectors and support points). Ordinary print settings
        # such as seam_position or support_enable are not face references.
        for path, data in self.entries.items():
            lower = path.lower()
            if lower.endswith(('.gcode', '.bgcode')):
                return f"cached toolpaths in {path}; open and re-save an unsliced project first"
            if not lower.startswith("metadata/") or not lower.endswith((".config", ".xml")):
                continue
            if not data.lstrip().startswith(b"<"):
                continue
            root = _xml(data, path)
            for node in root.iter():
                tag = node.tag.rsplit("}",1)[-1].lower()
                keys = {key.rsplit("}",1)[-1].lower() for key in node.attrib}
                if (tag in {"triangle", "facet", "support_points", "text_info", "shape", "emboss"}
                        or keys & {"firstid", "lastid", "triangle_id", "triangleid", "facet_id", "face_id"}
                        or (node.get("key", "").lower() in {"support_points", "seam_points", "paint_supports", "paint_seam", "paint_color"}
                            and node.get("value", "").strip())):
                    return f"topology-dependent annotations in {path}"
                if tag == "cut_id" and node.get("connectors_cnt", "0") != "0":
                    return f"cut connector annotations in {path}"
        return None


def _geometry_section(qname, item, keys, rows, extra_attributes=None):
    prefix = qname.rsplit(b":", 1)[0] + b":" if b":" in qname else b""
    if extra_attributes is None:
        p_str = prefix.decode("ascii")
        q_str = qname.decode("ascii")
        raw_rows = rows.tolist() if hasattr(rows, "tolist") else rows
        if item == b"vertex" and keys == ("x", "y", "z"):
            body = "\n".join(
                f'<{p_str}vertex x="{x!r}" y="{y!r}" z="{z!r}"/>'
                for x, y, z in raw_rows
            )
            return f"<{q_str}>\n{body}\n</{q_str}>".encode("ascii")
        if item == b"triangle" and keys == ("v1", "v2", "v3"):
            body = "\n".join(
                f'<{p_str}triangle v1="{a}" v2="{b}" v3="{c}"/>'
                for a, b, c in raw_rows
            )
            return f"<{q_str}>\n{body}\n</{q_str}>".encode("ascii")
    lines = [b"<" + qname + b">\n"]
    for index, row in enumerate(rows):
        values = (format(value, ".17g") if type(value) is not int else str(value) for value in row)
        attrs = " ".join(f'{key}="{value}"' for key, value in zip(keys, values)).encode("ascii")
        if extra_attributes is not None:
            attrs += b"".join(f' {key}="{value}"'.encode("ascii")
                              for key,value in extra_attributes[index].items())
        lines.append(b"<" + prefix + item + b" " + attrs + b"/>\n")
    lines.append(b"</" + qname + b">")
    return b"".join(lines)


def _check_paint_swatches(mesh, codes, colors):
    # Apply before and after transfer. Spatial reprojection can replace a
    # missing face but cannot establish the meaning of a missing filament.
    for code in set(codes):
        slot = face_paint.SLOT.get(code)
        if slot and (slot > 3 or colors) and not face_paint.swatch(colors, slot):
            raise Refused(f"{mesh.label}: no project swatch for filament {slot}. Check the saved palette.")


def _mapped_triangle_paint(mesh, payload):
    """Map only independently verified whole-triangle Bambu paint states.

    Require a declared project swatch for Maquette's extended slots 4–16.
    Keep slots 1–3 available on earlier files with no saved palette.
    Split selectors depend on corner order and are outside this contract.
    """
    obj = mesh.element
    vertex_elements = obj.find(f"{{{CORE}}}vertices")
    triangle_elements = obj.find(f"{{{CORE}}}triangles")
    if (obj.attrib or len(obj) != 2 or vertex_elements.attrib or triangle_elements.attrib
            or any(set(v.attrib) != {"x","y","z"} or len(v) for v in vertex_elements)):
        raise Refused(f"{mesh.label}: unsupported mesh/vertex extensions prevent safe color transfer")
    source_attrs = []
    for triangle in triangle_elements:
        attrs = {key:value for key,value in triangle.attrib.items() if key not in {"v1","v2","v3"}}
        paint = attrs.get("paint_color")
        slot = face_paint.SLOT.get(paint)
        if (len(triangle) or set(attrs) - {"paint_color"}
                or (paint is not None and slot is None)):
            raise Refused(f"{mesh.label}: paint subdivision, supports, seams or per-corner material data cannot be transferred safely")
        source_attrs.append(attrs)
    provenance = payload.get("_triangle_provenance")
    if not isinstance(provenance, dict) or provenance.get("schema") != 1:
        raise Refused(f"{mesh.label}: validated triangle provenance is required to preserve colors")
    triangles, vertices = payload["triangles"], payload["vertices"]
    sources = provenance.get("triangle_sources")
    corners = provenance.get("triangle_corner_sources")
    vertex_sources = provenance.get("vertex_sources")
    if (not isinstance(sources,list) or len(sources) != len(triangles)
            or not isinstance(corners,list) or len(corners) != len(triangles)
            or not isinstance(vertex_sources,list) or len(vertex_sources) != len(vertices)
            or provenance.get("source_triangle_count") != len(mesh.triangles)):
        raise Refused(f"{mesh.label}: incomplete triangle provenance")
    for original_ids in vertex_sources:
        if (not isinstance(original_ids,list) or any(type(i) is not int or not 0 <= i < len(mesh.vertices)
                                                   for i in original_ids)):
            raise Refused(f"{mesh.label}: invalid vertex provenance")
    span = math.sqrt(sum((max(v[axis] for v in mesh.vertices)-min(v[axis] for v in mesh.vertices))**2 for axis in range(3)))
    expected_tolerance = max(span*0.000002,1e-12)
    declared_tolerance = provenance.get("repair_tolerance")
    if (type(declared_tolerance) not in (int,float) or not math.isfinite(declared_tolerance)
            or not math.isclose(declared_tolerance,expected_tolerance,rel_tol=1e-5,abs_tol=1e-12)):
        raise Refused(f"{mesh.label}: provenance repair tolerance does not match the bounded repair scale")
    float32_allowance = max(max(abs(coordinate) for vertex in mesh.vertices for coordinate in vertex)*2**-23,1e-12)
    bound = 2*declared_tolerance + float32_allowance
    declared_movement = provenance.get("max_vertex_displacement")
    if (type(declared_movement) not in (int,float) or not math.isfinite(declared_movement)
            or not 0 <= declared_movement <= bound):
        raise Refused(f"{mesh.label}: provenance exceeds the bounded local repair displacement")
    largest_movement = 0.0
    mapped = []
    for face_id, source in enumerate(sources):
        if source is None:
            mapped.append(None)
            continue
        if type(source) is not int or not 0 <= source < len(source_attrs):
            raise Refused(f"{mesh.label}: invalid source triangle provenance")
        order = corners[face_id]
        if not isinstance(order,list) or any(type(index) is not int for index in order) or sorted(order) != [0,1,2]:
            raise Refused(f"{mesh.label}: ambiguous source triangle corners")
        for vertex_id, old_corner in zip(triangles[face_id], order):
            old_vertex = mesh.triangles[source][old_corner]
            if old_vertex not in vertex_sources[vertex_id]:
                raise Refused(f"{mesh.label}: triangle provenance does not match source vertex identities")
            movement = math.dist(vertices[vertex_id], mesh.vertices[old_vertex])
            largest_movement = max(largest_movement,movement)
            if movement > bound:
                raise Refused(f"{mesh.label}: color provenance exceeds the bounded local repair displacement")
        mapped.append(dict(source_attrs[source]))
    active_sources = {source for source in sources if source is not None}
    removed = provenance.get("removed_source_faces")
    if not isinstance(removed,list) or set(removed) != set(range(len(mesh.triangles))) - active_sources:
        raise Refused(f"{mesh.label}: removed-face provenance is incomplete")
    duplicates = defaultdict(list)
    for index, triangle in enumerate(mesh.triangles):
        duplicates[tuple(sorted(tuple(mesh.vertices[v]) for v in triangle))].append(index)
    for indices in duplicates.values():
        colors = {tuple(source_attrs[index].items()) for index in indices}
        if len(colors) > 1 and any(index in active_sources for index in indices):
            raise Refused(f"{mesh.label}: surviving duplicate source triangles have conflicting colors")
    edges = defaultdict(list)
    for face_id, (a,b,c) in enumerate(triangles):
        for edge in ((a,b),(b,c),(c,a)):
            edges[tuple(sorted(edge))].append(face_id)
    adjacency = defaultdict(set)
    for face_ids in edges.values():
        if len(face_ids) != 2:
            raise Refused(f"{mesh.label}: paint transfer requires a closed manifold mesh")
        left,right = face_ids
        adjacency[left].add(right)
        adjacency[right].add(left)
    unknown = {index for index, attrs in enumerate(mapped) if attrs is None}
    new_count, patches = len(unknown), 0
    while unknown:
        todo, patch, boundary = [next(iter(unknown))], set(), set()
        while todo:
            current = todo.pop()
            if current not in unknown:
                continue
            unknown.remove(current)
            patch.add(current)
            for neighbor in adjacency[current]:
                if sources[neighbor] is None:
                    if neighbor in unknown:
                        todo.append(neighbor)
                else:
                    boundary.add(tuple(mapped[neighbor].items()))
        if len(boundary) != 1:
            raise Refused(f"{mesh.label}: new hole triangles meet ambiguous neighboring colors; color transfer was refused")
        attrs = dict(next(iter(boundary)))
        for face_id in patch:
            mapped[face_id] = dict(attrs)
        patches += 1
    return mapped, [f"Preserved source colors on {len(triangles)-new_count} surviving triangles using verified face/corner provenance; {new_count} new hole triangles in {patches} patch(es) inherited unanimous boundary colors. Maximum mapped vertex displacement: {largest_movement:.9g} model units."]


def _reprojected_triangle_paint(mesh, payload):
    """Opt-in spatial/Z-band paint_color transfer for repaired Bambu 3MF meshes.

    Only ``paint_color`` attributes are transferred. Non-paint annotations
    (supports, seams, per-corner materials, vertex/mesh extensions) are still
    refused.
    """
    obj = mesh.element
    vertex_elements = obj.find(f"{{{CORE}}}vertices")
    triangle_elements = obj.find(f"{{{CORE}}}triangles")
    if (obj.attrib or len(obj) != 2 or vertex_elements.attrib or triangle_elements.attrib
            or any(set(v.attrib) != {"x", "y", "z"} or len(v) for v in vertex_elements)):
        raise Refused(f"{mesh.label}: unsupported mesh/vertex extensions prevent safe color transfer")
    source_paint_colors = []
    for triangle in triangle_elements:
        attrs = {key: value for key, value in triangle.attrib.items() if key not in {"v1", "v2", "v3"}}
        if len(triangle) or set(attrs) - {"paint_color"}:
            raise Refused(f"{mesh.label}: supports, seams or per-corner material data cannot be transferred by paint reprojection")
        source_paint_colors.append(attrs.get("paint_color"))
    try:
        from .paint_transfer import reproject_triangle_paint
    except ModuleNotFoundError as exc:
        if exc.name != "numpy":
            raise
        raise Refused(f"{mesh.label}: paint reprojection requires NumPy. "
                      "Install the 'manifold' extra to enable this option.") from None
    try:
        return reproject_triangle_paint(
            mesh.vertices,
            mesh.triangles,
            source_paint_colors,
            payload["vertices"],
            payload["triangles"],
        )
    except ValueError as exc:
        raise Refused(f"{mesh.label}: paint reprojection failed ({exc})") from None


def _patch_sparse_vertices(orig_slice, qname, orig_np, new_np, np):
    """If only a tiny fraction of vertices changed, splice only those <vertex> tags in-place.

    Returns `(patched_bytes, diff_indices)` or `(None, None)` when full serialization is needed.
    """
    if orig_np is None or new_np.shape != orig_np.shape:
        return None, None
    diff_idx = np.flatnonzero(np.any(orig_np != new_np, axis=1))
    if len(diff_idx) == 0:
        return orig_slice, diff_idx
    if len(diff_idx) > max(2048, int(len(orig_np) * 0.05)):
        return None, None
    prefix = qname.rsplit(b":", 1)[0] + b":" if b":" in qname else b""
    p_str = prefix.decode("ascii")
    tag_re = re.compile(rb"<" + re.escape(prefix) + rb'vertex\b[^>]*/>')
    wanted = set(int(i) for i in diff_idx.tolist())
    max_idx = int(diff_idx[-1])
    out_parts = []
    cursor = 0
    matched = 0
    for idx, m in enumerate(tag_re.finditer(orig_slice)):
        if idx in wanted:
            x, y, z = new_np[idx].tolist()
            out_parts.append(orig_slice[cursor:m.start()])
            out_parts.append(f'<{p_str}vertex x="{x!r}" y="{y!r}" z="{z!r}"/>'.encode("ascii"))
            cursor = m.end()
            matched += 1
            if idx >= max_idx:
                break
    if matched != len(wanted):
        return None, None
    out_parts.append(orig_slice[cursor:])
    return b"".join(out_parts), diff_idx


def _verify_sparse_vertices_block(saved_data, orig_data, span_start, span_end, patched, qname, diff_idx, expected_v):
    """Verify a sparse-spliced <vertices> block on disk without re-regexing 500k untouched vertices."""
    new_end = span_start + len(patched)
    if saved_data[:span_start] != orig_data[:span_start] or saved_data[new_end:] != orig_data[span_end:]:
        return False
    if saved_data[span_start:new_end] != patched:
        return False
    prefix = qname.rsplit(b":", 1)[0] + b":" if b":" in qname else b""
    p_str = prefix.decode("ascii")
    for idx in diff_idx.tolist():
        x, y, z = expected_v[idx].tolist()
        tag = f'<{p_str}vertex x="{x!r}" y="{y!r}" z="{z!r}"/>'.encode("ascii")
        if tag not in patched:
            return False
    return True


def _verify_vertices_block(data, span_start, qname, expected_v, np):
    """Fast readback parser for a single updated <vertices> block."""
    open_tag = b"<" + qname + b">"
    close_tag = b"</" + qname + b">"
    if not data.startswith(open_tag, span_start):
        return False
    body_start = span_start + len(open_tag)
    body_end = data.find(close_tag, body_start)
    if body_end < 0:
        return False
    prefix = qname.rsplit(b":", 1)[0] + b":" if b":" in qname else b""
    v_re = re.compile(
        rb"<" + re.escape(prefix) + rb'vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/>'
    )
    v_sub, n_v = v_re.subn(rb" \1 \2 \3 ", data[body_start:body_end])
    if n_v != len(expected_v) or v_sub.translate(None, b"0123456789eE.+-\t\r\n "):
        return False
    parsed = np.fromstring(v_sub, dtype=np.float64, sep=" ")
    if len(parsed) != n_v * 3:
        return False
    return bool(np.array_equal(parsed.reshape(n_v, 3), expected_v))


def repair(src, dst, repair_mesh, *, triangle_provenance=False, discard_missing_cached_toolpaths=False,
           reproject_paint=False, extra_entry_overrides=None, drop_cached_gcode=False):
    """Repair every resource using callback(payload, label), then atomically write.

    Callback output must have vertices/triangles and already have passed the
    repair engine's saved/reloaded geometry validation. Any refusal/exception
    leaves both the input and an existing destination untouched.
    """
    if os.path.realpath(src) == os.path.realpath(dst):
        raise Refused("the output would overwrite the input")
    package = Package(src, discard_missing_cached_toolpaths=discard_missing_cached_toolpaths)
    original_entries = package.original_entries
    notes = list(package.notes)
    replacements = defaultdict(list)
    expected = {}
    changed = 0
    only_vertices_changed = True
    vertex_check_targets = []
    vertices = faces = 0
    project_annotations = package._project_annotations()
    colors = face_paint.project_palette(package.entries.get(face_paint.SETTINGS))
    expected_paint = {}
    for mesh in package.meshes:
        use_fast_np = (mesh._vertices_np is not None and mesh._triangles_np is not None
                       and not mesh.topology_annotations and mesh.triangle_count >= 5_000)
        if use_fast_np:
            in_payload = {
                "_vertices_np": mesh._vertices_np,
                "_triangles_np": mesh._triangles_np,
                "_prefer_binary": True,
            }
        else:
            in_payload = {
                "vertices": [list(row) for row in mesh.vertices],
                "triangles": [list(row) for row in mesh.triangles],
            }
        payload = repair_mesh(in_payload, mesh.label)
        validate_geometry(payload, mesh.label)
        has_np_out = payload.get("_vertices_np") is not None and payload.get("_triangles_np") is not None
        if has_np_out:
            np = _try_numpy()
            vv_np = np.asarray(payload["_vertices_np"], dtype=np.float64)
            tt_np = np.asarray(payload["_triangles_np"], dtype=np.int64)
            expected[mesh.model_path, mesh.object_id] = ("np", vv_np, tt_np)
            vertices += int(vv_np.shape[0])
            faces += int(tt_np.shape[0])
            if (mesh._vertices_np is not None and mesh._triangles_np is not None
                    and np.array_equal(vv_np, mesh._vertices_np)
                    and np.array_equal(tt_np, mesh._triangles_np)):
                continue
            vv, tt = vv_np, tt_np
        else:
            vv, tt = payload["vertices"], payload["triangles"]
            expected[mesh.model_path, mesh.object_id] = ("list", vv, tt)
            vertices += len(vv)
            faces += len(tt)
            if vv == mesh.vertices and tt == mesh.triangles:
                continue
        mapped_attrs = None
        if mesh.topology_annotations:
            if not triangle_provenance and not reproject_paint:
                raise Refused(f"{mesh.label}: repair would invalidate per-triangle paint, supports, seams, materials or mesh extension data; repair the unpainted source mesh first")
            # Object-level extension payloads are still outside the paint-only
            # transfer contract, even when the triangle attributes are known.
            original_object = package.models[mesh.model_path].objects[mesh.object_id]
            safe = {"id","type","name","partnumber","pid","pindex",f"{{{PRODUCTION}}}UUID"}
            if (set(original_object.attrib)-safe
                    or any(child.tag not in (f"{{{CORE}}}mesh",f"{{{CORE}}}metadata") for child in original_object)
                    or any(re.search(r"paint|support|seam|triangle|facet|vertex|indices", child.get("name", ""), re.I)
                           for child in original_object.findall(f"{{{CORE}}}metadata"))):
                raise Refused(f"{mesh.label}: object extension data cannot be transferred safely")
            nodes = mesh.element.find(f"{{{CORE}}}triangles")
            _check_paint_swatches(mesh, (n.get("paint_color") for n in nodes), colors)
            if triangle_provenance and not reproject_paint:
                mapped_attrs, paint_notes = _mapped_triangle_paint(mesh, payload)
            elif triangle_provenance and isinstance(payload.get("_triangle_provenance"), dict):
                try:
                    mapped_attrs, paint_notes = _mapped_triangle_paint(mesh, payload)
                except Refused:
                    mapped_attrs, paint_notes = _reprojected_triangle_paint(mesh, payload)
            else:
                mapped_attrs, paint_notes = _reprojected_triangle_paint(mesh, payload)
            notes.extend(paint_notes)
            expected_paint[mesh.model_path, mesh.object_id] = [
                attrs.get("paint_color") for attrs in mapped_attrs]
            _check_paint_swatches(mesh, expected_paint[mesh.model_path, mesh.object_id], colors)
        if project_annotations:
            raise Refused(f"{mesh.label}: repair would invalidate {project_annotations}")
        changed += 1
        np = _try_numpy()
        verts_unchanged = (
            has_np_out and np is not None and mesh._vertices_np is not None
            and np.array_equal(vv, mesh._vertices_np)
        )
        tris_unchanged = (
            has_np_out and np is not None and mesh._triangles_np is not None
            and mapped_attrs is None
            and np.array_equal(tt, mesh._triangles_np)
        )
        for kind, rows, item, keys, skip in (
            ("vertices", vv, b"vertex", ("x", "y", "z"), verts_unchanged),
            ("triangles", tt, b"triangle", ("v1", "v2", "v3"), tris_unchanged),
        ):
            if skip:
                continue
            begin, end, qname = mesh.spans[kind]
            if kind == "triangles":
                only_vertices_changed = False
            patched, sparse_diff = None, None
            if kind == "vertices" and has_np_out and np is not None and mapped_attrs is None:
                patched, sparse_diff = _patch_sparse_vertices(
                    package.entries[mesh.model_path][begin:end], qname, mesh._vertices_np, vv, np
                )
            if patched is None:
                patched = _geometry_section(qname, item, keys, rows,
                    mapped_attrs if kind == "triangles" else None)
            if kind == "vertices" and has_np_out and np is not None:
                vertex_check_targets.append((mesh.model_path, begin, end, patched, qname, sparse_diff, vv))
            replacements[mesh.model_path].append((begin, end, patched))
        if not has_np_out or not tris_unchanged:
            only_vertices_changed = False
    output_entries = dict(package.entries)
    for path, edits in replacements.items():
        data = output_entries[path]
        for begin, end, replacement in sorted(edits, reverse=True):
            data = data[:begin] + replacement + data[end:]
        output_entries[path] = data
    # Slicer mesh_stat / face_count data is a historical diagnostic, not a
    # per-triangle assignment. Remove only those stale diagnostic elements if
    # triangle counts changed; all placement/material/print settings survive.
    if changed and "Metadata/model_settings.config" in output_entries:
        path = "Metadata/model_settings.config"
        root = _xml(output_entries[path], path)
        edited = False
        for parent in root.iter():
            for child in list(parent):
                if child.tag == "mesh_stat" or (child.tag == "metadata" and "face_count" in child.attrib):
                    parent.remove(child)
                    edited = True
        if edited:
            output_entries[path] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if extra_entry_overrides:
        for ov_name, ov_bytes in extra_entry_overrides.items():
            output_entries[ov_name] = ov_bytes
    kept_infos = []
    for info in package.infos:
        if drop_cached_gcode and info.filename.lower().endswith((".gcode", ".gcode.md5")):
            output_entries.pop(info.filename, None)
            continue
        kept_infos.append(info)
    dest_dir = os.path.dirname(os.path.abspath(dst))
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".object-healer-", suffix=".3mf", dir=dest_dir)
        use_fast_zip = faces >= 50_000
        with os.fdopen(fd, "w+b") as stream:
            zip_kwargs = {"compresslevel": 1} if use_fast_zip else {}
            with zipfile.ZipFile(stream, "w", **zip_kwargs) as archive:
                archive.comment = package.comment
                written_names = set()
                for info in kept_infos:
                    written_names.add(info.filename)
                    if use_fast_zip and info.compress_type == zipfile.ZIP_DEFLATED:
                        archive.writestr(info, output_entries[info.filename], compresslevel=1)
                    else:
                        archive.writestr(info, output_entries[info.filename])
                for ov_name, ov_bytes in (extra_entry_overrides or {}).items():
                    if ov_name not in written_names:
                        archive.writestr(ov_name, ov_bytes, compresslevel=1 if use_fast_zip else None)
            stream.flush()
            os.fsync(stream.fileno())
        # Read the actual newly written package, verify CRCs, every reference,
        # all retained member bytes, and every saved mesh. Success refers to
        # this artifact, never the callback's in-memory result alone.
        np = _try_numpy()
        if changed == 0 and faces >= 50_000:
            # Every member was written byte-for-byte identical to the already-parsed
            # source package; verify ZIP integrity, CRCs, and exact bytes on disk.
            with zipfile.ZipFile(temporary) as check_z:
                saved_entries = {info.filename: check_z.read(info) for info in check_z.infolist()}
            if saved_entries != output_entries:
                raise Refused("saved 3MF package differs from the checked entries")
        elif (changed > 0 and only_vertices_changed and faces >= 50_000
              and np is not None and len(vertex_check_targets) == changed
              and all(len(edits) == 1 for edits in replacements.values())):
            # Only <vertices> changed; verify ZIP CRCs, exact archive bytes, and
            # round-trip parse of every written <vertices> section.
            with zipfile.ZipFile(temporary) as check_z:
                saved_entries = {info.filename: check_z.read(info) for info in check_z.infolist()}
            if saved_entries != output_entries:
                raise Refused("saved 3MF package differs from the checked entries")
            for mpath, span_start, span_end, patched_blk, qname, sparse_diff, exp_v in vertex_check_targets:
                if sparse_diff is not None:
                    ok_v = _verify_sparse_vertices_block(
                        saved_entries[mpath], package.entries[mpath], span_start, span_end,
                        patched_blk, qname, sparse_diff, exp_v,
                    )
                else:
                    ok_v = _verify_vertices_block(saved_entries[mpath], span_start, qname, exp_v, np)
                if not ok_v:
                    raise Refused(f"{mpath}: saved 3MF geometry does not match the repaired mesh")
        else:
            saved = Package(temporary)
            if saved.entries != output_entries:
                raise Refused("saved 3MF package differs from the checked entries")
            for mesh in saved.meshes:
                wanted = expected.get((mesh.model_path, mesh.object_id))
                if wanted is None:
                    raise Refused(f"{mesh.label}: saved 3MF geometry does not match the repaired mesh")
                paint = expected_paint.get((mesh.model_path, mesh.object_id))
                if paint is not None:
                    nodes = mesh.element.find(f"{{{CORE}}}triangles")
                    if not mesh.topology_annotations:
                        if any(paint):
                            raise Refused(f"{mesh.label}: saved 3MF lost triangle paint")
                    elif nodes is None or [n.get("paint_color") for n in nodes] != paint:
                        raise Refused(f"{mesh.label}: saved 3MF paint differs from the checked assignments")
                kind_w, w_v, w_t = wanted
                if kind_w == "np" and np is not None and mesh._vertices_np is not None and mesh._triangles_np is not None:
                    if not (np.array_equal(w_v, mesh._vertices_np) and np.array_equal(w_t, mesh._triangles_np)):
                        raise Refused(f"{mesh.label}: saved 3MF geometry does not match the repaired mesh")
                else:
                    w_v_list = w_v.tolist() if hasattr(w_v, "tolist") else w_v
                    w_t_list = w_t.tolist() if hasattr(w_t, "tolist") else w_t
                    if (w_v_list, w_t_list) != (mesh.vertices, mesh.triangles):
                        raise Refused(f"{mesh.label}: saved 3MF geometry does not match the repaired mesh")
                    validate_geometry(mesh.payload(), mesh.label)
        os.replace(temporary, dst)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return RepairSummary(vertices, faces, len(package.meshes), changed,
                         sum(output_entries.get(name) == data for name, data in original_entries.items()),
                         tuple(sorted({mesh.unit for mesh in package.meshes})), notes)
