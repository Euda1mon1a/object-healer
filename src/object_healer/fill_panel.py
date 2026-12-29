"""Fill plate tab: Maker Suite two-pane inspector + live 2D/2.5D/3D build-plate stage."""
import html
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from . import assemble as asm
from . import core_veneer as cv
from . import plate_fill as pf
from . import theme
from .plate_stage import PlateStage

try:
    from . import shared_attention
except ImportError:  # pragma: no cover - parallel worker fallback
    shared_attention = None

MUTED, GOOD, BAD = theme.TEXT_MUTED, theme.GOOD, theme.BAD
LOAD_ERRORS = (pf.FillError, OSError, KeyError, ValueError, zipfile.BadZipFile, RecursionError)


def _file_signature(path: Path | None) -> tuple[int, int] | None:
    if shared_attention is not None and hasattr(shared_attention, "file_signature"):
        return shared_attention.file_signature(path)
    if path is None:
        return None
    try:
        st = Path(path).stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _file_changed(path: Path | None, prev_sig: tuple[int, int] | None) -> bool:
    if shared_attention is not None and hasattr(shared_attention, "file_changed"):
        return bool(shared_attention.file_changed(path, prev_sig))
    if prev_sig is None or path is None:
        return False
    cur = _file_signature(path)
    return cur is not None and cur != prev_sig


def _sec_label(text: str) -> QLabel:
    w = QLabel(text)
    w.setObjectName("section")
    return w


class FillPanel(QWidget):
    ui_focus_changed = pyqtSignal(dict)

    def __init__(self, recent=None, opener=None, on_send_to_bambu=None, on_send_to_heal=None):
        super().__init__()
        self._recent = recent if recent is not None else (lambda: pf.recent_project())
        self._open = opener if opener is not None else (lambda path: pf.open_in_bambu(path))
        self._on_send_to_bambu = on_send_to_bambu
        self._on_send_to_heal = on_send_to_heal
        self._plan = None
        self._multi = None
        self._source = None   # (path, (mtime_ns, size)) of what is loaded
        self._source_path: Path | None = None
        self._source_sig: tuple[int, int] | None = None
        self._chosen = False  # True once a file was picked by hand: stop following Bambu
        self._preview_mode = "assemble"  # "assemble" or "one-plate"
        self._view_mode = "3d"           # "3d", "2.5d", or "2d"
        self._last_output: Path | None = None
        self._written: dict[Path, tuple[int, int] | None] = {}  # kits this window wrote, as written
        self.setAcceptDrops(True)
        self._build_ui()
        self._watch_timer = QTimer(self)
        self._watch_timer.setInterval(2500)
        self._watch_timer.timeout.connect(self.check_source_changed)
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            self._watch_timer.start()
        self.reload()

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        split = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(split, 1)

        # --- Left Inspector Rail (#inspector) ---
        sidebar = QWidget()
        sidebar.setObjectName("inspector")
        controls = QVBoxLayout(sidebar)
        controls.setContentsMargins(18, 12, 18, 8)
        controls.setSpacing(7)

        src_hdr = QHBoxLayout()
        src_hdr.addWidget(_sec_label("SOURCE PROJECT"))
        src_hdr.addStretch()
        latest = QPushButton("Latest from Bambu")
        latest.setObjectName("clear")
        latest.setCursor(Qt.CursorShape.PointingHandCursor)
        latest.setToolTip("Use the project Bambu Studio opened or saved most recently")
        latest.clicked.connect(self.use_latest)
        src_hdr.addWidget(latest)
        controls.addLayout(src_hdr)

        box = QFrame()
        box.setObjectName("card")
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(12, 10, 12, 10)
        box_layout.setSpacing(8)
        self._source_label = QLabel("")
        self._source_label.setWordWrap(True)
        self._source_label.setStyleSheet("background: transparent;")
        box_layout.addWidget(self._source_label)

        src_btns = QHBoxLayout()
        choose = QPushButton("Choose 3MF…")
        choose.setCursor(Qt.CursorShape.PointingHandCursor)
        choose.clicked.connect(self._choose)
        src_btns.addWidget(choose)
        self._reveal_src_btn = QPushButton("Reveal file")
        self._reveal_src_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reveal_src_btn.clicked.connect(self._reveal_source)
        src_btns.addWidget(self._reveal_src_btn)
        box_layout.addLayout(src_btns)
        controls.addWidget(box)

        controls.addWidget(_sec_label("PRINTER & BUILD PLATE"))
        self._printer = QComboBox()
        self._printer.addItem("Source project bed", "source")
        self._printer.addItem("Bambu Lab H2C (330 × 320 · Dual Nozzle)", "h2c")
        self._printer.addItem("Bambu Lab A1 (256 × 256 · Single Nozzle)", "a1")
        self._printer.setToolTip(
            "Choose whether to keep the source project's bed or target Bambu Lab H2C or Bambu Lab A1"
        )
        controls.addWidget(self._printer)

        self._printer_hint = QLabel("", objectName="muted")
        self._printer_hint.setWordWrap(True)
        controls.addWidget(self._printer_hint)

        controls.addWidget(_sec_label("LAYOUT & COPIES"))
        row_copies = QHBoxLayout()
        lbl_c = QLabel("Copies on plate 1")
        lbl_c.setObjectName("muted")
        row_copies.addWidget(lbl_c)
        row_copies.addStretch()
        self._count = QSpinBox()
        self._count.setRange(1, 999)
        self._count.setValue(10)
        self._count.setFixedWidth(96)
        row_copies.addWidget(self._count)
        controls.addLayout(row_copies)

        row_gap = QHBoxLayout()
        lbl_g = QLabel("Part clearance gap")
        lbl_g.setObjectName("muted")
        row_gap.addWidget(lbl_g)
        row_gap.addStretch()
        self._gap = QDoubleSpinBox()
        self._gap.setRange(0.0, 30.0)
        self._gap.setSingleStep(0.5)
        self._gap.setDecimals(1)
        self._gap.setValue(4.0)
        self._gap.setSuffix(" mm")
        self._gap.setFixedWidth(96)
        row_gap.addWidget(self._gap)
        controls.addLayout(row_gap)

        self._turn = QCheckBox("Rotate 90° on build plate")
        controls.addWidget(self._turn)

        self._fil_section = _sec_label("FILAMENT & NOZZLE GROUPING")
        controls.addWidget(self._fil_section)
        self._red_base = QCheckBox("Red base tiers (slot 3 → Left nozzle)")
        self._red_base.setToolTip("Set stepped base/tier sections to filament slot 3 (Red)")
        self._red_base.setChecked(True)
        controls.addWidget(self._red_base)

        self._core_veneer = QCheckBox("Black core + color veneer")
        self._core_veneer.setToolTip(
            "Inset an internal Black core modifier inside colored parts, leaving only an outer color veneer"
        )
        self._core_veneer.setChecked(False)
        controls.addWidget(self._core_veneer)

        self._veneer_row = QWidget()
        vrow = QHBoxLayout(self._veneer_row)
        vrow.setContentsMargins(0, 0, 0, 0)
        lbl_v = QLabel("Veneer shell thickness")
        lbl_v.setObjectName("muted")
        vrow.addWidget(lbl_v)
        vrow.addStretch()
        self._veneer_mm = QDoubleSpinBox()
        self._veneer_mm.setRange(0.4, 5.0)
        self._veneer_mm.setSingleStep(0.2)
        self._veneer_mm.setDecimals(1)
        self._veneer_mm.setValue(0.8)
        self._veneer_mm.setSuffix(" mm")
        self._veneer_mm.setFixedWidth(96)
        vrow.addWidget(self._veneer_mm)
        controls.addWidget(self._veneer_row)

        self._swatches = QHBoxLayout()
        self._swatches.setSpacing(6)
        controls.addLayout(self._swatches)

        controls.addWidget(_sec_label("PHYSICAL OUTPUT"))
        self._info = QLabel("")
        self._info.setWordWrap(True)
        self._info.setTextFormat(Qt.TextFormat.PlainText)
        controls.addWidget(self._info)

        self._note = QLabel("")
        self._note.setWordWrap(True)
        self._note.setTextFormat(Qt.TextFormat.PlainText)  # messages can quote the file
        self._note.setStyleSheet(f"color: {MUTED}; font-size: 12px;")
        controls.addWidget(self._note)
        controls.addStretch()

        inspector_scroll = QScrollArea()
        inspector_scroll.setWidgetResizable(True)
        inspector_scroll.setWidget(sidebar)
        inspector_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        inspector = QWidget()
        inspector.setObjectName("inspector")
        inspector.setMinimumWidth(338)
        inspector.setMaximumWidth(396)
        insp_layout = QVBoxLayout(inspector)
        insp_layout.setContentsMargins(0, 0, 0, 0)
        insp_layout.setSpacing(0)
        insp_layout.addWidget(inspector_scroll, 1)

        footer = QVBoxLayout()
        footer.setContentsMargins(18, 10, 18, 14)
        footer.setSpacing(7)
        self._fill_btn = QPushButton("Fill plate")
        self._fill_btn.setObjectName("heal")
        self._fill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fill_btn.clicked.connect(self.fill)
        footer.addWidget(self._fill_btn)

        self._pack_btn = QPushButton("Pack on plate 1")
        self._pack_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pack_btn.clicked.connect(self.pack)
        self._pack_btn.setVisible(False)
        footer.addWidget(self._pack_btn)
        insp_layout.addLayout(footer)
        split.addWidget(inspector)

        # --- Right Workspace Stage ---
        workspace = QWidget()
        main = QVBoxLayout(workspace)
        main.setContentsMargins(22, 16, 22, 16)
        main.setSpacing(10)

        self._stage_title = QLabel("Build plate workspace")
        self._stage_title.setStyleSheet("font-size: 17px; font-weight: 600;")
        main.addWidget(self._stage_title)

        self._stage_facts = QLabel("Bambu Studio .3mf plate layout · Bambu Lab A1 & H2C workbench",
                                   objectName="muted")
        main.addWidget(self._stage_facts)

        self._reload_banner = QFrame()
        self._reload_banner.setObjectName("reloadBanner")
        rb_row = QHBoxLayout(self._reload_banner)
        rb_row.setContentsMargins(10, 6, 10, 6)
        rb_row.setSpacing(8)
        self._reload_banner_label = QLabel("Project changed on disk — reload to inspect latest")
        self._reload_banner_label.setTextFormat(Qt.TextFormat.PlainText)
        self._reload_banner_label.setStyleSheet(
            f"color: {theme.ACCENT_HI}; font-size: 12px; font-weight: 600; border: none;"
        )
        rb_row.addWidget(self._reload_banner_label, 1)
        self._reload_btn = QPushButton("Reload (⌘R)")
        self._reload_btn.setProperty("class", "pillWarn")
        self._reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reload_btn.clicked.connect(self.reload_source)
        rb_row.addWidget(self._reload_btn)
        self._reload_banner.setVisible(False)
        main.addWidget(self._reload_banner)

        modes = QHBoxLayout()
        self._mode_btns = {}
        for key, text in (("assemble", "Assembled 1-Piece"), ("one-plate", "Packed 1-Plate")):
            b = QPushButton(text)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self._set_preview_mode(k))
            self._mode_btns[key] = b
            modes.addWidget(b)
        modes.addStretch()
        self._view_btns = {}
        for key, text, tip in (
            ("3d", "3D", "Interactive 3D mesh & build-plate orbit preview"),
            ("2.5d", "2.5D", "Oblique 2.5D slice stack & core/veneer cutaway"),
            ("2d", "2D", "Top-down 2D build-plate schematic & ruler dimensions"),
        ):
            vb = QPushButton(text)
            vb.setToolTip(tip)
            vb.setCursor(Qt.CursorShape.PointingHandCursor)
            vb.clicked.connect(lambda _=False, k=key: self._set_view_mode(k))
            self._view_btns[key] = vb
            modes.addWidget(vb)
        self._send_heal_btn = QPushButton("Heal mesh →")
        self._send_heal_btn.setObjectName("clear")
        self._send_heal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_heal_btn.setToolTip("Send this project to the Heal mesh tab for 3D inspection and repair")
        self._send_heal_btn.clicked.connect(self._send_to_heal)
        self._send_heal_btn.setVisible(self._on_send_to_heal is not None)
        modes.addWidget(self._send_heal_btn)
        self._send_bambu_btn = QPushButton("Prepare for Bambu →")
        self._send_bambu_btn.setObjectName("clear")
        self._send_bambu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_bambu_btn.setToolTip("Send this .3mf project to the Prepare for Bambu tab")
        self._send_bambu_btn.clicked.connect(self._send_to_bambu)
        self._send_bambu_btn.setVisible(self._on_send_to_bambu is not None)
        modes.addWidget(self._send_bambu_btn)
        self._reveal_out_btn = QPushButton("Reveal in Finder")
        self._reveal_out_btn.setObjectName("clear")
        self._reveal_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reveal_out_btn.clicked.connect(self._reveal_source)
        modes.addWidget(self._reveal_out_btn)
        main.addLayout(modes)

        self._stage = PlateStage()
        self._stage.files_dropped.connect(self._on_stage_drop)
        main.addWidget(self._stage, 1)

        hint = QLabel("Bambu Studio opens the generated .3mf beside your source file.", objectName="muted")
        hint.setWordWrap(True)
        main.addWidget(hint)
        split.addWidget(workspace)
        split.setSizes([356, 704])
        split.setStretchFactor(1, 1)

        for widget, signal in ((self._count, "valueChanged"), (self._gap, "valueChanged"),
                               (self._turn, "toggled"),
                               (self._red_base, "toggled"), (self._core_veneer, "toggled"),
                               (self._veneer_mm, "valueChanged")):
            getattr(widget, signal).connect(self._refresh)
        self._printer.currentIndexChanged.connect(self._on_printer_changed)

    # --- source ---------------------------------------------------------------------------

    def target_printer(self) -> str:
        return str(self._printer.currentData() or "source")

    def set_target_printer(self, printer: str):
        idx = self._printer.findData(printer)
        if idx >= 0:
            self._printer.setCurrentIndex(idx)

    def _set_default_printer(self, printer: str):
        idx = self._printer.findData(printer)
        if idx >= 0:
            self._printer.blockSignals(True)
            self._printer.setCurrentIndex(idx)
            self._printer.blockSignals(False)

    def _active_cfg(self) -> dict:
        target = self.target_printer()
        if self._multi is not None:
            return self._multi._active_cfg(printer=target)
        if self._plan is not None:
            return self._plan._active_cfg(printer=target)
        return {}

    def _effective_printer_kind(self) -> str:
        target = self.target_printer()
        if target in ("a1", "h2c"):
            return target
        return asm.detect_printer_kind(self._active_cfg())

    def _on_printer_changed(self, _index: int):
        self._refresh()
        self._emit_ui_focus()

    def focus_state(self) -> dict:
        src = self._source_path or (self._source[0] if self._source else None)
        out = self._last_output
        kind = self._effective_printer_kind()
        printer = kind if kind != "other" else self.target_printer()
        if self._multi is not None:
            status = f"multi:{self._preview_mode}"
        elif self._plan is not None:
            status = f"plan:{self._count.value()}"
        else:
            status = "empty"
        return {
            "active_tab": "fill",
            "selected_path": str(src) if src else None,
            "output_path": str(out) if out else None,
            "target_printer": printer,
            "status": status,
            "view_mode": self._view_mode,
        }

    def _emit_ui_focus(self):
        self.ui_focus_changed.emit(self.focus_state())

    def _set_preview_mode(self, mode: str):
        self._preview_mode = mode
        self._refresh()
        self._emit_ui_focus()

    def set_view_mode(self, mode: str):
        self._set_view_mode(mode)

    def instrument_snapshot(self) -> dict:
        active = self._multi or self._plan
        kind = self._effective_printer_kind()
        if kind == "h2c":
            printer_label, printer_detail, p_tone = "H2C", "330×320 · dual", "warn"
        elif kind == "a1":
            printer_label, printer_detail, p_tone = "A1", "256×256 · single", "warn"
        elif active is not None:
            bed = active.bed_for(printer=self.target_printer())
            printer_label = "Source"
            printer_detail = f"{bed[2] - bed[0]:.0f}×{bed[3] - bed[1]:.0f} mm"
            p_tone = "muted"
        else:
            printer_label, printer_detail, p_tone = "—", "", "muted"
        if active is None:
            return {
                "printer_label": printer_label,
                "printer_detail": printer_detail,
                "printer_tone": p_tone,
                "ams_slots": None,
                "ams_colours": [],
                "ams_warn": False,
                "health_label": "PLATE",
                "health_text": "No plate loaded",
                "health_tone": "muted",
                "active_defects": None,
                "fixed_defects": None,
                "view_mode": self._view_mode.upper(),
            }
        cfg = self._active_cfg()
        colours = list(cfg.get("filament_colour") or [])
        rot = 90.0 if self._turn.isChecked() else 0.0
        if self._multi is not None:
            lay = self._multi.layout(self._preview_mode, self._count.value(), self._gap.value(), rot, **self._multi_opts())
            ams_slots = int(getattr(lay, "ams_slots", 0) or len(colours) or 0)
            count_txt = f"{self._multi.part_count} parts · " + ("Fits" if lay.fits else "Overflow")
        else:
            lay = self._layout()
            ams_slots = int(getattr(lay, "ams_slots", 0) or len(colours) or 0)
            count_txt = f"{lay.count} copies · " + ("Fits" if lay.fits else "Overflow")
        shown_cols = colours[:ams_slots] if (kind == "a1" and ams_slots and ams_slots < len(colours)) else colours
        return {
            "printer_label": printer_label,
            "printer_detail": printer_detail,
            "printer_tone": p_tone,
            "ams_slots": ams_slots if ams_slots > 0 else (len(shown_cols) or None),
            "ams_colours": [str(c) if str(c).startswith("#") else f"#{c}" for c in shown_cols],
            "ams_warn": bool(kind == "a1" and ams_slots > asm.A1_AMS_LITE_SLOTS),
            "health_label": "PLATE",
            "health_text": count_txt,
            "health_tone": "good" if lay.fits else "bad",
            "active_defects": None,
            "fixed_defects": None,
            "view_mode": self._view_mode.upper(),
        }

    def _set_view_mode(self, mode: str):
        self._view_mode = mode
        self._stage.set_view_mode(mode)
        self._refresh()
        self._emit_ui_focus()

    def _on_stage_drop(self, paths: list[str]):
        for p in paths:
            if p.lower().endswith((".3mf", ".stl", ".obj")):
                self.load(p, chosen=True)
                break

    def active_file(self) -> Path | None:
        target = self._last_output or (self._source[0] if self._source else None)
        if target and Path(target).exists():
            return Path(target)
        return None

    def _send_to_heal(self):
        target = self.active_file()
        if target is not None and self._on_send_to_heal is not None:
            self._on_send_to_heal(target)

    def _send_to_bambu(self):
        target = self.active_file()
        if target is not None and target.suffix.lower() == ".3mf" and self._on_send_to_bambu is not None:
            self._on_send_to_bambu(target)

    def _reveal_source(self):
        target = self.active_file()
        if target is not None:
            if sys.platform == "darwin" and target.is_file():
                try:
                    subprocess.Popen(["open", "-R", str(target)])
                    return
                except OSError:
                    pass
            folder = target.parent if target.is_file() else target
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def reload(self):
        """Follow Bambu Studio's latest project unless a file was chosen by hand."""
        if not self._chosen:
            rec = self._recent()
            if rec is not None:
                rec = Path(rec)
                base_stem = asm.re.sub(r"_(assembled(_x\d+)?|one_plate|x\d+)(-\d+)?$", "", rec.stem)
                base_path = rec.with_name(f"{base_stem}.3mf")
                if base_path != rec and base_path.is_file():
                    rec = base_path
            if (
                rec is not None
                and self._source_path is not None
                and rec == self._source_path
                and (self._plan is not None or self._multi is not None)
            ):
                self.check_source_changed()
                return
            self.load(rec)

    def use_latest(self):
        self._chosen = False
        self._source = None
        self._source_path = None
        self._source_sig = None
        self._reload_banner.setVisible(False)
        self.reload()

    def check_source_changed(self) -> bool:
        """Return True if the loaded source changed on disk; show non-destructive amber banner."""
        if self._source_path is None or self._source_sig is None:
            self._reload_banner.setVisible(False)
            return False
        changed = _file_changed(self._source_path, self._source_sig)
        self._reload_banner.setVisible(bool(changed))
        return bool(changed)

    def reload_source(self) -> bool:
        """Reload the current source from disk while preserving PlateStage camera yaw/pitch/zoom."""
        if self._source_path is None:
            self._reload_banner.setVisible(False)
            return False
        cam = (self._stage._yaw, self._stage._pitch, self._stage._zoom)
        prev_printer = self.target_printer()
        prev_view = self._view_mode
        self.load(self._source_path, chosen=self._chosen, force=True)
        if prev_printer and prev_printer != self.target_printer():
            self._set_default_printer(prev_printer)
            self._refresh()
        self._view_mode = prev_view
        self._stage.set_view_mode(prev_view)
        self._stage._yaw, self._stage._pitch, self._stage._zoom = cam
        self._stage.update()
        self._reload_banner.setVisible(False)
        self._emit_ui_focus()
        return self._plan is not None or self._multi is not None

    def load(self, path, chosen=False, *, force=False):
        orig_path = Path(path) if path else None
        path = orig_path
        self._chosen = self._chosen or chosen
        sig = _file_signature(orig_path) if orig_path else None
        stamp = (orig_path, sig) if orig_path else None
        if not force and stamp == self._source and (self._plan is not None or self._multi is not None):
            return  # unchanged since it was read
        self._source, self._plan, self._multi = stamp, None, None
        self._source_path = orig_path
        self._source_sig = sig
        self._reload_banner.setVisible(False)
        self._last_output = None
        self._note.setText("")
        if path is None:
            self._source_label.setText("No Bambu Studio project yet. Choose a 3MF or drop one here.")
        else:
            if path.suffix.lower() in (".stl", ".obj"):
                try:
                    path = cv.wrap_mesh_as_3mf(path)
                except LOAD_ERRORS as e:
                    self._source_label.setText(html.escape(path.name))
                    self._say(str(e), BAD)
                    self._refresh()
                    self._emit_ui_focus()
                    return
            try:
                self._plan = pf.Plan(path)
            except pf.FillError as e:
                if "different objects" in str(e):
                    try:
                        self._multi = asm.MultiPlan(path)
                    except LOAD_ERRORS as me:
                        self._source_label.setText(html.escape(path.name))
                        self._say(str(me), BAD)
                    else:
                        self._count.blockSignals(True)
                        self._count.setValue(1)
                        self._count.blockSignals(False)
                        name, detail = (html.escape(s) for s in
                                        (path.name, f"{self._multi.name} · {self._multi.printer}"))
                        self._source_label.setText(f"<b>{name}</b><br><span style='color:{MUTED}'>"
                                                   f"{detail}</span>")
                else:
                    self._source_label.setText(html.escape(path.name))
                    self._say(str(e), BAD)
            except LOAD_ERRORS as e:
                self._source_label.setText(html.escape(path.name))
                self._say(str(e), BAD)
            else:
                # Only probe MultiPlan when the single object actually contains >1 component
                # (avoids parsing an 83 MB single-part 3MF XML a second time!).
                comp_count = len(asm.re.findall(r"<component\b", self._plan.model))
                if comp_count > 1:
                    try:
                        mp = asm.MultiPlan(path)
                        if (not self._plan.layout(1).fits or mp.part_count >= 4) and mp.part_count > 1 and mp.layout("assemble", 1).fits:
                            self._multi, self._plan = mp, None
                            self._count.blockSignals(True)
                            self._count.setValue(1)
                            self._count.blockSignals(False)
                    except LOAD_ERRORS:
                        pass
                active = self._multi or self._plan
                name, detail = (html.escape(s) for s in
                                (path.name, f"{active.name} · {active.printer}"))
                self._source_label.setText(f"<b>{name}</b><br><span style='color:{MUTED}'>"
                                           f"{detail}</span>")  # names come from the file
        if self._multi is not None:
            src_kind = asm.detect_printer_kind(self._multi.cfg)
            if src_kind == "a1":
                self._set_default_printer("a1")
            elif src_kind == "h2c" or asm.BBL_SYSTEM.is_dir():
                self._set_default_printer("h2c")
            else:
                self._set_default_printer("source")
        elif self._plan is not None:
            self._set_default_printer("source")
        self._refresh()
        self._emit_ui_focus()

    def try_load_project(self, path) -> bool:
        """Load a 3MF path only if it is a valid Bambu Studio project; return True on success."""
        try:
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
                if not ({pf.MODEL, pf.MSET, pf.PSET} <= names):
                    return False
        except LOAD_ERRORS:
            return False
        self.load(path, chosen=True)
        return self._plan is not None or self._multi is not None

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a Bambu Studio project or mesh", "",
            "3MF or Mesh (*.3mf *.stl *.obj);;Bambu Studio project (*.3mf)"
        )
        if path:
            self.load(path, chosen=True)

    def dragEnterEvent(self, event):
        if any(u.toLocalFile().lower().endswith((".3mf", ".stl", ".obj")) for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        for u in event.mimeData().urls():
            if u.toLocalFile().lower().endswith((".3mf", ".stl", ".obj")):
                self.load(u.toLocalFile(), chosen=True)
                break

    def showEvent(self, event):
        super().showEvent(event)
        if self._chosen:
            self.check_source_changed()
        else:
            self.reload()  # Bambu may have opened or saved something since

    def closeEvent(self, event):
        self._watch_timer.stop()
        super().closeEvent(event)

    # --- layout and fill --------------------------------------------------------------------

    def _layout(self):
        core_ext = "black" if self._core_veneer.isChecked() else None
        return self._plan.layout(
            self._count.value(), self._gap.value(),
            90.0 if self._turn.isChecked() else 0.0,
            core_extruder=core_ext, veneer_mm=self._veneer_mm.value(),
            printer=self.target_printer(),
        )

    def _multi_opts(self):
        target = self.target_printer()
        cfg = self._multi._active_cfg(printer=target) if self._multi is not None else {}
        red_s = asm.find_color_slots(cfg.get("filament_colour") or []).get("red", "3")
        return {
            "printer": target,
            "base_extruder": red_s if self._red_base.isChecked() else None,
            "core_extruder": "black" if self._core_veneer.isChecked() else None,
            "veneer_mm": self._veneer_mm.value(),
        }

    def _update_printer_hint(self, kind: str, ams_slots: int = 0):
        target = self.target_printer()
        if kind == "a1":
            if ams_slots > asm.A1_AMS_LITE_SLOTS:
                self._printer_hint.setText(
                    f"256×256 mm · Single nozzle · Back-left tower · "
                    f"AMS Lite {ams_slots}/{asm.A1_AMS_LITE_SLOTS} slots"
                )
                self._printer_hint.setStyleSheet(f"color: {theme.ACCENT_HI}; font-size: 12px;")
            else:
                self._printer_hint.setText(
                    "256×256 · Single nozzle · Back-left tower · AMS Lite"
                )
                self._printer_hint.setStyleSheet("")
        elif kind == "h2c":
            self._printer_hint.setText(
                "330×320 · Dual nozzle (25–325 shared) · Back-right tower"
            )
            self._printer_hint.setStyleSheet("")
        else:
            active = self._multi or self._plan
            if active is not None:
                bed = active.bed_for(printer=target)
                self._printer_hint.setText(
                    f"{bed[2] - bed[0]:.0f} × {bed[3] - bed[1]:.0f} mm · Source project bed"
                )
            else:
                self._printer_hint.setText("Uses the build plate saved inside your .3mf project")
            self._printer_hint.setStyleSheet("")

    def _update_swatches(self, kind: str, ams_slots: int = 0):
        while self._swatches.count():
            item = self._swatches.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        active = self._multi or self._plan
        if active is None:
            return
        cfg = self._active_cfg()
        colours = list(cfg.get("filament_colour") or [])
        if kind == "a1" and ams_slots and ams_slots < len(colours):
            colours = colours[:ams_slots]
        slots = asm.find_color_slots(colours)
        red_s = slots.get("red", "3")
        blk_s = cv.resolve_core_slot(colours, "black")
        is_h2c_multi = self._multi is not None and kind == "h2c"
        if is_h2c_multi:
            self._red_base.setText(f"Red base tiers (slot {red_s} → Left nozzle)")
            self._red_base.setToolTip(
                f"Set stepped base/tier sections to filament slot {red_s} (Red) for H2C Left nozzle grouping"
            )
        else:
            self._red_base.setText(f"Red base tiers (slot {red_s})")
            self._red_base.setToolTip(f"Set stepped base/tier sections to filament slot {red_s} (Red)")
        self._core_veneer.setText(f"Black core (slot {blk_s}) + color veneer")
        base_slot = red_s if (self._multi is not None and self._red_base.isChecked()) else "1"
        right_slots = {blk_s, slots.get("gold", "4")}
        for idx, raw in enumerate(colours[:9]):
            slot = str(idx + 1)
            hex_col = raw if str(raw).startswith("#") else f"#{raw}"
            nozzle = ""
            if is_h2c_multi:
                if slot == base_slot:
                    nozzle = " · L"
                elif slot in right_slots:
                    nozzle = " · R"
            elif self._core_veneer.isChecked() and slot == blk_s:
                nozzle = " · C"
            chip = QLabel(f"{slot}{nozzle}")
            chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chip.setFixedSize(38 if nozzle else 24, 24)
            ink = theme.BG_OBSIDIAN if QColor(hex_col).lightness() > 140 else "#ffffff"
            over_ams = kind == "a1" and (idx + 1) > asm.A1_AMS_LITE_SLOTS
            border = BAD if over_ams else (theme.ACCENT if nozzle else theme.BORDER_STRONG)
            chip.setStyleSheet(
                f"background: {hex_col}; color: {ink}; border: 1.5px solid {border}; "
                f"border-radius: 5px; font-size: 11px; font-weight: 600;"
            )
            extra = " (beyond 4-slot AMS Lite)" if over_ams else ""
            chip.setToolTip(f"Filament slot {slot}: {hex_col}{nozzle}{extra}")
            self._swatches.addWidget(chip)
        self._swatches.addStretch()

    def _refresh(self):
        is_multi = self._multi is not None
        has_any = is_multi or (self._plan is not None)
        kind = self._effective_printer_kind()
        self._fil_section.setText(
            "FILAMENT & NOZZLE GROUPING" if (is_multi and kind == "h2c") else "FILAMENT & COLOR OPTIONS"
        )
        self._fil_section.setVisible(has_any)
        self._red_base.setVisible(is_multi)
        self._core_veneer.setVisible(has_any)
        self._veneer_row.setVisible(has_any and self._core_veneer.isChecked())
        for key, btn in self._mode_btns.items():
            btn.setVisible(is_multi)
            cls = "segOn" if key == self._preview_mode else "seg"
            btn.setProperty("class", cls)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        for key, vbtn in self._view_btns.items():
            vbtn.setVisible(has_any)
            cls = "segOn" if key == self._view_mode else "seg"
            vbtn.setProperty("class", cls)
            vbtn.style().unpolish(vbtn)
            vbtn.style().polish(vbtn)
        self._stage.set_view_mode(self._view_mode)
        active_file = self.active_file()
        self._reveal_src_btn.setEnabled(active_file is not None)
        self._reveal_out_btn.setEnabled(active_file is not None)
        self._send_heal_btn.setEnabled(active_file is not None)
        self._send_bambu_btn.setEnabled(
            active_file is not None and active_file.suffix.lower() == ".3mf"
        )

        rot = 90.0 if self._turn.isChecked() else 0.0

        if is_multi:
            opts = self._multi_opts()
            lay_asm = self._multi.layout("assemble", self._count.value(), self._gap.value(), rot, **opts)
            lay_pack = self._multi.layout("one-plate", 1, self._gap.value(), rot, **opts)
            active_lay = lay_asm if self._preview_mode == "assemble" else lay_pack
            ams_slots = int(getattr(active_lay, "ams_slots", 0) or 0)
            self._update_printer_hint(kind, ams_slots)
            self._update_swatches(kind, ams_slots)
            self._info.setText(lay_asm.summary() + "\n" + lay_pack.summary())
            self._info.setStyleSheet(f"color: {GOOD if (lay_asm.fits or lay_pack.fits) else BAD};")
            self._fill_btn.setText("Assemble 1 object")
            self._fill_btn.setEnabled(lay_asm.fits)
            self._pack_btn.setVisible(True)
            self._pack_btn.setEnabled(lay_pack.fits)

            src_name = self._source[0].name if (self._source and self._source[0]) else "Project"
            mode_title = "Assembled 1-Piece Print" if self._preview_mode == "assemble" else "Packed 1-Plate Layout"
            self._stage_title.setText(f"{src_name} · {mode_title}")
            if kind == "a1":
                printer_lbl = "Bambu Lab A1 (256 × 256 mm · Single Nozzle)"
                base_lbl = f"Red base (Slot {lay_asm.base_extruder})" if lay_asm.base_extruder else "Original slot colors"
                if ams_slots > asm.A1_AMS_LITE_SLOTS:
                    base_lbl += f" · AMS Lite {ams_slots}/{asm.A1_AMS_LITE_SLOTS} slots"
            elif kind == "h2c":
                printer_lbl = "Bambu Lab H2C (330 × 320 mm · Dual Nozzle)"
                base_lbl = "Red base (Left nozzle)" if lay_asm.base_extruder else "Original slot colors"
            else:
                printer_lbl = self._multi.printer
                base_lbl = f"Red base (Slot {lay_asm.base_extruder})" if lay_asm.base_extruder else "Original slot colors"
            if active_lay.core_extruder:
                base_lbl += f" · Black core (Slot {active_lay.core_extruder}, {active_lay.veneer_mm:g}mm veneer)"
            self._stage_facts.setText(f"{printer_lbl} · {self._multi.part_count} parts · {base_lbl}")
            self._stage.set_state(multi=self._multi, layout=active_lay,
                                  mode=self._preview_mode, rotate=rot)
            return

        self._pack_btn.setVisible(False)
        self._fill_btn.setText("Fill plate")
        if self._plan is None:
            self._update_printer_hint(kind, 0)
            self._update_swatches(kind, 0)
            self._info.setText("")
            self._fill_btn.setEnabled(False)
            self._stage_title.setText("Build plate workspace")
            self._stage_facts.setText("Open or drop a Bambu Studio .3mf project to preview plate placement")
            self._stage.set_state()
            return
        lay = self._layout()
        ams_slots = int(getattr(lay, "ams_slots", 0) or 0)
        self._update_printer_hint(kind, ams_slots)
        self._update_swatches(kind, ams_slots)
        self._info.setText(lay.summary())
        self._info.setStyleSheet(f"color: {GOOD if lay.fits else BAD};")
        self._fill_btn.setEnabled(lay.fits)
        src_name = self._source[0].name if (self._source and self._source[0]) else self._plan.name
        self._stage_title.setText(f"{src_name} · {lay.count} copies on Plate 1")
        if kind == "a1":
            printer_lbl = "Bambu Lab A1 (256 × 256 mm · Single Nozzle)"
        elif kind == "h2c":
            printer_lbl = "Bambu Lab H2C (330 × 320 mm · Dual Nozzle)"
        else:
            printer_lbl = self._plan.printer
        ams_lbl = (f" · AMS Lite {ams_slots}/{asm.A1_AMS_LITE_SLOTS} slots"
                   if (kind == "a1" and ams_slots > asm.A1_AMS_LITE_SLOTS) else "")
        core_lbl = f" · Black core (Slot {lay.core_extruder}, {lay.veneer_mm:g}mm veneer)" if lay.core_extruder else ""
        self._stage_facts.setText(f"{printer_lbl} · {lay.part[0]:.1f} × {lay.part[1]:.1f} mm footprint{ams_lbl}{core_lbl}")
        self._stage.set_state(plan=self._plan, layout=lay, mode="fill", rotate=rot)

    def _say(self, text, color=MUTED):
        self._note.setText(text)
        self._note.setStyleSheet(f"color: {color}; font-size: 12px;")

    def fill(self):
        if self._multi is not None:
            self._preview_mode = "assemble"
            return self._write_multi("assemble")
        if self._plan is None:
            return None
        lay = self._layout()
        try:
            out = self._plan.write(lay, self._plan.default_output(lay.count))
        except LOAD_ERRORS as e:
            self._say(str(e), BAD)
            return None
        return self._finish_open(out)

    def pack(self):
        if self._multi is None:
            return None
        self._preview_mode = "one-plate"
        return self._write_multi("one-plate")

    def _kit_target(self, usual: Path) -> Path:
        """The usual name, or the next number when that file is not exactly what this window wrote.

        Bambu Studio opens the kit in place, so a save there puts edits under the usual name.
        """
        out, n = usual, 2
        while out.exists() and (out == self._multi.path or self._written.get(out) != _file_signature(out)):
            out, n = usual.with_name(f"{usual.stem}-{n}.3mf"), n + 1
        return out

    def _write_multi(self, mode):
        rot = 90.0 if self._turn.isChecked() else 0.0
        lay = self._multi.layout(mode, self._count.value(), self._gap.value(), rot, **self._multi_opts())
        suffix = f"_assembled_x{lay.count}" if (mode == "assemble" and lay.count > 1) else (
            "_assembled" if mode == "assemble" else "_one_plate"
        )
        stem = asm.re.sub(r"_(assembled(_x\d+)?|one_plate|x\d+)(-\d+)?$", "", self._multi.out_stem)
        usual = self._multi.out_dir / f"{stem}{suffix}.3mf"
        target = self._kit_target(usual)
        kept = "" if target == usual else f" Kept the existing {usual.name}."
        try:
            out = self._multi.write(lay, target, force=True)
        except LOAD_ERRORS as e:
            self._say(str(e), BAD)
            return None
        self._written[Path(out)] = _file_signature(Path(out))
        self._refresh()
        return self._finish_open(out, kept)

    def _finish_open(self, out, kept=""):
        self._last_output = Path(out)
        active_file = self.active_file()
        self._reveal_src_btn.setEnabled(active_file is not None)
        self._reveal_out_btn.setEnabled(active_file is not None)
        self._send_heal_btn.setEnabled(active_file is not None)
        self._send_bambu_btn.setEnabled(
            active_file is not None and active_file.suffix.lower() == ".3mf"
        )
        self._emit_ui_focus()
        try:
            self._open(out)
        except (OSError, subprocess.SubprocessError) as e:
            self._say(f"Wrote {out.name}, but Bambu Studio did not open it: {e}{kept}", BAD)
            return out
        self._say(f"Wrote {out.name} beside the source and opened it in Bambu Studio.{kept}", GOOD)
        return out
