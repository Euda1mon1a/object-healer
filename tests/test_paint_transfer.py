"""Tests for opt-in spatial and Z-band Bambu paint_color transfer."""
from collections import Counter
import os
from pathlib import Path
import zipfile

import pytest

from object_healer import paint_transfer as pt
from object_healer import three_mf as t

REAL_CAUTION_3MF = str(Path(__file__).resolve().parent / "local_samples" / "repair.3mf")


def _box_mesh(x0, x1, y0, y1, z0, z1):
    """Return outward-wound closed manifold box (vertices, triangles)."""
    verts = [
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ]
    tris = [
        [0, 2, 1], [0, 3, 2],  # bottom (z0)
        [4, 5, 6], [4, 6, 7],  # top (z1)
        [0, 1, 5], [0, 5, 4],  # front (y0)
        [2, 3, 7], [2, 7, 6],  # back (y1)
        [0, 4, 7], [0, 7, 3],  # left (x0)
        [1, 2, 6], [1, 6, 5],  # right (x1)
    ]
    return verts, tris


def _make_3mf(path, vertices, triangles, tri_attrs=None):
    """Write a minimal valid 3MF archive with optional per-triangle attribute strings."""
    tri_attrs = tri_attrs or ["" for _ in triangles]
    v_xml = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    t_xml = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"{(" " + attr) if attr else ""}/>'
        for (a, b, c), attr in zip(triangles, tri_attrs)
    )
    model = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{t.CORE}">'
        f'<resources><object id="1" type="model"><mesh>'
        f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
        f'</mesh></object></resources>'
        f'<build><item objectid="1"/></build></model>'
    ).encode("utf-8")
    types = (
        f'<Types xmlns="{t.CONTENT_TYPES}">'
        f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        f'</Types>'
    ).encode("utf-8")
    rels = (
        f'<Relationships xmlns="{t.REL}">'
        f'<Relationship Id="r1" Type="{t.MODEL_REL}" Target="/3D/3dmodel.model"/>'
        f'</Relationships>'
    ).encode("utf-8")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("3D/3dmodel.model", model)
    return path


def _read_paint_colors(path):
    pkg = t.Package(path)
    tris = pkg.meshes[0].element.find(f"{{{t.CORE}}}triangles")
    return [tri.get("paint_color") for tri in tris]


# --- 1. Bambu hex decoder and whole-triangle validation ---


def test_decode_bambu_paint_whole_and_subdivided():
    assert pt.decode_bambu_paint(None) == Counter({None: 1})
    assert pt.decode_bambu_paint("") == Counter({None: 1})
    assert pt.decode_bambu_paint("4") == Counter({"4": 1})
    assert pt.decode_bambu_paint("8") == Counter({"8": 1})
    assert pt.decode_bambu_paint("0C") == Counter({"0C": 1})
    assert pt.decode_bambu_paint("1C") == Counter({"1C": 1})
    # Real Bambu subdivided strings from caution_elf_mess.3mf:
    assert pt.decode_bambu_paint("04003") == Counter({None: 3, "4": 1})
    assert pt.decode_bambu_paint("04443") == Counter({"4": 3, None: 1})
    assert pt.dominant_slot_from_paint("04443") == "4"
    assert pt.dominant_slot_from_paint("04003") is None
    dec = pt.decode_bambu_paint("808006088A2886808006088A6800200AA200A")
    assert set(dec.keys()) == {None, "8"}
    assert dec["8"] == 11 and dec[None] == 14


# --- 2. Default reproject_paint=False still fails closed ---


def test_default_reproject_false_refuses_subdivided_paint_and_missing_provenance(tmp_path):
    base_v, base_t = _box_mesh(0, 10, 0, 10, 0, 2)
    # Break mesh by dropping last face; mark one face with subdivided paint
    broken_t = base_t[:-1]
    attrs = ['paint_color="8"'] * 2 + ['paint_color="04443"'] + [""] * (len(broken_t) - 3)
    src = _make_3mf(tmp_path / "subdiv.3mf", base_v, broken_t, attrs)
    dst = tmp_path / "out.3mf"

    def remesh(payload, label):
        return {"vertices": base_v, "triangles": base_t}

    # Without triangle_provenance and without reproject_paint: refused
    with pytest.raises(t.Refused, match="invalidate per-triangle"):
        t.repair(src, dst, remesh)
    assert not dst.exists()

    # With triangle_provenance=True (default reproject_paint=False): still refused on subdivided paint
    with pytest.raises(t.Refused, match="paint subdivision"):
        t.repair(src, dst, remesh, triangle_provenance=True)
    assert not dst.exists()


def test_reproject_paint_still_refuses_non_paint_annotations(tmp_path):
    base_v, base_t = _box_mesh(0, 10, 0, 10, 0, 2)
    broken_t = base_t[:-1]
    attrs = ['paint_color="8" paint_supports="1"'] + [""] * (len(broken_t) - 1)
    src = _make_3mf(tmp_path / "supports.3mf", base_v, broken_t, attrs)
    dst = tmp_path / "out.3mf"

    with pytest.raises(t.Refused, match="supports, seams or per-corner"):
        t.repair(
            src,
            dst,
            lambda payload, label: {"vertices": base_v, "triangles": base_t},
            reproject_paint=True,
        )
    assert not dst.exists()


# --- 3. Z-band height-range transfer (synthetic + real caution_elf_mess.3mf) ---


def test_z_band_transfer_synthetic_raised_relief(tmp_path):
    """Simulate caution_elf_mess structure: base Z=[-2.4, 1.6] ('' / '4'), raised text Z=[1.6, 2.4] ('8'),
    and subdivided vertical walls spanning Z=[0.4, 2.4]."""
    base_v, base_t = _box_mesh(0, 20, 0, 20, -2.4, 1.6)
    text_v, text_t = _box_mesh(5, 15, 5, 15, 0.4, 2.4)
    offset = len(base_v)
    src_v = base_v + text_v
    src_t = base_t + [[a + offset, b + offset, c + offset] for a, b, c in text_t]

    src_attrs = []
    for tri in src_t:
        zs = [src_v[i][2] for i in tri]
        zmin, zmax = min(zs), max(zs)
        if zmin == 2.4 and zmax == 2.4:
            src_attrs.append('paint_color="8"')
        elif zmin == 1.6 and zmax == 1.6:
            src_attrs.append('paint_color="4"')
        elif zmin == 0.4 and zmax == 2.4:
            # Subdivided vertical text wall bridging Z=1.6
            src_attrs.append('paint_color="808006088A2886808006088A6800200AA200A"')
        else:
            src_attrs.append("")

    # Source is slightly broken (drop one base face) so repair changes geometry
    src = _make_3mf(tmp_path / "relief.3mf", src_v, src_t[:-1], src_attrs[:-1])
    dst = tmp_path / "relief_healed.3mf"

    # Repaired mesh: clean base box [-2.4, 1.6] + clean raised box [1.6, 2.4] (separate closed shells for unit test)
    rep_base_v, rep_base_t = _box_mesh(0, 20, 0, 20, -2.4, 1.6)
    rep_top_v, rep_top_t = _box_mesh(5, 15, 5, 15, 1.602, 2.4)
    rep_off = len(rep_base_v)
    rep_v = rep_base_v + rep_top_v
    rep_t = rep_base_t + [[a + rep_off, b + rep_off, c + rep_off] for a, b, c in rep_top_t]

    summary = t.repair(
        src,
        dst,
        lambda payload, label: {"vertices": rep_v, "triangles": rep_t},
        reproject_paint=True,
    )
    assert any("Z-band height classification" in n for n in summary.notes)
    colors = _read_paint_colors(dst)
    assert len(colors) == len(rep_t)
    # Every repaired triangle must have a valid Bambu whole-triangle code or None
    assert all(pt.is_whole_triangle_paint(c) for c in colors)
    # Base bottom & walls (Z_c < 1.58) -> None; base top (Z=1.6) -> '4'; raised text walls & top (Z > 1.601) -> '8'
    for tri, color in zip(rep_t, colors):
        zc = sum(rep_v[i][2] for i in tri) / 3.0
        if zc > 1.601:
            assert color == "8", f"expected '8' at zc={zc}, got {color!r}"
        elif abs(zc - 1.6) < 1e-6:
            assert color == "4", f"expected '4' on base top, got {color!r}"
        else:
            assert color is None, f"expected None on base body at zc={zc}, got {color!r}"


@pytest.mark.skipif(not os.path.isfile(REAL_CAUTION_3MF), reason="Optional tests/local_samples/repair.3mf is unavailable")
def test_real_caution_elf_mess_z_band_detection_and_transfer():
    """Verify Z-band detection and paint transfer against the real caution_elf_mess.3mf paint structure."""
    pkg = t.Package(REAL_CAUTION_3MF, discard_missing_cached_toolpaths=True)
    mesh = pkg.meshes[0]
    tri_elems = mesh.element.find(f"{{{t.CORE}}}triangles")
    src_paints = [el.get("paint_color") for el in tri_elems]

    plan = pt.detect_z_bands(mesh.vertices, mesh.triangles, src_paints)
    assert plan is not None
    assert [b.color for b in plan.bands] == [None, "4", "8"]
    # Threshold separating base top (1.60) from raised text walls+top must sit just above 1.60
    assert 1.60 < plan.thresholds[-1] < 1.65

    # Simulate repaired mesh with base faces (Z<=1.60) and raised text walls/tops (Z in [1.60, 2.40])
    rep_base_v, rep_base_t = _box_mesh(-50, 50, -50, 50, -2.4, 1.6)
    rep_text_v, rep_text_t = _box_mesh(-10, 10, -10, 10, 1.6, 2.4)
    off = len(rep_base_v)
    rep_v = rep_base_v + rep_text_v
    rep_t = rep_base_t + [[a + off, b + off, c + off] for a, b, c in rep_text_t]

    mapped, notes = pt.reproject_triangle_paint(
        mesh.vertices, mesh.triangles, src_paints, rep_v, rep_t
    )
    assert any("Z-band" in n for n in notes)
    assert len(mapped) == len(rep_t)
    # Base top (Z=1.6) -> '4', raised text walls & top (zc > 1.601) -> '8'
    raised_colors = [
        mapped[i].get("paint_color")
        for i, tri in enumerate(rep_t)
        if sum(rep_v[v][2] for v in tri) / 3.0 > 1.65
    ]
    assert raised_colors and all(c == "8" for c in raised_colors)


# --- 4. Nearest-source-face spatial fallback for non-Z-banded meshes ---


def test_nearest_face_spatial_transfer_left_right_multicolor(tmp_path):
    """Left box (X in [0, 5]) painted '4', right box (X in [10, 15]) painted '0C',
    both spanning the exact same Z=[0, 5] so Z-band detection must NOT trigger."""
    left_v, left_t = _box_mesh(0, 5, 0, 5, 0, 5)
    right_v, right_t = _box_mesh(10, 15, 0, 5, 0, 5)
    off = len(left_v)
    src_v = left_v + right_v
    src_t = left_t + [[a + off, b + off, c + off] for a, b, c in right_t]
    # Include a subdivided triangle on the left box that is majority '4' ('04443')
    src_attrs = ['paint_color="04443"'] + ['paint_color="4"'] * (len(left_t) - 1) + ['paint_color="0C"'] * len(right_t)

    # Verify Z-band detection returns None (same Z range!)
    assert pt.detect_z_bands(src_v, src_t, [
        "04443", *(["4"] * (len(left_t) - 1)), *(["0C"] * len(right_t))
    ]) is None

    # Drop one triangle from source so repair runs; remesh shifts vertices slightly by 0.05
    src = _make_3mf(tmp_path / "lr.3mf", src_v, src_t[:-1], src_attrs[:-1])
    dst = tmp_path / "lr_healed.3mf"
    rep_v = [[x + 0.05, y, z] for x, y, z in src_v]
    rep_t = src_t

    summary = t.repair(
        src,
        dst,
        lambda payload, label: {"vertices": rep_v, "triangles": rep_t},
        reproject_paint=True,
    )
    assert any("nearest-source-face" in n for n in summary.notes)
    colors = _read_paint_colors(dst)
    assert len(colors) == len(rep_t)
    assert all(pt.is_whole_triangle_paint(c) for c in colors)
    for tri, color in zip(rep_t, colors):
        xc = sum(rep_v[i][0] for i in tri) / 3.0
        if xc < 7.5:
            assert color == "4"
        else:
            assert color == "0C"


def test_z_band_transfer_merged_base_and_slot1_and_three_bands():
    """Base with overlapping '' and '4' at Z=[0, 2] merges into base band while Z=[2.5, 4] gets '8'."""
    low_v, low_t = _box_mesh(0, 10, 0, 10, 0, 2)
    high_v, high_t = _box_mesh(2, 8, 2, 8, 2.5, 4)
    off = len(low_v)
    src_v = low_v + high_v
    src_t = low_t + [[a + off, b + off, c + off] for a, b, c in high_t]
    # Alternate '' and '4' on the exact same base Z range so raw Z bands overlap
    src_paints = [None if i % 2 == 0 else "4" for i in range(len(low_t))] + ["8"] * len(high_t)

    plan = pt.detect_z_bands(src_v, src_t, src_paints)
    assert plan is not None
    assert plan.merged_base_slot1 is True
    assert [b.color for b in plan.bands] == [None, "8"]

    # Three distinct Z bands: None -> '8' -> '0C'
    top_v, top_t = _box_mesh(3, 7, 3, 7, 5, 6)
    off2 = len(src_v)
    v3 = src_v + top_v
    t3 = src_t + [[a + off2, b + off2, c + off2] for a, b, c in top_t]
    p3 = [None] * len(low_t) + ["8"] * len(high_t) + ["0C"] * len(top_t)
    plan3 = pt.detect_z_bands(v3, t3, p3)
    assert plan3 is not None
    assert [b.color for b in plan3.bands] == [None, "8", "0C"]
    mapped, _ = pt.reproject_triangle_paint(v3, t3, p3, v3, t3)
    assert [m.get("paint_color") for m in mapped] == p3


def test_nearest_face_fallback_skips_unparseable_source_and_uses_nearest_clean():
    left_v, left_t = _box_mesh(0, 5, 0, 5, 0, 5)
    right_v, right_t = _box_mesh(10, 15, 0, 5, 0, 5)
    off = len(left_v)
    v = left_v + right_v
    tris = left_t + [[a + off, b + off, c + off] for a, b, c in right_t]
    # One malformed string on the left box; remaining left faces are '8', right faces are '1C'
    paints = ["ZZZZ_BAD"] + ["8"] * (len(left_t) - 1) + ["1C"] * len(right_t)

    mapped, notes = pt.reproject_triangle_paint(v, tris, paints, v, tris)
    assert any("nearest-source-face" in n for n in notes)
    colors = [m.get("paint_color") for m in mapped]
    assert all(pt.is_whole_triangle_paint(c) for c in colors)
    assert all(c == "8" for c in colors[:len(left_t)])
    assert all(c == "1C" for c in colors[len(left_t):])


def test_reproject_paint_prefers_exact_provenance_when_valid(tmp_path):
    """When both triangle_provenance=True and reproject_paint=True are set and valid
    exact provenance is supplied for whole-triangle paint, exact provenance runs first."""
    verts = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    tris = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]]
    src = _make_3mf(tmp_path / "tet.3mf", verts, tris[:3], ['paint_color="8"'] * 3)
    dst = tmp_path / "tet_out.3mf"

    def exact_cb(payload, label):
        return {
            "vertices": verts,
            "triangles": tris,
            "_triangle_provenance": {
                "schema": 1,
                "source_triangle_count": 3,
                "triangle_sources": [0, 1, 2, None],
                "triangle_corner_sources": [[0, 1, 2]] * 3 + [None],
                "vertex_sources": [[0], [1], [2], [3]],
                "removed_source_faces": [],
                "repair_tolerance": (3 ** 0.5) * 0.000002,
                "max_vertex_displacement": 0.0,
            },
        }

    summary = t.repair(src, dst, exact_cb, triangle_provenance=True, reproject_paint=True)
    assert any("verified face/corner provenance" in n for n in summary.notes)
    assert _read_paint_colors(dst) == ["8"] * 4
