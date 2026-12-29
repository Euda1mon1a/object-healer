"""Read-only comparison of saved paint. Building a new plate is explicit."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QThread, QTimer, Qt
from PyQt6.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton,
                             QVBoxLayout, QWidget)

from . import face_paint, maquette_colors, maquette_plate
from .mesh_preview import MeshPreviewWidget, load_preview_scene
from .paint_strip import PaintStrip


def _stamp(path):
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    except OSError:
        return None


@dataclass
class Review:
    path: Path
    scene: object
    facts: dict
    note: str
    stamp: tuple
    report_stamp: tuple | None

    def current(self):
        return self.stamp == _stamp(self.path) and (
            self.path.name != "Painted.3mf" or self.report_stamp == _stamp(self.path.with_name("report.json")))


def read_plate(path, *, fingerprint=True):
    before = _stamp(path)
    report_stamp = _stamp(path.with_name("report.json"))
    if maquette_colors.is_project(path):
        facts, scene = maquette_colors.inspect(path, preview=True)
        note = ("Maquette project   ·   Restored print mesh   ·   No slice run" if facts["can_build"]
                else "Choose two or more distinct filament colors in Maquette before building an H2C plate.")
        view = Review(path, scene, facts, note, before, None)
        if not before or not view.current():
            raise ValueError("The source changed during review. Reopen the project.")
        return view
    facts = face_paint.inspect(path, fingerprint=fingerprint)
    scene = load_preview_scene(path, full_paint=True)
    if scene.error or not scene.parts:
        raise ValueError(scene.error or "No plate geometry to review.")
    note = "Saved geometry only. No slice measurements."
    if path.name == "Painted.3mf":
        try:
            stamp = maquette_plate.receipt(path, facts)
        except (OSError, ValueError, RecursionError):
            note = "No matching Maquette report. Slice time and weight are unavailable."
        else:
            minutes = round(stamp["prediction_seconds"] / 60)
            note = (f'Matching Maquette report   ·   H2C   ·   {minutes//60} h {minutes%60:02} min'
                    f'   ·   {stamp["weight_grams"]:.2f} g   ·   Local test slice only')
            if stamp["native_warnings"]:
                note += (f'   ·   {len(stamp["native_warnings"])} Studio warning(s). See report.json. '
                         + stamp["native_warnings"][0][:160])
    view = Review(path, scene, facts, note, before, report_stamp)
    if not before or not view.current():
        raise ValueError("The file changed during review. Reopen the saved copy.")
    return view


class _Worker(QThread):
    def __init__(self, source, build_to, parent, original=None):
        super().__init__(parent)
        self.path = source
        self.build_to = build_to
        self.result = None
        self.error = ""
        self.original = original
        self.comparison = ""

    def run(self):
        try:
            project = self.original if self.original and maquette_colors.is_project(self.original.path) else None
            expected = project.facts["sha256"] if project else None
            check = None
            if self.build_to is not None:
                built = maquette_plate.prepare(self.path, self.build_to, expected=expected)
                self.path, check = Path(built["plate"]), built.get("review")
            view = read_plate(self.path, fingerprint=not project)
            if project:
                check = check or maquette_colors.inspect(project.path, self.path, expected=expected)
                if view.facts["sha256"] != check["candidate"]["sha256"]:
                    raise ValueError("The plate changed. Review the saved copy again.")
                match = check["placement_check"]
                if check["same_painted_geometry"]:
                    self.comparison = (f"Matched {match['checked_faces']:,} faces, winding and colors on the centered plate. "
                                       f"Largest vertex difference {match['max_vertex_error_mm']:.3g} mm.")
                else:
                    self.comparison = "No verified match. " + match.get("reason", "Check every paint assignment.")
            self.result = view
        except Exception as exc:
            self.error = str(exc)[:700] or "Could not read that plate."


class PaintReview(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Maquette paint review")
        self.resize(930, 680)
        self.setMinimumSize(640, 480)
        self.setAcceptDrops(True)
        self.views = []
        self.worker = None
        self.selected = None
        self.geometry = self.project_path = None
        self.message = ""
        main = QVBoxLayout(self)
        main.setContentsMargins(18, 18, 18, 18)
        main.setSpacing(10)
        row = QHBoxLayout()
        self.open_btn = QPushButton("Open paint…")
        self.open_btn.setToolTip("Inspect a reduced .maquette.zip or an editable .3mf without slicing")
        self.build_btn = QPushButton("Build from Maquette…")
        self.compare = QPushButton("Compare copy…")
        self.source = QComboBox()
        self.source.setAccessibleName("Plate to inspect")
        for item in (self.open_btn, self.build_btn, self.compare, self.source):
            row.addWidget(item)
        row.addStretch()
        main.addLayout(row)
        self.preview = MeshPreviewWidget(title="PAINT REVIEW")
        self.preview.canvas.review_paint = True
        main.addWidget(self.preview, 1)
        self.strip = PaintStrip(self.preview)
        main.addWidget(self.strip)
        self.summary = QLabel()
        self.details = QLabel("", objectName="muted")
        for label in (self.summary, self.details):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            main.addWidget(label)
        foot = QHBoxLayout()
        self.open_in = QPushButton("Open in Heal mesh", objectName="go")
        self.close_btn = QPushButton("Close")
        self.above, self.below, self.fit = QPushButton("Top"), QPushButton("Bottom"), QPushButton("Reset")
        for control, pitch in ((self.above, 90), (self.below, -90), (self.fit, None)):
            control.setAutoDefault(False)
            control.clicked.connect(lambda _, p=pitch: self._camera(p))
            foot.addWidget(control)
        foot.addStretch()
        self.geometry_btn = QPushButton("Geometry only…")
        self.geometry_btn.setToolTip("Open the original placed STL without paint, then save a copy for repair")
        self.geometry_btn.clicked.connect(self._geometry)
        foot.addWidget(self.geometry_btn)
        foot.addWidget(self.open_in)
        foot.addWidget(self.close_btn)
        main.addLayout(foot)
        self.source.currentIndexChanged.connect(self._show)
        self.open_btn.clicked.connect(lambda: self._choose(False))
        self.compare.clicked.connect(lambda: self._choose(True))
        self.build_btn.clicked.connect(self._build)
        self.open_in.clicked.connect(self._use)
        self.close_btn.clicked.connect(self.reject)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._check)
        self.timer.start(1500)
        self._controls()
        self.summary.setText("Open or drop a reduced .maquette.zip or .3mf to inspect its paint without slicing.")
        self.details.setText("Building runs a local H2C test slice with dual 0.4 mm nozzles, PLA Basic, "
                             "Textured PEI and tree supports. Nothing is sent to a printer.")

    def _camera(self, pitch):
        self.preview.set_view_mode("3d")
        if pitch is None:
            self.preview.canvas.reset_camera()
        else:
            self.preview.canvas.set_camera_state(0, pitch, 1.37)

    def _controls(self):
        idle = self.worker is None
        project = self.views and self.views[0].facts.get("kind") == "maquette"
        index = self.source.currentIndex()
        active = self.views[index] if 0 <= index < len(self.views) else None
        self.open_btn.setEnabled(idle)
        self.build_btn.setText("Build checked plate…" if project else "Build from Maquette…")
        self.build_btn.setEnabled(idle and (not project or self.views[0].facts["can_build"]))
        self.build_btn.setToolTip("Run a local H2C test slice. Choose a new output folder. No printer job.")
        self.source.setEnabled(idle)
        self.source.setVisible(len(self.views) > 1)
        self.open_in.setEnabled(idle and active is not None and active.path.suffix.lower() == ".3mf")
        self.geometry_btn.setVisible(self.project_path is not None and index < 1)
        self.geometry_btn.setEnabled(idle and self.project_path is not None)
        self.compare.setText("Check H2C plate…" if project else "Compare copy…")
        self.compare.setEnabled(idle and bool(self.views))
        for control in (self.above, self.below, self.fit):
            control.setEnabled(idle and bool(self.views))
        self.close_btn.setEnabled(idle)

    def _choose(self, compare):
        kinds = "Editable project (*.3mf)" if compare else "Saved paint (*.3mf *.maquette.zip)"
        path, _ = QFileDialog.getOpenFileName(self, "Choose saved paint", "", kinds)
        if path:
            self.start(Path(path), compare=compare)

    def _build(self):
        if not self._check():
            return
        checked = bool(self.views and maquette_colors.is_project(self.views[0].path))
        if checked:
            project = self.views[0].path
        else:
            project, _ = QFileDialog.getOpenFileName(self, "Choose a reduced project", "", "Maquette (*.maquette.zip)")
        if not project:
            return
        suggested = str(Path(project).with_suffix("").with_suffix("")) + " H2C"
        dialog = QFileDialog(self, "New folder for the editable H2C plate and local test slice")
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setLabelText(QFileDialog.DialogLabel.Accept, "Build & check")
        dialog.selectFile(suggested)
        if dialog.exec() and dialog.selectedFiles():
            self.start(Path(project), build_to=Path(dialog.selectedFiles()[0]), compare=checked)

    def _drop(self, event):
        urls = event.mimeData().urls()
        if self.worker is not None or len(urls) != 1 or not urls[0].isLocalFile():
            return None
        path = Path(urls[0].toLocalFile())
        if path.name.lower().endswith((".3mf", ".maquette.zip")) and path.is_file():
            event.acceptProposedAction()
            return path
        return None

    def dragEnterEvent(self, event):
        self._drop(event)

    def dropEvent(self, event):
        source = self._drop(event)
        if source:
            self.start(source)

    def start(self, path, *, build_to=None, compare=False):
        if self.worker is not None:
            return
        self.message = ""
        self.views = self.views[:1] if compare else []
        if not self.views:
            self.project_path = path if maquette_colors.is_project(path) and not build_to else None
        self.strip.clear()
        if not self.views:
            self.preview.clear()
        self.source.clear()
        self.worker = _Worker(path, build_to, self, self.views[0] if self.views else None)
        self.worker.finished.connect(self._done)
        self.summary.setText("Running Maquette and a local H2C test slice…" if build_to
                             else "Restoring the saved paint in Maquette…" if maquette_colors.is_project(path)
                             else "Reading the saved faces…")
        self.details.setText(str(path))
        self._controls()
        self.worker.start()

    def _done(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        if worker.error:
            self.message = worker.error
        else:
            self.views.append(worker.result)
        if len(self.views) == 2:
            self.message = worker.comparison or face_paint.comparison_text(*(v.facts for v in self.views))
        self.source.blockSignals(True)
        names = ("Maquette", "H2C plate") if worker.comparison else ("Original", "Copy")
        for name in names[:len(self.views)]:
            self.source.addItem(name)
        self.source.setCurrentIndex(len(self.views)-1)
        self.source.blockSignals(False)
        self._controls()
        self._show()

    def _show(self, *_):
        index = self.source.currentIndex()
        if index < 0:
            self.summary.setText(self.message)
            self.details.clear()
            return
        if not self._check():
            return
        self._controls()
        view = self.views[index]
        self.preview.display_scene(view.scene, preserve_camera=len(self.views) > 1)
        self.strip.load(view)
        self.summary.setText(self.message or view.note)
        self.details.setText((view.note + "\n" if self.message else "") + f"{view.path}   ·   {view.facts['sha256'][:12]}")

    def _check(self):
        if self.worker is not None:
            return False
        if all(view.current() for view in self.views):
            return True
        self.views.clear()
        self.source.clear()
        self.strip.clear()
        self.preview.clear()
        self._controls()
        self.summary.setText("The saved project, plate or report changed. Open the file again to refresh the review.")
        self.details.clear()
        return False

    def _use(self):
        if self.views and self._check() and self.open_in.isEnabled():
            self.selected = self.views[self.source.currentIndex()].path
            self.accept()

    def _geometry(self):
        if self.project_path and self._check():
            expected = self.views[0].facts["sha256"] if self.views else None
            self.geometry = (self.project_path, expected)
            self.accept()

    def done(self, code):
        if self.worker is None:
            self.timer.stop()
            self.preview.close()
            super().done(code)

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)
