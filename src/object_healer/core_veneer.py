"""Core & Veneer mesh generator and arbitrary-shape 3MF wrapper for Fettle.

Creates an inward-offset (eroded) core mesh inside any 3D shape or multi-part 3MF
component and registers it as a Bambu Studio `modifier_part` assigned to the core
filament (e.g., Black), leaving only a thin outer veneer of the surface color(s).
Also wraps raw `.stl` / `.obj` meshes into Bambu Studio `.3mf` projects so any
arbitrary shape can be given a colored core and outer veneer.
"""
from __future__ import annotations

from dataclasses import dataclass
import html
import json
import math
from pathlib import Path
import re
import struct
import uuid
import zipfile

from . import plate_fill as pf


@dataclass
class CorePart:
    core_id: str
    parent_part_id: str
    model_path: str
    name: str
    extruder: str
    face_count: int
    verts: list[tuple[float, float, float]]


def resolve_core_slot(colours: list[str] | None, preferred: str | None = None) -> str:
    """Return the 1-based filament slot for the inner core (defaulting to Black)."""
    if preferred and preferred not in ("auto", "black"):
        return str(preferred)
    for idx, c in enumerate(colours or []):
        s = str(c).strip().lstrip("#")
        if len(s) >= 6:
            try:
                r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
                if max(r, g, b) < 55:
                    return str(idx + 1)
            except ValueError:
                pass
    return "2" if len(colours or []) >= 2 else "1"


def make_inset_core(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    veneer_xy: float = 0.8,
    veneer_z: float | None = None,
) -> list[tuple[float, float, float]] | None:
    """Compute a watertight, mitered, flip-guarded inward-offset core mesh."""
    if not verts or not tris or veneer_xy <= 0.0:
        return None
    vz = veneer_z if veneer_z is not None else min(veneer_xy, 0.8)
    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    zs = [v[2] for v in verts]
    x0, x1, y0, y1, z0, z1 = min(xs), max(xs), min(ys), max(ys), min(zs), max(zs)
    if (x1 - x0) <= 2.2 * veneer_xy or (y1 - y0) <= 2.2 * veneer_xy or (z1 - z0) <= 2.2 * vz:
        return None

    pos_key = lambda p: (round(p[0], 4), round(p[1], 4), round(p[2], 4))
    key_norms: dict[tuple[float, float, float], dict[tuple[float, float, float], tuple[float, float, float]]] = {}
    orig_fnorms: list[tuple[float, float, float]] = []
    for v1, v2, v3 in tris:
        p1, p2, p3 = verts[v1], verts[v2], verts[v3]
        ux, uy, uz = p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]
        vx, vy, vz_e = p3[0] - p1[0], p3[1] - p1[1], p3[2] - p1[2]
        nx, ny, nz = uy * vz_e - uz * vy, uz * vx - ux * vz_e, ux * vy - uy * vx
        fl = math.hypot(nx, ny, nz)
        fn = (nx / fl, ny / fl, nz / fl) if fl > 1e-12 else (0.0, 0.0, 0.0)
        orig_fnorms.append(fn)
        if fl > 1e-12:
            rfn = (round(fn[0], 2), round(fn[1], 2), round(fn[2], 2))
            for vi in (v1, v2, v3):
                key_norms.setdefault(pos_key(verts[vi]), {})[rfn] = fn

    key_disp: dict[tuple[float, float, float], tuple[float, float, float]] = {}
    for k, bucket in key_norms.items():
        fns = list(bucket.values())
        sx = sum(n[0] for n in fns)
        sy = sum(n[1] for n in fns)
        sz = sum(n[2] for n in fns)
        l = math.hypot(sx, sy, sz)
        if l <= 1e-9:
            key_disp[k] = (0.0, 0.0, 0.0)
            continue
        mx, my, mz = sx / l, sy / l, sz / l
        avg_dot = sum(abs(mx * n[0] + my * n[1] + mz * n[2]) for n in fns) / len(fns)
        miter = min(1.45, 1.0 / max(0.5, avg_dot))
        key_disp[k] = (-veneer_xy * miter * mx, -veneer_xy * miter * my, -vz * miter * mz)

    v_keys = [pos_key(v) for v in verts]
    key_scale: dict[tuple[float, float, float], float] = {k: 1.0 for k in key_disp}
    for _pass in range(3):
        flipped = 0
        for (v1, v2, v3), fn in zip(tris, orig_fnorms):
            if fn == (0.0, 0.0, 0.0):
                continue
            k1, k2, k3 = v_keys[v1], v_keys[v2], v_keys[v3]
            d1, d2, d3 = key_disp.get(k1, (0.0, 0.0, 0.0)), key_disp.get(k2, (0.0, 0.0, 0.0)), key_disp.get(k3, (0.0, 0.0, 0.0))
            s1, s2, s3 = key_scale.get(k1, 1.0), key_scale.get(k2, 1.0), key_scale.get(k3, 1.0)
            q1 = (verts[v1][0] + s1 * d1[0], verts[v1][1] + s1 * d1[1], verts[v1][2] + s1 * d1[2])
            q2 = (verts[v2][0] + s2 * d2[0], verts[v2][1] + s2 * d2[1], verts[v2][2] + s2 * d2[2])
            q3 = (verts[v3][0] + s3 * d3[0], verts[v3][1] + s3 * d3[1], verts[v3][2] + s3 * d3[2])
            ux, uy, uz = q2[0] - q1[0], q2[1] - q1[1], q2[2] - q1[2]
            vx, vy, vz_e = q3[0] - q1[0], q3[1] - q1[1], q3[2] - q1[2]
            nx, ny, nz = uy * vz_e - uz * vy, uz * vx - ux * vz_e, ux * vy - uy * vx
            if nx * fn[0] + ny * fn[1] + nz * fn[2] <= 0.0:
                flipped += 1
                for k in (k1, k2, k3):
                    key_scale[k] = key_scale.get(k, 1.0) * 0.5
        if not flipped:
            break

    cx0, cx1 = x0 + veneer_xy, x1 - veneer_xy
    cy0, cy1 = y0 + veneer_xy, y1 - veneer_xy
    cz0, cz1 = z0 + vz, z1 - vz
    out: list[tuple[float, float, float]] = []
    for v, k in zip(verts, v_keys):
        d = key_disp.get(k, (0.0, 0.0, 0.0))
        s = key_scale.get(k, 1.0)
        out.append((
            min(cx1, max(cx0, v[0] + s * d[0])),
            min(cy1, max(cy0, v[1] + s * d[1])),
            min(cz1, max(cz0, v[2] + s * d[2])),
        ))
    return out


def core_part_xml(cp: CorePart) -> str:
    """Format a Bambu Studio `modifier_part` XML block for `Metadata/model_settings.config`."""
    ename = html.escape(cp.name, quote=True)
    fc_line = (
        f'      <mesh_stat face_count="{cp.face_count}" edges_fixed="0" '
        f'degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
        if cp.face_count else ""
    )
    return (
        f'    <part id="{cp.core_id}" subtype="modifier_part">\n'
        f'      <metadata key="name" value="{ename}"/>\n'
        f'      <metadata key="extruder" value="{cp.extruder}"/>\n'
        f'      <metadata key="wall_loops" value="1"/>\n'
        f'      <metadata key="top_shell_layers" value="0"/>\n'
        f'      <metadata key="bottom_shell_layers" value="0"/>\n'
        f'{fc_line}'
        f'    </part>'
    )


def build_core_parts(
    z: zipfile.ZipFile,
    targets: list[tuple[str, str, str, str]],
    core_extruder: str,
    veneer_xy: float = 0.8,
) -> tuple[dict[str, str], dict[str, CorePart]]:
    """Build inset core `<object>` entries for target parts `(model_path, part_id, name, outer_ext)`.

    Returns `(updated_model_xml_by_path, core_part_by_parent_part_id)`.
    """
    model_texts: dict[str, str] = {}
    max_id = 50
    for info in z.infolist():
        if info.filename.endswith(".model"):
            txt = z.read(info.filename).decode("utf-8")
            model_texts[info.filename] = txt
            for m in re.findall(r'<object\b[^>]*\bid="(\d+)"', txt):
                max_id = max(max_id, int(m))

    next_id = max_id + 100
    core_by_part: dict[str, CorePart] = {}
    appended_by_file: dict[str, list[str]] = {}

    for model_path, part_id, name, outer_ext in targets:
        if str(outer_ext) == str(core_extruder):
            continue
        mpath = model_path.lstrip("/")
        txt = model_texts.get(mpath)
        if not txt:
            continue
        obj_m = re.search(rf'<object\b[^>]*\bid="{re.escape(part_id)}"[^>]*>(.*?)</object>', txt, re.S)
        if not obj_m:
            continue
        blk = obj_m.group(1)
        verts = [
            (float(x), float(y), float(zz))
            for x, y, zz in re.findall(r'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"', blk)
        ]
        tris_idx = [
            (int(a), int(b), int(c))
            for a, b, c in re.findall(r'<triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"', blk)
        ]
        tris_raw = re.findall(r"<triangle\b[^>]*/>", blk)
        inset = make_inset_core(verts, tris_idx, veneer_xy=veneer_xy)
        if not inset or not tris_raw:
            continue
        next_id += 1
        cid = str(next_id)
        with_uuid = "xmlns:p=" in txt
        uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
        v_lines = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in inset)
        t_lines = "\n".join(f"     {t}" for t in tris_raw)
        obj_xml = (
            f'  <object id="{cid}"{uid} type="model">\n'
            f'   <mesh>\n    <vertices>\n{v_lines}\n    </vertices>\n'
            f'    <triangles>\n{t_lines}\n    </triangles>\n   </mesh>\n  </object>'
        )
        appended_by_file.setdefault(mpath, []).append(obj_xml)
        core_by_part[part_id] = CorePart(
            cid, part_id, mpath, f"{name} (core)", str(core_extruder), len(tris_raw), inset
        )

    updated: dict[str, str] = {}
    for mpath, blocks in appended_by_file.items():
        orig = model_texts[mpath]
        res_end = re.search(r"[ \t]*</resources>", orig)
        if res_end:
            updated[mpath] = orig[:res_end.start()] + "\n".join(blocks) + "\n" + orig[res_end.start():]
    return updated, core_by_part


def read_raw_mesh(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Read an ASCII/binary `.stl` or Wavefront `.obj` into `(verts, tris)` in pure Python."""
    ext = path.suffix.lower()
    raw = path.read_bytes()
    if ext == ".obj":
        verts: list[tuple[float, float, float]] = []
        tris: list[tuple[int, int, int]] = []
        for line in raw.decode("utf-8", errors="ignore").splitlines():
            parts = line.strip().split()
            if not parts:
                continue
            if parts[0] == "v" and len(parts) >= 4:
                verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
            elif parts[0] == "f" and len(parts) >= 4:
                idx = [int(p.split("/")[0]) - 1 for p in parts[1:]]
                for k in range(1, len(idx) - 1):
                    tris.append((idx[0], idx[k], idx[k + 1]))
        return verts, tris

    # STL (ASCII or binary)
    text_head = raw[:256].decode("utf-8", errors="ignore").lstrip()
    if text_head.lower().startswith("solid") and b"facet" in raw[:2048]:
        v_map: dict[tuple[float, float, float], int] = {}
        verts, tris = [], []
        cur: list[int] = []
        for m in re.finditer(r"vertex\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)", raw.decode("utf-8", errors="ignore")):
            pt = (round(float(m.group(1)), 5), round(float(m.group(2)), 5), round(float(m.group(3)), 5))
            vi = v_map.get(pt)
            if vi is None:
                vi = len(verts)
                verts.append(pt)
                v_map[pt] = vi
            cur.append(vi)
            if len(cur) == 3:
                tris.append((cur[0], cur[1], cur[2]))
                cur = []
        if tris:
            return verts, tris

    if len(raw) >= 84:
        n_tri = struct.unpack_from("<I", raw, 80)[0]
        if 84 + n_tri * 50 <= len(raw):
            v_map = {}
            verts, tris = [], []
            off = 84
            for _ in range(n_tri):
                vals = struct.unpack_from("<12fH", raw, off)
                off += 50
                tri_i = []
                for j in (3, 6, 9):
                    pt = (round(vals[j], 5), round(vals[j + 1], 5), round(vals[j + 2], 5))
                    vi = v_map.get(pt)
                    if vi is None:
                        vi = len(verts)
                        verts.append(pt)
                        v_map[pt] = vi
                    tri_i.append(vi)
                tris.append((tri_i[0], tri_i[1], tri_i[2]))
            return verts, tris
    raise pf.FillError(f"Could not parse mesh from {path.name}.")


def wrap_mesh_as_3mf(mesh_path: Path, out_3mf: Path | None = None, colours: list[str] | None = None) -> Path:
    """Wrap a standalone `.stl` or `.obj` mesh into a Bambu Studio `.3mf` project."""
    verts, tris = read_raw_mesh(mesh_path)
    if not verts or not tris:
        raise pf.FillError(f"{mesh_path.name} has no triangles.")
    xs, ys, zs = [v[0] for v in verts], [v[1] for v in verts], [v[2] for v in verts]
    cx, cy, z0 = (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5, min(zs)
    c_verts = [(x - cx, y - cy, z - z0) for x, y, z in verts]
    v_xml = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in c_verts)
    t_xml = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    stem = html.escape(mesh_path.stem, quote=True)
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
        ' <resources>\n'
        f'  <object id="2" p:UUID="{uuid.uuid4()}" type="model">\n'
        '   <components>\n'
        f'    <component p:path="/3D/Objects/object_1.model" objectid="1" p:UUID="{uuid.uuid4()}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
        '   </components>\n  </object>\n </resources>\n'
        f' <build p:UUID="{uuid.uuid4()}">\n'
        f'  <item objectid="2" p:UUID="{uuid.uuid4()}" transform="1 0 0 0 1 0 0 0 1 165 160 0" printable="1"/>\n'
        ' </build>\n</model>\n'
    )
    obj1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
        ' <resources>\n'
        f'  <object id="1" p:UUID="{uuid.uuid4()}" type="model">\n'
        f'   <mesh>\n    <vertices>\n{v_xml}\n    </vertices>\n    <triangles>\n{t_xml}\n    </triangles>\n   </mesh>\n'
        '  </object>\n </resources>\n</model>\n'
    )
    mset_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        '  <object id="2">\n'
        f'    <metadata key="name" value="{stem}"/>\n'
        '    <metadata key="extruder" value="1"/>\n'
        '    <part id="1" subtype="normal_part">\n'
        f'      <metadata key="name" value="{stem}"/>\n'
        '      <metadata key="extruder" value="1"/>\n'
        f'      <mesh_stat face_count="{len(tris)}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
        '    </part>\n  </object>\n'
        '  <plate>\n    <metadata key="plater_id" value="1"/>\n    <metadata key="plater_name" value="Plate 1"/>\n'
        '    <model_instance>\n      <metadata key="object_id" value="2"/>\n      <metadata key="instance_id" value="0"/>\n'
        '      <metadata key="identify_id" value="100"/>\n    </model_instance>\n  </plate>\n'
        '  <assemble>\n   <assemble_item object_id="2" instance_id="0" transform="1 0 0 0 1 0 0 0 1 165 160 0" offset="0 0 0" />\n  </assemble>\n'
        '</config>\n'
    )
    cols = colours or ["#C12E1F", "#161616", "#F4EE2A", "#FFFFFF"]
    pset = {
        "printable_area": ["0x0", "330x0", "330x320", "0x320"],
        "extruder_printable_area": ["0x0,325x0,325x320,0x320", "25x0,330x0,330x320,25x320"],
        "printable_height": "325",
        "printer_model": "Bambu Lab H2C",
        "printer_settings_id": "Bambu Lab H2C 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL H2C",
        "enable_prime_tower": "1",
        "prime_tower_width": "60",
        "wipe_tower_x": ["262.0"],
        "wipe_tower_y": ["257.0"],
        "filament_colour": cols,
    }
    target = out_3mf or mesh_path.with_suffix(".3mf")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(pf.MODEL, model_xml)
        z.writestr("3D/Objects/object_1.model", obj1_xml)
        z.writestr(pf.MSET, mset_xml)
        z.writestr(pf.PSET, json.dumps(pset, indent=4))
    return target


def apply_core_to_single_plan(
    z: zipfile.ZipFile,
    model_txt: str,
    mset_txt: str,
    oid: str,
    name: str,
    core_extruder: str,
    veneer_xy: float = 0.8,
) -> tuple[dict[str, str], str, str]:
    """Add an inset core `modifier_part` to a single-object `pf.Plan` project."""
    obj_m = re.search(rf'<object\b[^>]*\bid="{re.escape(oid)}"[^>]*>(.*?)</object>', model_txt, re.S)
    if not obj_m:
        return {}, model_txt, mset_txt
    body = obj_m.group(1)
    with_uuid = "xmlns:p=" in model_txt
    ext_m = re.search(rf'<object id="{re.escape(oid)}">.*?<metadata key="extruder" value="([^"]*)"', mset_txt, re.S)
    outer_ext = ext_m.group(1) if ext_m else "1"
    if str(outer_ext) == str(core_extruder):
        return {}, model_txt, mset_txt

    comp_tags = re.findall(r"<component\b[^>]*>", body)
    if comp_tags:
        at = dict(pf.ATTR.findall(comp_tags[0]))
        c_path = at.get("p:path", "/" + pf.MODEL).lstrip("/")
        c_oid = pf.object_id(at.get("objectid", ""))
        c_xf = at.get("transform", pf.fmt(pf.IDENT))
        updated, core_by_part = build_core_parts(
            z, [(c_path, c_oid, name, outer_ext)], core_extruder, veneer_xy=veneer_xy
        )
        cp = core_by_part.get(c_oid)
        if cp is None:
            return {}, model_txt, mset_txt
        base_m = updated.get(pf.MODEL, model_txt)
        uid = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
        comp_line = f'\n    <component p:path="/{cp.model_path}" objectid="{cp.core_id}"{uid} transform="{c_xf}"/>'
        base_m = re.sub(
            rf'(<object\b[^>]*\bid="{re.escape(oid)}"[^>]*>\s*<components>.*?)(\n[ \t]*</components>)',
            lambda m: m.group(1) + comp_line + m.group(2),
            base_m, flags=re.S, count=1,
        )
        c_xml = core_part_xml(cp)
        if f'<part id="{c_oid}"' in mset_txt:
            mset_txt = re.sub(
                rf'(<part id="{re.escape(c_oid)}"[^>]*>.*?</part>)',
                lambda m: m.group(1) + "\n" + c_xml,
                mset_txt, flags=re.S, count=1,
            )
        else:
            mset_txt = re.sub(
                rf'(<object id="{re.escape(oid)}">.*?)(</object>)',
                lambda m: m.group(1) + c_xml + "\n  " + m.group(2),
                mset_txt, flags=re.S, count=1,
            )
        return updated, base_m, mset_txt

    # Direct <mesh> inside 3D/3dmodel.model
    verts = [(float(x), float(y), float(zz)) for x, y, zz in re.findall(r'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"', body)]
    tris_idx = [(int(a), int(b), int(c)) for a, b, c in re.findall(r'<triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"', body)]
    tris_raw = re.findall(r"<triangle\b[^>]*/>", body)
    inset = make_inset_core(verts, tris_idx, veneer_xy=veneer_xy)
    if not inset or not tris_raw:
        return {}, model_txt, mset_txt
    all_ids = [int(x) for x in re.findall(r'<object\b[^>]*\bid="(\d+)"', model_txt)] or [1]
    sub_id, core_id = str(max(all_ids) + 101), str(max(all_ids) + 102)
    u1 = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    u2 = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    u3 = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    u4 = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    u5 = f' p:UUID="{uuid.uuid4()}"' if with_uuid else ""
    v_lines = "\n".join(f'     <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in inset)
    t_lines = "\n".join(f"     {t}" for t in tris_raw)
    repl_objs = (
        f'  <object id="{sub_id}"{u1} type="model">{body}</object>\n'
        f'  <object id="{core_id}"{u2} type="model">\n'
        f'   <mesh>\n    <vertices>\n{v_lines}\n    </vertices>\n    <triangles>\n{t_lines}\n    </triangles>\n   </mesh>\n  </object>\n'
        f'  <object id="{oid}"{u3} type="model">\n   <components>\n'
        f'    <component p:path="/{pf.MODEL}" objectid="{sub_id}"{u4} transform="{pf.fmt(pf.IDENT)}"/>\n'
        f'    <component p:path="/{pf.MODEL}" objectid="{core_id}"{u5} transform="{pf.fmt(pf.IDENT)}"/>\n'
        f'   </components>\n  </object>'
    )
    model_txt = model_txt[:obj_m.start()] + repl_objs + model_txt[obj_m.end():]
    ename = html.escape(name, quote=True)
    cp = CorePart(core_id, sub_id, pf.MODEL, f"{name} (core)", str(core_extruder), len(tris_raw), inset)
    parts_xml = (
        f'    <part id="{sub_id}" subtype="normal_part">\n'
        f'      <metadata key="name" value="{ename}"/>\n'
        f'      <metadata key="extruder" value="{outer_ext}"/>\n'
        f'    </part>\n' + core_part_xml(cp) + "\n"
    )
    mset_txt = re.sub(
        rf'(<object id="{re.escape(oid)}">.*?)(</object>)',
        lambda m: m.group(1) + parts_xml + "  " + m.group(2),
        mset_txt, flags=re.S, count=1,
    )
    return {}, model_txt, mset_txt
