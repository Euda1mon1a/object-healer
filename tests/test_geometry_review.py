"""Drive the Qt review actions with isolated sources. No repair or slicer invoked."""
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog

from object_healer import maquette_mesh as mm
from object_healer.geometry_review import GeometryReview
from object_healer.gui import App
from object_healer.paint_review import PaintReview
from test_maquette_mesh import saved, placed, scene


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(app, fn, timeout=12):
    end = time.monotonic()+timeout
    while time.monotonic()<end:
        app.processEvents()
        if fn():
            return
        QTest.qWait(10)
    pytest.fail("Qt review step timed out")


def click(button):
    assert button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def test_placed_geometry_review_checks_dimensions_and_saves_exact_copy(tmp_path, app, monkeypatch):
    source = saved(tmp_path/"case.maquette.zip")
    output = tmp_path/"model.stl"
    monkeypatch.setattr(QFileDialog,"getSaveFileName",lambda *a: (str(output),""))
    dialog = GeometryReview(source)
    try:
        dialog.show()
        wait(app,lambda:dialog.worker is None)
        assert dialog.save_btn.isEnabled() and not dialog.axes.isVisible() and not dialog.seek.isVisible()
        assert dialog.facts["size_mm"] == [17,9,3]
        assert "17.000 × 9.000 × 3.000 mm" in dialog.summary.text()
        click(dialog.above)
        assert dialog.preview.canvas.camera_state()[1]==90
        click(dialog.front)
        assert dialog.preview.canvas.camera_state()[1]==0
        click(dialog.save_btn)
        wait(app,lambda:dialog.selected is not None)
        assert dialog.scratch is None and not dialog.isVisible()
        assert dialog.selected==output and output.read_bytes()==placed()
    finally:
        dialog.dispose()
        dialog.close()


def test_failed_save_keeps_checked_preview_but_changed_source_invalidates(tmp_path,app,monkeypatch):
    f = saved(tmp_path/"wheel.maquette.zip")
    dst = tmp_path/"existing.stl"
    dst.write_bytes(b"preserve")
    monkeypatch.setattr(QFileDialog,"getSaveFileName",lambda *a: (str(dst),""))
    window = GeometryReview(f)
    try:
        window.show()
        wait(app,lambda:window.worker is None)
        click(window.save_btn)
        wait(app,lambda:window.worker is None)
        assert window.selected is None and window.save_btn.isEnabled()
        assert "Existing files" in window.summary.text() and dst.read_bytes()==b"preserve"
        f.write_bytes(b"other")
        assert not window._current()
        assert not window.save_btn.isEnabled() and window.preview.canvas._scene is None
    finally:
        window.dispose()
        window.close()


def test_frame_is_explicit_and_old_preview_never_saved_for_another_frame(tmp_path,app,monkeypatch):
    src = scene(tmp_path/"arms.glb",moving=True)
    go = threading.Event()
    digest = mm._hash(src)
    requested = []
    def check(subject, work, *, frame, expected, maquette_mm):
        requested.append(frame)
        assert not maquette_mm
        data = dict(frame=frame,moving=True,last_frame=30,joints=1,source_sha256=digest,
                    kind="motion",last_key_s=1,transform="fixture")
        if frame is None:
            return dict(data,triangles=4,needs_frame=True)
        assert expected==digest and go.wait(3)
        (work/"surface.stl").write_bytes(placed())
        return dict(data,**mm.measure(work/"surface.stl"))
    monkeypatch.setattr(mm,"read",check)
    dialog = GeometryReview(src)
    try:
        dialog.show()
        wait(app, lambda:dialog.worker is None)
        assert dialog.seek.isVisible() and not dialog.axes.isEnabled()
        assert not dialog.save_btn.isEnabled()
        assert requested==[None]
        dialog.slider.setValue(18)
        click(dialog.check_btn)
        dialog.close()
        assert dialog.isVisible() and dialog.worker is not None
        go.set()
        wait(app,lambda:dialog.worker is None)
        assert requested==[None,18] and dialog.save_btn.isEnabled()
        dialog.frame.setValue(20)
        assert not dialog.save_btn.isEnabled()
        assert "Showing frame 18" in dialog.summary.text()
        dialog.frame.setValue(18)
        assert dialog.save_btn.isEnabled()
        assert "Frame 18" in dialog.summary.text()
    finally:
        go.set()
        dialog.dispose()
        dialog.close()


def test_unreduced_archive_can_open_geometry_from_paint_review(tmp_path,app):
    source = saved(tmp_path/"part.maquette.zip")
    dialog = PaintReview()
    try:
        dialog.show()
        dialog.start(source)
        wait(app,lambda:dialog.worker is None)
        assert not dialog.views and dialog.geometry_btn.isVisible()
        click(dialog.geometry_btn)
        assert dialog.geometry==(source,None) and dialog.selected is None
    finally:
        dialog.close()


def test_drop_motion_choses_the_frame_picker_and_keeps_it_out_of_the_queue(tmp_path,app,monkeypatch):
    src = scene(tmp_path/"motion.glb",moving=True)
    seen = []
    window = App()
    try:
        monkeypatch.setattr(window,"_import_model",lambda *,source:seen.append(source))
        window._add_files([str(src),str(src)])
        wait(app,lambda:len(seen)>0)
        assert seen==[src] and not window._rows
        assert window._model_action.text()=="Import Maquette Model…"
    finally:
        window.close()
