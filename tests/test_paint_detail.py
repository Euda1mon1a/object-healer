"""Protection against placing a slot on a different triangle or a stale view."""
from collections import Counter
import os
import threading
import time

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QMimeData, Qt, QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from object_healer import mesh_preview as mp
from object_healer.paint_surface import render
from object_healer.paint_review import PaintReview, read_plate
from object_healer.stage_3d import Camera3D
from test_face_paint import project


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_review_alone_keeps_original_triangle_colors_across_grid_clustering(tmp_path):
    source = project(tmp_path/"colored.3mf", ["4","8","DC","1C"])
    usual = mp.load_preview_scene(source, max_tris=1)
    full = mp.load_preview_scene(source, max_tris=1, full_paint=True)
    assert not usual.error and not full.error
    assert usual.paint_detail is None and len(full.paint_detail) == 1
    dense = full.paint_detail[0]
    assert dense.paint_slots == bytes([1,2,16,4])
    assert len(dense.tris) == 4
    assert np.array_equal(dense.tris, [[0,2,1],[0,1,3],[1,2,3],[2,0,3]])
    # 2x scale plus translation on root, then the child's offset.
    assert np.allclose(dense.verts[0], [21,42,63])
    assert np.allclose(np.ptp(dense.verts, axis=0), [2,2,2])
    assert full.size_mm == pytest.approx([2,2,2])


def _camera():
    return Camera3D(180, 180, 20, 20, 20, 0, 90, 3)


def dense_scene(tmp_path):
    v = np.array([[0,0,0],[20,0,0],[0,20,0],[0,0,1],[20,0,1],[0,20,1]], dtype="f4")
    bounds = (0,20,0,20,0,1)
    # Visible blue surface occurs only after crossing a batch boundary. Fill
    # intervening indices with subpixel geometry to keep this test small.
    far = mp.PreviewPart(v, [[0,1,2]], bounds, paint_slots=b"\x01")
    faces = np.zeros((8200,3), dtype=np.int32)
    faces[0] = [0,1,2]
    faces[-1] = [3,4,5]
    near = mp.PreviewPart(v, faces, bounds, paint_slots=b"\x01"*8199 + b"\x02")
    return mp.PreviewScene(tmp_path/"colored.3mf", parts=[far], bounds=bounds, paint_counts=Counter({1:8199, 2:1}),
                           paint_detail=[near], palette=("#FF0000","#0000FF"), paint_sampled=True)


def test_detail_batches_share_depth_and_cancellation_hides_partial_results(tmp_path):
    scene, camera = dense_scene(tmp_path), _camera()
    _, coarse = render(scene, camera, 180, 180, "flat", mp._face_rgb, np)
    image, full = render(scene, camera, 180, 180, "flat", mp._face_rgb, np, detail=True)
    assert (coarse == 1).any() and np.array_equal(coarse==1, full==2)
    assert np.all(image[full==2] == [0,0,255,255])
    stopped = threading.Event()
    def cancel(*args):
        stopped.set()
        return mp._face_rgb(*args)
    assert render(scene, camera, 180,180,"flat",cancel,np,detail=True,stop=stopped) is None


def test_reverse_view_and_fast_camera_changes_never_hit_an_old_frame(tmp_path, app):
    window = PaintReview()
    scene = dense_scene(tmp_path)
    canvas = window.preview.canvas
    window.show()
    window.preview.display_scene(scene)
    def check(pitch, slot):
        canvas.set_camera_state(0,pitch,1)
        assert canvas.camera_state()[1] == pitch
        app.processEvents()
        deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            if canvas._paint_hits is not None and (canvas._paint_hits == slot).any():
                break
            QTest.qWait(20)
        assert canvas._detail.state == "All faces"
        assert set(np.unique(canvas._paint_hits)) == {0,slot}
    try:
        check(90,2)
        for angle in [0,-90,25,90]:
            canvas.set_camera_state(4,angle,1)
            app.processEvents()
        check(-90,1)
        check(90,2)
        window.preview.clear()
        assert canvas._paint_hits is None and not canvas._detail.state
        assert not canvas._detail.timer.isActive()
    finally:
        window.close()


def test_swatches_isolate_by_number_and_stale_files_clear_both_views(tmp_path, app):
    a,b = [project(tmp_path/name, ["4","8","DC","1C"]) for name in ["a.3mf", "b.3mf"]]
    window = PaintReview()
    try:
        window.show()
        window.views = [read_plate(a),read_plate(b)]
        window.source.addItems(["Original", "Copy"])
        window._show()
        app.processEvents()
        assert sorted(window.strip.chips) == [1,2,4,16]
        QTest.mouseClick(window.strip.chips[16], Qt.MouseButton.LeftButton)
        assert window.preview.canvas.paint_mode == 16 and "Slot 16" in window.strip.note.text()
        window.source.setCurrentIndex(1)
        assert window.strip.chips[16].isChecked()
        QTest.mouseClick(window.below, Qt.MouseButton.LeftButton)
        assert window.preview.canvas.camera_state()[1] == -90
        a.write_bytes(b"other")
        assert not window._check()
        assert not window.views and not window.strip.chips and not window.open_in.isEnabled()
    finally:
        window.close()


def test_drop_project_keeps_it_out_of_the_repair_queue(tmp_path, app, monkeypatch):
    from object_healer.gui import App,_HealTabWidget
    source = tmp_path/"part.Maquette.ZIP"
    source.write_bytes(b"routing")
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(source)),QUrl("https://example.invalid/part.maquette.zip")])
    assert _HealTabWidget._supported_paths(data) == [str(source)]
    window = App()
    queued = []
    try:
        monkeypatch.setattr(window, "_review_paint", lambda *, project: queued.append(project))
        window._add_files([str(source),str(source)])
        app.processEvents()
        assert queued == [source]
        assert all(r.path != str(source) for r in window._rows)
    finally:
        window.close()
