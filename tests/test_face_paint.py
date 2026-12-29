"""Maquette's whole-face H2C palette, independent of spatial reprojection."""

import json
from pathlib import Path
import sys
import pytest

from object_healer import three_mf as t
from test_three_mf import archive, entries, painted_repair

CHILD = "3D/Objects/child.model"
SETTINGS = "Metadata/project_settings.config"
CODES = ("4", "8", "0C", "1C", "2C", "3C", "4C", "5C",
         "6C", "7C", "8C", "9C", "AC", "BC", "CC", "DC")
PALETTE = [f"#{i:02X}3366" for i in range(16)]


def project(path, colors, *, broken=False, palette=PALETTE):
    data = entries(broken=broken, triangle_attrs='paint_color="slot"')
    for code in colors:
        data[CHILD] = data[CHILD].replace(b'paint_color="slot"',
            b'' if code is None else f'paint_color="{code}"'.encode(), 1)
    assert b'paint_color="slot"' not in data[CHILD]
    data[SETTINGS] = json.dumps(dict(filament_colour=palette)).encode()
    return archive(path, data)


@pytest.mark.parametrize("code", CODES)
def test_all_sixteen_whole_face_states_keep_provenance(tmp_path, code, monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)
    source = project(tmp_path / 'source.3mf', [code]*3, broken=True)
    original = source.read_bytes()
    dest = tmp_path / 'copy.3mf'
    report = t.repair(source, dest, painted_repair, triangle_provenance=True)
    assert source.read_bytes() == original
    saved = t.Package(dest)
    assert json.loads(saved.entries[SETTINGS])['filament_colour'] == PALETTE
    assert [face.get('paint_color') for face in saved.meshes[0].element.find(
        f'{{{t.CORE}}}triangles')] == [code] * 4
    assert 'unanimous' in report.notes[0] and 'Reprojected' not in str(report.notes)


@pytest.mark.parametrize("code", ["04443", "1", "EC", "FC", "0CC", "", "dc", "1C "])
def test_subdivided_or_unverified_codes_do_not_gain_an_exact_path(tmp_path, code):
    src = project(tmp_path / 'src.3mf', [code]*3, broken=True)
    dst = tmp_path / 'dst.3mf'
    with pytest.raises(t.Refused):
        t.repair(src, dst, painted_repair, triangle_provenance=True)
    assert not dst.exists()


@pytest.mark.parametrize('palette', [PALETTE[:15], PALETTE[:15]+['red'], '0'*32, None, []])
@pytest.mark.parametrize('project_by_position', [False, True])
def test_extended_face_state_requires_a_real_project_swatch(tmp_path, palette, project_by_position):
    src = project(tmp_path/'src.3mf', ['DC']*3, broken=True, palette=palette)
    with pytest.raises(t.Refused, match="no project swatch for filament 16"):
        t.repair(src, tmp_path/'dst.3mf', painted_repair, triangle_provenance=True,
                 reproject_paint=project_by_position)
    assert not (tmp_path/'dst.3mf').exists()


def test_legacy_palette_free_project_cannot_resolve_slot_four(tmp_path):
    src = archive(tmp_path/'source.3mf', entries(broken=True, triangle_attrs='paint_color="1C"'))
    with pytest.raises(t.Refused, match="no project swatch for filament 4"):
        t.repair(src, tmp_path/'copy.3mf', painted_repair, triangle_provenance=True)


def test_mixed_seam_does_not_get_a_synthetic_paint_color(tmp_path):
    src = project(tmp_path/'src.3mf', ['AC', 'AC', 'DC'], broken=True)
    with pytest.raises(t.Refused, match="ambiguous neighboring"):
        t.repair(src, tmp_path/'dst.3mf', painted_repair, triangle_provenance=True)


def test_source_face_inspection_catches_equal_count_swaps_and_palette_edits(tmp_path, capsys):
    from object_healer import cli
    a = project(tmp_path/'a.3mf', ['4','1C','DC','3C'])
    b = project(tmp_path/'b.3mf', ['4','DC','1C','3C'])
    c = project(tmp_path/'c.3mf', ['4','1C','DC','3C'], palette=PALETTE[:-1]+["#000001"])
    assert cli.main(['paint-map', str(a), '--compare', str(a)]) == 0
    assert json.loads(capsys.readouterr().out)['same_painted_geometry']
    for other in (b, c):
        assert cli.main(['paint-map', str(a), '--compare', str(other)]) == 1
        report = json.loads(capsys.readouterr().out)
        assert not report['same_painted_geometry'] and not report['same_at_float32']
        assert report['source']['whole_faces'] == report['candidate']['whole_faces'] == 4


def test_cyclic_face_reordering_is_allowed_but_reversed_winding_is_not(tmp_path):
    from object_healer import face_paint
    src = project(tmp_path/'src.3mf', ['4', 'AC', '8', 'AC'])
    data = t.Package(src).entries
    tag = b'v1="0" v2="2" v3="1"'
    for i, (other, expected) in enumerate([(b'v1="1" v2="0" v3="2"', True),
                                           (b'v1="1" v2="2" v3="0"', False)]):
        dst = archive(tmp_path/f'{i}.3mf', {**data, CHILD: data[CHILD].replace(tag, other)})
        assert face_paint.check(src, dst)['same_painted_geometry'] is expected


def test_difference_smaller_than_float32_is_still_not_exact(tmp_path):
    from object_healer import face_paint
    src = project(tmp_path/'src.3mf', ['8'] * 4)
    data = t.Package(src).entries
    dst = archive(tmp_path/'other.3mf', {**data, CHILD: data[CHILD].replace(b'x="1.0"', b'x="1.00000001"')})
    result = face_paint.check(src, dst)
    assert result['same_at_float32'] and not result['same_painted_geometry']


def test_unknown_never_compares_as_identical(tmp_path):
    from object_healer import face_paint
    source = project(tmp_path/'unresolved.3mf', [None,'AC','8','04443'], palette=PALETTE[:2])
    result = face_paint.check(source, source)
    assert not result['same_painted_geometry'] and not result['same_at_float32']
    assert result['source']['unresolved'] == result['source']['unpainted'] == 1
    assert result['source']['missing_swatches'] == [13]


def test_preview_copies_follow_source_faces_and_do_not_color_a_subdivision(tmp_path, monkeypatch):
    from object_healer import mesh_preview as mp
    path = project(tmp_path/'model.3mf', ['4','BC','DC','04443'])
    for np in (mp._try_numpy(), None):
        monkeypatch.setattr(mp, '_try_numpy', lambda: np)
        scene = mp.load_preview_scene(path)
        assert not scene.error
        assert scene.paint_counts == {1: 1, 14: 1, 16: 1, 255: 1}
        part, = scene.parts
        assert part.paint_slots == bytes([1,14,16,255])
        assert mp._face_rgb(part, scene.palette, "flat") == [
            (0,51,102), (13,51,102), (15,51,102), (255,81,173)]
        assert mp._face_rgb(part, scene.palette, 16)[:3] == [
            (61,68,78), (61,68,78), (15,51,102)]


def test_paint_clustering_maps_kept_indices_and_array_assembly_preview(tmp_path):
    import trimesh
    from types import SimpleNamespace
    from object_healer import mesh_preview as mp, stage_3d
    sphere = trimesh.creation.icosphere(subdivisions=5)
    verts, tris, face_ids = mp._cluster_preview(sphere.vertices, sphere.faces, 1300)
    assert len(tris) == len(face_ids) < len(sphere.faces)
    import numpy as np
    assert np.max(np.abs(verts[tris].mean(axis=1) - sphere.triangles_center[face_ids])) < .1
    part = SimpleNamespace(verts=sphere.vertices, tris=sphere.faces)
    assert len(stage_3d._decimated_subpart(part)[1]) < len(sphere.faces)


def test_paint_controls_do_not_follow_another_project(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from object_healer import mesh_preview as mp
    app = QApplication.instance() or QApplication([])
    path = project(tmp_path/'saved.3mf', ['4','AC','8','DC'])
    plain = archive(tmp_path/'plain.3mf')
    widget = mp.MeshPreviewWidget()
    widget.load_file(path, sync=True)
    assert not widget._paint_row.isHidden()
    widget._paint_choice.setCurrentIndex(widget._paint_choice.findData(16))
    assert widget.canvas.paint_mode == 16
    widget.set_view_mode("2d")
    assert widget._paint_row.isHidden()
    widget.set_view_mode("3d")
    widget.load_file(plain, sync=True)
    assert widget._paint_row.isHidden() and widget.canvas.paint_mode == "shaded"
    widget.clear()
    widget._on_loaded(widget._gen-1, mp.load_preview_scene(path))
    assert widget._paint_row.isHidden()
    widget.close()


def test_thin_surfaces_pick_the_nearest_slot_at_each_pixel():
    from types import SimpleNamespace
    from object_healer.mesh_preview import PreviewScene, PreviewPart, _face_rgb
    from object_healer.paint_surface import render
    import numpy as np
    # Both faces have the same screen footprint. The red face slopes across
    # the blue one, so no sort of whole faces can be correct on both sides.
    cam = SimpleNamespace(cx_bed=0, cy_bed=0, cz_bed=0, cy=1, sy=0, sp=0, cp=1, scale=1, ox=0, oy=20)
    red = [[0,-1,0], [20,1,0], [0,-1,20]]
    blue = [[0,0,0], [20,0,0], [0,0,20]]
    for faces, slots in (([[0,1,2],[3,4,5]], [1,2]), ([[3,4,5],[0,1,2]], [2,1])):
        part = PreviewPart(red+blue, faces, (0,20,-1,1,0,20), paint_slots=bytes(slots))
        scene = PreviewScene(Path('painted.3mf'), parts=[part], palette=('#FF0000','#0000FF'))
        rgba, hits = render(scene, cam, 20, 20, 'flat', _face_rgb, np)
        assert list(rgba[17, 3]) == [255,0,0,255]
        assert list(rgba[17, 13]) == [0,0,255,255]
        assert hits[17,3] == 1 and hits[17,13] == 2
        assert rgba[2,17,3] == 0 and hits[2,17] == 0
        assert render(scene, cam, 20, 20, "flat", _face_rgb, None) is None
        assert render(scene, cam, 5000, 5000, "flat", _face_rgb, np) is None


def test_click_isolates_then_restores_a_painted_face(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtCore import Qt, QPoint
    from PyQt6.QtTest import QTest
    from object_healer import mesh_preview as mp
    import numpy as np
    app = QApplication.instance() or QApplication([])
    path = project(tmp_path/'saved.3mf', ['DC']*4)
    widget = mp.MeshPreviewWidget()
    widget.resize(680, 510)
    widget.load_file(path, sync=True)
    widget.show()
    app.processEvents()
    widget.grab()
    yy, xx = np.where(widget.canvas._paint_hits == 16)
    assert len(xx) > 2
    point = QPoint(int(xx[len(xx)//2]), int(yy[len(yy)//2]))
    QTest.mouseClick(widget.canvas, Qt.MouseButton.LeftButton, pos=point)
    assert widget.canvas.paint_mode == 16
    QTest.mouseClick(widget.canvas, Qt.MouseButton.LeftButton, pos=point)
    assert widget.canvas.paint_mode == 'shaded'
    widget.close()
