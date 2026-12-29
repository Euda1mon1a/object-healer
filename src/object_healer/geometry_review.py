"""Select a full-size Maquette surface and explicitly queue a separate STL."""
from __future__ import annotations

from pathlib import Path
import tempfile

from PyQt6.QtCore import Qt, QThread, QTimer
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton, QSlider, QSpinBox,
    QStackedWidget, QVBoxLayout, QWidget,
)

from . import maquette_mesh as mesh
from .mesh_preview import MeshPreviewWidget, load_preview_scene
from .paint_review import _stamp


class _Worker(QThread):
    def __init__(self, dialog, output=None):
        super().__init__(dialog)
        self.source = dialog.source
        self.work = Path(dialog.scratch.name)
        self.facts = dialog.facts
        self.axes = dialog.axes.currentIndex()
        self.frame = dialog.frame.value() if dialog.moving else None
        self.expected = dialog.expected
        self.output = output
        self.scene = None
        self.error = ""

    def run(self):
        try:
            if self.output is not None:
                mesh.publish(self.source, self.work, self.output, self.facts)
                return
            self.facts = mesh.read(self.source, self.work, frame=self.frame,
                                   expected=self.expected, maquette_mm=self.axes == 1)
            if self.facts.get("needs_frame"):
                return
            scene = load_preview_scene(self.work/"surface.stl", full_surface=True)
            if (scene.error or not scene.parts or scene.raw_faces != self.facts["triangles"]
                    or list(scene.size_mm) != self.facts["size_mm"]):
                raise ValueError(scene.error or "The preview dimensions differ from the checked model.")
            scene.source = self.source
            self.scene = scene
        except Exception as exc:
            self.error = str(exc)[:640] or "Could not read this surface."


def _text(content="", muted=False):
    label = QLabel(content, objectName="muted" if muted else "")
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class GeometryReview(QDialog):
    def __init__(self, source, parent=None, *, expected=None):
        super().__init__(parent)
        self.source = Path(source)
        self.stamp = _stamp(self.source)
        self.expected = expected
        self.worker = self.scratch = self.selected = self.facts = None
        self.moving = False
        self.changed = False
        self.setWindowTitle("Import Maquette model")
        self.resize(935, 704)
        self.setMinimumSize(640, 480)
        main = QVBoxLayout(self)
        main.setContentsMargins(18, 18, 18, 18)
        main.setSpacing(11)
        top = QHBoxLayout()
        top.addWidget(_text(self.source.name), 1)
        self.axes = QComboBox()
        self.axes.setAccessibleName("GLB coordinates")
        self.axes.addItems(["Standard glTF   ·   metres   ·   Y up", "Maquette Finder   ·   mm   ·   Z up"])
        self.axes.setToolTip("Choose the coordinate system used by the exporter. Fettle keeps the origin.")
        self.axes.setVisible(self.source.suffix.lower() == ".glb")
        top.addWidget(self.axes)
        main.addLayout(top)
        self.deck = QStackedWidget()
        self.notice = _text()
        self.notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.notice.setMargin(30)
        self.deck.addWidget(self.notice)
        self.preview = MeshPreviewWidget(title="SURFACE")
        self.preview.canvas.review_paint = True
        self.deck.addWidget(self.preview)
        main.addWidget(self.deck, 1)
        self.seek = QWidget()
        row = QHBoxLayout(self.seek)
        row.setContentsMargins(0, 0, 0, 0)
        self.frame = QSpinBox()
        self.frame.setAccessibleName("Frame at 30 fps")
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName("Select a frame")
        self.timer_text = QLabel()
        self.check_btn = QPushButton("Preview frame")
        row.addWidget(QLabel("Frame"))
        row.addWidget(self.frame)
        row.addWidget(self.slider, 1)
        row.addWidget(self.timer_text)
        row.addWidget(self.check_btn)
        main.addWidget(self.seek)
        self.summary, self.details = _text(), _text(muted=True)
        main.addWidget(self.summary)
        main.addWidget(self.details)
        foot = QHBoxLayout()
        self.above, self.front, self.fit = QPushButton("Top"), QPushButton("Front"), QPushButton("Reset")
        self.side = QPushButton("Side")
        for btn, pitch in ((self.above, 90), (self.front, 0), (self.fit, None)):
            btn.clicked.connect(lambda _, p=pitch: self._camera(p))
            foot.addWidget(btn)
        self.side.clicked.connect(lambda: self._camera(0, 90))
        foot.insertWidget(2, self.side)
        foot.addStretch()
        self.save_btn = QPushButton("Save STL and queue…", objectName="go")
        self.save_btn.setToolTip("Save the checked geometry in a new file and open it in Heal mesh. Repair stays manual.")
        self.close_btn = QPushButton("Cancel")
        foot.addWidget(self.save_btn)
        foot.addWidget(self.close_btn)
        main.addLayout(foot)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        self.frame.valueChanged.connect(self.slider.setValue)
        self.frame.valueChanged.connect(self._seek)
        self.slider.valueChanged.connect(self.frame.setValue)
        self.axes.currentIndexChanged.connect(self._start)
        self.check_btn.clicked.connect(self._start)
        self.save_btn.clicked.connect(self._save)
        self.close_btn.clicked.connect(self.reject)
        self.watch = QTimer(self)
        self.watch.timeout.connect(self._current)
        self.watch.start(1300)
        self._start()

    def _camera(self, pitch, yaw=0):
        self.preview.set_view_mode("3d")
        if pitch is None:
            self.preview.canvas.reset_camera()
        else:
            self.preview.canvas.set_camera_state(yaw, pitch, 1.33)

    def _current(self):
        if self.worker is not None:
            return False
        if not self.changed and self.stamp is not None and self.stamp == _stamp(self.source):
            return True
        self.changed = True
        self.facts = None
        self.summary.setText("The source changed. Reopen it to start a new review.")
        self.details.clear()
        self.preview.clear()
        self._controls()
        return False

    def _controls(self):
        idle = self.worker is None and not self.changed
        self.seek.setVisible(self.moving)
        self.seek.setEnabled(idle)
        self.axes.setEnabled(idle and not self.moving)
        self.close_btn.setEnabled(self.worker is None)
        ready = idle and self.facts is not None and "stl_sha256" in self.facts
        for btn in (self.above, self.front, self.side, self.fit):
            btn.setEnabled(ready)
        self.save_btn.setEnabled(ready and (not self.moving or self.frame.value() == self.facts["frame"]))

    def _seek(self):
        selected = self.frame.value()
        self.timer_text.setText(f"{selected/30:.2f} s  /  {self.frame.maximum()/30:.2f} s")
        if self.moving and self.facts and "stl_sha256" in self.facts and self.worker is None:
            if self.facts["frame"] != selected:
                self.summary.setText(f"Showing frame {self.facts['frame']}. Preview frame {selected} before saving.")
            else:
                self._summary()
        self._controls()

    def _start(self, *_):
        if not self._current():
            return
        if self.scratch:
            self.scratch.cleanup()
        self.scratch = tempfile.TemporaryDirectory(prefix="fettle-preview-")
        self.facts = None
        self.worker = _Worker(self)
        self.worker.finished.connect(self._done)
        self.notice.setText(f"Evaluating frame {self.frame.value()} with Repoussé and Blender…"
                            if self.moving else "Checking the saved model…")
        self.deck.setCurrentWidget(self.notice)
        self.summary.setText("The original stays in place. Repair starts only when you choose Heal.")
        self.details.setText(str(self.source))
        self._controls()
        self.worker.start()


    def _summary(self):
        record = self.facts
        size = " × ".join(f"{x:,.3f}" for x in record["size_mm"])
        label = (f"Frame {record['frame']} at 30 fps" if self.moving else
                 "Placed STL" if record["kind"] == "placed" else "Static model")
        self.summary.setText(f"{label}   ·   {size} mm   ·   {record['triangles']:,} faces")
        hint = ("Check the size. Maquette’s Reveal in Finder exports GLBs in mm with Z up."
                if record["kind"] == "static" and max(record["size_mm"]) > 5000 else
                "For painted output, use Maquette Paint Review." if record.get("has_assignments") else
                "The STL keeps its original position. Only the view is centered.")
        self.details.setText(f"Geometry only   ·   {record['transform']}   ·   {self.expected[:12]}\n{hint}")

    def _done(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        if worker.output is not None and not worker.error:
            self.selected = worker.output
            self.accept()
            return
        if not self._current():
            return
        if worker.error:
            if worker.output is None:
                self.notice.setText(worker.error)
                self.summary.setText("Check the source and coordinate system.")
            else:
                self.summary.setText(worker.error)
            self._controls()
            return
        self.facts = record = worker.facts
        self.expected = record["source_sha256"]
        self.moving = record["moving"]
        if self.moving:
            for control in (self.frame, self.slider):
                control.setRange(0, record["last_frame"])
            self._seek()
        if record.get("needs_frame"):
            self.notice.setText("Select a frame below, then choose Preview frame.\n\n"
                                "Repoussé and Blender will evaluate the skin and all moving parts together.")
            self.summary.setText(f"Frames 0–{record['last_frame']} at 30 fps   ·   {record['joints']} joints"
                                 f"   ·   {record['triangles']:,} faces")
            self.details.setText(("First 20 seconds only. " if record["last_key_s"] > 20 else "")
                                 + "The saved STL will contain only this frame, without animation or paint.")
        else:
            first = self.preview.canvas._scene is None
            self.preview.display_scene(worker.scene, preserve_camera=not first)
            # Show the broad side of a thin part first. Leave the data and
            # the camera the user picks for subsequent frames untouched.
            size = record["size_mm"]
            if first and min(size) < .5 * sorted(size)[1]:
                self._camera(*[(0, 90), (0, 0), (90, 0)][size.index(min(size))])
            self.deck.setCurrentWidget(self.preview)
            self._summary()
        self._controls()

    def _save(self):
        if not self._current() or not self.save_btn.isEnabled():
            return
        stem = self.source.name[:-len(".maquette.zip")] if self.facts["kind"] == "placed" else self.source.stem
        suffix = f"frame {self.frame.value()}" if self.moving else "geometry"
        default = self.source.with_name(f"{stem} · {suffix}.stl")
        target, _ = QFileDialog.getSaveFileName(self, "Save new STL for repair", str(default), "Mesh (*.stl)")
        if not target or not self._current() or not self.save_btn.isEnabled():
            return
        self.worker = _Worker(self, Path(target))
        self.worker.finished.connect(self._done)
        self.summary.setText("Checking the source and saving the reviewed surface…")
        self._controls()
        self.worker.start()

    def dispose(self):
        self.watch.stop()
        if self.worker:
            self.worker.wait()
        self.preview.close()
        if self.scratch:
            self.scratch.cleanup()
            self.scratch = None

    def done(self, code):
        if self.worker is None:
            self.dispose()
            super().done(code)

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)
